"""Hourly collection: walk each channel's public preview from newest to older posts.

A channel is *read* (network only: pages fetched and parsed, nothing written) and
then *applied* (one write from the run's own thread). Splitting the two is what
lets a run read its channels at the same time: `run_collection` gives every channel
to a worker, the workers only touch HTTP, and the run thread writes each channel's
result to the one SQLite file as it comes in. One writer, many readers, no lock
waits — a day of 30 channels then finishes in tens of seconds instead of the
minutes a strictly sequential walk took (and no longer runs into the hourly job's
timeout).
"""

from __future__ import annotations

import fcntl
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from .fetch import FetchError, preview_url
from .parser import Page, ParseError, Post, epoch_to_iso, parse_page
from .store import ChannelList, Store

MAX_PAGES_PER_CHANNEL = 60      # about 1,200 posts; more than 30 days for nearly any channel
FAILURE_ALERT_AFTER = 3         # consecutive failed runs before status reports the channel
PAGE_GAP_SECONDS = 0.5          # between two pages of the same channel (per-channel politeness)
WORKERS = 6                     # channels read at once; the fetcher paces the whole host
HANGUL_RE = re.compile(r"[가-힣ᄀ-ᇿ㄰-㆏]")
LETTER_RE = re.compile(r"[^\W\d_]", re.UNICODE)
URL_RE = re.compile(r"https?://\S+|www\.\S+|t\.me/\S+")


def hangul_ratio(texts: List[str]) -> Optional[float]:
    """Share of letters that are Hangul, ignoring URLs. None when there are no letters."""
    letters = hangul = 0
    for text in texts:
        cleaned = URL_RE.sub(" ", text or "")
        letters += len(LETTER_RE.findall(cleaned))
        hangul += len(HANGUL_RE.findall(cleaned))
    if letters == 0:
        return None
    return hangul / letters


class PageError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def fetch_page(fetcher, handle: str, before: Optional[int] = None) -> Page:
    """Fetch and verify one preview page. Raises PageError with a stable code."""
    try:
        response = fetcher.get(preview_url(handle, before))
    except FetchError as exc:
        raise PageError(exc.code, str(exc))
    try:
        page = parse_page(response.body, handle)
    except ParseError as exc:
        raise PageError(exc.code, str(exc))
    if page.header_handle is not None and page.header_handle != handle:
        raise PageError("preview_identity", f"header shows {page.header_handle}")
    if not page.posts:
        # An empty page is only trusted when it is clearly this channel's history page
        # with nothing older to load. Anything else probably means Telegram changed its layout.
        if not (page.has_history and page.header_handle == handle and not page.has_more):
            raise PageError("preview_empty_unverified", handle)
    return page


@dataclass
class ChannelResult:
    handle: str
    status: str = "ok"            # ok | partial | failed | skipped
    error: Optional[str] = None
    pages: int = 0
    new: int = 0
    updated: int = 0
    warnings: List[str] = field(default_factory=list)


@dataclass
class ChannelRead:
    """What one channel's pages held — no database involved, so a thread can do it."""

    handle: str
    status: str = "ok"            # ok | failed | skipped (run_deadline, not_korean)
    error: Optional[str] = None
    pages: int = 0
    posts: List[Post] = field(default_factory=list)
    top_id: Optional[int] = None
    next_before: Optional[int] = None
    oldest_epoch: Optional[int] = None
    done_reason: Optional[str] = None   # cutoff | known | exhausted | None (=page limit)
    title: Optional[str] = None
    warnings: List[str] = field(default_factory=list)


