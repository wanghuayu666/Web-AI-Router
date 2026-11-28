#!/usr/bin/env python3
r"""Router 自有任务中心：SQLite 持久化任务、步骤日志与汇报，是任务状态的唯一事实来源。

状态机：queued -> dispatched -> running -> done / failed
                         \-> awaiting_approval -> queued（批准）/ failed（拒绝）
"""
import json
import sqlite3
import threading
import time
from pathlib import Path

ACTIVE_STATES = ("queued", "dispatched", "running")
FINAL_STATES = ("done", "failed")
ALL_STATES = ACTIVE_STATES + ("awaiting_approval",) + FINAL_STATES

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  task_id TEXT PRIMARY KEY,
  agent_id TEXT NOT NULL,
  driver TEXT NOT NULL,
  title TEXT,
  objective TEXT,
  risk_level TEXT,
  state TEXT NOT NULL,
  created_at TEXT,
  updated_ts REAL,
  dispatched_ts REAL,
  started_ts REAL,
  finished_at TEXT,
  lease_until REAL,
  attempts INTEGER DEFAULT 0,
  origin TEXT,
  task_json TEXT,
  report_json TEXT,
  error TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_state ON tasks(state);
CREATE INDEX IF NOT EXISTS idx_tasks_agent ON tasks(agent_id);
CREATE TABLE IF NOT EXISTS task_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  ts REAL NOT NULL,
  stream TEXT,
  line TEXT
);
CREATE INDEX IF NOT EXISTS idx_logs_task ON task_logs(task_id, id);
"""


class TaskStore:
    """线程安全的轻量 SQLite 任务仓库（单进程 asyncio 内同步调用即可）。"""

    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ---------- 写 ----------
    def create(self, task_obj, agent, state="queued", origin=None):
        now = time.time()
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO tasks(task_id, agent_id, driver, title, objective, risk_level, state, created_at,"
                " updated_ts, origin, task_json, attempts) VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
                (
                    task_obj["task_id"], agent.get("id", ""), agent.get("type", ""), task_obj.get("title", ""),
                    task_obj.get("objective", ""), task_obj.get("risk_level", ""), state, task_obj.get("created_at", ""),
                    now, json.dumps(origin or {}, ensure_ascii=False), json.dumps(task_obj, ensure_ascii=False),
                ),
            )
            self.conn.commit()

    def import_if_missing(self, task_obj, agent, state, report=None, finished_at=None):
        """导入历史任务（如 WatchPaths 目录中的旧单），已存在则只补状态与汇报。"""
        tid = task_obj.get("task_id")
        if not tid:
            return False
        cur = self.get(tid)
        if cur is None:
            self.create(task_obj, agent, state=state, origin={"imported": True})
        if state != (cur or {}).get("state") or report is not None:
            self.update(tid, state=state, report=report, finished_at=finished_at)
        return cur is None

    def update(self, task_id, state=None, report=None, error=None, finished_at=None, lease_until=None,
               dispatched=False, started=False, bump_attempt=False, task_obj=None):
        sets, vals = ["updated_ts=?"], [time.time()]
        if state:
            sets.append("state=?"); vals.append(state)
        if report is not None:
            sets.append("report_json=?"); vals.append(json.dumps(report, ensure_ascii=False))
        if error is not None:
            sets.append("error=?"); vals.append(str(error)[:2000])
        if finished_at:
            sets.append("finished_at=?"); vals.append(finished_at)
        if lease_until is not None:
            sets.append("lease_until=?"); vals.append(lease_until)
        if dispatched:
            sets.append("dispatched_ts=?"); vals.append(time.time())
        if started:
            sets.append("started_ts=COALESCE(started_ts, ?)"); vals.append(time.time())
        if bump_attempt:
            sets.append("attempts=attempts+1")
        if task_obj is not None:
            sets.append("task_json=?"); vals.append(json.dumps(task_obj, ensure_ascii=False))
        vals.append(task_id)
        with self._lock:
            self.conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE task_id=?", vals)
            self.conn.commit()

    def add_log(self, task_id, line, stream="stdout"):
        if line is None:
            return
        line = str(line)
        if len(line) > 4000:
            line = line[:4000] + " …(截断)"
        with self._lock:
            self.conn.execute("INSERT INTO task_logs(task_id, ts, stream, line) VALUES(?,?,?,?)", (task_id, time.time(), stream, line))
            self.conn.commit()

    # ---------- 读 ----------
    def _row(self, r):
        if r is None:
            return None
        d = dict(r)
        for k in ("task_json", "report_json", "origin"):
            try:
                d[k.replace("_json", "")] = json.loads(d.pop(k)) if d.get(k) else None
            except Exception:
                d[k.replace("_json", "")] = None
                d.pop(k, None)
        return d

    def get(self, task_id):
        with self._lock:
            r = self.conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        return self._row(r)

    def list(self, states=None, agent_id=None, limit=40):
        q, vals = "SELECT * FROM tasks", []
        conds = []
        if states:
            conds.append(f"state IN ({','.join('?' * len(states))})"); vals += list(states)
        if agent_id:
            conds.append("agent_id=?"); vals.append(agent_id)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        q += " ORDER BY updated_ts DESC LIMIT ?"
        vals.append(limit)
        with self._lock:
            rows = self.conn.execute(q, vals).fetchall()
        return [self._row(r) for r in rows]

    def logs(self, task_id, after_id=0, limit=500):
        with self._lock:
            rows = self.conn.execute(
                "SELECT id, ts, stream, line FROM task_logs WHERE task_id=? AND id>? ORDER BY id LIMIT ?",
                (task_id, after_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def count_active(self, agent_id):
        with self._lock:
            r = self.conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE agent_id=? AND state IN ('dispatched','running')", (agent_id,)
            ).fetchone()
        return r[0] if r else 0
