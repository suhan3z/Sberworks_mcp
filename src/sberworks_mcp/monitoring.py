from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class MonitorStore:
    """Single-writer durable store for monitor state and at-least-once events."""

    def __init__(self, path: str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS monitors(id TEXT PRIMARY KEY, identity TEXT NOT NULL UNIQUE, config TEXT NOT NULL, snapshot TEXT, health TEXT NOT NULL, created TEXT NOT NULL, last_success TEXT);
                CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, monitor_id TEXT NOT NULL, payload TEXT NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0, created TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS schema_version(version INTEGER NOT NULL);
                INSERT INTO schema_version SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM schema_version);
            """)

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA busy_timeout=15000")
        return db

    def create(self, project: str, repo: str, pr: int, instance: str, idempotency_key: str | None, baseline: dict[str, Any], emit_initial: bool) -> dict[str, Any]:
        identity = f"{instance}|{project}|{repo}|{pr}"
        with self.lock, self._db() as db:
            existing = db.execute("SELECT * FROM monitors WHERE identity=?", (identity,)).fetchone()
            if existing:
                return self.get(existing["id"])
            monitor_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{identity}|{idempotency_key or ''}"))
            db.execute("INSERT INTO monitors VALUES(?,?,?,?,?,?,?)", (monitor_id, identity, json.dumps({"project":project,"repo":repo,"pr":pr,"instance":instance,"paused":False}), json.dumps(baseline), json.dumps({"bitbucket":{"ok":True,"observed_at":now()}}), now(), now()))
            if emit_initial:
                self._event(db, monitor_id, "pull_request.baseline", {}, baseline, "baseline")
        return self.get(monitor_id)

    def _event(self, db: sqlite3.Connection, monitor_id: str, kind: str, before: Any, after: Any, revision: str) -> None:
        payload = {"event_id":str(uuid.uuid4()),"monitor_id":monitor_id,"type":kind,"observed_at":now(),"source_revision":revision,"subject":{"id":monitor_id},"before":before,"after":after}
        db.execute("INSERT INTO events VALUES(?,?,?,?,?)", (payload["event_id"],monitor_id,json.dumps(payload),0,payload["observed_at"]))

    def get(self, monitor_id: str) -> dict[str, Any]:
        with self._db() as db:
            row = db.execute("SELECT * FROM monitors WHERE id=?",(monitor_id,)).fetchone()
            if not row: raise KeyError("Monitor not found")
            result = dict(row); result["config"] = json.loads(row["config"]); result["health"] = json.loads(row["health"])
            result["pending_events"] = db.execute("SELECT count(*) FROM events WHERE monitor_id=? AND acknowledged=0",(monitor_id,)).fetchone()[0]
            return result

    def list(self) -> list[dict[str, Any]]:
        with self._db() as db: ids = [r[0] for r in db.execute("SELECT id FROM monitors ORDER BY created")]
        return [self.get(i) for i in ids]

    def check(self, monitor_id: str, collect: Callable[[], tuple[dict[str, Any], dict[str, Any]]], limit: int) -> dict[str, Any]:
        with self.lock:
            monitor = self.get(monitor_id)
            config = monitor["config"]
            if not config["paused"]:
                try:
                    current, health = collect()
                except Exception as exc:
                    current = None; health = {"bitbucket":{"ok":False,"error":str(exc),"observed_at":now()}}
                with self._db() as db:
                    row = db.execute("SELECT snapshot FROM monitors WHERE id=?",(monitor_id,)).fetchone()
                    previous = json.loads(row[0]) if row[0] else {}
                    if current is not None:
                        for key, kind in (("source_sha","revision.source_changed"),("target_sha","revision.target_changed"),("state","pull_request.state_changed"),("participants","review.participants_changed"),("comments","comment.changed"),("statuses","build.status_changed"),("conflicted","conflict.changed")):
                            if previous.get(key) != current.get(key): self._event(db,monitor_id,kind,previous.get(key),current.get(key),current.get("source_sha",""))
                        db.execute("UPDATE monitors SET snapshot=?,health=?,last_success=? WHERE id=?",(json.dumps(current),json.dumps(health),now(),monitor_id))
                    else:
                        db.execute("UPDATE monitors SET health=? WHERE id=?",(json.dumps(health),monitor_id))
            else: health = monitor["health"]
            with self._db() as db:
                events = [json.loads(r[0]) for r in db.execute("SELECT payload FROM events WHERE monitor_id=? AND acknowledged=0 ORDER BY created LIMIT ?",(monitor_id,max(1,min(limit,500))))]
            state=self.get(monitor_id); snapshot=json.loads(state["snapshot"]) if state["snapshot"] else {}
            return {"monitor_id":monitor_id,"events":events,"more_pending":state["pending_events"]>len(events),"current":{"source_sha":snapshot.get("source_sha"),"target_sha":snapshot.get("target_sha")},"sources":health,"last_success":state["last_success"],"retry_after_seconds":30 if any(not x.get("ok") for x in health.values()) else None}

    def acknowledge(self, monitor_id: str, ids: list[str]) -> int:
        with self._db() as db:
            count=0
            for event_id in ids: count += db.execute("UPDATE events SET acknowledged=1 WHERE id=? AND monitor_id=? AND acknowledged=0",(event_id,monitor_id)).rowcount
            return count

    def update(self, monitor_id: str, paused: bool | None) -> dict[str, Any]:
        state=self.get(monitor_id); config=state["config"]
        if paused is not None: config["paused"]=paused
        with self._db() as db: db.execute("UPDATE monitors SET config=? WHERE id=?",(json.dumps(config),monitor_id))
        return self.get(monitor_id)

    def remove(self, monitor_id: str) -> bool:
        with self._db() as db:
            db.execute("DELETE FROM events WHERE monitor_id=?",(monitor_id,)); return db.execute("DELETE FROM monitors WHERE id=?",(monitor_id,)).rowcount>0

