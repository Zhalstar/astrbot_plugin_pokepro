"""短期戳一戳上下文；不向事件队列重新投递通知。"""

import asyncio
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from weakref import WeakKeyDictionary

from astrbot.api import logger

from .llm import parse_poke_text
from .utils import get_nickname


def _id(value) -> str:
    value = str(value or "")
    return value if value.isdecimal() and value != "0" else ""


@dataclass(frozen=True, eq=False)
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


@dataclass
class History:
    pokes: deque = field(default_factory=lambda: deque(maxlen=5))
    reservations: WeakKeyDictionary = field(default_factory=WeakKeyDictionary)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class SendWindow:
    started: int
    expires: float
    remaining: int
    receipt: asyncio.Future | None


class PokeObservations:
    NOTICE = "notice.notify.poke"
    TTL = 120
    TIMEOUT = 3
    SEND_TIMEOUT = 5

    def __init__(self):
        self._listeners = {}
        self._pending = {}
        self._sends = OrderedDict()
        self._seen = OrderedDict()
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
        self._sends.clear()
        self._seen.clear()
        self._recent.clear()

    def _duplicate(self, key, raw, poke):
        delivery = raw.get("notice_id") or raw.get("event_id") or raw.get("message_id")
        stamp = raw.get("time")
        # NapCat 通常只上报秒级 time。无 ID 和时间的适配器只做短时去重。
        identity = (str(delivery),) if delivery else (
            str(stamp), poke.action, poke.suffix, poke.names
        )
        fingerprint = (key, poke.sender, identity)
        if self._seen.get(fingerprint, 0) > poke.at:
            return True
        self._seen[fingerprint] = poke.at + (self.TTL if delivery or stamp else 1)
        self._seen.move_to_end(fingerprint)
        if len(self._seen) > 1024:
            self._seen.popitem(last=False)
        return False

    def _begin_send(self, key, count, receipt=None):
        """OneBot 通知没有 API echo。多个发送尚未结清时，不猜测归属。"""
        now = time.monotonic()
        previous = self._sends.get(key)
        if previous and previous.expires > now:
            count += previous.remaining
            for waiter in (previous.receipt, receipt):
                if waiter is not None and not waiter.done():
                    waiter.set_result(None)
            receipt = None
        self._sends[key] = SendWindow(int(time.time()), now + self.TTL, count, receipt)
        self._sends.move_to_end(key)
        if len(self._sends) > 1024:
            self._sends.popitem(last=False)

    def background_send(self, client, bot, group, target):
        """命令、反戳、跟戳和关键词发送均在调用 API 前登记。"""
        self.watch(client)
        self._begin_send((client, _id(bot), _id(group), _id(target)), 1)

    def _claim(self, key, raw, poke):
        window = self._sends.get(key)
        if not window or window.expires <= poke.at:
            return False
        stamp = raw.get("time")
        if stamp is not None and (not str(stamp).isdecimal() or int(stamp) < window.started):
            return False
        window.remaining -= 1
        if not window.remaining:
            del self._sends[key]
        if window.receipt is None:
            return False
        if not window.receipt.done():
            window.receipt.set_result(poke)
        return True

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
        if self._duplicate(key, raw, poke):
            return
        logger.debug(
            "[PokePro] %s：raw_info=%s，含后缀=%s",
            "主动戳回执" if outgoing else "群友互戳",
            bool(raw.get("raw_info")), bool(raw.get("raw_info") and poke.suffix),
        )
        if outgoing and self._claim(key, raw, poke):
            return

        scope = (client, bot, group, "" if group else poke.target)
        history = self._recent.setdefault(scope, History())
        history.pokes.append(poke)
        self._recent.move_to_end(scope)
        if len(self._recent) > 128:
            self._recent.popitem(last=False)

    @staticmethod
    def _scope(event):
        bot, group = _id(event.get_self_id()), _id(event.get_group_id())
        peer = "" if group else _id(event.get_sender_id())
        return event.bot, bot, group, peer

    def reserve(self, event):
        """在模型排队时记录事件顺序，不等异步请求钩子处理完再抢占队列。"""
        history = self._recent.get(self._scope(event))
        if history and history.pokes:
            history.reservations.setdefault(
                event, (getattr(event, "created_at", time.time()), time.monotonic())
            )

    async def take(self, event):
        """同会话按事件顺序消费；解析失败或取消时保留尚未交付的记录。"""
        client, bot, group, peer = self._scope(event)
        history = self._recent.get((client, bot, group, peer))
        if not history or not history.pokes:
            return []
        self.reserve(event)
        try:
            async with history.lock:
                order, until = history.reservations[event]
                cutoff = time.monotonic() - self.TTL
                earlier = max(
                    (at for created, at in history.reservations.values()
                     if (created, at) < (order, until)),
                    default=0,
                )
                pokes = [
                    p for p in history.pokes if p.at >= cutoff and earlier < p.at <= until
                ]
                lines = await self._describe(client, bot, group, pokes)
                # 解析昵称期间可能又收到通知，不能清空整条队列。
                history.pokes = deque(
                    (p for p in history.pokes if p.at >= cutoff and p not in pokes),
                    maxlen=5,
                )
                return lines
        finally:
            history.reservations.pop(event, None)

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

    async def send_tool(self, sender, client, group, target, times, *, key=None):
        # 包含配置允许的连戳间隔（最多每次 3 秒），不无限等待 OneBot。
        interval = min(3.0, max(0.0, float(sender.cfg.poke_interval)))

        async def transmit():
            # wait_for 可能先让出事件循环；紧贴实际发送登记，避免认领发送前的通知。
            if key is not None:
                self._begin_send(key, times, self._pending[key])
            return await sender.client_send(
                client, target_ids=[target], group_id=group, times=times
            )

        try:
            return await asyncio.wait_for(
                transmit(), timeout=self.SEND_TIMEOUT + interval * times
            )
        except asyncio.TimeoutError as exc:
            raise TimeoutError("OneBot 发送超时，实际发送次数未知，请勿自动重试") from exc

    async def send_and_wait(self, sender, client, bot, group, target, times):
        """先登记再发送，兼容回执先于 API 返回的情况。相同目标不并发认领。"""
        self.watch(client)
        key = (client, _id(bot), _id(group), _id(target))
        if key in self._pending:
            raise ValueError("该会话正在等待同一目标的戳一戳回执，请勿重复发送")
        future = self._pending[key] = asyncio.get_running_loop().create_future()
        try:
            sent = await self.send_tool(sender, client, group, target, times, key=key)
            if not sent:
                return sent, None
            try:
                poke = await asyncio.wait_for(future, self.TIMEOUT)
            except asyncio.TimeoutError:
                logger.debug("[PokePro] 主动戳没有收到匹配的 OneBot 回执")
                return sent, None
        finally:
            self._pending.pop(key, None)
            window = self._sends.get(key)
            if window and window.receipt is future:
                # 超时、取消、连戳的未返回部分仍可能迟到，保留未结清计数。
                window.receipt = None
            if not future.done():
                future.cancel()
        if poke is None:
            return sent, None
        lines = await self._describe(client, key[1], key[2], [poke])
        return sent, lines[0]
