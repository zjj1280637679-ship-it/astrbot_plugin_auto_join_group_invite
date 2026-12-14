<div align="center">

<img src="logo.png" width="116" height="116" alt="邀我我就进 Logo" />

# 🚪 邀我我就进 (`astrbot_plugin_auto_join_group_invite`)

**主人拉群秒通过，路人拉群先拦截：零 LLM 工具占用的 QQ 双通道自动进群守门员**

[![Version](https://img.shields.io/badge/version-v1.1.0-3b82f6?style=flat-square)](#)
[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.0.0-10b981?style=flat-square)](https://github.com/AstrBotDevs/AstrBot)
[![Platform](https://img.shields.io/badge/Platform-OneBot%20v11%20%2F%20NapCat-8b5cf6?style=flat-square)](#)
[![LLM Tools](https://img.shields.io/badge/LLM%20Tools-0%20占用-f59e0b?style=flat-square)](#双通道工作流)
[![License](https://img.shields.io/badge/License-MIT-64748b?style=flat-square)](LICENSE)

</div>

---

## 为什么要做「邀我我就进」？

养一只 QQ 机器人，最常遇到的尴尬瞬间之一就是：
1. 你在手机 QQ 里顺手把机器人拉进新群，结果机器人呆呆地卡在「等待对方同意」——你还得专门切回电脑/协议端手动点同意；
2. 有些时候 NTQQ 客户端只给机器人发了一张私聊「邀请你加入群聊」Ark 卡片，却迟迟没推实时 `request.group.invite` 事件；
3. 更头疼的是：如果把进群审批做成“所有人来者不拒”，路人随便一拉就能把机器人拖进广告群或风控高危群！

**「邀我我就进」**把这件事做到极致安静与克制——**0 个 LLM 工具占用**（完全不吃主模型的上下文 Token 与 KV Cache），管理员拉群自动秒过，非管理员拉群自动拦截并私聊通知主人一键放行。

---

## 双通道工作流

```mermaid
flowchart LR
    A["QQ 进群邀请"] --> B{"通道 1: 实时 request.group.invite"}
    A --> C{"通道 2: 私聊结构化 Ark 卡片"}
    B --> D{"邀请人 ∈ 管理员白名单?"}
    C --> E["严格校验 JSON/Ark 段 + 纯数字群号<br/>(0ms 脱钩后台延迟兜底)"]
    E --> F["get_group_system_msg 精确匹配群号"]
    D -- 是 --> G["加锁幂等去重 + set_group_add_request(approve=True)"]
    F --> G
    G --> H["私聊回执管理员 + 哈希去重持久化"]
    D -- 否 --> I["绝不自动通过 → 私聊告警主人附 /同意进群 flag"]
```

### 传统人工审批 vs 🚪 邀我我就进

| 场景 | 传统方式 | 🚪 邀我我就进 v1.1.0 |
| :--- | :--- | :--- |
| **管理员拉群** | 切回协议端/手机手动点同意 | **实时事件秒过**，并私聊发一条轻回执 |
| **偶发丢事件只收到邀请卡片** | 石沉大海，机器人进不去 | **私聊结构化 Ark 卡片 0ms 后台兜底**，精确匹配目标群号自动补通过 |
| **管理员正常私聊提“拉群”** | — | **只认结构化卡片 + 明确群号**，绝不误触发、绝不吞掉正常聊天 |
| **非管理员拉群** | 全自动放行容易被拖进垃圾群 | **自动拦截不放行**，私聊告警主人并附一键 `/同意进群 <flag>` |
| **主模型 Token 开销** | 挂工具会永久占前缀 Token | **0 LLM Tools 占用**，对主对话 KV Cache 零干扰 |

---

## 运维指令速查（仅管理员）

| 指令 | 说明 |
| :--- | :--- |
| `/查进群邀请` | 实时拉取 NapCat `get_group_system_msg`，列出所有未处理的进群邀请与 `flag` |
| `/同意进群 <flag>` | 手动放行指定 `flag` 的非管理员进群邀请 |

---

## 配置项速查

| 字段 | 说明 | 默认值 |
| :--- | :--- | :---: |
| `enabled` | 插件总开关 | `true` |
| `extra_inviter_qqs` | 除 AstrBot `admins_id` 外额外信任的邀群 QQ 号（逗号分隔） | `""` |
| `notify_inviter_on_approve` | 自动通过后给发起邀请的管理员发一条私聊确认回执 | `true` |
| `notify_owner_on_non_admin_invite` | 拦截非管理员邀群时私聊告警首位管理员 | `true` |
| `handle_private_invite_card_fallback` | 开启管理员私聊结构化群邀请卡片异步兜底通道 | `true` |
| `stop_event_on_invite_card` | 拦截已确认的邀请卡片 JSON，避免主模型把它当普通聊天回复 | `true` |

---

## 安全与隐私边界

- **严格信任白名单**：仅 `admins_id` 与 `extra_inviter_qqs` 可触发自动同意，非管理员零自动放行。
- **拒绝纯文本伪造与批量误批**：兜底通道只解析 `json`/`xml`/`ark` 结构化卡片并严格校验纯数字群号；提不出明确群号时**绝不批量同意历史邀请、绝不吞掉正常私聊**。
- **双通道防竞态与零明文落盘**：实时通道与后台兜底共享异步互斥锁防重复审批，持久化去重文件 `handled_invites.json` 仅存 SHA-256 哈希，磁盘零明文 QQ 号或群号。
