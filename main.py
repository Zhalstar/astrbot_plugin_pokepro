from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.platform import MessageType
from astrbot.api.star import Context, Star
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
    AiocqhttpAdapter,
)

from .core.config import PluginConfig
from .core.on_poke import GetPokeHandler
from .core.send_poke import PokeSender
from .core.utils import get_ats, get_member_ids


class PokeproPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.cfg = PluginConfig(config, context)
        self.sender = PokeSender(self.cfg)
        self.get_poke_handler = GetPokeHandler(context, self.cfg, self.sender)

    def _normalize_poke_times(self, times: int | str | None) -> int:
        try:
            value = int(times) if times is not None else 1
        except (TypeError, ValueError):
            value = 1
        return max(1, min(self.cfg.poke_max_times, value))

    @filter.command("戳", alias={"戳我", "戳全体成员"})
    async def on_poke_cmd(self, event: AiocqhttpMessageEvent):
        """戳 @某人/我/全体成员"""
        if not isinstance(event, AiocqhttpMessageEvent):
            return
        msg = event.message_str
        end = msg.split()[-1]
        times = self._normalize_poke_times(end if end.isdigit() else 1)

        is_admin = event.is_admin()
        gid = event.get_group_id()
        self_id = event.get_self_id()

        # 获取目标用户ID
        target_ids: list[str] = get_ats(event)
        if "我" in msg:
            target_ids.append(event.get_sender_id())
        if "全体成员" in msg:
            if not is_admin or not gid:
                event.stop_event()
                return
            target_ids = [str(mid) for mid in await get_member_ids(event)]
        if not target_ids and (not is_admin or not gid):
            target_ids = [event.get_sender_id()]
        if not target_ids:
            result: dict = await event.bot.get_group_msg_history(group_id=int(gid))
            messages = result.get("messages", [])
            target_ids = list(
                dict.fromkeys(
                    str(m["sender"]["user_id"])
                    for m in messages
                    if m.get("sender")
                    and str(m["sender"].get("user_id")) != str(self_id)
                )
            )
        if self_id in target_ids:
            target_ids.remove(self_id)
        if not target_ids:
            return

        await self.sender.event_send(
            event,
            target_ids=target_ids,
            times=times,
        )
        event.stop_event()

    @filter.llm_tool()
    async def llm_poke_user(
        self,
        event: AstrMessageEvent,
        user_id: str,
        times: int = 1,
    ) -> str:
        """在当前 OneBot v11 会话中戳指定 QQ 用户。

        Args:
            user_id (string): 目标用户的 QQ 号，例如 12345678。
            times (number): 戳的次数，默认 1 次，上限由插件配置决定。

        Returns:
            戳一戳的执行结果。
        """
        user_id = str(user_id).strip()
        if not user_id.isdecimal():
            return "戳一戳失败：user_id 必须是纯数字 QQ 号"

        actual_times = self._normalize_poke_times(times)

        try:
            target_id = int(user_id)
            if target_id == 0:
                return "戳一戳失败：user_id 不能为 0"

            if isinstance(event, AiocqhttpMessageEvent):
                client = event.bot
                group_id = event.get_group_id()
                self_id = event.get_self_id()
            else:
                adapter = self.context.get_platform_inst(event.get_platform_id())
                if not isinstance(adapter, AiocqhttpAdapter):
                    return "戳一戳失败：请选择 OneBot v11 会话"
                client = adapter.get_client()
                group_id = event.get_group_id()
                if event.get_message_type() == MessageType.GROUP_MESSAGE:
                    # Use the group suffix of an isolated session ID, like the adapter.
                    group_id = group_id or event.get_session_id().rsplit("_", 1)[-1]
                    if not group_id.isdecimal() or int(group_id) == 0:
                        return "戳一戳失败：无法从会话获取有效的群号"
                self_id = str((await client.get_login_info())["user_id"])

            if str(target_id) == self_id:
                return "戳一戳失败：不能戳机器人自己"

            sent = await self.sender.client_send(
                client,
                target_ids=[target_id],
                group_id=group_id,
                times=actual_times,
            )
            if sent < actual_times:
                return f"戳用户 {target_id} 成功 {sent}/{actual_times} 次"
            return f"已戳用户 {target_id} {sent} 次"
        except Exception as e:
            return f"戳一戳失败：{e}"

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AiocqhttpMessageEvent):
        """监听消息"""
        if not isinstance(event, AiocqhttpMessageEvent):
            return
        # 收到自己被戳的事件
        if self.cfg.on_poke:
            async for msg in self.get_poke_handler.handle(event):
                yield msg

        # 关键字触发戳一戳
        if event.is_at_or_wake_command and self.cfg.poke_keywords:
            if self.cfg.hit_poke_keywords(event.message_str):
                await self.sender.event_send(
                    event,
                    target_ids=[event.get_sender_id()],
                    times=1,
                )
