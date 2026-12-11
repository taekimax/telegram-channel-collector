"""Hourly collection: walk each channel's public preview from newest to older posts."""

from __future__ import annotations

import fcntl
import os
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from .fetch import FetchError, preview_url
from .parser import Page, ParseError, Post, epoch_to_iso, parse_page
from .store import ChannelList, Store

MAX_PAGES_PER_CHANNEL = 60      # about 1,200 posts; more than 30 days for nearly any channel
FAILURE_ALERT_AFTER = 3         # consecutive failed runs before status reports the channel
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


def collect_channel(store: Store, fetcher, handle: str, retention_days: int, now: int,
                    max_pages: int = MAX_PAGES_PER_CHANNEL) -> ChannelResult:
    result = ChannelResult(handle=handle)
    state = store.state(handle)
    state["last_attempt_at"] = epoch_to_iso(now)
    cutoff = now - retention_days * 86400
    known_newest = state.get("newest_post_id")
    covered_since = state.get("covered_since")
    incremental = known_newest is not None and covered_since is not None and covered_since <= cutoff

    before: Optional[int] = None
    previous_oldest: Optional[int] = None
    top_id: Optional[int] = None
    oldest_epoch: Optional[int] = None
    done_reason: Optional[str] = None
    try:
        while result.pages < max_pages:
            page = fetch_page(fetcher, handle, before)
            result.pages += 1
            if page.channel_title:
                state["title"] = page.channel_title
            if not page.posts:
                done_reason = "exhausted"
                break
            ids = [p.post_id for p in page.posts]
            oldest_id = min(ids)
            if previous_oldest is not None and oldest_id >= previous_oldest:
                raise PageError("preview_cursor_stalled", f"before={before} returned {oldest_id}")
            previous_oldest = oldest_id
            top_id = max(top_id or 0, max(ids))
            keep: List[Post] = [p for p in page.posts if p.published_epoch >= cutoff]
            if keep:
                counts = store.upsert_posts(keep, now)
                result.new += counts["new"]
                result.updated += counts["updated"]
                page_oldest = min(p.published_epoch for p in keep)
                oldest_epoch = page_oldest if oldest_epoch is None else min(oldest_epoch, page_oldest)
            if min(p.published_epoch for p in page.posts) < cutoff:
                done_reason = "cutoff"
                break
            if incremental and oldest_id <= known_newest:
                done_reason = "known"
                break
            if not page.has_more:
                done_reason = "exhausted"
                break
            before = oldest_id
    except PageError as exc:
        result.status = "failed"
        result.error = exc.code
        state["consecutive_failures"] = int(state.get("consecutive_failures") or 0) + 1
        state["last_error"] = f"{exc.code} ({result.pages} pages read)"
        store.save_state(state)
        return result

    if done_reason is None:
        # Page limit reached before the window was covered: keep what we read, note the gap.
        result.status = "partial"
        result.warnings.append("page_limit")
        state["covered_since"] = oldest_epoch
        state["last_error"] = "page_limit"
    else:
        # Everything from the cutoff to now is stored (or the channel has nothing older).
        state["covered_since"] = cutoff
        state["last_error"] = None
    if top_id is not None:
        state["newest_post_id"] = max(top_id, known_newest or 0)
    state["consecutive_failures"] = 0
    state["last_success_at"] = epoch_to_iso(now)
    store.save_state(state)
    return result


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


def run_collection(store: Store, channels: ChannelList, fetcher, now: Optional[int] = None,
                   deadline_seconds: int = 50 * 60, prune: bool = True,
                   clock: Callable[[], float] = time.time,
                   only: Optional[List[str]] = None) -> Dict:
    started = int(now if now is not None else clock())
    run_id = store.start_run(started)
    retention = channels.settings["retention_days"]
    targets = [c["handle"] for c in channels.active()]
    if only:
        targets = [h for h in targets if h in only]
    results: List[ChannelResult] = []
    for handle in targets:
        if clock() - started > deadline_seconds:
            results.append(ChannelResult(handle=handle, status="skipped", error="run_deadline"))
            continue
        results.append(collect_channel(store, fetcher, handle, retention, started))
    pruned = store.prune(retention, started) if prune else 0
    failed = [r for r in results if r.status in ("failed", "skipped")]
    summary = {
        "channels": len(results),
        "failed": len(failed),
        "new": sum(r.new for r in results),
        "updated": sum(r.updated for r in results),
        "pages": sum(r.pages for r in results),
        "pruned": pruned,
        "detail": {r.handle: {"status": r.status, "error": r.error, "new": r.new, "pages": r.pages,
                              "warnings": r.warnings} for r in results},
    }
    status = "ok" if not failed else ("failed" if len(failed) == len(results) else "partial")
    store.finish_run(run_id, int(clock()), status, summary)
    summary["status"] = status
    summary["run_id"] = run_id
    return summary