def read_channel(fetcher, handle: str, cutoff: int, known_newest: Optional[int],
                 max_pages: int = MAX_PAGES_PER_CHANNEL, page_gap: float = 0.0,
                 sleep: Callable[[float], None] = time.sleep,
                 korean_only: bool = False, min_hangul_ratio: float = 0.3,
                 deadline: Optional[float] = None,
                 clock: Callable[[], float] = time.time,
                 before_id: Optional[int] = None) -> ChannelRead:
    """Walk a channel's preview newest → older and keep what is inside the window.

    It stops at whichever comes first:

    * ``cutoff``    — a page reached back past the retention window;
    * ``known``     — a page reached the newest post the last run already stored, so
                      every newer post has now been seen (this is the hourly case: one
                      page, not sixty);
    * ``exhausted`` — the channel has nothing older;
    * the page limit, which is reported as a partial read with the window still open.

    ``deadline`` (epoch seconds, on ``clock``) is checked before every
    page, not just when the channel starts: a 60-page backfill must not
    run past the run's deadline because it began in time. Running out
    mid-channel discards the pages already read (applying them would
    advance the cursor past the unread gap) and reports ``skipped`` /
    ``run_deadline``; the next run retries the channel whole. One
    page's own fetch time is bounded by the fetcher's total cap.
    """
    read = ChannelRead(handle=handle)
    before = before_id
    previous_oldest = before_id
    seen: Dict[int, Post] = {}
    try:
        while read.pages < max_pages:
            if read.pages and page_gap > 0:
                sleep(page_gap)
            if deadline is not None and clock() >= deadline:
                read.status = "skipped"
                read.error = "run_deadline"
                read.posts = []
                return read
            page = fetch_page(fetcher, handle, before)
            read.pages += 1
            read.warnings.extend(page.warnings)
            if page.channel_title:
                read.title = page.channel_title
            if not page.posts:
                read.done_reason = "exhausted"
                break
            # Korean-only gate: check the newest page before keeping anything.
            # A channel that drifted to mostly non-Korean is skipped for this
            # run (per-run skip, retried next hour); it is not removed here.
            if read.pages == 1 and korean_only and before_id is None:
                ratio = hangul_ratio([p.text for p in page.posts])
                if ratio is None or ratio < min_hangul_ratio:
                    shown = "-" if ratio is None else f"{ratio:.0%}"
                    read.status = "skipped"
                    read.error = "not_korean"
                    read.warnings.append(f"not_korean (hangul {shown})")
                    read.posts = []
                    return read
            ids = [p.post_id for p in page.posts]
            oldest_id = min(ids)
            if previous_oldest is not None and oldest_id >= previous_oldest:
                raise PageError("preview_cursor_stalled", f"before={before} returned {oldest_id}")
            previous_oldest = oldest_id
            read.top_id = max(read.top_id or 0, max(ids))
            for post in page.posts:
                if post.published_epoch >= cutoff and post.post_id not in seen:
                    seen[post.post_id] = post
            recent = [p for p in page.posts if p.published_epoch >= cutoff]
            if recent:
                page_oldest = min(p.published_epoch for p in recent)
                read.oldest_epoch = page_oldest if read.oldest_epoch is None \
                    else min(read.oldest_epoch, page_oldest)
            if min(p.published_epoch for p in page.posts) < cutoff:
                read.done_reason = "cutoff"
                break
            if known_newest is not None and oldest_id <= known_newest:
                # Everything newer than the last stored post was on the pages just read.
                read.done_reason = "known"
                break
            if not page.has_more:
                read.done_reason = "exhausted"
                break
            before = oldest_id
            read.next_before = oldest_id
    except PageError as exc:
        read.status = "failed"
        read.error = exc.code
        read.posts = []
        return read
    read.posts = [seen[i] for i in sorted(seen, reverse=True)]
    return read


