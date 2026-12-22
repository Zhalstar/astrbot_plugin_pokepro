"""短期戳一戳上下文；不向事件队列重新投递通知。"""

import asyncio
import time
from collections import OrderedDict, deque
from dataclasses import dataclass

from astrbot.api import logger

from .llm import parse_poke_text
from .utils import get_nickname


def _id(value) -> str:
    value = str(value or "")
    return value if value.isdecimal() and value != "0" else ""


@dataclass(frozen=True)
class Observation:
    at: float
    sender: str
    target: str
    action: str
    suffix: str
    names: tuple[str, str]

    @classmethod
    def parse(cls, raw):
        if not isinstance(raw, dict) or (
            raw.get("post_type"), raw.get("notice_type"), raw.get("sub_type")
        ) != ("notice", "notify", "poke"):
            return None
        sender, target = _id(raw.get("user_id")), _id(raw.get("target_id"))
        if not sender or not target:
            return None
        nodes = raw.get("raw_info")
        names = []
        if isinstance(nodes, list):
            for node in nodes:
                if isinstance(node, dict) and node.get("type") == "qq":
                    name = node.get("nm")
                    names.append(name if isinstance(name, str) else "")
                    if len(names) == 2:
                        break
        names.extend([""] * (2 - len(names)))
        action, suffix = parse_poke_text(raw)
        if not isinstance(nodes, list) or not nodes:
            suffix = "（未上报动作原文及后缀）"
        return cls(time.monotonic(), sender, target, action, suffix, (names[0], names[1]))


class PokeObservations:
    NOTICE = "notice.notify.poke"
    TTL = 120
    TIMEOUT = 3

    def __init__(self):
        self._listeners = {}
        self._pending = {}
        self._recent = OrderedDict()

    def watch(self, client):
        """仅监听自己的发送回执，不依赖框架是否过滤自身消息。"""
        if client in self._listeners:
            return

        async def receive(raw):
            self.observe(client, raw, outgoing=True)

        client.subscribe(self.NOTICE, receive)
        self._listeners[client] = receive

    def close(self):
        for client, callback in self._listeners.items():
            client.unsubscribe(self.NOTICE, callback)
        self._listeners.clear()
        for future in self._pending.values():
            if not future.done():
                future.set_result(None)
        self._pending.clear()
        self._recent.clear()

    def observe(self, client, raw, *, outgoing=False):
        poke = Observation.parse(raw)
        if poke is None:
            return
        bot, group = _id(raw.get("self_id")), _id(raw.get("group_id"))
        if not bot or poke.target == bot or (poke.sender == bot) != outgoing:
            return
        if not outgoing and not group:
            return

        # 同一平台的多个机器人、不同群和不同私聊对象均隔离。
        key = (client, bot, group, poke.target)
        logger.debug(
            "[PokePro] %s：raw_info=%s，含后缀=%s",
            "主动戳回执" if outgoing else "群友互戳",
            bool(raw.get("raw_info")), bool(raw.get("raw_info") and poke.suffix),
        )
        if outgoing and key in self._pending:
            future = self._pending[key]
            if not future.done():
                future.set_result(poke)
            return

        scope = (client, bot, group, "" if group else poke.target)
        queue = self._recent.setdefault(scope, deque(maxlen=5))
        queue.append(poke)
        self._recent.move_to_end(scope)
        if len(self._recent) > 128:
            self._recent.popitem(last=False)

    async def take(self, event):
        """只将同一群或同一私聊的近期互动交给下一次模型请求。"""
        client = event.bot
        bot, group = _id(event.get_self_id()), _id(event.get_group_id())
        peer = "" if group else _id(event.get_sender_id())
        scope = (client, bot, group, peer)
        cutoff = time.monotonic() - self.TTL
        pokes = [p for p in self._recent.pop(scope, ()) if p.at >= cutoff]
        return await self._describe(client, bot, group, pokes)

    @staticmethod
    async def _describe(client, bot, group, pokes):
        if not pokes:
            return []
        names = {bot: "你"}
        users = set()
        for poke in pokes:
            for uid, name in zip((poke.sender, poke.target), poke.names):
                users.add(uid)
                if name.strip():
                    names.setdefault(uid, " ".join(name.split())[:48])

        async def resolve(uid):
            try:
                name = await asyncio.wait_for(get_nickname(client, group, uid), 1.5)
                names[uid] = " ".join(str(name).split())[:48] or uid
            except (asyncio.TimeoutError, ValueError, TypeError, AttributeError):
                names[uid] = uid

        await asyncio.gather(*(resolve(uid) for uid in users - names.keys()))
        return [
            f"{names[p.sender]}{p.action}{names[p.target]}{p.suffix}"
            for p in pokes
        ]

    async def send_and_wait(self, sender, client, bot, group, target, times):
        """先登记再发送，兼容回执先于 API 返回的情况。相同目标不并发认领。"""
        self.watch(client)
        key = (client, _id(bot), _id(group), _id(target))
        if key in self._pending:
            raise ValueError("该会话正在等待同一目标的戳一戳回执，请勿重复发送")
        future = self._pending[key] = asyncio.get_running_loop().create_future()
        try:
            sent = await sender.client_send(
                client, target_ids=[target], group_id=group, times=times
            )
            if not sent:
                return sent, None
            try:
                poke = await asyncio.wait_for(future, self.TIMEOUT)
            except asyncio.TimeoutError:
                logger.debug("[PokePro] 主动戳没有收到匹配的 OneBot 回执")
                return sent, None
        finally:
            self._pending.pop(key, None)
            if not future.done():
                future.cancel()
        if poke is None:
            return sent, None
        lines = await self._describe(client, key[1], key[2], [poke])
        return sent, lines[0]
