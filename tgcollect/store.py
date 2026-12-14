"""Storage: one SQLite file for messages and run records, one JSON file for channels."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
from typing import Any, Dict, Iterable, List, Optional

from .parser import Post, canonical_handle, canonical_key, epoch_to_iso, iso_to_epoch, text_hash

SCHEMA_VERSION = 4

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
    canonical_key TEXT,
    text_hash TEXT,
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
CREATE INDEX IF NOT EXISTS idx_messages_published_at ON messages (published_at);
CREATE INDEX IF NOT EXISTS messages_forward ON messages (forward_handle);
-- The columns added after schema 1 (canonical_key, text_hash, media_json, hidden)
-- and the two identity indexes are made by Store.migrate(), so an older file has
-- the table without them until it is opened once.

CREATE TABLE IF NOT EXISTS channel_state (
    handle TEXT PRIMARY KEY,
    title TEXT,
    newest_post_id INTEGER,
    covered_since INTEGER,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_success_at TEXT,
    last_attempt_at TEXT,
    last_error TEXT,
    pending_before_id INTEGER,
    pending_top_id INTEGER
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


def _stored_media(media_json: Optional[str]) -> bool:
    """Whether a stored media_json holds at least one item worth keeping."""
    if not media_json:
        return False
    try:
        return bool(json.loads(media_json))
    except ValueError:
        return True                     # unreadable, but not ours to erase


class Store:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.path = path
        # WAL lets the hourly run write while `recent`/`status` read, and keeps the
        # commit cheap; busy_timeout makes a writer wait for the other rather than fail.
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self.db.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),)
        )
        # An older database is upgraded in place: the hourly run keeps writing this
        # file, so nothing is dropped and no row is rewritten beyond its two keys.
        self.migrate()
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # -- schema -----------------------------------------------------------

    # Columns added after schema 1, with the type each is added as. media_json is
    # nullable on purpose: NULL is a row stored before media extraction (its media
    # are unknown until the post is read again), '[]' is a post read since and
    # found to have none. hidden defaults to 0 for those older rows the same way.
    ADDED_COLUMNS = {
        "canonical_key": "TEXT",
        "text_hash": "TEXT",
        "media_json": "TEXT",
        "hidden": "INTEGER NOT NULL DEFAULT 0",
    }

    def migrate(self) -> None:
        """Bring a database already in use up to SCHEMA_VERSION.

        Schema 2 adds the two identity columns and one index each, then fills them
        for the rows stored before them. Schema 3 adds media_json and hidden; the
        rows already stored keep NULL / 0 there until a later run reads their page
        again and upsert_posts fills them in. Schema 4 adds a pending channel walk
        separately from its fully covered head. The columns are additive and every row
        keeps its `(handle, post_id)`, so a half-written upgrade cannot lose a post:
        the hourly cursor (`newest_post_id`) and the 30-day statistics still read
        the same rows, and a run that starts mid-upgrade finds the columns there.
        """
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(messages)")}
        added = False
        for name, decl in self.ADDED_COLUMNS.items():
            if name not in columns:
                try:
                    self.db.execute("ALTER TABLE messages ADD COLUMN %s %s" % (name, decl))
                    added = True
                except sqlite3.OperationalError:
                    pass                      # another process added it first
        state_columns = {row[1] for row in self.db.execute("PRAGMA table_info(channel_state)")}
        for name in ("pending_before_id", "pending_top_id"):
            if name not in state_columns:
                try:
                    self.db.execute("ALTER TABLE channel_state ADD COLUMN %s INTEGER" % name)
                except sqlite3.OperationalError:
                    if name not in {row[1] for row in self.db.execute("PRAGMA table_info(channel_state)")}:
                        raise
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_messages_canonical ON messages (canonical_key)")
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_messages_text_hash ON messages (text_hash)")
        row = self.db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        try:
            version = int(row[0]) if row else 1
        except (TypeError, ValueError):
            version = 1
        unfilled = self.db.execute(
            "SELECT 1 FROM messages WHERE canonical_key IS NULL LIMIT 1").fetchone()
        if added or version < SCHEMA_VERSION or unfilled:
            self.backfill_keys()
            self.db.execute(
                "INSERT INTO meta(key, value) VALUES ('schema_version', ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (str(SCHEMA_VERSION),))
        self.db.commit()

    def backfill_keys(self, batch: int = 500) -> int:
        """Fill canonical_key and text_hash for the rows stored before schema 2.

        In batches, each committed on its own: the hourly run takes this file's
        write lock between batches instead of waiting for one long transaction.
        A NULL canonical_key is the marker of a row not done yet; text_hash stays
        NULL for a body too short to identify a post, which is an answer, not a gap.
        """
        done = 0
        while True:
            rows = self.db.execute(
                "SELECT handle, post_id, forwarded, forward_handle, forward_post_id, text"
                " FROM messages WHERE canonical_key IS NULL LIMIT ?", (batch,)).fetchall()
            if not rows:
                return done
            updates = [
                (canonical_key(r["handle"], r["post_id"], bool(r["forwarded"]),
                               r["forward_handle"], r["forward_post_id"]),
                 text_hash(r["text"]), r["handle"], r["post_id"])
                for r in rows
            ]
            self.db.executemany(
                "UPDATE messages SET canonical_key = ?, text_hash = ? WHERE handle = ? AND post_id = ?",
                updates)
            self.db.commit()
            done += len(rows)

    # -- messages ---------------------------------------------------------

    def upsert_posts(self, posts: Iterable[Post], seen_at: int) -> Dict[str, int]:
        """Store posts; ``last_seen_at`` moves only when the content changed.

        ``last_seen_at`` is the "first stored or changed at" stamp a
        ``--since`` read keys on, so re-reading an unchanged post on the
        next hourly page must not move it — otherwise every ``--since``
        read re-returns the whole first page of every channel. A views
        count moving is not a content change and never moves it either
        (the stored count still follows the newest reading).
        """
        new = updated = 0
        seen_iso = epoch_to_iso(seen_at)
        for post in posts:
            row = self.db.execute(
                "SELECT text, links, edited, views, has_photo, has_video, has_audio,"
                " document_name, document_size, forwarded, forward_handle,"
                " forward_post_id, forward_title, media_json, hidden, last_seen_at"
                " FROM messages WHERE handle=? AND post_id=?",
                (post.handle, post.post_id),
            ).fetchone()
            links = json.dumps(post.links, ensure_ascii=False)
            media_json = json.dumps(post.media, ensure_ascii=False)
            key = post.canonical_key
            digest = text_hash(post.text)
            if row is None:
                self.db.execute(
                    """INSERT INTO messages (handle, post_id, published_at, published_epoch, text, links,
                        forwarded, forward_handle, forward_post_id, forward_title, has_photo, has_video,
                        has_audio, document_name, document_size, views, edited, first_seen_at, last_seen_at,
                        canonical_key, text_hash, media_json, hidden)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (post.handle, post.post_id, post.published_at, post.published_epoch, post.text, links,
                     int(post.forwarded), post.forward_handle, post.forward_post_id, post.forward_title,
                     int(post.has_photo), int(post.has_video), int(post.has_audio), post.document_name,
                     post.document_size, post.views, int(post.edited), seen_iso, seen_iso, key, digest,
                     media_json, int(post.hidden)),
                )
                new += 1
            else:
                # Media follow the newest reading of the page — that is how a row
                # stored before schema 3 (media_json NULL) gains its media, and how
                # an edited post's new photo replaces the old one. The one thing a
                # re-read must not do is erase media it failed to see: an empty
                # parse over a stored non-empty list keeps the stored list, and
                # hidden/has_photo/has_video stay with it, since they describe
                # that same media. An empty parse over NULL or '[]' is recorded
                # as '[]' — the post has now been read and has no media.
                keep_stored = not post.media and _stored_media(row["media_json"])
                if keep_stored:
                    media_json = row["media_json"]
                    hidden = row["hidden"]
                    has_photo = row["has_photo"]
                    has_video = row["has_video"]
                else:
                    hidden = int(post.hidden)
                    has_photo = int(post.has_photo)
                    has_video = int(post.has_video)
                try:
                    stored_media = json.loads(row["media_json"]) if row["media_json"] else None
                except ValueError:
                    stored_media = row["media_json"]     # unreadable counts as different
                changed = (
                    row["text"] != post.text or row["links"] != links
                    or bool(row["edited"]) != post.edited
                    or stored_media != json.loads(media_json)
                    or int(row["hidden"]) != int(hidden)
                    or int(row["has_photo"]) != int(has_photo)
                    or int(row["has_video"]) != int(has_video)
                    or int(row["has_audio"]) != int(post.has_audio)
                    or row["document_name"] != post.document_name
                    or row["document_size"] != post.document_size
                    or bool(row["forwarded"]) != post.forwarded
                    or row["forward_handle"] != post.forward_handle
                    or row["forward_post_id"] != post.forward_post_id
                    or row["forward_title"] != post.forward_title)
                # the keys follow an edited body: a post whose text moved is no
                # longer a copy of what the old text matched. last_seen_at
                # (the --since stamp) moves only on a content change.
                self.db.execute(
                    """UPDATE messages SET text=?, links=?, edited=?, views=?, last_seen_at=?,
                           canonical_key=?, text_hash=?, media_json=?, hidden=?,
                           has_photo=?, has_video=?, has_audio=?, document_name=?,
                           document_size=?, forwarded=?, forward_handle=?,
                           forward_post_id=?, forward_title=?
                       WHERE handle=? AND post_id=?""",
                    (post.text, links, int(post.edited), post.views,
                     seen_iso if changed else row["last_seen_at"], key, digest,
                     media_json, hidden, has_photo, has_video, int(post.has_audio),
                     post.document_name, post.document_size, int(post.forwarded),
                     post.forward_handle, post.forward_post_id, post.forward_title,
                     post.handle, post.post_id),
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
                    "last_error": None, "pending_before_id": None, "pending_top_id": None}
        return dict(row)

    def all_states(self) -> Dict[str, Dict[str, Any]]:
        return {row["handle"]: dict(row) for row in self.db.execute("SELECT * FROM channel_state")}

    def save_state(self, state: Dict[str, Any]) -> None:
        self.db.execute(
            """INSERT INTO channel_state (handle, title, newest_post_id, covered_since, consecutive_failures,
                    last_success_at, last_attempt_at, last_error, pending_before_id, pending_top_id)
               VALUES (:handle, :title, :newest_post_id, :covered_since, :consecutive_failures,
                    :last_success_at, :last_attempt_at, :last_error, :pending_before_id, :pending_top_id)
               ON CONFLICT(handle) DO UPDATE SET title=excluded.title, newest_post_id=excluded.newest_post_id,
                    covered_since=excluded.covered_since, consecutive_failures=excluded.consecutive_failures,
                    last_success_at=excluded.last_success_at, last_attempt_at=excluded.last_attempt_at,
                    last_error=excluded.last_error, pending_before_id=excluded.pending_before_id,
                    pending_top_id=excluded.pending_top_id""",
            {"pending_before_id": None, "pending_top_id": None, **state},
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
              limit: int = 500, updated_since: Optional[str] = None,
              dedup: bool = False) -> List[Dict[str, Any]]:
        """Posts published since `since_epoch` — plus, when `updated_since` (an ISO stamp) is
        given, posts first stored or content-changed since then (`last_seen_at`
        only moves on a change), so a `--since` read also sees corrections
        to older posts without re-returning unchanged ones.

        `dedup` answers one post per original: every forward of the same 글, and every
        copy whose body is the same, collapse to a single row (see dedupe_rows). The
        rows themselves stay in the file — this only changes what a reader is shown.
        """
        args: List[Any] = [since_epoch]
        if updated_since:
            sql = "SELECT * FROM messages WHERE (published_epoch >= ? OR last_seen_at >= ?)"
            args.append(updated_since)
        else:
            sql = "SELECT * FROM messages WHERE published_epoch >= ?"
        if handles:
            sql += " AND handle IN (%s)" % ",".join("?" * len(handles))
            args.extend(handles)
        if keyword:
            sql += " AND (text LIKE ? OR document_name LIKE ?)"
            args.extend([f"%{keyword}%", f"%{keyword}%"])
        sql += " ORDER BY published_epoch DESC, handle, post_id DESC LIMIT ?"
        # a group of forwards can be a third of the rows read, so fetch more than
        # asked for and cut after collapsing; without dedup this is exactly `limit`
        args.append(min(max(limit * 2, limit + 100), 20000) if dedup else limit)
        rows = []
        for row in self.db.execute(sql, args):
            item = dict(row)
            item["links"] = json.loads(item["links"])
            # media_json stays as stored (NULL = stored before schema 3, media
            # not read yet); media is the same list decoded, [] when there is none.
            item["media"] = json.loads(item["media_json"]) if item.get("media_json") else []
            item["url"] = f"https://t.me/{item['handle']}/{item['post_id']}"
            rows.append(item)
        if dedup:
            rows = dedupe_rows(rows)[:limit]
        return rows

    def counts(self) -> Dict[str, Any]:
        total = self.db.execute("SELECT COUNT(*), MIN(published_epoch), MAX(published_epoch) FROM messages").fetchone()
        per = {r[0]: r[1] for r in self.db.execute("SELECT handle, COUNT(*) FROM messages GROUP BY handle")}
        return {"messages": total[0], "oldest_epoch": total[1], "newest_epoch": total[2], "per_channel": per}


