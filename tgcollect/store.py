"""Storage: one SQLite file for messages and run records, one JSON file for channels."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
from typing import Any, Dict, Iterable, List, Optional

from .parser import Post, canonical_handle, epoch_to_iso

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    handle TEXT NOT NULL,
    post_id INTEGER NOT NULL,
    published_at TEXT NOT NULL,
    published_epoch INTEGER NOT NULL,
    text TEXT NOT NULL,
    links TEXT NOT NULL,
    forwarded INTEGER NOT NULL DEFAULT 0,
    forward_handle TEXT,
    forward_post_id INTEGER,
    forward_title TEXT,
    has_photo INTEGER NOT NULL DEFAULT 0,
    has_video INTEGER NOT NULL DEFAULT 0,
    has_audio INTEGER NOT NULL DEFAULT 0,
    document_name TEXT,
    document_size TEXT,
    views TEXT,
    edited INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    PRIMARY KEY (handle, post_id)
);
CREATE INDEX IF NOT EXISTS messages_time ON messages (published_epoch);
CREATE INDEX IF NOT EXISTS messages_forward ON messages (forward_handle);

CREATE TABLE IF NOT EXISTS channel_state (
    handle TEXT PRIMARY KEY,
    title TEXT,
    newest_post_id INTEGER,
    covered_since INTEGER,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_success_at TEXT,
    last_attempt_at TEXT,
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    channels INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    new_posts INTEGER NOT NULL DEFAULT 0,
    updated_posts INTEGER NOT NULL DEFAULT 0,
    pruned_posts INTEGER NOT NULL DEFAULT 0,
    pages INTEGER NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def now_epoch() -> int:
    return int(time.time())


class Store:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self.db.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),)
        )
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # -- messages ---------------------------------------------------------

    def upsert_posts(self, posts: Iterable[Post], seen_at: int) -> Dict[str, int]:
        new = updated = 0
        seen_iso = epoch_to_iso(seen_at)
        for post in posts:
            row = self.db.execute(
                "SELECT text, links, edited, views FROM messages WHERE handle=? AND post_id=?",
                (post.handle, post.post_id),
            ).fetchone()
            links = json.dumps(post.links, ensure_ascii=False)
            if row is None:
                self.db.execute(
                    """INSERT INTO messages (handle, post_id, published_at, published_epoch, text, links,
                        forwarded, forward_handle, forward_post_id, forward_title, has_photo, has_video,
                        has_audio, document_name, document_size, views, edited, first_seen_at, last_seen_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (post.handle, post.post_id, post.published_at, post.published_epoch, post.text, links,
                     int(post.forwarded), post.forward_handle, post.forward_post_id, post.forward_title,
                     int(post.has_photo), int(post.has_video), int(post.has_audio), post.document_name,
                     post.document_size, post.views, int(post.edited), seen_iso, seen_iso),
                )
                new += 1
            else:
                changed = row["text"] != post.text or row["links"] != links or bool(row["edited"]) != post.edited
                self.db.execute(
                    """UPDATE messages SET text=?, links=?, edited=?, views=?, last_seen_at=?
                       WHERE handle=? AND post_id=?""",
                    (post.text, links, int(post.edited), post.views, seen_iso, post.handle, post.post_id),
                )
                updated += int(changed)
        self.db.commit()
        return {"new": new, "updated": updated}

    def prune(self, keep_days: int, now: Optional[int] = None) -> int:
        cutoff = (now or now_epoch()) - keep_days * 86400
        cur = self.db.execute("DELETE FROM messages WHERE published_epoch < ?", (cutoff,))
        self.db.execute(
            "DELETE FROM runs WHERE started_at < ?", (epoch_to_iso(cutoff),)
        )
        self.db.commit()
        return cur.rowcount

    def vacuum(self) -> None:
        self.db.execute("VACUUM")

    # -- channel state ----------------------------------------------------

    def state(self, handle: str) -> Dict[str, Any]:
        row = self.db.execute("SELECT * FROM channel_state WHERE handle=?", (handle,)).fetchone()
        if row is None:
            return {"handle": handle, "title": None, "newest_post_id": None, "covered_since": None,
                    "consecutive_failures": 0, "last_success_at": None, "last_attempt_at": None,
                    "last_error": None}
        return dict(row)

    def all_states(self) -> Dict[str, Dict[str, Any]]:
        return {row["handle"]: dict(row) for row in self.db.execute("SELECT * FROM channel_state")}

    def save_state(self, state: Dict[str, Any]) -> None:
        self.db.execute(
            """INSERT INTO channel_state (handle, title, newest_post_id, covered_since, consecutive_failures,
                    last_success_at, last_attempt_at, last_error)
               VALUES (:handle, :title, :newest_post_id, :covered_since, :consecutive_failures,
                    :last_success_at, :last_attempt_at, :last_error)
               ON CONFLICT(handle) DO UPDATE SET title=excluded.title, newest_post_id=excluded.newest_post_id,
                    covered_since=excluded.covered_since, consecutive_failures=excluded.consecutive_failures,
                    last_success_at=excluded.last_success_at, last_attempt_at=excluded.last_attempt_at,
                    last_error=excluded.last_error""",
            state,
        )
        self.db.commit()

    # -- runs -------------------------------------------------------------

    def start_run(self, started: int) -> int:
        cur = self.db.execute(
            "INSERT INTO runs (started_at, status) VALUES (?, 'running')", (epoch_to_iso(started),)
        )
        self.db.commit()
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, finished: int, status: str, summary: Dict[str, Any]) -> None:
        self.db.execute(
            """UPDATE runs SET finished_at=?, status=?, channels=?, failed=?, new_posts=?, updated_posts=?,
                   pruned_posts=?, pages=?, detail=? WHERE run_id=?""",
            (epoch_to_iso(finished), status, summary.get("channels", 0), summary.get("failed", 0),
             summary.get("new", 0), summary.get("updated", 0), summary.get("pruned", 0),
             summary.get("pages", 0), json.dumps(summary.get("detail", {}), ensure_ascii=False), run_id),
        )
        self.db.commit()

    def last_runs(self, limit: int = 5) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.db.execute("SELECT * FROM runs ORDER BY run_id DESC LIMIT ?", (limit,))]

    # -- reads ------------------------------------------------------------

    def query(self, since_epoch: int, handles: Optional[List[str]] = None, keyword: Optional[str] = None,
              limit: int = 500) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM messages WHERE published_epoch >= ?"
        args: List[Any] = [since_epoch]
        if handles:
            sql += " AND handle IN (%s)" % ",".join("?" * len(handles))
            args.extend(handles)
        if keyword:
            sql += " AND (text LIKE ? OR document_name LIKE ?)"
            args.extend([f"%{keyword}%", f"%{keyword}%"])
        sql += " ORDER BY published_epoch DESC, handle, post_id DESC LIMIT ?"
        args.append(limit)
        rows = []
        for row in self.db.execute(sql, args):
            item = dict(row)
            item["links"] = json.loads(item["links"])
            item["url"] = f"https://t.me/{item['handle']}/{item['post_id']}"
            rows.append(item)
        return rows

    def counts(self) -> Dict[str, Any]:
        total = self.db.execute("SELECT COUNT(*), MIN(published_epoch), MAX(published_epoch) FROM messages").fetchone()
        per = {r[0]: r[1] for r in self.db.execute("SELECT handle, COUNT(*) FROM messages GROUP BY handle")}
        return {"messages": total[0], "oldest_epoch": total[1], "newest_epoch": total[2], "per_channel": per}


