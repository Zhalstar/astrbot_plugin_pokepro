import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
plugin = importlib.import_module(f"{ROOT.name}.main")
config = importlib.import_module(f"{ROOT.name}.core.config")


class PokeEventTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = plugin.PokeproPlugin.__new__(plugin.PokeproPlugin)
        self.bot.cfg = SimpleNamespace(on_poke=False, poke_keywords=["bot"], poke_max_times=5,
                                       poke_interval=0, hit_poke_keywords=lambda value: "bot" in value)
        self.bot.sender = plugin.PokeSender(self.bot.cfg)
        self.client = Mock(group_poke=AsyncMock(), get_login_info=AsyncMock(return_value={"user_id": 10001}))
        adapter = Mock(spec=plugin.AiocqhttpAdapter)
        adapter.get_client.return_value = self.client
        self.bot.context = Mock(get_platform_inst=Mock(return_value=adapter))

    async def test_wakeup_ignores_listener_but_can_explicitly_call_tool(self):
        wakeup = Mock(spec=plugin.AstrMessageEvent)
        wakeup.get_group_id.return_value = "20001"
        wakeup.get_message_type.return_value = plugin.MessageType.GROUP_MESSAGE
        self.assertEqual([m async for m in self.bot.on_message(wakeup)], [])
        self.client.group_poke.assert_not_called()
        message = await self.bot.llm_poke_user(wakeup, "30001", 5)
        self.assertIn("5 次", message)
        self.assertEqual(self.client.group_poke.await_count, 5)
        for call in self.client.group_poke.await_args_list:
            self.assertEqual(call.kwargs, {"user_id": 30001, "group_id": 20001})

    async def test_real_keyword_and_unauthorized_group_command(self):
        event = Mock(spec=plugin.AiocqhttpMessageEvent)
        event.bot = self.client
        event.get_group_id.return_value = "20001"
        event.get_sender_id.return_value = "30001"
        event.get_self_id.return_value = "10001"
        event.is_at_or_wake_command = True
        event.message_str = "bot"
        self.assertEqual([m async for m in self.bot.on_message(event)], [])
        self.client.group_poke.assert_awaited_once_with(group_id=20001, user_id=30001)
        event.message_str = "戳全体成员"
        event.is_admin.return_value = False
        event.get_messages.return_value = []
        await self.bot.on_poke_cmd(event)
        self.client.get_group_msg_history.assert_not_called()
        self.assertEqual(self.client.group_poke.await_count, 1)
        event.message_str = "戳"
        await self.bot.on_poke_cmd(event)
        self.client.get_group_msg_history.assert_not_called()
        self.client.group_poke.assert_awaited_with(group_id=20001, user_id=30001)
        self.assertEqual(self.client.group_poke.await_count, 2)

    def test_legacy_config_is_saved_as_complete_keywords(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            schema = json.loads((ROOT / "_conf_schema.json").read_text("utf-8-sig"))
            cfg = plugin.AstrBotConfig(str(path), schema=schema)
            cfg["poke_keywords"] = " 笨蛋，人机, bot ，"
            with (
                patch.object(config, "get_astrbot_plugin_data_path", return_value=tmp),
                patch.object(config.PluginConfig, "_ensure_non_empty_pools"),
                patch.object(config.PluginConfig, "_collect_meme_images", return_value=[]),
            ):
                instance = config.PluginConfig(cfg, Mock())
            self.assertEqual(json.loads(path.read_text("utf-8-sig"))["poke_keywords"], ["笨蛋", "人机", "bot"])
            self.assertFalse(instance.hit_poke_keywords("人"))
