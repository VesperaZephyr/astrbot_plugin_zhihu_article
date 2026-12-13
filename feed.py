# -*- coding: utf-8 -*-
"""知乎答主动态转发：白名单答主的新回答 / 新文章，截图 + 链接推送到指定会话。"""

import asyncio
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

logger = logging.getLogger(__name__)

KV_STATE = "zhihu_feed_delivery_v2"
KV_SEEN = "zhihu_feed_seen_v1"
KV_BASELINE = "zhihu_feed_baseline_v1"

API_ANSWERS = ("https://www.zhihu.com/api/v4/members/{token}/answers"
               "?limit={limit}&offset=0&sort_by=created")
API_ARTICLES = ("https://www.zhihu.com/api/v4/members/{token}/articles"
                "?limit={limit}&offset=0&sort_by=created")

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "Referer": "https://www.zhihu.com",
    "Accept": "*/*",
}

_TAG_RE = re.compile(r"<[^>]+>")


def parse_watch_users(raw: Any) -> List[str]:
    """把配置文本拆成 url_token 列表，兼容主页链接 / /people/xxx / 纯 token。"""
    tokens: List[str] = []
    for part in re.split(r"[,，;；\s]+", str(raw or "")):
        part = part.strip()
        if not part:
            continue
        match = re.search(r"zhihu\.com/people/([^/?#\s]+)", part)
        token = match.group(1) if match else part.strip("/")
        if token and token not in tokens:
            tokens.append(token)
    return tokens


def parse_push_targets(raw: Any) -> List[str]:
    """解析推送目标（unified_msg_origin），逗号 / 换行 / 空格分隔。"""
    return [p.strip() for p in re.split(r"[,，;；\s]+", str(raw or "")) if p.strip()]


def _clean(text: Any, limit: int) -> str:
    plain = _TAG_RE.sub("", str(text or ""))
    plain = re.sub(r"\s+", " ", plain).strip()
    if len(plain) > limit:
        plain = plain[:limit].rstrip() + "…"
    return plain


def _stamp(ts: Any) -> str:
    try:
        value = int(ts or 0)
    except (TypeError, ValueError):
        return ""
    return time.strftime("%m-%d %H:%M", time.localtime(value)) if value else ""


def item_url(kind: str, item: Dict[str, Any]) -> str:
    if kind == "answer":
        question = item.get("question") or {}
        qid = question.get("id")
        return f"https://www.zhihu.com/question/{qid}/answer/{item.get('id')}" if qid else ""
    return f"https://zhuanlan.zhihu.com/p/{item.get('id')}"


def format_card(kind: str, author: str, item: Dict[str, Any]) -> str:
    """把一条回答/文章渲染成轻量文本（截图失败时的兜底，也作为图片附言）。"""
    if kind == "answer":
        question = item.get("question") or {}
        title = _clean(question.get("title"), 80) or "知乎回答"
        head = "【回答】"
        extra = ""
    else:
        title = _clean(item.get("title") or item.get("excerpt_title"), 80) or "知乎文章"
        head = "【文章】"
        extra = _clean(item.get("excerpt"), 100)

    lines = [f"📚 知乎动态 · {author}", f"{head}{title}"]
    if extra:
        lines.append(extra)
    stamp = _stamp(item.get("created_time") or item.get("created"))
    if stamp:
        lines.append(f"🕒 {stamp}")
    url = item_url(kind, item)
    if url:
        lines.append(url)
    return "\n".join(lines)


