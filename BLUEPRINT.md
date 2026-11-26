# Agent File Bridge — 通用可复现工程蓝图（v2.0）

> **目标读者**：人类开发者或任意具备文件/终端操作能力的 AI Agent（Gemini、Claude Code、Codex、Hermes Agent、OpenCode 等）。
> **使用方式**：将本文档直接提供给 Agent，补齐第 0 节的 5 个变量后，按 `第 1 节 → 第 6 节` 单步串行部署即可完整复现。

---

## 0. 部署前必须确认的配置变量

Agent 在开始部署前，必须向用户确认以下变量（**严禁将任何密码或应用专用密码写入 `<BRIDGE_DIR>` 目录内**）：

| 变量名 | 说明 | 示例 |
| --- | --- | --- |
| `<BRIDGE_DIR>` | Architect 与 Executor 均可读写的共享目录绝对路径 | `/Users/alice/agent-bridge` |
| `<EXECUTOR_TARGET>` | 同机部署填 `local`；跨机部署填已配置免密登录的 SSH Host 别名 | `local` 或 `executor-host` |
| `<EXECUTOR_WAKE_CMD>` | 非交互唤醒 Executor 处理队列任务的命令 | `hermes -z "检查并处理 <BRIDGE_DIR>/tasks/01_queued/"` |
| `<TRIGGER_EMAIL>` | 用于事件回传的自发自收 Gmail 地址 | `your-email@gmail.com` |
| `<REPORT_TAG>` | 触发邮件主题固定前缀 | `[Agent-Bridge-Report]` |

---

## 1. 共享目录状态机与核心协议

### 1.1 初始化目录
```bash
mkdir -p "<BRIDGE_DIR>"/{tasks/{01_queued,02_running,03_awaiting_approval,04_done,05_failed},reports,artifacts,logs}
touch "<BRIDGE_DIR>/logs/events.jsonl"
```

### 1.2 协议核心规则（双方共同遵守）
1. **分命名空间 + 时间戳发号（杜绝撞号）**：
   - Architect 下发任务：`A-YYYYMMDD-HHMMSS-<slug>`（如 `A-20261126-093000-health-check`）
   - Executor 主动汇报：`E-YYYYMMDD-HHMMSS-<slug>`
   - **禁止**使用双方共享的自增序号（并发必撞号）。
2. **原子写入**：任何 JSON 文件均先写入同目录 `.tmp_<filename>`，写完后使用 `mv` 重命名为正式文件名。
3. **目录即状态机**：
   - Architect 将任务写入 `tasks/01_queued/<task_id>.json`；
   - Executor 认领时立刻 `mv` 至 `tasks/02_running/`，防止重复消费；
   - 执行完毕后，先原子写入 `reports/R-<task_id>.json`（若目标已存在则自动追加 `-r2` 禁止覆盖），再将任务文件 `mv` 至 `tasks/04_done/` 或 `tasks/05_failed/`。
4. **三档风险闸门**：
   - `low`（只读查询/巡检）：自动执行；
   - `medium`（常规可逆变更）：必须先备份原配置并附带 `rollback_plan`；
   - `high`（删除数据/改网络/重启宿主机/停核心库）：若 `auto_approve` 不为 `true`，仅执行只读预检，将任务移至 `tasks/03_awaiting_approval/` 等待用户确认。
5. **永久安全红线**：
   - **零明文凭据**：`<BRIDGE_DIR>` 下任何文件及触发邮件中严禁写入明文密码、API Key、Token 或私钥；
   - **单步串行与单次验证**：所有步骤按序执行，禁止并发撞门或反复发送重复测试探针/邮件。

---

## 2. 标准 JSON 数据契约

### 2.1 任务单（`tasks/01_queued/<task_id>.json`）
```json
{
  "protocol_version": "2.0",
  "task_id": "A-20261126-093000-handshake",
  "created_at": "2026-11-26T09:30:00+08:00",
  "from": "architect",
  "to": "executor",
  "title": "协议桥首次握手与能力自报",
  "objective": "验证共享目录读写、状态流转与邮件回传闭环，并汇报 Executor 当前可用工具类别。",
  "risk_level": "low",
  "auto_approve": true,
  "constraints": [
    "仅执行只读查询，不修改任何系统或业务配置",
    "汇报中严禁包含任何明文凭据"
  ],
  "steps": [
    { "id": 1, "action": "认领任务移至 02_running/ 并记录 task_claimed", "expected_output": "进入 running 状态" },
    { "id": 2, "action": "采集基础环境信息（OS 版本、主机名、当前时间）与可用工具类别", "expected_output": "基础能力摘要" },
    { "id": 3, "action": "原子写入汇报、归档至 04_done/ 并触发汇报邮件", "expected_output": "闭环完成" }
  ],
  "deliverables": ["reports/R-A-20261126-093000-handshake.json"],
  "rollback_plan": null
}
```