def apply_read(store: Store, state: Dict, read: ChannelRead, now: int,
               retention_days: int) -> ChannelResult:
    """Write one channel's read: the posts, then the channel's state. The run's own thread only."""
    result = ChannelResult(handle=read.handle, pages=read.pages,
                           warnings=list(read.warnings))
    cutoff = now - retention_days * 86400
    known_newest = state.get("newest_post_id")
    covered_since = state.get("covered_since")
    if read.title:
        state["title"] = read.title
    if read.status == "failed":
        result.status = "failed"
        result.error = read.error
        state["consecutive_failures"] = int(state.get("consecutive_failures") or 0) + 1
        state["last_error"] = f"{read.error} ({read.pages} pages read)"
        store.save_state(state)
        return result

    if read.posts:
        counts = store.upsert_posts(read.posts, now)
        result.new = counts["new"]
        result.updated = counts["updated"]

    pending_before = state.get("pending_before_id")
    head = max(state.get("pending_top_id") or 0, read.top_id or 0) or None
    if read.done_reason is None:
        # The fetched rows are useful, but the verified head must not move until
        # this walk bridges the gap. Resume below the last page next run.
        result.status = "partial"
        result.warnings.append("page_limit")
        state["pending_before_id"] = read.next_before
        state["pending_top_id"] = head
        # An old page_limit had already advanced its head past the gap. Keep
        # ignoring it across subsequent pages in a repair started by _walk_head.
        if state.get("last_error") == "page_limit" and pending_before is None:
            state["newest_post_id"] = None
        state["last_error"] = "page_limit"
        state["consecutive_failures"] = 0
        store.save_state(state)
        return result
    if read.done_reason == "cutoff":
        # Everything from the cutoff to now is stored.
        state["covered_since"] = cutoff
        state["last_error"] = None
    elif read.done_reason == "known":
        # The window's edge was already covered by an earlier run; keep that edge.
        state["covered_since"] = _earliest(covered_since, read.oldest_epoch)
        state["last_error"] = None
    else:  # exhausted — the channel has nothing older than what it holds
        state["covered_since"] = cutoff
        state["last_error"] = None
    if head is not None:
        state["newest_post_id"] = max(head, known_newest or 0)
    state["pending_before_id"] = None
    state["pending_top_id"] = None
    state["consecutive_failures"] = 0
    state["last_success_at"] = epoch_to_iso(now)
    store.save_state(state)
    return result


def _earliest(*values: Optional[int]) -> Optional[int]:
    present = [v for v in values if v is not None]
    return min(present) if present else None


def _walk_head(state: Dict) -> Optional[int]:
    # A visible page_limit written by schema 3 did not keep its resume location;
    # replay that walk from the head without trusting the old high-water mark.
    if state.get("last_error") == "page_limit" and not state.get("pending_before_id"):
        return None
    return state.get("newest_post_id")


def _skipped_result(store: Store, state: Dict, read: ChannelRead) -> ChannelResult:
    """A skipped read (deadline, Korean-only gate): nothing stored, failure count untouched."""
    result = ChannelResult(handle=read.handle, status="skipped", error=read.error,
                           pages=read.pages, warnings=list(read.warnings))
    if read.error in ("not_korean", "run_deadline"):
        state["last_error"] = read.warnings[0] if read.warnings else read.error
        store.save_state(state)
    return result


def collect_channel(store: Store, fetcher, handle: str, retention_days: int, now: int,
                    max_pages: int = MAX_PAGES_PER_CHANNEL,
                    korean_only: bool = False, min_hangul_ratio: float = 0.3,
                    deadline: Optional[float] = None,
                    clock: Callable[[], float] = time.time) -> ChannelResult:
    """Read one channel and write it at once (the `--channel` path and the tests)."""
    state = store.state(handle)
    state["last_attempt_at"] = epoch_to_iso(now)
    cutoff = now - retention_days * 86400
    read = read_channel(fetcher, handle, cutoff, _walk_head(state),
                        max_pages=max_pages, korean_only=korean_only,
                        min_hangul_ratio=min_hangul_ratio,
                        deadline=deadline, clock=clock, before_id=state.get("pending_before_id"))
    if read.status == "skipped":
        return _skipped_result(store, state, read)
    return apply_read(store, state, read, now, retention_days)


class LockBusy(Exception):
    pass


class RunLock:
    """Non-blocking file lock so two scheduled runs never overlap."""

    def __init__(self, path: str):
        self.path = path
        self.fh = None

    def __enter__(self):
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        self.fh = open(self.path, "a+")
        try:
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.close()
            raise LockBusy(self.path)
        self.fh.seek(0)
        self.fh.truncate()
        self.fh.write(f"{os.getpid()} {epoch_to_iso(time.time())}\n")
        self.fh.flush()
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        self.fh.close()


