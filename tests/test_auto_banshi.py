import asyncio
import base64
import io
import json
import logging
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from PIL import Image, PngImagePlugin

# Load the plugin root under a stable package name, as MaiBot does.
import importlib.util
import sys
ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("auto_banshi", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
module = importlib.util.module_from_spec(spec)
sys.modules["auto_banshi"] = module
spec.loader.exec_module(module)

from auto_banshi.core import SentStore, decode_image, decision, decision_details, pixel_digest, resolve_stream
from auto_banshi.plugin import AutoBanshi
from auto_banshi.settings import Settings
from maibot_sdk.context import PluginContext


def picture(animated=False):
    out = io.BytesIO()
    im = Image.new("RGB", (12, 12), "red")
    if animated:
        im.save(out, format="GIF", save_all=True,
                append_images=[Image.new("RGB", (12, 12), "blue")], duration=100, loop=0)
    else:
        im.save(out, format="PNG")
    return base64.b64encode(out.getvalue()).decode()


class CoreTests(unittest.TestCase):
    def test_old_form_hidden_without_losing_legacy_settings(self):
        schema = AutoBanshi().get_webui_config_schema(plugin_id="PPZSSQY.auto-banshi")
        self.assertEqual(schema["sections"], {})
        self.assertEqual([w["id"] for w in schema["runtime_widgets"]], ["dashboard_guide"])
        config = Settings.model_validate({"forward": {"active": True, "source": "A", "target": "B", "rules": "旧规则"}})
        self.assertTrue(config.forward.active)
        self.assertEqual(config.model_dump()["forward"]["rules"], "旧规则")

    def test_reason_is_short_single_line(self):
        accepted, reason = decision_details(json.dumps({"forward": True, "reason": "符合规则\n红色图片\x1b"}))
        self.assertTrue(accepted)
        self.assertEqual(reason, "符合规则 红色图片")
        self.assertEqual(len(decision_details(json.dumps({"forward": False, "reason": "字" * 500}))[1]), 400)
        with self.assertRaises(ValueError):
            decision_details('{"forward":true,"reason":123}')

    def test_animation_fingerprint_includes_later_frames_and_timing(self):
        original = base64.b64decode(picture(True))
        for color, duration in [("green", 100), ("blue", 200)]:
            out = io.BytesIO()
            Image.new("RGB", (12, 12), "red").save(out, format="GIF", save_all=True,
                append_images=[Image.new("RGB", (12, 12), color)], duration=duration, loop=0)
            self.assertNotEqual(pixel_digest(original), pixel_digest(out.getvalue()))

    def test_animation_and_size(self):
        self.assertFalse(decode_image(picture(), 10000)[1])
        self.assertTrue(decode_image(picture(True), 10000)[1])
        with self.assertRaises(ValueError):
            decode_image(picture(), 1)
        with self.assertRaises(Exception):
            decode_image("not an image", 10000)

    def test_strict_model_decision(self):
        self.assertTrue(decision('{"forward": true}'))
        self.assertFalse(decision('```json\n{"forward": false}\n```'))
        for text in ['{"forward":"false"}', '{"forward":1}', 'yes', '{}']:
            with self.assertRaises((ValueError, TypeError)):
                decision(text)

    def test_duplicate_names_fail_closed(self):
        streams = [{"stream_id": "a", "group_id": "1", "group_name": "群"},
                   {"stream_id": "b", "group_id": "2", "group_name": "群"}]
        with self.assertRaises(ValueError):
            resolve_stream(streams, "群")
        self.assertEqual(resolve_stream(streams, "b")["group_id"], "2")

    def test_dedup_survives_restart_and_is_per_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sent.db"
            db = SentStore(path)
            db.add("a", "sha", "pixels-v1:test")
            db.close()
            db = SentStore(path)
            self.assertTrue(db.contains("a", "sha"))
            self.assertTrue(db.contains("a", "pixels-v1:test"))
            self.assertFalse(db.contains("b", "pixels-v1:test"))
            self.assertFalse(db.contains("b", "sha"))
            db.close()


class PluginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = AutoBanshi()
        self.p._plugin_config_instance = Settings.model_validate({"forward": {
            "active": True, "source": "源群", "target": "目标群", "rules": "转发红色图片",
            "interval_seconds": 1,
        }})
        streams = [{"stream_id": "source", "group_id": "1", "group_name": "源群", "account_id": "bot", "scope": ""},
                   {"stream_id": "target", "group_id": "2", "group_name": "目标群", "account_id": "bot", "scope": ""}]
        self.ctx = SimpleNamespace(
            paths=SimpleNamespace(data_dir=Path(self.tmp.name)), logger=logging.getLogger("test"),
            chat=SimpleNamespace(get_group_streams=AsyncMock(return_value=PluginContext._normalize_capability_result(
                "chat.get_group_streams", {"success": True, "streams": streams}))),
            llm=SimpleNamespace(generate=AsyncMock(return_value={"success": True, "response": '{"forward":true}'})),
            send=SimpleNamespace(image=AsyncMock(return_value={"sent": True}), emoji=AsyncMock(return_value={"sent": True})),
        )
        self.p._ctx = self.ctx
        await self.p.on_load()

    async def asyncTearDown(self):
        await self.p.on_unload()
        self.tmp.cleanup()

    def message(self, animated=False):
        return {"platform": "qq", "account_id": "bot", "scope": "", "session_id": "source",
                "message_info": {"group_info": {"group_id": "1", "group_name": "源群"}, "user_info": {"user_id": "human"}},
                "raw_message": [{"type": "image", "binary_data_base64": picture(animated)}]}

    async def drain(self):
        await asyncio.wait_for(self.p.queue.join(), timeout=4)

    async def test_static_vision_forward_and_duplicate(self):
        await self.p.collect_images(self.message())
        await self.drain()
        self.ctx.send.image.assert_awaited_once()
        prompt = self.ctx.llm.generate.call_args.kwargs["prompt"]
        self.assertEqual(self.ctx.llm.generate.call_args.kwargs["task_name"], "vlm")
        self.assertNotIn("model_name", self.ctx.llm.generate.call_args.kwargs)
        self.assertTrue(prompt[1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertEqual(self.ctx.send.image.call_args.args[1], "target")
        await self.p.collect_images(self.message())
        await self.drain()
        self.ctx.send.image.assert_awaited_once()
        self.ctx.llm.generate.assert_awaited_once()

    async def test_gif_uses_model_and_sends_original(self):
        await self.p.collect_images(self.message(True))
        await self.drain()
        self.ctx.send.emoji.assert_awaited_once()
        self.ctx.llm.generate.assert_awaited_once()
        parts = self.ctx.llm.generate.call_args.kwargs["prompt"][1]["content"]
        self.assertEqual(len(parts), 3)
        self.assertNotEqual(parts[1], parts[2])
        self.assertEqual(self.ctx.send.emoji.call_args.args[0], picture(True))

    async def test_same_pixels_different_file_skipped(self):
        await self.p.collect_images(self.message())
        await self.drain()
        out = io.BytesIO()
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("comment", "changed metadata")
        Image.new("RGB", (12, 12), "red").save(out, format="PNG", pnginfo=metadata, compress_level=0)
        changed = base64.b64encode(out.getvalue()).decode()
        self.assertNotEqual(changed, picture())
        msg = self.message()
        msg["raw_message"][0]["binary_data_base64"] = changed
        await self.p.collect_images(msg)
        await self.drain()
        self.ctx.send.image.assert_awaited_once()
        self.ctx.llm.generate.assert_awaited_once()
        self.assertIn("画面相同", self.p.status)

    async def test_decision_reason_logged_for_acceptance_and_rejection(self):
        for accepted in (False, True):
            self.ctx.llm.generate.return_value = {"success": True, "response": json.dumps({"forward": accepted, "reason": "画面符合红色主题"})}
            with self.assertLogs("test", level="INFO") as logs:
                await self.p.collect_images(self.message())
                await self.drain()
            label = "搬史理由" if accepted else "不搬理由"
            self.assertTrue(any(f"[自动搬史]：{label}：画面符合红色主题" in line for line in logs.output))
        self.ctx.send.image.assert_awaited_once()

    async def test_gif_without_rules_not_sent(self):
        self.p.config.forward.rules = ""
        await self.p.collect_images(self.message(True))
        await self.drain()
        self.ctx.send.emoji.assert_not_called()
        self.ctx.llm.generate.assert_not_called()

    async def test_gif_rejected_or_model_failed_not_sent(self):
        for result in ({"success": True, "response": '{"forward":false}'}, {"success": False}):
            self.ctx.llm.generate.return_value = result
            await self.p.collect_images(self.message(True))
            await self.drain()
        self.ctx.send.emoji.assert_not_called()

    async def test_rejection_no_send(self):
        self.ctx.llm.generate.return_value = {"success": True, "response": '{"forward":false}'}
        await self.p.collect_images(self.message())
        await self.drain()
        self.ctx.send.image.assert_not_called()

    async def test_group_configuration_widget_with_real_sdk_shape(self):
        await self.p.on_config_widget_action("refresh_groups")
        self.assertIn("群配置正确", self.p.status)
        self.assertIn("目标群", self.p.groups_text)

    async def test_mute_blocks_outgoing_not_incoming_forwarding(self):
        await self.p.set_group_mute("source", True)
        self.assertEqual((await self.p.block_muted_group(self.message()))["action"], "abort")
        await self.p.collect_images(self.message(True))
        await self.drain()
        self.ctx.send.emoji.assert_awaited_once()
        target = self.message()
        target["session_id"] = "target"
        target["message_info"]["group_info"]["group_id"] = "2"
        self.assertEqual((await self.p.block_muted_group(target))["action"], "continue")
        self.p.config.forward.active = False
        self.assertEqual((await self.p.block_muted_group(self.message()))["action"], "abort")
        await self.p.set_group_mute("source", False)
        self.assertEqual((await self.p.block_muted_group(self.message()))["action"], "continue")

    async def test_mute_persists_and_route_fallback_is_scoped(self):
        await self.p.set_group_mute("source", True)
        self.assertIn("source", self.p.store.muted_groups())
        msg = self.message()
        msg["session_id"] = ""
        self.assertEqual((await self.p.block_muted_group(msg))["action"], "abort")
        msg["account_id"] = "another-bot"
        self.assertEqual((await self.p.block_muted_group(msg))["action"], "continue")
        msg["message_info"]["group_info"] = None
        self.assertEqual((await self.p.block_muted_group(msg))["action"], "continue")
        with self.assertRaises(ValueError):
            await self.p.set_group_mute("unknown", True)
        rows = await self.p.mute_groups()
        self.assertTrue(next(g for g in rows["groups"] if g["stream_id"] == "source")["muted"])

    async def test_group_error_is_not_an_empty_list(self):
        self.ctx.chat.get_group_streams.return_value = {"success": False, "error": "权限不足"}
        await self.p.on_config_widget_action("refresh_groups")
        self.assertIn("权限不足", self.p.status)

    async def test_failed_send_does_not_poison_dedup(self):
        self.ctx.send.image.return_value = {"sent": False}
        await self.p.collect_images(self.message())
        await self.drain()
        self.ctx.send.image.return_value = {"sent": True}
        await self.p.collect_images(self.message())
        await self.drain()
        self.assertEqual(self.ctx.send.image.await_count, 2)

    async def test_config_change_during_model_cancels_send(self):
        async def changed(**kwargs):
            self.p.config.forward.target = "新目标"
            return {"success": True, "response": '{"forward":true}'}
        self.ctx.llm.generate.side_effect = changed
        await self.p.collect_images(self.message())
        await self.drain()
        self.ctx.send.image.assert_not_called()

    async def test_disabled_wrong_group_self_ignored(self):
        for kind in ("disabled", "wrong", "self"):
            msg = self.message()
            self.p.config.forward.active = kind != "disabled"
            if kind == "wrong":
                msg["message_info"]["group_info"] = {"group_id": "3", "group_name": "无关群"}
                msg["session_id"] = "other"
            if kind == "self":
                msg["message_info"]["user_info"]["user_id"] = "bot"
            await self.p.collect_images(msg)
        await self.drain()
        self.ctx.send.image.assert_not_called()

    async def test_same_group_blocked(self):
        self.p.config.forward.target = "源群"
        await self.p.collect_images(self.message(True))
        await self.drain()
        self.ctx.send.emoji.assert_not_called()

    async def test_model_failure_and_malformed_output_no_send(self):
        for response in ({"success": False}, {"success": True, "response": '{"forward":"true"}'}):
            self.ctx.llm.generate.return_value = response
            await self.p.collect_images(self.message())
            await self.drain()
        self.ctx.send.image.assert_not_called()

    async def multi_setup(self):
        self.ctx.chat.get_group_streams.return_value.extend([
            {"stream_id": "source2", "group_id": "3", "group_name": "来源B", "account_id": "bot", "scope": ""},
            {"stream_id": "target2", "group_id": "4", "group_name": "目标D", "account_id": "bot", "scope": ""}])
        await self.p.save_forwarding_groups(["source", "source2"], ["target", "target2"])

    async def test_dashboard_save_rules_used_and_persisted(self):
        await self.p.save_dashboard(["source"], ["target"], True, "只搬猫咪图片", 1, 6)
        await self.p.collect_images(self.message())
        await self.drain()
        prompt = self.ctx.llm.generate.call_args.kwargs["prompt"]
        self.assertIn("只搬猫咪图片", prompt[1]["content"][0]["text"])
        await self.p.on_unload()
        await self.p.on_load()
        result = await self.p.dashboard()
        self.assertEqual(result["settings"]["rules"], "只搬猫咪图片")
        self.assertEqual(result["settings"]["max_image_mb"], 6)
        self.assertEqual(result["sources"], ["source"])

    async def test_dashboard_invalid_save_atomic_and_offline_stop(self):
        await self.p.save_dashboard(["source"], ["target"], True, "测试规则", 1, 8)
        with self.assertRaises(ValueError):
            await self.p.save_dashboard(["source"], ["source"], True, "新规则", 1, 8)
        self.assertEqual(self.p._forward().rules, "测试规则")
        self.assertEqual(self.p._selectors(), (["source"], ["target"]))
        self.ctx.chat.get_group_streams.side_effect = RuntimeError("离线")
        await self.p.save_dashboard(["source"], ["target"], False, "测试规则", 1, 8)
        result = await self.p.dashboard()
        self.assertFalse(result["settings"]["active"])
        self.assertTrue(result["warnings"])
        await self.p.collect_images(self.message())
        await self.drain()
        self.ctx.send.image.assert_not_called()

    async def test_multi_source_fanout_dedup_and_restart(self):
        await self.multi_setup()
        await self.p.collect_images(self.message())
        await self.drain()
        self.assertEqual([c.args[1] for c in self.ctx.send.image.call_args_list], ["target", "target2"])
        self.ctx.llm.generate.assert_awaited_once()
        await self.p.on_unload()
        await self.p.on_load()
        selected = await self.p.forwarding_groups()
        self.assertEqual(selected["sources"], ["source", "source2"])
        msg = self.message()
        msg["session_id"] = "source2"
        msg["message_info"]["group_info"] = {"group_id": "3", "group_name": "来源B"}
        await self.p.collect_images(msg)
        await self.drain()
        self.assertEqual(self.ctx.send.image.await_count, 2)
        self.ctx.llm.generate.assert_awaited_once()

    async def test_failed_target_does_not_block_others_or_resend_success(self):
        await self.multi_setup()
        self.ctx.send.image.side_effect = [RuntimeError("target unavailable"), {"sent": True}, {"sent": True}]
        await self.p.collect_images(self.message())
        await self.drain()
        await self.p.collect_images(self.message())
        await self.drain()
        self.assertEqual([c.args[1] for c in self.ctx.send.image.call_args_list], ["target", "target2", "target"])

    async def test_muted_target_skipped_other_target_sent(self):
        await self.multi_setup()
        await self.p.set_group_mute("target", True)
        await self.p.collect_images(self.message())
        await self.drain()
        self.ctx.send.image.assert_awaited_once()
        self.assertEqual(self.ctx.send.image.call_args.args[1], "target2")

    async def test_selection_validation_and_epoch(self):
        await self.multi_setup()
        original = self.p.store.get_routes("qq")
        for sources, targets in [([], ["target"]), (["source"], []), (["source"], ["source"]), (["unknown"], ["target"])]:
            with self.assertRaises(ValueError):
                await self.p.save_forwarding_groups(sources, targets)
            self.assertEqual(self.p.store.get_routes("qq"), original)
        async def changed(**kwargs):
            await self.p.save_forwarding_groups(["source2"], ["target2"])
            return {"success": True, "response": '{"forward":true}'}
        self.ctx.llm.generate.side_effect = changed
        await self.p.collect_images(self.message())
        await self.drain()
        self.ctx.send.image.assert_not_called()


if __name__ == "__main__":
    unittest.main()