class ZhihuFeedPoller:
    """后台轮询白名单答主，发现新内容就推送「截图 + 链接」。"""

    def __init__(self, plugin):
        self.plugin = plugin
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._poll_lock = asyncio.Lock()

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())
        logger.info("[ZhihuFeed] 答主动态轮询已启动")

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except Exception:
                pass
            self._task = None

    async def _loop(self) -> None:
        await asyncio.sleep(30)
        while self._running:
            try:
                pushed = await self.poll_once()
                if pushed:
                    logger.info(f"[ZhihuFeed] 本轮推送 {len(pushed)} 条动态")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(f"[ZhihuFeed] 轮询失败: {exc}", exc_info=True)
            await asyncio.sleep(self._int("feed_poll_interval_minutes", 10, 1, 240) * 60)

    def _int(self, key: str, default: int, low: int, high: int) -> int:
        try:
            value = int(self.plugin.config.get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))

    async def status_text(self):
        state = await self.plugin.get_kv_data(KV_STATE, {}) or {}
        queue = state.get("queue", {})
        count = sum(len(job["targets"]) for job in queue.values())
        def stamp(key):
            ts = state.get(key)
            return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "暂无"
        return (f"知乎订阅｜最近一轮 {state.get('status', '尚未轮询')}\n"
                f"上次成功抓取 {stamp('fetched')}，上次提交发送 {stamp('sent')}\n"
                f"待发动态 {len(queue)} 条，待投递目标共 {count} 个\n"
                f"认证退避至 {stamp('retry_at') if state.get('retry_at', 0) > time.time() else '无'}")

    async def poll_once(self, dry_run: bool = False) -> List[str]:
        async with self._poll_lock:
            return await self._poll(dry_run)

    async def _poll(self, dry_run):
        import copy
        tokens = parse_watch_users(self.plugin.config.get("feed_watch_users", ""))
        targets = list(dict.fromkeys(parse_push_targets(self.plugin.config.get("feed_push_targets", ""))))
        if not tokens or (not targets and not dry_run):
            return []
        state = copy.deepcopy(await self.plugin.get_kv_data(KV_STATE, {}) or {})
        seen = state.setdefault("seen", {})
        queue = state.setdefault("queue", {})
        # Never replay a removed subscription or send queued items to a new target.
        for key, job in list(queue.items()):
            job["targets"] = [t for t in job["targets"] if t in targets]
            if job["token"] not in tokens or not job["targets"]:
                del queue[key]
        legacy = await self.plugin.get_kv_data(KV_SEEN, {}) or {}
        cookie = self.plugin._get_cookie()
        limit = self._int("feed_scan_limit", 5, 1, 10)
        per_user = self._int("feed_max_per_user", 2, 1, 10)
        max_total = self._int("feed_max_per_poll", 5, 1, 20)
        push_history = bool(self.plugin.config.get("feed_push_history_on_start", False))
        errors = []
        if state.get("retry_at", 0) <= time.time():
            for token in tokens:
                try:
                    author, groups = await self._fetch(token, cookie, limit)
                except Exception as exc:
                    msg = str(exc) if re.fullmatch(r"HTTP \d{3}", str(exc)) else type(exc).__name__
                    errors.append(msg)
                    if msg in ("HTTP 401", "HTTP 403"):
                        failures = min(6, state.get("auth_errors", 0) + 1)
                        state["auth_errors"] = failures
                        interval = self._int("feed_poll_interval_minutes", 10, 1, 240)
                        state["retry_at"] = time.time() + min(12*3600, interval * 60 * 2**failures) - 1
                        if failures == 1 and not dry_run:
                            logger.warning("[ZhihuFeed] %s，暂停抓取并退避，请检查知乎登录状态及接口权限", msg)
                        break
                    continue
                state["fetched"] = time.time()
                migrated = token not in seen
                old = set(legacy.get(token, [])) if migrated else set()
                baseline = migrated and not old and not push_history
                history = seen.setdefault(token, [])
                for kind, items in groups:
                    for item in reversed(items):
                        cid = str(item.get("id") or "")
                        key = f"{token}:{kind}:{cid}"
                        if not cid or key in history or key in queue:
                            continue
                        history.append(key)
                        if baseline or cid in old:
                            continue
                        # Store just enough for a later card, without author profiles or full bodies.
                        brief = {k:item.get(k) for k in ("id","created_time","created")}
                        brief.update(title=_clean(item.get("title"),80), excerpt=_clean(item.get("excerpt"),100))
                        q = item.get("question") or {}
                        brief["question"] = {"id":q.get("id"), "title":_clean(q.get("title"),80)}
                        queue[key] = dict(token=token, kind=kind, author=author, item=brief, targets=targets[:])
                seen[token] = history[-100:]
            if not errors:
                state.update(auth_errors=0, retry_at=0)
            state["status"] = "、".join(sorted(set(errors))) if errors else "正常"
        if not dry_run:
            # Discovery and the outstanding target list must commit together, before any sends.
            await self.plugin.put_kv_data(KV_STATE, state)
        sent, counts = [], {}
        attempts = 0
        for key, job in list(queue.items()):
            token = job["token"]
            if attempts >= max_total:
                break
            if counts.get(token, 0) >= per_user:
                continue
            counts[token] = counts.get(token, 0) + 1
            attempts += 1
            args = (job["kind"], job["author"], job["item"])
            if dry_run:
                sent.append(format_card(*args))
                continue
            paths, text = await self._payload(*args, cookie)
            for target in list(job["targets"]):
                try:
                    await self._send_payload(target, paths, text)
                except Exception as exc:
                    logger.warning("[ZhihuFeed] 投递失败，保留重试：%s", type(exc).__name__)
                else:
                    job["targets"].remove(target)
                    state["sent"] = time.time()
                    if not job["targets"]:
                        del queue[key]
                        sent.append(text)
                    await self.plugin.put_kv_data(KV_STATE, state)
                await asyncio.sleep(1)
            if job["targets"]:
                # Rotate failures so a broken destination cannot starve later items.
                queue[key] = queue.pop(key)
        if not dry_run:
            await self.plugin.put_kv_data(KV_STATE, state)
        return sent

    async def latest_payloads(self, count: int = 3, token: str = "") -> List[Tuple[List[str], str]]:
        """立刻取白名单答主最近的动态（不读写去重状态，供手动查看/测试用）。"""
        tokens = [token] if token else parse_watch_users(self.plugin.config.get("feed_watch_users", ""))
        if not tokens:
            return []
        count = max(1, min(10, int(count)))
        cookie = self.plugin._get_cookie()
        collected: List[Tuple[int, str, str, Dict[str, Any]]] = []
        for tk in tokens:
            try:
                author, groups = await self._fetch(tk, cookie, max(3, count))
            except Exception as exc:
                logger.warning(f"[ZhihuFeed] 拉取 {tk} 失败: {exc}")
                continue
            for kind, items in groups:
                for item in items:
                    ts = int(item.get("created_time") or item.get("created") or 0)
                    collected.append((ts, kind, author, item))
            await asyncio.sleep(0.8)
        collected.sort(key=lambda row: row[0], reverse=True)
        payloads = []
        for _ts, kind, author, item in collected[:count]:
            payloads.append(await self._payload(kind, author, item, cookie))
        return payloads

    async def _payload(self, kind: str, author: str, item: Dict[str, Any], cookie: str):
        """生成一条动态的发送内容：(图片路径列表, 文本)。"""
        text = format_card(kind, author, item)
        if not self.plugin.config.get("feed_send_screenshot", True):
            return [], text
        url = item_url(kind, item)
        if not url:
            return [], text
        try:
            from .renderer import ZhihuRenderer
            paths = await ZhihuRenderer.render_direct_zhihu_page(
                url=url,
                cookie_str=cookie,
                max_slice_height=self._int("feed_image_max_height", 4000, 1000, 12000),
                content_width=self._int("content_width", 760, 600, 1000),
                content_padding=self._int("content_padding", 26, 0, 60),
                wait_timeout=float(self._int("content_wait_timeout", 25, 5, 90)),
            )
        except Exception as exc:
            logger.warning(f"[ZhihuFeed] 截图失败，退回文本: {exc}")
            return [], text
        usable = [p for p in paths if os.path.exists(p) and os.path.getsize(p) > 2048]
        return usable[:1], text

    async def _send_payload(self, umo: str, paths: List[str], text: str) -> None:
        from astrbot.api.event import MessageChain
        from astrbot.api.message_components import Image, Plain

        chain = []
        for path in paths:
            chain.append(Image.fromFileSystem(path))
        chain.append(Plain(text))
        if not await self.plugin.context.send_message(umo, MessageChain(chain)):
            raise RuntimeError("未找到目标平台")

    async def _fetch(self, token: str, cookie: str, limit: int):
        headers = dict(HEADERS)
        if cookie:
            headers["Cookie"] = cookie
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async def read(url: str) -> List[Dict[str, Any]]:
                async with session.get(url, headers=headers) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"HTTP {resp.status}")
                    data = await resp.json(content_type=None)
                    if not isinstance(data.get("data"), list):
                        raise ValueError("动态数据缺失")
                    return data["data"]

            answers = await read(API_ANSWERS.format(token=token, limit=limit))
            await asyncio.sleep(1.2)
            articles = await read(API_ARTICLES.format(token=token, limit=limit))

        author = token
        for item in (answers[:1] + articles[:1]):
            name = ((item.get("author") or {}).get("name") or "").strip()
            if name:
                author = name
                break
        return author, [("answer", answers), ("article", articles)]
