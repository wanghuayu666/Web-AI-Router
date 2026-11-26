# Agent File Bridge

**零中间件的双 AI Agent 双向事件驱动协议桥。**

让擅长全局规划与验收的 **云端规划 Agent（Architect）** 与擅长本机/内网执行的 **本地执行 Agent（Executor）** 通过「共享目录状态机 + 系统原生文件监听 + 邮件事件回传」实现全自动、可审计、安全可控的协同工作流。

---

## 为什么做这个项目？

在实际使用 AI Agent 自动化运维、开发或桌面任务时，常见一种能力割裂：

- **云端规划端（Architect）**（如 Gemini App 任务模式）：全局拆解、方案设计、代码/配置审查与验收能力强，但受限于沙箱，无法直接操控本机终端、内网服务器、Docker 或桌面应用。
- **本地执行端（Executor）**（如 Hermes Agent、Claude Code、Codex、OpenCode 等）：拥有完整的本机 Shell、SSH、Docker、浏览器与桌面自动化能力，但缺少独立审查闭环，直接口头指挥容易漏备份、缺回滚或执行跑偏。

**Agent File Bridge** 不引入 Redis、消息队列或常驻 Web 后端，只依靠 **POSIX 文件系统 + 原生事件监听 + 标准 SMTP 邮件触发**，把两个 Agent 组织成清晰的「架构师 + 执行工程师」双角色闭环。

---

## 核心架构

```text
[用户向 Architect 提出需求]
           │
           ▼  (0 秒) Architect 拆解方案，原子写入 tasks/01_queued/A-xxx.json
           │
           ▼  (1–2 秒) 系统原生文件监听（macOS launchd WatchPaths / Linux systemd.path）
                       → 原子锁防抖 → 本机或免密 SSH 唤醒 Executor
           │
           ▼  (执行中) Executor 认领移入 02_running/ → 单步串行执行 → 采集证据
           │
           ▼  (完成瞬间) Executor 原子写入 reports/R-A-xxx.json → 归档 04_done/
                         → Python 标准库 smtplib 发送脱敏触发邮件
                         Subject: [Agent-Bridge-Report] <task_id> <status>
           │
           ▼  (邮件到达即触发) Architect 邮件触发器自动唤醒
                               → 审阅汇报 → 主动向用户推送验收结论与下一步建议
```

---

## 核心特性

- **零外部中间件**：仅依赖文件系统、系统原生监听服务与 Python 3 标准库，支持同机或跨机（经 SSH）部署。
- **双向事件驱动**：正向 1–2 秒内唤醒 Executor（空队列 0 CPU / 0 Token），反向通过邮件事件自动唤醒云端 Architect，无需人工来回传话。
- **目录即状态机**：`01_queued → 02_running → 03_awaiting_approval / 04_done / 05_failed`，每一步天然可视、可审计。
- **工程级防踩坑设计**：
  - **原子写入**：先写 `.tmp_<filename>` 再 `mv` 重命名，杜绝半读写；
  - **命名空间 + 时间戳发号**：`A-YYYYMMDD-HHMMSS-<slug>` / `E-YYYYMMDD-HHMMSS-<slug>`，彻底告别共享自增计数器撞号；
  - **汇报防覆盖**：重名自动追加 `-r2`，历史记录永不丢失；
  - **三档风险闸门**：`low` 自动执行、`medium` 先备份再改、`high` 未授权自动停在 `03_awaiting_approval/` 等待人工批复；
  - **零明文凭据红线**：共享目录与触发邮件强制脱敏，凭据仅留存在本地系统钥匙串或受保护的私有凭据库。

---

## 使用方法（以 Gemini App 任务模式为例）

本仓库提供了一份专为 AI Agent 编写的可执行实施蓝图：[**`BLUEPRINT.md`**](./BLUEPRINT.md)，不需要手动敲配置，按下面 5 步即可跑通：

1. **创建共享文件夹**：在本地新建一个空目录作为协议桥根目录（例如 `~/Desktop/agent-bridge`），并将本仓库的 `BLUEPRINT.md` 放进去或留作备用。
2. **在 Gemini App 中连接共享文件夹**：打开 **Gemini App**，切换到 **任务模式**，在连接本地文件夹的选项中选择刚刚创建的共享文件夹，授予读写权限。
3. **初始化协议桥**：在 Gemini App 任务模式里把 `BLUEPRINT.md` 发给 Gemini，让它按蓝图在共享文件夹中初始化目录状态机、`PROTOCOL.md`、`bridge_state.json` 以及首个只读握手任务单。
4. **接入本地执行端（Executor）**：把 `BLUEPRINT.md` 发给你的本地执行 Agent（如 Hermes Agent、Claude Code、Codex、OpenCode 等），补齐蓝图第 0 节的 5 个变量（含 Gmail 应用专用密码，**仅存本地钥匙串或受保护的凭据库，不写进共享目录**），由它自动安装 `bridge_exec.py` 与本机 `launchd` / `systemd.path` 秒级监听。
5. **开启自动审阅并握手验收**：在 Gemini App 任务模式里按蓝图第 5 节创建一条邮件事件触发任务（过滤条件 `subject:"[Agent-Bridge-Report]"`），然后执行一次只读握手任务；确认「Gemini 写单 → 秒级唤醒本地 Agent → 自动发脱敏汇报邮件 → Gemini 自动醒来推送验收结论」全链路跑通即可。

### 日常怎么用
搭好之后，平时只需在 **Gemini App 任务模式** 里直接提需求（例如巡检服务器、部署服务、整理环境）：Gemini 负责出方案并写入 `tasks/01_queued/`，本地 Agent 秒级自动接单执行，跑完后自动发邮件唤醒 Gemini 把验收结论和下一步建议推送给你。

---

## 目录结构说明

部署完成后，你的共享工作目录结构如下：

```text
<BRIDGE_DIR>/
├── PROTOCOL.md                  # 双方共同遵守的协议规范
├── bridge_state.json            # 双方心跳与能力清单
├── tasks/
│   ├── 01_queued/               # Architect 下发的待认领任务
│   ├── 02_running/              # Executor 正在执行的任务
│   ├── 03_awaiting_approval/    # 高危待人工审批任务
│   ├── 04_done/                 # 已完成归档
│   └── 05_failed/               # 失败归档
├── reports/                     # Executor 回写的结构化汇报 (R-<task_id>.json)
├── artifacts/                   # 大型盘点表、日志等共享附件
└── logs/
    └── events.jsonl             # 追加式事件审计流水
```

---

## 适用场景与安全边界

- **推荐场景**：家庭服务器 / Homelab 巡检与排障、虚拟机/容器批量盘点与部署、定时数据收集与报告生成、代码仓库自动化审查与构建。
- **安全建议**：
  - 严禁在共享目录、任务单、汇报、日志或触发邮件中写入明文密码、API Key、Token 或私钥；
  - 涉及删除数据、停核心数据库、修改防火墙或修改 Agent 自身配置的高危操作，建议保持「Architect 出完整方案 → 人工复核 → 手动发给 Executor 执行 → 邮件自动回传验收」的人机协同模式；
  - 建议在 Gmail 中对触发主题前缀设置过滤器（跳过收件箱并自动贴标签），保持日常收件箱整洁。

---

## 文档导航

- [**`BLUEPRINT.md`**](./BLUEPRINT.md) — 完整协议规范、JSON 契约、`bridge_exec.py` 设计、macOS `launchd` / Linux `systemd.path` 触发模板与端到端验收清单（可直接喂给任意 Agent 复现）。

---

## License

MIT License
