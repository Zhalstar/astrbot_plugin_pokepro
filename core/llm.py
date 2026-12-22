from astrbot.api import logger
from astrbot.api.provider import ProviderRequest
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.star.context import Context

from .config import PluginConfig
from .utils import get_nickname

POKE_REPLY = "pokepro:poke_reply"


def parse_poke_text(raw_message: dict) -> tuple[str, str]:
    """按第二个 qq（被戳对象）的位置分隔动作和后缀，兼容缺少动作的通知。"""
    raw_info = raw_message.get("raw_info")
    if not isinstance(raw_info, list):
        return "戳了戳", ""

    action_parts = []
    image_action = ""
    suffix_parts = []
    qq_count = 0
    for item in raw_info:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "qq":
            qq_count += 1
            continue
        if item.get("type") == "img" and qq_count < 2:
            # 文字动作优先；不要把图片链接或文件名当作动作。
            for key in ("txt", "alt", "summary", "desc", "title"):
                value = item.get(key)
                if isinstance(value, str) and value.strip():
                    image_action = " ".join(value.split())
                    break
            image_action = image_action or "（图片动作未知）"
            continue
        # 部分 OneBot 实现省略后缀的 type。
        if item.get("type", "nor") != "nor":
            continue
        text = item.get("txt")
        if not isinstance(text, str):
            continue
        if qq_count >= 2:
            suffix_parts.append(text)
        else:
            action_parts.append(text)

    action = " ".join("".join(action_parts).split()) or image_action or "戳了戳"
    suffix = " ".join("".join(suffix_parts).split())
    return action[:64], suffix[:256]


class LLMService:
    def __init__(self, context: Context, config: PluginConfig):
        self.context = context
        self.cfg = config

    async def request_reply(
        self, event: AiocqhttpMessageEvent, template: str
    ) -> ProviderRequest:
        """标记普通和禁言反馈请求，供框架装配完工具后统一限制。"""
        prompt = await self.build_prompt(event, template)
        conversation = await self.get_conversation(event)
        event.set_extra(POKE_REPLY, True)
        return event.request_llm(prompt=prompt, conversation=conversation)

    async def get_conversation(self, event: AiocqhttpMessageEvent):
        """获取或创建当前会话的 conversation 对象"""
        umo = event.unified_msg_origin
        conv_mgr = self.context.conversation_manager
        try:
            cid = await conv_mgr.get_curr_conversation_id(umo)
            if not cid:
                cid = await conv_mgr.new_conversation(umo, event.get_platform_id())
            return await conv_mgr.get_conversation(umo, cid)
        except Exception as e:
            logger.warning(f"[Pokepro] 获取 conversation 失败: {e}")
            return None

    async def build_prompt(
        self, event: AiocqhttpMessageEvent, prompt_template: str
    ) -> str:
        """构建用户 prompt"""
        raw = getattr(event.message_obj, "raw_message", None)
        if not isinstance(raw, dict):
            raw = {}
        user_id = str(event.get_sender_id() or raw.get("user_id") or "")
        group_id = event.get_group_id() or raw.get("group_id")
        private = group_id in (None, "", 0, "0")
        username = "对方"
        if user_id.isdecimal():
            username = await get_nickname(event.bot, "" if private else group_id, user_id)
        action, suffix = parse_poke_text(raw)
        return prompt_template.format(
            username=username,
            user_id=user_id,
            sender_name=username,
            sender_id=user_id,
            target_name="你",
            target_id=str(raw.get("target_id") or event.get_self_id()),
            direction="被戳",
            scene="私聊" if private else "群聊",
            action=action,
            suffix=suffix,
            poke_text=f"{username}{action}你{suffix}",
        )
