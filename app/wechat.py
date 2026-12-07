"""微信公众号消息回调（明文模式）。"""
from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections import Counter
from typing import Dict

try:
    from defusedxml import ElementTree as ET
except ImportError:
    from xml.etree import ElementTree as ET  # type: ignore[assignment]

from . import prompts
from .config import settings
from .qa import QAService

MAX_BYTES = 2000


def check_signature(token: str, signature: str, timestamp: str, nonce: str) -> bool:
    if not token:
        return False
    raw = "".join(sorted([token, timestamp, nonce]))
    return hashlib.sha1(raw.encode()).hexdigest() == signature


def parse_message(body: bytes) -> Dict[str, str]:
    root = ET.fromstring(body)
    return {child.tag: (child.text or "") for child in root}


def _cdata(s: str) -> str:
    return "<![CDATA[" + s.replace("]]>", "]]]]><![CDATA[>") + "]]>"


def text_reply(to_user: str, from_user: str, content: str) -> str:
    return (
        f"<xml><ToUserName>{_cdata(to_user)}</ToUserName><FromUserName>{_cdata(from_user)}</FromUserName>"
        f"<CreateTime>{int(time.time())}</CreateTime><MsgType><![CDATA[text]]></MsgType>"
        f"<Content>{_cdata(content)}</Content></xml>"
    )


def to_wechat_text(md: str) -> str:
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', md)
    s = re.sub(r"\*\*(.+?)\*\*", r"【\1】", s)
    s = re.sub(r"^#+\s*", "", s, flags=re.M)
    s = re.sub(r"^\s*[-*]\s+", "• ", s, flags=re.M)
    return s.strip()


def _truncate_bytes(s: str, limit: int) -> str:
    b = s.encode()
    if len(b) <= limit:
        return s
    return b[: limit - 10].decode("utf-8", errors="ignore") + "……"


class WeChatHandler:
    def __init__(self, qa: QAService):
        self.qa = qa
        self.pending: Dict[str, asyncio.Task] = {}
        self.attempts: Counter = Counter()

    @property
    def h5_link(self) -> str:
        return f'<a href="{settings.public_base_url}/chat?channel=wechat_h5">打开网页版问答</a>'

    def _format(self, res: Dict) -> str:
        text = to_wechat_text(res["answer"])
        if res.get("suggestions"):
            text += "\n\n你可能还想问：\n" + "\n".join(f"· {s}" for s in res["suggestions"][:3])
        tail = f"\n\n多轮对话请{self.h5_link}"
        return _truncate_bytes(text, MAX_BYTES - len(tail.encode())) + tail

    async def handle(self, body: bytes) -> str:
        msg = parse_message(body)
        user, me = msg.get("FromUserName", ""), msg.get("ToUserName", "")
        mtype = msg.get("MsgType")

        if mtype == "event":
            if msg.get("Event") == "subscribe":
                return text_reply(user, me, f"{prompts.WELCOME}\n\n直接在对话框发送问题即可，或{self.h5_link}")
            return "success"

        content = msg.get("Content", "") if mtype == "text" else msg.get("Recognition", "")
        if not content.strip():
            return text_reply(user, me, "目前只支持文字提问哦～请直接输入你的问题。")

        key = msg.get("MsgId") or f"{user}:{msg.get('CreateTime')}"
        self.attempts[key] += 1
        task = self.pending.get(key)
        if task is None:
            task = asyncio.create_task(self.qa.ask(content, session_id=user, channel="wechat_mp"))
            self.pending[key] = task
            asyncio.get_running_loop().call_later(60, self._cleanup, key)

        timeout = 4.5 if self.attempts[key] >= 3 else 30
        try:
            res = await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except asyncio.TimeoutError:
            return text_reply(user, me, f"这个问题比较复杂，正在整理答案……\n请稍后重新发送，或{self.h5_link}")
        return text_reply(user, me, self._format(res))

    def _cleanup(self, key: str) -> None:
        self.pending.pop(key, None)
        self.attempts.pop(key, None)