def _apply_safely(store: Store, state: Dict, read: ChannelRead, now: int,
                  retention_days: int) -> ChannelResult:
    """Apply one channel, isolating any failure to that channel.

    An exception while writing one channel (a SQLite error, a post the
    store chokes on) must not sink the run: the other channels still
    apply, the run record still finishes, and this channel is reported
    failed with its failure count bumped when the state write itself
    still works.
    """
    try:
        if read.status == "skipped":
            return _skipped_result(store, state, read)
        return apply_read(store, state, read, now, retention_days)
    except Exception as exc:                          # one channel, not the run
        result = ChannelResult(handle=read.handle, status="failed",
                               error=f"internal: {type(exc).__name__}",
                               pages=read.pages, warnings=list(read.warnings))
        try:
            store.db.rollback()
            state["consecutive_failures"] = int(state.get("consecutive_failures") or 0) + 1
            state["last_error"] = result.error
            store.save_state(state)
        except Exception:
            pass                                      # the store itself is broken
        return result


def run_collection(store: Store, channels: ChannelList, fetcher, now: Optional[int] = None,
                   deadline_seconds: int = 50 * 60, prune: bool = True,
                   clock: Callable[[], float] = time.time,
                   only: Optional[List[str]] = None, workers: int = 1,
                   page_gap: float = PAGE_GAP_SECONDS) -> Dict:
    """Every active channel, read at the same time, written as each one comes back.

    ``workers`` channels are read at once (the CLI passes WORKERS); the writing side
    is this thread alone, so the SQLite file sees one writer and no lock waits. With
    ``workers=1`` the walk is the old sequential one.
    """
    started = int(now if now is not None else clock())
    run_id = store.start_run(started)
    retention = channels.settings["retention_days"]
    korean_only = channels.settings.get("korean_only", True)
    min_ratio = channels.settings.get("min_hangul_ratio", 0.3)
    targets = [c["handle"] for c in channels.active()]
    if only:
        targets = [h for h in targets if h in only]
    cutoff = started - retention * 86400
    results: List[ChannelResult] = []
    states = {handle: store.state(handle) for handle in targets}
    for state in states.values():
        state["last_attempt_at"] = epoch_to_iso(started)

    def read(handle: str) -> ChannelRead:
        if clock() - started > deadline_seconds:
            return ChannelRead(handle=handle, status="skipped", error="run_deadline")
        return read_channel(fetcher, handle, cutoff, _walk_head(states[handle]),
                            page_gap=page_gap, korean_only=korean_only,
                            min_hangul_ratio=min_ratio,
                            deadline=started + deadline_seconds, clock=clock,
                            before_id=states[handle].get("pending_before_id"))

    if workers > 1 and len(targets) > 1:
        by_handle: Dict[str, ChannelResult] = {}
        with ThreadPoolExecutor(max_workers=min(workers, len(targets))) as pool:
            pending = {pool.submit(read, handle): handle for handle in targets}
            for future in as_completed(pending):
                handle = pending[future]
                try:
                    read_result = future.result()
                except Exception as exc:                      # a worker never sinks the run
                    read_result = ChannelRead(handle=handle, status="failed",
                                              error=f"internal: {type(exc).__name__}")
                by_handle[handle] = _apply_safely(store, states[handle], read_result,
                                                  started, retention)
        results = [by_handle[handle] for handle in targets]
    else:
        for handle in targets:
            try:
                read_result = read(handle)
            except Exception as exc:                  # same isolation as the pool
                read_result = ChannelRead(handle=handle, status="failed",
                                          error=f"internal: {type(exc).__name__}")
            results.append(_apply_safely(store, states[handle], read_result,
                                         started, retention))
    pruned = store.prune(retention, started) if prune else 0
    failed = [r for r in results if r.status in ("failed", "skipped")]
    partial = sum(r.status == "partial" for r in results)
    summary = {
        "channels": len(results),
        "failed": len(failed),
        "partial": partial,
        "new": sum(r.new for r in results),
        "updated": sum(r.updated for r in results),
        "pages": sum(r.pages for r in results),
        "pruned": pruned,
        "detail": {r.handle: {"status": r.status, "error": r.error, "new": r.new, "pages": r.pages,
                              "warnings": r.warnings} for r in results},
    }
    status = ("failed" if failed and len(failed) == len(results)
              else "partial" if failed or partial else "ok")
    store.finish_run(run_id, int(clock()), status, summary)
    summary["status"] = status
    summary["run_id"] = run_id
    return summary