# ---------------------------------------------------------------------------
# One post out of many rows: the representative a reader sees
# ---------------------------------------------------------------------------

def owns_row(row: Dict[str, Any]) -> bool:
    """Whether the row is the original its canonical key names — not a forward of it."""
    if row.get("forwarded"):
        return False
    return (row.get("canonical_key") or f"{row['handle']}/{row['post_id']}") == f"{row['handle']}/{row['post_id']}"


def _row_rank(row: Dict[str, Any]):
    """Which row of a group speaks for it: the original, else the first published."""
    return (0 if owns_row(row) else 1, int(row.get("published_epoch") or 0), int(row["post_id"]))


def dedupe_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One row per post, in the order the rows arrived.

    Two rows are the same 글 when they share a `canonical_key` (a forward and its
    original, forwards of one original across channels) or a `text_hash` (a forward
    with no origin link — a private channel, a person, a bot — and a copy typed into
    another channel; the same words twice in one channel stay two rows, because
    that is the channel's own voice and not a copy of somebody else's post). Of each
    group the reader gets one row:

    * the original (`forwarded = 0`, and its key is its own address), or
    * when the original is not stored, the forward published first (`published_epoch`
      lowest, then the lowest `post_id`).

    Nothing is deleted: the archive keeps every row for the incremental cursor, the
    30-day statistics and edit detection, and a group changes only what a read shows.
    """
    items = list(enumerate(rows or []))
    if not items:
        return []
    parent = list(range(len(items)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    by_key: Dict[str, int] = {}
    by_hash: Dict[str, List[int]] = {}
    for index, (_order, row) in enumerate(items):
        key = row.get("canonical_key") or f"{row['handle']}/{row['post_id']}"
        if key in by_key:
            union(index, by_key[key])
        else:
            by_key[key] = index
        digest = row.get("text_hash")
        if digest:
            by_hash.setdefault(digest, []).append(index)
    for members in by_hash.values():
        # Same words are the same post only when they came from somewhere else: a
        # forward with no origin link, or a copy in another channel. One channel
        # posting the same words twice is that channel's own voice (a re-send, a
        # repeated footer), and hiding one of them would hide its post.
        handles = {items[i][1]["handle"] for i in members}
        forwarded = any(items[i][1].get("forwarded") for i in members)
        if len(members) > 1 and (forwarded or len(handles) > 1):
            for other in members[1:]:
                union(members[0], other)
    groups: Dict[int, List[int]] = {}
    for index in range(len(items)):
        groups.setdefault(find(index), []).append(index)
    out = []
    for members in groups.values():
        best = min((items[i] for i in members), key=lambda pair: _row_rank(pair[1]))
        out.append(best)
    out.sort(key=lambda pair: pair[0])
    return [row for _order, row in out]


# ---------------------------------------------------------------------------
# Channel list (JSON, edited by the CLI; safe to hand-edit)
# ---------------------------------------------------------------------------

DEFAULT_SETTINGS = {
    # General-channel cap. Kept channels (seeds/kept.txt, or a local pin)
    # are exempt: total active = general cap + however many kept channels
    # are eligible, never a fixed total.
    "max_active": 50,
    "retention_days": 30,
    "korean_only": True,
    "min_hangul_ratio": 0.3,
    # Ranking shape (tgcollect/ranking.py): Heatseeker-style 14-day rules and
    # greedy unique-content selection up to max_active general channels;
    # earliest selected existing general channels fill primary_limit, the
    # rest are provisional. Kept channels are primary on top of that.
    "primary_limit": 45,
    "provisional_limit": 5,
}

CHANNEL_FLAGS = ("primary", "provisional", "muted")

# Settings shape before the general cap went 30 -> 50. A channels.json still
# carrying exactly this triple was never hand-tuned, so it upgrades in place;
# any other values are the owner's and stay untouched.
_LEGACY_CAP_SETTINGS = {"max_active": 30, "primary_limit": 25, "provisional_limit": 5}


def _seed_handles(filename: str) -> set:
    """Handles from a repo ``seeds/<filename>`` list (may be absent).

    One handle per line; ``#`` starts a comment. These lists are how an
    owner decision — keep, block, mute — holds on every agent and VM
    instead of only in one machine's local ``channels.json``.
    """
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "seeds", filename)
    handles = set()
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                handle = canonical_handle(line.split("#", 1)[0].strip())
                if handle:
                    handles.add(handle)
    except OSError:
        pass
    return handles


def kept_handles() -> set:
    """Repo-level kept channels from ``seeds/kept.txt``.

    Kept channels are pinned on every install and exempt from the general
    cap, so autonomous ranking behaves the same across agents and VMs
    without depending on local ``channels.json`` state.
    """
    return _seed_handles("kept.txt")


def blocked_handles() -> set:
    """Repo-level blocked channels from ``seeds/blocked.txt``.

    The mirror of ``kept_handles``: never collected, never a ranking or
    review candidate, and ``channels add`` refuses them on every
    install. A local ``unblock`` / ``add --force`` does not override
    the list; unblocking means removing the line and committing.
    """
    return _seed_handles("blocked.txt")


def muted_handles() -> set:
    """Repo-level owner-muted channels from ``seeds/muted.txt``.

    Mute, not block: an entry already in ``channels.json`` stays listed
    but is forced muted/disabled, and the handle is never rediscovered
    as a candidate or re-added on another install.
    """
    return _seed_handles("muted.txt")


class ChannelList:
    def __init__(self, path: str):
        self.path = path
        self.data: Dict[str, Any] = {"version": 1, "settings": dict(DEFAULT_SETTINGS),
                                     "channels": [], "blocked": [], "removed": [],
                                     "exclusions": []}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                loaded = json.load(fh)
            self.data.update({k: v for k, v in loaded.items()
                              if k in ("version", "channels", "blocked", "removed", "exclusions")})
            self.data["settings"] = {**DEFAULT_SETTINGS, **loaded.get("settings", {})}
            if all(self.data["settings"].get(k) == v
                   for k, v in _LEGACY_CAP_SETTINGS.items()):
                self.data["settings"].update(
                    {k: DEFAULT_SETTINGS[k] for k in _LEGACY_CAP_SETTINGS})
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

    @property
    def exclusions(self) -> List[Dict[str, Any]]:
        return self.data.setdefault("exclusions", [])

    # -- repo-level block/mute (seeds/blocked.txt, seeds/muted.txt) -------

    def local_blocked_handles(self) -> set:
        return {b["handle"] for b in self.blocked
                if isinstance(b, dict) and b.get("handle")}

    def is_repo_blocked(self, handle: str) -> bool:
        return (canonical_handle(handle) or handle) in blocked_handles()

    def is_repo_muted(self, handle: str) -> bool:
        return (canonical_handle(handle) or handle) in muted_handles()

    def is_blocked(self, handle: str) -> bool:
        """Blocked locally or by the repo list (either one bars the channel)."""
        handle = canonical_handle(handle) or handle
        return handle in self.local_blocked_handles() or handle in blocked_handles()

    def barred_handles(self) -> set:
        """Handles that must never be collected or become candidates:
        local blocks, repo blocks, and repo mutes together."""
        return self.local_blocked_handles() | blocked_handles() | muted_handles()

    def active(self) -> List[Dict[str, Any]]:
        # A blocked/muted handle that is also in channels (stale local
        # state, a seed file added before the block) is never collected,
        # even if its entry still says enabled.
        barred = self.barred_handles()
        return [c for c in self.channels
                if c.get("enabled", True) and c["handle"] not in barred]

    def is_kept(self, entry: Dict[str, Any]) -> bool:
        # A block/mute wins over kept: a barred channel is not protected
        # as kept (and is not collected or ranked at all).
        if entry["handle"] in self.barred_handles():
            return False
        return bool(entry.get("pinned")) or entry["handle"] in kept_handles()

    def general_active(self) -> List[Dict[str, Any]]:
        """Enabled channels that count against the general cap."""
        return [c for c in self.active() if not self.is_kept(c)]

    def kept_active(self) -> List[Dict[str, Any]]:
        return [c for c in self.active() if self.is_kept(c)]

    def get(self, handle: str) -> Optional[Dict[str, Any]]:
        handle = canonical_handle(handle) or handle
        return next((c for c in self.channels if c["handle"] == handle), None)

    def block_entry(self, handle: str) -> Optional[Dict[str, Any]]:
        return next((b for b in self.blocked if b["handle"] == handle), None)

    def _normalize_handle_records(self, key: str, keep_last: bool = False) -> None:
        """Canonicalise a ``blocked``/``removed`` list in place.

        Hand-edited entries (``"@Foo"``, ``"t.me/foo"``, a bare string)
        become ``{"handle": "foo", ...}`` and duplicates collapse, so a
        block recorded in any spelling actually bars the channel. For
        ``removed`` the last record wins — its ``at`` drives the
        re-discovery cooldown, and an older duplicate must not shorten
        it; for ``blocked`` the first record (the original reason) wins.
        """
        records: Dict[str, Dict[str, Any]] = {}
        order: List[str] = []
        for item in self.data.get(key, []) or []:
            if isinstance(item, str):
                item = {"handle": item}
            if not isinstance(item, dict):
                raise ValueError(f"invalid {key} entry in {self.path}: {item!r}")
            handle = canonical_handle(str(item.get("handle", "")))
            if handle is None:
                raise ValueError(f"invalid {key} handle in {self.path}: {item.get('handle')!r}")
            item = {**item, "handle": handle}
            at = item.get("at")
            if at:
                try:
                    item["at"] = epoch_to_iso(iso_to_epoch(str(at)))
                except (TypeError, ValueError):
                    pass                # leave it; readers ignore a bad stamp
            if handle not in records:
                order.append(handle)
                records[handle] = item
            elif keep_last:
                records[handle] = item
        self.data[key] = [records[h] for h in order]

    def validate(self) -> None:
        self._normalize_handle_records("blocked")
        self._normalize_handle_records("removed", keep_last=True)
        barred = self.barred_handles()
        repo_muted = muted_handles()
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
            # Entries written before flags existed are the curated set: primary.
            entry.setdefault("flag", "primary")
            if entry["flag"] not in CHANNEL_FLAGS:
                raise ValueError(f"invalid channel flag in {self.path}: {handle} {entry['flag']!r}")
            if handle in repo_muted:
                # Owner-muted in the repo: muted on every install, whatever
                # this machine's file says.
                entry["flag"] = "muted"
            if entry["flag"] == "muted" or handle in barred:
                # Neutralise a blocked/muted entry that is still listed:
                # it stays visible in the file but is never collected
                # or ranked (active() also excludes it outright).
                entry["enabled"] = False
        exclusions = []
        seen_exclusions = set()
        for item in self.data.get("exclusions", []):
            if not isinstance(item, dict):
                raise ValueError(f"invalid exclusion in {self.path}: {item!r}")
            handle = canonical_handle(str(item.get("handle", "")))
            if handle is None:
                raise ValueError(f"invalid exclusion handle in {self.path}: {item.get('handle')!r}")
            if handle in seen_exclusions:
                continue
            seen_exclusions.add(handle)
            item["handle"] = handle
            # barred_until may be hand-written with an offset
            # (+09:00); normalise to UTC Z so every reader agrees, and
            # refuse a stamp nobody can parse instead of silently
            # letting the channel back in early.
            try:
                item["barred_until"] = epoch_to_iso(iso_to_epoch(str(item["barred_until"])))
            except (KeyError, TypeError, ValueError):
                raise ValueError(
                    f"invalid exclusion barred_until in {self.path}: "
                    f"{handle} {item.get('barred_until')!r}") from None
            if item.get("dropped_at"):
                try:
                    item["dropped_at"] = epoch_to_iso(iso_to_epoch(str(item["dropped_at"])))
                except (TypeError, ValueError):
                    pass
            exclusions.append(item)
        self.data["exclusions"] = exclusions
        for key in ("max_active", "retention_days"):
            if not isinstance(self.settings[key], int) or self.settings[key] < 1:
                raise ValueError(f"settings.{key} must be a positive integer")
        for key in ("primary_limit", "provisional_limit"):
            if not isinstance(self.settings[key], int) or self.settings[key] < 0:
                raise ValueError(f"settings.{key} must be a non-negative integer")

    def save(self) -> None:
        self.validate()
        general = len(self.general_active())
        if general > self.settings["max_active"]:
            raise ValueError(
                f"general active channels {general} exceed cap "
                f"{self.settings['max_active']} (kept channels are exempt)")
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".channels.", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, self.path)
