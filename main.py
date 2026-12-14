from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register

PLUGIN_NAME = "astrbot_plugin_auto_join_group_invite"

_INVITE_CARD_HINTS = (
    "邀请你加入群聊",
    "邀请你加入群",
    "com.tencent.qun.invite",
    "group_invite",
    "join_group",
)
# Strictly match group-id keys only; NEVER match personal "uin" to avoid false extraction.
_GROUP_ID_PATTERNS = (
    re.compile(r'"(?:group_?id|groupCode|group_code|groupUin|gc)"\s*:\s*"?(\d{5,13})"?', re.IGNORECASE),
    re.compile(r"groupCode=(\d{5,13})", re.IGNORECASE),
    re.compile(r"group_code=(\d{5,13})", re.IGNORECASE),
)
_STRUCTURED_RAW_TYPES = frozenset({"json", "xml", "ark", "lightapp"})
_STRUCTURED_SEG_CLASSES = frozenset({"json", "xml", "ark", "lightapp"})
_FLAG_DEDUPE_TTL_SECONDS = 600.0
_PAIR_DEDUPE_TTL_SECONDS = 90.0


def _hash_key(kind: str, raw: str) -> str:
    return hashlib.sha256(f"{kind}:{raw}".encode("utf-8")).hexdigest()[:32]


def _resolve_aiocqhttp_bot(context: Any, event: Any = None) -> Any:
    if event is not None:
        b = getattr(event, "bot", None)
        if b is not None and hasattr(b, "call_action"):
            return b
    pm = getattr(context, "platform_manager", None)
    if pm is not None:
        insts = getattr(pm, "platform_insts", None) or []
        for inst in insts:
            b = getattr(inst, "bot", None)
            if b is not None and hasattr(b, "call_action"):
                return b
    return None


def _extract_raw_dict(event: Any) -> dict[str, Any]:
    msg_obj = getattr(event, "message_obj", None)
    raw = getattr(msg_obj, "raw_message", None) if msg_obj is not None else None
    if isinstance(raw, dict):
        return raw
    if hasattr(raw, "__dict__"):
        return dict(raw.__dict__)
    return {}


def _extract_invite_card_group_id(event: Any) -> tuple[bool, str]:
    """检测私聊消息中是否包含结构化 QQ 群邀请 JSON/Ark/XML 卡片，并严格提取目标群号。

    严禁读取纯文本 message_str 或 Plain/text 消息段，避免管理员正常私聊误触发。
    """
    raw = _extract_raw_dict(event)
    card_payloads: list[str] = []

    # 1. Inspect AstrBot structured message components (exclude Plain/Text)
    msg_obj = getattr(event, "message_obj", None)
    chain = getattr(msg_obj, "message", None) if msg_obj is not None else None
    if isinstance(chain, list):
        for seg in chain:
            cls_name = type(seg).__name__.lower()
            if cls_name not in _STRUCTURED_SEG_CLASSES:
                continue
            for attr in ("data", "raw", "content"):
                val = getattr(seg, attr, None)
                if isinstance(val, str) and val.strip():
                    card_payloads.append(val)
                elif isinstance(val, dict) and val:
                    card_payloads.append(json.dumps(val, ensure_ascii=False))

    # 2. Inspect OneBot v11 structured raw message segments (exclude "text")
    raw_msg = raw.get("message")
    if isinstance(raw_msg, list):
        for seg in raw_msg:
            if not isinstance(seg, dict):
                continue
            seg_type = str(seg.get("type") or "").strip().lower()
            if seg_type not in _STRUCTURED_RAW_TYPES:
                continue
            seg_data = seg.get("data")
            if isinstance(seg_data, str) and seg_data.strip():
                card_payloads.append(seg_data)
            elif isinstance(seg_data, dict) and seg_data:
                inner = seg_data.get("data")
                if isinstance(inner, str) and inner.strip():
                    card_payloads.append(inner)
                card_payloads.append(json.dumps(seg_data, ensure_ascii=False))

    if not card_payloads:
        return False, ""

    joined = "\n".join(card_payloads)
    lowered = joined.lower()
    is_invite_card = any(h.lower() in lowered for h in _INVITE_CARD_HINTS)
    if not is_invite_card:
        return False, ""

    for pat in _GROUP_ID_PATTERNS:
        m = pat.search(joined)
        if m:
            return True, m.group(1)
    return True, ""