### 2.2 汇报单（`reports/R-<task_id>.json`）
```json
{
  "protocol_version": "2.0",
  "task_id": "A-20261126-093000-handshake",
  "from": "executor",
  "to": "architect",
  "kind": "task_report",
  "status": "success | partial | failed | awaiting_approval",
  "started_at": "2026-11-26T09:30:02+08:00",
  "finished_at": "2026-11-26T09:30:10+08:00",
  "summary": "一句话总结执行结果",
  "step_results": [
    {
      "step_id": 1,
      "status": "ok | error | skipped",
      "output_summary": "关键输出摘要（超长日志放 artifacts/）",
      "exit_code": 0
    }
  ],
  "artifacts": [],
  "issues": [],
  "next_suggestions": []
}
```

### 2.3 事件流水（`logs/events.jsonl`）
每次状态变更追加一行 JSON：
```json
{"ts":"2026-11-26T09:30:10+08:00","actor":"executor","event":"task_success","task_id":"A-20261126-093000-handshake","detail":"汇报已生成并归档 04_done"}
```

---

## 3. 组件 A：Executor 归档与自动发信脚本（`bridge_exec.py` 规范）

建议在 Executor 侧独立目录（如 `~/.agent-bridge/bridge_exec.py`，不要放在 `<BRIDGE_DIR>` 内）实现纯 Python 3 标准库脚本，提供两个子命令：

1. **`claim <task_filename>`**：
   - 原子将 `tasks/01_queued/<task_filename>` 移至 `tasks/02_running/`；
   - 向 `logs/events.jsonl` 追加 `task_claimed` 事件。
2. **`finish <task_id> <report_json_path>`**：
   - 读取 `<report_json_path>`，先通过 `.tmp_` 重命名原子写入 `<BRIDGE_DIR>/reports/R-<task_id>.json`（若已存在则依次尝试 `-r2`、`-r3`）；
   - 将任务文件从 `02_running/` 移至 `04_done/`（`success`/`partial`）或 `05_failed/`（`failed`）；
   - 更新 `bridge_state.json` 心跳并向 `logs/events.jsonl` 追加完成事件；
   - **自动脱敏发信（非阻断）**：
     - 若 `task_id` 以 `P-` 开头或包含 `selftest`，跳过发信避免噪音；
     - 递归过滤汇报字典，剥离所有键名匹配 `password|passwd|secret|token|api_key|private_key|credential` 的字段；
     - 从环境变量、系统钥匙串（macOS Keychain）或 `chmod 600` 私有凭据文件读取 `<TRIGGER_EMAIL>` 与 16 位 Gmail 应用专用密码；
     - 优先使用 `smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15)` 发送，超时或失败时回退 `smtplib.SMTP("smtp.gmail.com", 587, timeout=15)` + `starttls()`；
     - 邮件主题严格固定为 `<REPORT_TAG> <task_id> <status>`，正文为脱敏后的精简 JSON（UTF-8）；
     - 若 SMTP 发送失败，仅记录到本地日志，**不得**影响或回滚任务归档。

---

## 4. 组件 B：正向秒级监听与 60 秒本地兜底

### 4.1 通用触发脚本（`~/.local/bin/agent-bridge-watch.sh`，`chmod +x`）
```bash
#!/bin/bash
set -euo pipefail

QUEUE_DIR="<BRIDGE_DIR>/tasks/01_queued"
LOCK_DIR="/tmp/agent-bridge-watch.lock"
LOG_FILE="/tmp/agent-bridge-watch.log"
TARGET="<EXECUTOR_TARGET>"

has_tasks() {
  find "$QUEUE_DIR" -maxdepth 1 -type f -name '*.json' ! -name '.tmp_*' ! -name '.*' | grep -q .
}

# 空队列直接本地秒退：0 SSH、0 Token
has_tasks || exit 0

# 原子互斥锁（超过 30 分钟的陈旧锁自动清理）
if [ -d "$LOCK_DIR" ] && [ -n "$(find "$LOCK_DIR" -maxdepth 0 -mmin +30 2>/dev/null)" ]; then
  rmdir "$LOCK_DIR" 2>/dev/null || true
fi
mkdir "$LOCK_DIR" 2>/dev/null || exit 0
trap 'rmdir "$LOCK_DIR" 2>/dev/null || true' EXIT

# 循环复查最多 6 轮，兜住运行期间落盘的新任务
for _ in 1 2 3 4 5 6; do
  has_tasks || break
  echo "$(date -Iseconds) wake: queued task detected" >> "$LOG_FILE"
  if [ "$TARGET" = "local" ]; then
    eval '<EXECUTOR_WAKE_CMD>' >> "$LOG_FILE" 2>&1 || true
  else
    ssh -o BatchMode=yes -o ConnectTimeout=10 "$TARGET" '<EXECUTOR_WAKE_CMD>' >> "$LOG_FILE" 2>&1 || true
  fi
  sleep 5
done
```

