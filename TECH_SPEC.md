# TECH_SPEC — `astrbot_plugin_auto_join_group_invite`（邀我我就进）

## 1. 定位与 Non-Goals
- **核心定位**：面向 QQ（OneBot v11 / NapCat）的零 LLM 工具占用管理员进群邀请双通道自动审批器（实时 `request.group.invite` + 私聊结构化 Ark 邀请卡片异步兜底）。
- **Non-Goals**：不做非 QQ/非 OneBot 11 跨平台适配；永不自动同意非管理员进群邀请；不通过纯文本或模糊关键词猜测目标群号，绝不在缺少明确群号时批量审批历史邀请。

## 2. 对外工具、命令与 Hook 契约
- **LLM Tools**：0 个（不占用主代理工具前缀与 KV Cache）。
- **事件 Hook**：`@filter.event_message_type(ALL, priority=950)` `on_group_invite_or_private_card`
  - 通道 1（实时）：处理 `post_type == "request"` 且 `request_type == "group"`、`sub_type == "invite"`；
  - 通道 2（异步兜底）：处理管理员私聊中的结构化 `json`/`xml`/`ark`/`lightapp` 进群邀请卡片，同步决定 `stop_event()` 后将延迟 `get_group_system_msg` 查表审批投递至后台任务（入站 **0ms 阻塞**）。
- **管理员运维指令**：`/查进群邀请`、`/同意进群 <flag>`。

## 3. 硬边界（权限 / 结构化解析 / 并发互斥 / 持久化脱敏）
1. **严格信任白名单**：仅自动放行 AstrBot `admins_id` ∪ `extra_inviter_qqs`；非管理员邀请绝不自动通过，仅可选私聊告警首位管理员（附 `/同意进群 <flag>`）。
2. **结构化卡片解析与 Gate 0A 护栏**：
   - `_extract_invite_card_group_id()` 仅解析结构化卡片段（`json`/`xml`/`ark`/`lightapp`），**彻底排除 `message_str` 与 `Plain`/`text` 纯文本段**；
   - 群号正则严格排除个人 `"uin"` 字段，仅匹配明确群号键（`group_id`/`groupCode`/`group_code`/`groupUin`/`gc`）；
   - 提取不到明确纯数字 `target_group_id` 时，**绝不批量审批、绝不调用 `stop_event()`**，完整保护管理员正常私聊体验。
3. **双通道并发互斥与生命周期**：
   - `self._approve_lock = asyncio.Lock()` 保护查重、占位与 `set_group_add_request(flag, sub_type="invite", approve=True)`，按 `flag` 与 `(inviter_qq, group_id)` 双重判重，根治实时通道与兜底通道竞态双同意；
   - 全部后台兜底任务纳入 `self._bg_tasks`，`terminate()` 优雅取消并等待退出。
4. **零明文隐私去重持久化**：`handled_invites.json` 仅存 `flag` 与 `inviter:group` 的 SHA-256 哈希及时间戳（唯一 `.tmp` + `os.replace` 原子写），磁盘零明文 QQ 号或群号。

## 4. 可量化 SLO
- 私聊入站管线阻塞延迟：`0ms`（原 `0.8s` 阻塞彻底移出主事件路径）。
- 管理员纯文本私聊误触发/误吞率：`0%`。
- 非管理员自动放行率与双通道重复审批率：`0%`。
- 磁盘去重文件明文 QQ/群号泄露数：`0`。

## 5. 补丁 vs 机制 ADR 与仓归属
- **ADR 决策**：
  - **结构化卡片解析 + 后台任务脱钩**：选用零外部依赖轻机制（替换原纯文本拼接与管线内 `asyncio.sleep(0.8)`），直接根治误吞正常私聊、错抽 `uin` 与 800ms 阻塞；
  - **协议实证（NapCat `napcat.mjs`）**：确认 `GetGroupSystemMsg` 返回 `InvitedRequest`/`invited_requests` 含 `request_id`（`+o.seq`）、`invitor_uin`、`group_id`、`checked`，可直接作为 `set_group_add_request(flag=str(request_id), sub_type="invite", approve=True)` 参数；
  - **去重持久化**：采用轻量哈希 JSON 原子落盘而非 SQLite，可逆且零隐私落盘。
- **仓归属与脱敏**：私有备份仓 `astrbot-plugins-assets`（`astrbot_plugins/astrbot_plugin_auto_join_group_invite/`）；源码与单测严禁真实 QQ/群号/密钥，排除 `data/`、`handled_invites.json`、`__pycache__`。

## 6. 测试隔离契约
- 单测（`test_auto_join_group_invite.py`）全 mock `bot.call_action`、通过 `data_dir=tmp` 隔离至 `tempfile.TemporaryDirectory()`、全部使用合成测试号（`100001`/`100002`）；
- 使用 AstrBot venv `-B` 连续双跑全绿（含 AST 日志规范审计），验证生产目录零污染。