# ---------------------------------------------------------------------------
# Channel list (JSON, edited by the CLI; safe to hand-edit)
# ---------------------------------------------------------------------------

DEFAULT_SETTINGS = {
    "max_active": 30,
    "retention_days": 30,
    "korean_only": True,
    "min_hangul_ratio": 0.3,
}


class ChannelList:
    def __init__(self, path: str):
        self.path = path
        self.data: Dict[str, Any] = {"version": 1, "settings": dict(DEFAULT_SETTINGS), "channels": [], "blocked": [], "removed": []}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                loaded = json.load(fh)
            self.data.update({k: v for k, v in loaded.items() if k in ("version", "channels", "blocked", "removed")})
            self.data["settings"] = {**DEFAULT_SETTINGS, **loaded.get("settings", {})}
        self.validate()

    @property
    def settings(self) -> Dict[str, Any]:
        return self.data["settings"]

    @property
    def channels(self) -> List[Dict[str, Any]]:
        return self.data["channels"]

    @property
    def blocked(self) -> List[Dict[str, Any]]:
        return self.data["blocked"]

    def active(self) -> List[Dict[str, Any]]:
        return [c for c in self.channels if c.get("enabled", True)]

    def get(self, handle: str) -> Optional[Dict[str, Any]]:
        handle = canonical_handle(handle) or handle
        return next((c for c in self.channels if c["handle"] == handle), None)

    def block_entry(self, handle: str) -> Optional[Dict[str, Any]]:
        return next((b for b in self.blocked if b["handle"] == handle), None)

    def validate(self) -> None:
        seen = set()
        for entry in self.channels:
            handle = canonical_handle(entry.get("handle", ""))
            if handle is None:
                raise ValueError(f"invalid channel handle in {self.path}: {entry.get('handle')!r}")
            if handle in seen:
                raise ValueError(f"duplicate channel handle in {self.path}: {handle}")
            seen.add(handle)
            entry["handle"] = handle
            entry.setdefault("enabled", True)
            entry.setdefault("pinned", False)
        for key in ("max_active", "retention_days"):
            if not isinstance(self.settings[key], int) or self.settings[key] < 1:
                raise ValueError(f"settings.{key} must be a positive integer")

    def save(self) -> None:
        self.validate()
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".channels.", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, self.path)