### 4.2 方案 1：macOS 原生 `launchd`（`~/Library/LaunchAgents/com.local.agent-bridge-watch.plist`）
```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.local.agent-bridge-watch</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>/Users/<USERNAME>/.local/bin/agent-bridge-watch.sh</string>
  </array>
  <key>WatchPaths</key>
  <array>
    <string><BRIDGE_DIR>/tasks/01_queued</string>
  </array>
  <key>StartInterval</key>
  <integer>60</integer>
  <key>RunAtLoad</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>10</integer>
  <key>StandardOutPath</key>
  <string>/tmp/agent-bridge-watch.launchd.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/agent-bridge-watch.launchd.log</string>
</dict>
</plist>
```
加载并验证：
```bash
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.local.agent-bridge-watch.plist
launchctl print "gui/$(id -u)/com.local.agent-bridge-watch" | head -n 20
```

### 4.3 方案 2：Linux 原生 `systemd.path` + `systemd.timer`（如宿主机为 Linux）
创建 `~/.config/systemd/user/agent-bridge-watch.path`：
```ini
[Unit]
Description=Watch Agent Bridge Queue

[Path]
PathChanged=<BRIDGE_DIR>/tasks/01_queued
Unit=agent-bridge-watch.service

[Install]
WantedBy=default.target
```
配合同名 `agent-bridge-watch.service`（`Type=oneshot`，`ExecStart=%h/.local/bin/agent-bridge-watch.sh`）及可选 `agent-bridge-watch.timer`（`OnUnitActiveSec=60s`）启用：
```bash
systemctl --user daemon-reload
systemctl --user enable --now agent-bridge-watch.path agent-bridge-watch.timer
```

---

## 5. 组件 C：云端 Architect 自动审阅配置（Gmail 事件触发）

1. **申请 Gmail 应用专用密码**：在 Google 账号开启两步验证 → 生成 16 位应用专用密码 → 安全存入 Executor 本地钥匙串/凭据库。
2. **设置 Gmail 防打扰过滤器（推荐）**：搜索 `subject:"<REPORT_TAG>"` → 创建过滤器 → 勾选「跳过收件箱（归档）」并套用标签 `Agent-Bridge`。
3. **在云端 Architect 创建邮件事件触发任务**：
   - **过滤条件**：`subject:"<REPORT_TAG>"`
   - **执行指令**：
     > 阅读这封协议桥汇报邮件，提取 `task_id`、`status`、`summary`、`step_results`、`issues` 与 `next_suggestions`。如当前环境可访问 `<BRIDGE_DIR>`，同步核对 `reports/R-<task_id>.json` 并在 `logs/events.jsonl` 追加 `report_reviewed` 记录。严禁复述任何明文凭据。向我输出清晰的验收结论、异常点与下一步建议（仅提建议等我拍板，不擅自下发新任务）。

---

## 6. 端到端三步验收清单

部署完成后，严格按顺序执行一次单次验收即可交付：

1. **写入只读握手单**：由 Architect 按第 2.1 节模板写入一个 `risk_level: low` 任务单至 `<BRIDGE_DIR>/tasks/01_queued/`。
2. **验证正向秒级唤醒**：检查 `/tmp/agent-bridge-watch.log` 与 `<BRIDGE_DIR>/logs/events.jsonl`，确认文件落盘后数秒内触发唤醒、认领进入 `02_running/` 并最终归档至 `04_done/`。
3. **验证反向自动审阅**：确认 `<TRIGGER_EMAIL>` 收到主题为 `<REPORT_TAG> <task_id> success` 的脱敏汇报邮件，且云端 Architect 自动唤醒并向用户推送验收总结。