@register(
    PLUGIN_NAME,
    "zjj1280637679-ship-it",
    "自动同意管理员发起的 QQ 进群邀请（支持实时 request.group.invite 事件 + 管理员私聊结构化邀请卡片异步兜底，零 LLM 工具占用）",
    "1.1.0",
)
class AutoJoinGroupInvitePlugin(Star):
    def __init__(
        self,
        context: Context,
        config: AstrBotConfig | None = None,
        *,
        data_dir: Path | None = None,
        fallback_delay_seconds: float = 0.8,
    ) -> None:
        super().__init__(context)
        self.config = config or {}
        self.enabled = bool(self.config.get("enabled", True))
        self.extra_inviter_qqs_raw = str(self.config.get("extra_inviter_qqs", "") or "")
        self.notify_inviter_on_approve = bool(self.config.get("notify_inviter_on_approve", True))
        self.notify_owner_on_non_admin_invite = bool(
            self.config.get("notify_owner_on_non_admin_invite", True)
        )
        self.handle_private_invite_card_fallback = bool(
            self.config.get("handle_private_invite_card_fallback", True)
        )
        self.stop_event_on_invite_card = bool(self.config.get("stop_event_on_invite_card", True))
        self._fallback_delay_seconds = max(0.0, float(fallback_delay_seconds))

        # Hashed dedupe store (zero plaintext QQ/group IDs on disk)
        if data_dir is not None:
            self._data_dir = Path(data_dir)
        else:
            try:
                self._data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
            except Exception:
                self._data_dir = Path(__file__).resolve().parent / "_data"
        self._dedupe_path = self._data_dir / "handled_invites.json"

        self._handled_flag_hashes: dict[str, float] = {}
        self._handled_pair_hashes: dict[str, float] = {}
        self._load_dedupe_state()

        self._approve_lock = asyncio.Lock()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._approved_count = 0

        logger.info(
            "[auto_join_invite] 管理员进群邀请自动通过插件已就绪 "
            f"(enabled={self.enabled}, private_card_fallback={self.handle_private_invite_card_fallback})"
        )

    async def terminate(self) -> None:
        """Cancel and await all background fallback tasks cleanly on unload/reload."""
        tasks = list(self._bg_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._bg_tasks.clear()
        logger.info("[auto_join_invite] 插件已卸载并清理全部后台任务")

    def _spawn_bg_task(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    @staticmethod
    def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                json.dump(data, f, ensure_ascii=False)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)

    def _load_dedupe_state(self) -> None:
        try:
            if not self._dedupe_path.is_file():
                return
            raw = json.loads(self._dedupe_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            now = time.time()
            for k, ts in (raw.get("flag_hashes") or {}).items():
                if isinstance(k, str) and isinstance(ts, (int, float)) and now - float(ts) <= _FLAG_DEDUPE_TTL_SECONDS:
                    self._handled_flag_hashes[k] = float(ts)
            for k, ts in (raw.get("pair_hashes") or {}).items():
                if isinstance(k, str) and isinstance(ts, (int, float)) and now - float(ts) <= _PAIR_DEDUPE_TTL_SECONDS:
                    self._handled_pair_hashes[k] = float(ts)
        except Exception as exc:
            logger.debug(f"[auto_join_invite] 读取去重状态跳过: {exc}")

    async def _persist_dedupe_state(self) -> None:
        snapshot = {
            "flag_hashes": dict(self._handled_flag_hashes),
            "pair_hashes": dict(self._handled_pair_hashes),
        }
        try:
            await asyncio.to_thread(self._atomic_write_json, self._dedupe_path, snapshot)
        except Exception as exc:
            logger.debug(f"[auto_join_invite] 持久化去重状态失败: {exc}")

    def _allowed_inviter_qqs(self) -> set[str]:
        allowed: set[str] = set()
        if hasattr(self.context, "get_config"):
            try:
                cfg = self.context.get_config() or {}
                for x in cfg.get("admins_id", []) or []:
                    s = str(x).strip()
                    if s.isdigit():
                        allowed.add(s)
            except Exception:
                pass
        for part in re.split(r"[,，\s]+", self.extra_inviter_qqs_raw):
            s = part.strip()
            if s.isdigit():
                allowed.add(s)
        return allowed

    def _primary_owner_qq(self) -> str:
        if hasattr(self.context, "get_config"):
            try:
                cfg = self.context.get_config() or {}
                for x in cfg.get("admins_id", []) or []:
                    s = str(x).strip()
                    if s.isdigit():
                        return s
            except Exception:
                pass
        return ""

    def _prune_dedupe(self, now: float) -> None:
        for k in [k for k, ts in self._handled_flag_hashes.items() if now - ts > _FLAG_DEDUPE_TTL_SECONDS]:
            self._handled_flag_hashes.pop(k, None)
        for k in [k for k, ts in self._handled_pair_hashes.items() if now - ts > _PAIR_DEDUPE_TTL_SECONDS]:
            self._handled_pair_hashes.pop(k, None)

    def _already_handled(self, flag: str, inviter_qq: str, group_id: str) -> bool:
        now = time.time()
        self._prune_dedupe(now)
        if flag and _hash_key("flag", flag) in self._handled_flag_hashes:
            return True
        if inviter_qq and group_id and _hash_key("pair", f"{inviter_qq}:{group_id}") in self._handled_pair_hashes:
            return True
        return False

    def _mark_handled(self, flag: str, inviter_qq: str, group_id: str) -> tuple[str, str]:
        now = time.time()
        fh = _hash_key("flag", flag) if flag else ""
        ph = _hash_key("pair", f"{inviter_qq}:{group_id}") if (inviter_qq and group_id) else ""
        if fh:
            self._handled_flag_hashes[fh] = now
        if ph:
            self._handled_pair_hashes[ph] = now
        return fh, ph

    async def _approve_invite(
        self,
        bot: Any,
        *,
        flag: str,
        inviter_qq: str,
        group_id: str,
        group_name: str = "",
        channel: str = "request.group.invite",
    ) -> bool:
        async with self._approve_lock:
            if self._already_handled(flag, inviter_qq, group_id):
                return False
            fh, ph = self._mark_handled(flag, inviter_qq, group_id)
            try:
                await bot.call_action(
                    "set_group_add_request",
                    flag=str(flag),
                    sub_type="invite",
                    approve=True,
                )
            except Exception as exc:
                if fh:
                    self._handled_flag_hashes.pop(fh, None)
                if ph:
                    self._handled_pair_hashes.pop(ph, None)
                logger.warning(
                    f"[auto_join_invite] 自动同意进群邀请失败 (group={group_id}, flag={flag}): {exc}"
                )
                return False

            self._approved_count += 1
            await self._persist_dedupe_state()

        g_label = f"{group_name}({group_id})" if group_name else (group_id or "未知群")
        logger.info(
            f"[auto_join_invite] 已自动同意管理员 {inviter_qq} 的进群邀请 -> 群 {g_label} "
            f"(flag={flag}, channel={channel})"
        )
        if self.notify_inviter_on_approve and inviter_qq.isdigit():
            try:
                await bot.call_action(
                    "send_private_msg",
                    user_id=int(inviter_qq),
                    message=f"✅ 已自动同意你的进群邀请，正在加入群 {g_label}。",
                )
            except Exception as exc:
                logger.warning(f"[auto_join_invite] 私聊回执发送失败: {exc}")
        return True

    async def _delayed_card_fallback(
        self,
        bot: Any,
        *,
        inviter_qq: str,
        target_group_id: str,
    ) -> None:
        if self._fallback_delay_seconds > 0:
            await asyncio.sleep(self._fallback_delay_seconds)
        if self._already_handled("", inviter_qq, target_group_id):
            return
        await self._approve_pending_invites_for_inviter(
            bot, inviter_qq=inviter_qq, target_group_id=target_group_id
        )

    @filter.event_message_type(filter.EventMessageType.ALL, priority=950)
    async def on_group_invite_or_private_card(self, event: AstrMessageEvent) -> None:
        if not self.enabled:
            return

        raw = _extract_raw_dict(event)
        post_type = str(raw.get("post_type") or "").strip().lower()
        allowed = self._allowed_inviter_qqs()

        # 通道 1：OneBot v11 实时进群邀请事件 (request.group.invite)
        if post_type == "request":
            req_type = str(raw.get("request_type") or "").strip().lower()
            sub_type = str(raw.get("sub_type") or "").strip().lower()
            if req_type != "group" or sub_type != "invite":
                return

            inviter_qq = str(raw.get("user_id") or "").strip()
            group_id = str(raw.get("group_id") or "").strip()
            flag = str(raw.get("flag") or "").strip()
            comment = str(raw.get("comment") or "").strip()
            if not flag:
                return

            bot = _resolve_aiocqhttp_bot(self.context, event)
            if bot is None:
                logger.warning("[auto_join_invite] 收到进群邀请但未获取到 aiocqhttp bot 实例。")
                return

            if inviter_qq in allowed:
                await self._approve_invite(
                    bot,
                    flag=flag,
                    inviter_qq=inviter_qq,
                    group_id=group_id,
                    channel="request.group.invite",
                )
                event.stop_event()
            else:
                logger.info(
                    f"[auto_join_invite] 收到非管理员 {inviter_qq} 邀请进群 {group_id} (flag={flag})，不自动同意。"
                )
                owner_qq = self._primary_owner_qq()
                if self.notify_owner_on_non_admin_invite and owner_qq and owner_qq.isdigit():
                    try:
                        tip = (
                            f"📨 收到非管理员的进群邀请（未自动通过）\n"
                            f"• 邀请人: QQ {inviter_qq}\n"
                            f"• 目标群: {group_id}\n"
                            + (f"• 附言: {comment}\n" if comment else "")
                            + f"如需同意请回复：/同意进群 {flag}"
                        )
                        await bot.call_action("send_private_msg", user_id=int(owner_qq), message=tip)
                    except Exception as exc:
                        logger.warning(f"[auto_join_invite] 通知主人非管理员拉群失败: {exc}")
            return

        # 通道 2：管理员私聊发来结构化「邀请你加入群聊」JSON/Ark 卡片异步兜底（0ms 阻塞）
        if (
            self.handle_private_invite_card_fallback
            and post_type == "message"
            and (
                (hasattr(event, "is_private_chat") and event.is_private_chat())
                or str(raw.get("message_type") or "").lower() == "private"
            )
        ):
            sender_qq = str(
                (event.get_sender_id() if hasattr(event, "get_sender_id") else "")
                or raw.get("user_id")
                or ""
            ).strip()
            if sender_qq not in allowed:
                return

            is_card, card_gid = _extract_invite_card_group_id(event)
            if not is_card:
                return

            # Gate 0A hard guard: never batch-approve or swallow private chat when target group_id is missing
            if not card_gid or not card_gid.isdigit():
                logger.debug(
                    "[auto_join_invite] 检测到疑似邀请卡片但未提取到明确纯数字群号，跳过兜底审批并放行事件"
                )
                return

            if self.stop_event_on_invite_card:
                event.stop_event()

            if self._already_handled("", sender_qq, card_gid):
                return

            bot = _resolve_aiocqhttp_bot(self.context, event)
            if bot is None:
                return

            self._spawn_bg_task(
                self._delayed_card_fallback(
                    bot, inviter_qq=sender_qq, target_group_id=card_gid
                )
            )

    async def _approve_pending_invites_for_inviter(
        self,
        bot: Any,
        *,
        inviter_qq: str,
        target_group_id: str,
    ) -> bool:
        """兜底查询 NapCat get_group_system_msg，仅通过与目标群号精确匹配的未处理邀请。"""
        target_gid = str(target_group_id or "").strip()
        if not target_gid or not target_gid.isdigit():
            return False

        try:
            sys_msg = await bot.call_action("get_group_system_msg", count=50)
        except Exception as exc:
            logger.warning(f"[auto_join_invite] 调用 get_group_system_msg 失败: {exc}")
            return False

        if not isinstance(sys_msg, dict):
            return False

        invites = sys_msg.get("InvitedRequest") or sys_msg.get("invited_requests") or []
        approved_any = False
        for item in invites:
            if not isinstance(item, dict):
                continue
            if item.get("checked") is True:
                continue
            inv_uin = str(item.get("invitor_uin") or item.get("inviter_uin") or "").strip()
            gid = str(item.get("group_id") or "").strip()
            req_id = str(item.get("request_id") or item.get("seq") or "").strip()
            gname = str(item.get("group_name") or "").strip()
            if not req_id or inv_uin != inviter_qq or gid != target_gid:
                continue
            ok = await self._approve_invite(
                bot,
                flag=req_id,
                inviter_qq=inviter_qq,
                group_id=gid,
                group_name=gname,
                channel="private_card_fallback",
            )
            if ok:
                approved_any = True
        return approved_any

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("查进群邀请")
    async def cmd_list_group_invites(self, event: AstrMessageEvent):
        """查看当前未处理的 QQ 进群邀请列表"""
        bot = _resolve_aiocqhttp_bot(self.context, event)
        if bot is None:
            yield event.plain_result("❌ 未获取到 OneBot 连接实例。")
            return
        try:
            sys_msg = await bot.call_action("get_group_system_msg", count=50)
        except Exception as exc:
            yield event.plain_result(f"❌ 查询失败：{exc}")
            return
        invites = (sys_msg or {}).get("InvitedRequest") or (sys_msg or {}).get("invited_requests") or []
        pending = [x for x in invites if isinstance(x, dict) and not x.get("checked")]
        if not pending:
            yield event.plain_result(
                f"📭 当前没有未处理的进群邀请。（本轮运行已自动通过 {self._approved_count} 次管理员邀请）"
            )
            return
        lines = [f"📨 待处理的进群邀请（共 {len(pending)} 条）："]
        for it in pending[:15]:
            gid = it.get("group_id", "")
            gname = it.get("group_name", "")
            inv = it.get("invitor_uin", "")
            nick = it.get("invitor_nick", "")
            rid = it.get("request_id", "")
            lines.append(f"• 群 {gname}({gid}) | 邀请人: {nick}({inv}) | flag={rid}")
        lines.append("回复 /同意进群 <flag> 即可手动通过。")
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("同意进群")
    async def cmd_approve_group_invite(self, event: AstrMessageEvent, flag: str = ""):
        """手动同意指定 flag 的进群邀请：/同意进群 <flag>"""
        flag = flag.strip()
        if not flag:
            yield event.plain_result("用法：/同意进群 <flag>（可先发 /查进群邀请 查看 flag）")
            return
        bot = _resolve_aiocqhttp_bot(self.context, event)
        if bot is None:
            yield event.plain_result("❌ 未获取到 OneBot 连接实例。")
            return
        try:
            await bot.call_action(
                "set_group_add_request",
                flag=flag,
                sub_type="invite",
                approve=True,
            )
            yield event.plain_result(f"✅ 已同意进群邀请（flag={flag}）。")
        except Exception as exc:
            yield event.plain_result(f"❌ 同意失败：{exc}")
