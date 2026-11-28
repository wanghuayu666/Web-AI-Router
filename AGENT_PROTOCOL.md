# Web AI Router 执行端协议 v2

适用于 `file` 和 `ws` 两种驱动的执行端。`watchpaths`（现有 Hermes）继续使用原 PROTOCOL v1.1，不受影响；
`cli` / `ssh` 驱动由 Router 直接拉起命令，执行端只需读 stdin 并在输出末尾给出汇报。

## 汇报格式（所有驱动通用）

```json
{
  "task_id": "W-20261127-220000-coder",
  "status": "success | partial | failed",
  "summary": "一句话结论",
  "step_results": [
    {"id": "s1", "action": "做了什么", "command": "实际命令", "result": "关键输出", "exit_code": 0, "ok": true}
  ],
  "issues": [], "risks": [], "next_suggestions": [],
  "artifacts": ["artifacts/xxx.md"],
  "artifacts_text": "（可选）直接内联的附件文本"
}
```

cli / ssh / ws 执行端把它包在 `<<<WBR_REPORT>>>` 与 `<<<END_WBR_REPORT>>>` 之间输出即可。
**不需要发邮件**：Router 收到汇报后会自己派网页 AI 审阅，结果直接出现在控制台。

## file 驱动目录约定

```text
<target>/
├── inbox/<task_id>.json        Router 投递（含 executor_prompt 字段，可直接喂给你的 Agent）
├── claimed/<task_id>.json      执行端认领：mv inbox/<id>.json claimed/  → Router 标记为执行中
├── logs/<task_id>.log          可选：逐行追加的实时日志，控制台任务详情里实时可见
├── outbox/R-<task_id>.json     执行端交回汇报（先写 .tmp_ 再 mv，原子写入）
└── artifacts/                  附件
```

## ws 驱动消息

执行端连接 `ws://<router>/agent?token=<token>&agent_id=<id>`，首帧发 `hello`：

| 方向 | type | 字段 |
|---|---|---|
| → Router | `hello` | name, role, hostname, capabilities[], notes, concurrency, running[] |
| ← Router | `welcome` | agent_id |
| ← Router | `task_assign` | task, executor_prompt |
| ← Router | `task_cancel` | task_id |
| → Router | `task_claimed` | task_id |
| → Router | `task_log` | task_id, line, stream |
| → Router | `task_report` | task_id, report |
| → Router | `task_failed` | task_id, error |
| → Router | `heartbeat` | running[]（每 25 秒，续租约） |

任务租约 90 秒，执行端失联超过租约会重新排队一次，再失联判失败。
未在 Router 登记过的 `agent_id` 首次连上时会自动登记为 ws 类型 Agent。

现成实现：`agent/wbr_agent.py`（单文件、仅标准库）。
