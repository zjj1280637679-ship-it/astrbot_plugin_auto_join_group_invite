from __future__ import annotations

import ast
import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

PLUGIN_DIR = Path(__file__).resolve().parent
PLUGINS_PARENT = PLUGIN_DIR.parent
ASTRBOT_CORE = PLUGIN_DIR.parents[2]
for p in (str(ASTRBOT_CORE), str(PLUGINS_PARENT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from astrbot_plugin_auto_join_group_invite.main import (  # noqa: E402
    AutoJoinGroupInvitePlugin,
)

ADMIN_QQ = "100001"
BOT_QQ = "100002"
STRANGER_QQ = "200001"


class _FakeBot:
    def __init__(self, sys_msg=None, *, approve_delay: float = 0.0):
        self.calls = []
        self.sys_msg = sys_msg or {"InvitedRequest": [], "invited_requests": [], "join_requests": []}
        self.approve_delay = approve_delay

    async def call_action(self, action, **kwargs):
        if action == "set_group_add_request" and self.approve_delay > 0:
            await asyncio.sleep(self.approve_delay)
        self.calls.append((action, kwargs))
        if action == "get_group_system_msg":
            return self.sys_msg
        return {"retcode": 0}


class _FakeCtx:
    def __init__(self, admins=None, bot=None):
        self._admins = admins or [ADMIN_QQ]
        self.platform_manager = SimpleNamespace(platform_insts=[SimpleNamespace(bot=bot)] if bot else [])

    def get_config(self):
        return {"admins_id": self._admins}


class _FakeEvent:
    def __init__(self, raw, *, bot=None, sender_id="", is_private=False, text=""):
        self.bot = bot
        self._sender_id = sender_id or str(raw.get("user_id") or "")
        self._is_private = is_private
        self.message_str = text
        self.stopped = False
        self.message_obj = SimpleNamespace(raw_message=raw, message=[], self_id=BOT_QQ)

    def get_sender_id(self):
        return self._sender_id

    def is_private_chat(self):
        return self._is_private

    def stop_event(self):
        self.stopped = True


class TestAutoJoinGroupInvite(unittest.TestCase):
    def test_1_admin_realtime_invite_auto_approved_deduped_and_persisted(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                bot = _FakeBot()
                plug = AutoJoinGroupInvitePlugin(_FakeCtx([ADMIN_QQ], bot=bot), data_dir=Path(tmp))
                ev = _FakeEvent(
                    {
                        "post_type": "request",
                        "request_type": "group",
                        "sub_type": "invite",
                        "user_id": int(ADMIN_QQ),
                        "group_id": 888999,
                        "flag": "1734000123456",
                    },
                    bot=bot,
                )
                await plug.on_group_invite_or_private_card(ev)
                self.assertTrue(ev.stopped)
                approve_calls = [(a, kw) for a, kw in bot.calls if a == "set_group_add_request"]
                self.assertEqual(len(approve_calls), 1)
                self.assertEqual(
                    approve_calls[0][1],
                    {"flag": "1734000123456", "sub_type": "invite", "approve": True},
                )
                pm_calls = [(a, kw) for a, kw in bot.calls if a == "send_private_msg"]
                self.assertEqual(len(pm_calls), 1)
                self.assertEqual(pm_calls[0][1]["user_id"], int(ADMIN_QQ))

                # Duplicate event with same flag must be ignored idempotently
                await plug.on_group_invite_or_private_card(ev)
                self.assertEqual(len([a for a, _ in bot.calls if a == "set_group_add_request"]), 1)

                # Persisted dedupe file must contain ZERO plaintext QQ/group IDs and survive restart
                dedupe_file = Path(tmp) / "handled_invites.json"
                self.assertTrue(dedupe_file.is_file())
                raw_text = dedupe_file.read_text(encoding="utf-8")
                self.assertNotIn(ADMIN_QQ, raw_text)
                self.assertNotIn("888999", raw_text)
                self.assertNotIn("1734000123456", raw_text)

                plug2 = AutoJoinGroupInvitePlugin(_FakeCtx([ADMIN_QQ], bot=bot), data_dir=Path(tmp))
                await plug2.on_group_invite_or_private_card(ev)
                self.assertEqual(len([a for a, _ in bot.calls if a == "set_group_add_request"]), 1)
                await plug.terminate()
                await plug2.terminate()

        asyncio.run(run())

    def test_2_non_admin_invite_never_auto_approved_and_notifies_owner(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                bot = _FakeBot()
                plug = AutoJoinGroupInvitePlugin(_FakeCtx([ADMIN_QQ], bot=bot), data_dir=Path(tmp))
                ev = _FakeEvent(
                    {
                        "post_type": "request",
                        "request_type": "group",
                        "sub_type": "invite",
                        "user_id": int(STRANGER_QQ),
                        "group_id": 555666,
                        "flag": "999888777",
                    },
                    bot=bot,
                )
                await plug.on_group_invite_or_private_card(ev)
                self.assertFalse(ev.stopped)
                self.assertEqual(len([a for a, _ in bot.calls if a == "set_group_add_request"]), 0)
                pm_calls = [(a, kw) for a, kw in bot.calls if a == "send_private_msg"]
                self.assertEqual(len(pm_calls), 1)
                self.assertIn("/同意进群 999888777", pm_calls[0][1]["message"])
                await plug.terminate()

        asyncio.run(run())

    def test_3_admin_private_invite_card_async_fallback_nonblocking_and_exact_group(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                bot = _FakeBot(
                    sys_msg={
                        "InvitedRequest": [
                            {
                                "request_id": 1734000999888,
                                "invitor_uin": int(ADMIN_QQ),
                                "invitor_nick": "AdminUser",
                                "group_id": 777666,
                                "group_name": "测试大群",
                                "checked": False,
                            },
                            {
                                "request_id": 1734000999999,
                                "invitor_uin": int(ADMIN_QQ),
                                "invitor_nick": "AdminUser",
                                "group_id": 666555,
                                "group_name": "历史无关群",
                                "checked": False,
                            },
                        ]
                    }
                )
                plug = AutoJoinGroupInvitePlugin(
                    _FakeCtx([ADMIN_QQ], bot=bot),
                    data_dir=Path(tmp),
                    fallback_delay_seconds=0.05,
                )
                ev = _FakeEvent(
                    {
                        "post_type": "message",
                        "message_type": "private",
                        "user_id": int(ADMIN_QQ),
                        "message": [
                            {
                                "type": "json",
                                "data": {
                                    "data": '{"app":"com.tencent.qun.invite","prompt":"邀请你加入群聊","meta":{"groupCode":"777666"}}'
                                },
                            }
                        ],
                    },
                    bot=bot,
                    sender_id=ADMIN_QQ,
                    is_private=True,
                    text="",
                )
                t0 = time.perf_counter()
                await plug.on_group_invite_or_private_card(ev)
                elapsed = time.perf_counter() - t0
                # Non-blocking inbound hook: returns immediately without sleeping 0.8s
                self.assertLess(elapsed, 0.04)
                self.assertTrue(ev.stopped)

                await asyncio.gather(*list(plug._bg_tasks), return_exceptions=True)
                approve_calls = [(a, kw) for a, kw in bot.calls if a == "set_group_add_request"]
                self.assertEqual(len(approve_calls), 1)
                self.assertEqual(approve_calls[0][1]["flag"], "1734000999888")
                await plug.terminate()

        asyncio.run(run())

    def test_4_plain_text_and_missing_group_id_never_trigger_or_swallow(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                bot = _FakeBot(
                    sys_msg={
                        "InvitedRequest": [
                            {
                                "request_id": 1734000111222,
                                "invitor_uin": int(ADMIN_QQ),
                                "group_id": 777666,
                                "group_name": "历史群",
                                "checked": False,
                            }
                        ]
                    }
                )
                plug = AutoJoinGroupInvitePlugin(
                    _FakeCtx([ADMIN_QQ], bot=bot),
                    data_dir=Path(tmp),
                    fallback_delay_seconds=0.0,
                )

                # Case A: Admin normal plain text mentioning "邀请你加入群聊" and "join_group"
                ev_text = _FakeEvent(
                    {
                        "post_type": "message",
                        "message_type": "private",
                        "user_id": int(ADMIN_QQ),
                        "message": [
                            {"type": "text", "data": {"text": "我待会邀请你加入群聊 777666，测一下 join_group"}}
                        ],
                    },
                    bot=bot,
                    sender_id=ADMIN_QQ,
                    is_private=True,
                    text="我待会邀请你加入群聊 777666，测一下 join_group",
                )
                await plug.on_group_invite_or_private_card(ev_text)
                self.assertFalse(ev_text.stopped)
                self.assertEqual(len(plug._bg_tasks), 0)

                # Case B: Structured card containing only "uin" (personal QQ), NO groupCode
                ev_no_gid = _FakeEvent(
                    {
                        "post_type": "message",
                        "message_type": "private",
                        "user_id": int(ADMIN_QQ),
                        "message": [
                            {
                                "type": "json",
                                "data": {
                                    "data": f'{{"app":"com.tencent.qun.invite","prompt":"邀请你加入群聊","meta":{{"uin":"{ADMIN_QQ}"}}}}'
                                },
                            }
                        ],
                    },
                    bot=bot,
                    sender_id=ADMIN_QQ,
                    is_private=True,
                    text="",
                )
                await plug.on_group_invite_or_private_card(ev_no_gid)
                self.assertFalse(ev_no_gid.stopped)
                self.assertEqual(len(plug._bg_tasks), 0)
                self.assertEqual(len([a for a, _ in bot.calls if a == "set_group_add_request"]), 0)
                await plug.terminate()

        asyncio.run(run())

    def test_5_dual_channel_concurrent_race_approves_once_and_terminate_cancels(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                bot = _FakeBot(
                    sys_msg={
                        "InvitedRequest": [
                            {
                                "request_id": 555444333,
                                "invitor_uin": int(ADMIN_QQ),
                                "group_id": 999111,
                                "group_name": "并发测试群",
                                "checked": False,
                            }
                        ]
                    },
                    approve_delay=0.05,
                )
                plug = AutoJoinGroupInvitePlugin(
                    _FakeCtx([ADMIN_QQ], bot=bot),
                    data_dir=Path(tmp),
                    fallback_delay_seconds=0.0,
                )
                # Fire realtime channel (flag="rt_flag_1") and fallback channel (flag="555444333") concurrently
                await asyncio.gather(
                    plug._approve_invite(
                        bot,
                        flag="rt_flag_1",
                        inviter_qq=ADMIN_QQ,
                        group_id="999111",
                        channel="request.group.invite",
                    ),
                    plug._approve_pending_invites_for_inviter(
                        bot,
                        inviter_qq=ADMIN_QQ,
                        target_group_id="999111",
                    ),
                )
                approve_calls = [a for a, _ in bot.calls if a == "set_group_add_request"]
                self.assertEqual(len(approve_calls), 1)

                # Verify terminate() cancels long-sleeping background fallback tasks cleanly
                plug_slow = AutoJoinGroupInvitePlugin(
                    _FakeCtx([ADMIN_QQ], bot=bot),
                    data_dir=Path(tmp),
                    fallback_delay_seconds=30.0,
                )
                plug_slow._spawn_bg_task(
                    plug_slow._delayed_card_fallback(bot, inviter_qq=ADMIN_QQ, target_group_id="888222")
                )
                self.assertEqual(len(plug_slow._bg_tasks), 1)
                await plug_slow.terminate()
                self.assertEqual(len(plug_slow._bg_tasks), 0)
                await plug.terminate()

        asyncio.run(run())

    def test_6_astrbot_log_audit(self):
        tree = ast.parse((PLUGIN_DIR / "main.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotEqual(node.func.id, "print")
            if isinstance(node, ast.Import):
                for a in node.names:
                    self.assertNotIn(a.name, ("logging", "loguru"))


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestAutoJoinGroupInvite)
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if res.wasSuccessful() else 1)
