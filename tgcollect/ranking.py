"""Heatseeker-style autonomous channel ranking and selection.

The collector keeps at most ``settings.max_active`` *general* active
channels (50 in production). Kept channels sit on top of that cap, so the
total active count moves with however many kept channels are eligible; it
is never a fixed total.  Every decision is based on the last 14 *completed* KST days:

* Rule failures are dropped: more than 700 posts in the window, fewer than
  7 posts, more than 70% of posts under 30 visible characters, or at least
  six days with 18+ posts while fewer than 30% of posts reach 90 visible
  characters.  Content-shape rules require complete window coverage; an
  observed volume over 700 is conclusive even when coverage is incomplete.
* Pinned ("kept") channels are exempt from the rules and from cap eviction.
  Kept handles ship with the repo in ``seeds/kept.txt`` so every install
  ranks the same way; a local pin in ``channels.json`` adds to that list.
  The only way ranking removes a kept channel is inactivity (owner rule
  2026-12-13): every conditional kept channel is removed below 50
  messages in the last 7 completed KST days (unified 2026-12-13; no
  per-group threshold).  Judged only when archive
  coverage spans that whole window.  Volume caps and the other rules
  never remove a kept channel.  Channels in
  ``KEPT_INACTIVITY_EXEMPT`` are exempt by owner decision.
* Manually muted channels are sticky: they are never scored, selected, or
  rediscovered.  Manually disabled channels are likewise left untouched.
  Blocked channels — local blocks plus the repo lists in
  ``seeds/blocked.txt`` / ``seeds/muted.txt`` — are never contenders or
  candidates, even when a stale local entry still lists them; a block
  wins over kept.
* The remaining existing channels and forwarded-source candidates compete
  greedily by marginal unique-content contribution.  A post contributes
  fingerprints for its normalized text, its sorted link bundle, and its
  forward origin when Telegram supplies one.
* Existing channels selected first fill the primary slots; other selected
  existing channels and every newly added candidate are provisional.
* A rule-failed or cap-evicted managed channel is removed and recorded in
  ``exclusions`` for 28 days.  Discovery respects an unexpired exclusion.
  This is deliberately different from manual mute, which never expires.

``rank_channels`` is a pure plan (apart from an optional candidate validator
callback, used by the CLI to probe a candidate's public page and apply the
Korean-only gate before it can be selected).  The same plan drives dry-run
and ``rank --auto``; auto mode applies it and appends the decisions to
``ranking-decisions.jsonl`` in the data directory.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .collector import URL_RE, hangul_ratio
from .parser import canonical_handle, epoch_to_iso, iso_to_epoch
from .review import _has_text
from .store import ChannelList, Store, kept_handles

KST = timezone(timedelta(hours=9))
OBSERVATION_DAYS = 14
VOLUME_MAX_POSTS = 700          # >700 in 14 days = more than 50/day
INACTIVE_BELOW = 7
SHORT_POST_CHARS = 30           # visible, non-whitespace characters
LONG_POST_CHARS = 90
MOSTLY_SHORT_SHARE = 0.70
BUSY_DAY_POSTS = 18
BUSY_DAYS = 6
BUSY_LONG_SHARE_BELOW = 0.30
EXCLUSION_DAYS = 28
KEPT_INACTIVITY_DAYS = 7
# One threshold for every conditional kept channel (owner decision
# 2026-12-13, unified the same day): below 50 messages in 7 completed
# KST days removes it, whatever group it feeds.  Only
# KEPT_INACTIVITY_EXEMPT below is exempt.
KEPT_INACTIVITY_MIN_POSTS = 50
# Permanently exempt from the inactivity rule (owner decision
# 2026-12-13): chinadagudong / china_kis (12 / 7 messages in 7 days
# when measured) and kgrowth (added as a no-limit kept channel the
# same day).  Ranking reports their counts but never removes them
# for inactivity.
KEPT_INACTIVITY_EXEMPT = frozenset({
    "chinadagudong", "china_kis", "kgrowth",
})


FLAGS = ("primary", "provisional", "muted")

# Backwards-compatible name for callers that imported the old constant.
RANKING_DAYS = OBSERVATION_DAYS

_TEXT_NOISE_RE = re.compile(r"[^0-9A-Za-z가-힣]+")
CandidateValidator = Callable[[Dict[str, Any]], Dict[str, Any]]


class RankingDeadline(Exception):
    """Candidate validation ran out of time; no plan is produced.

    Applying a half-selected plan would drop every existing channel the
    greedy loop had not reached yet as a cap eviction, so the caller
    must abort the whole ranking (and apply nothing) instead.
    """


def observation_window(now: int, days: int = OBSERVATION_DAYS) -> Dict[str, Any]:
    """The last ``days`` completed KST calendar days, as [start, end)."""
    today = datetime.fromtimestamp(now, KST).replace(
        hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=days)
    return {
        "start": int(start.timestamp()),
        "end": int(today.timestamp()),
        "start_date": start.date().isoformat(),
        "end_date": (today - timedelta(days=1)).date().isoformat(),
        "days": days,
        "timezone": "Asia/Seoul",
    }


def _visible_len(text: str) -> int:
    return len(re.sub(r"\s+", "", text or ""))


def _digest(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8")).hexdigest()[:20]


def _row_value(row: Any, key: str) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return row.get(key) if isinstance(row, dict) else None


def post_fingerprints(row: Any) -> Set[str]:
    """Content fingerprints for one stored post.

    Text is normalized by removing URLs and every character other than
    ASCII alphanumerics and Hangul syllables.  Links are a sorted bundle, so
    link order does not manufacture uniqueness.  A forward with a known
    origin contributes that origin identity.
    """
    out: Set[str] = set()
    text = _TEXT_NOISE_RE.sub("", URL_RE.sub(" ", _row_value(row, "text") or ""))
    if text:
        out.add("text:" + _digest(text))

    raw_links = _row_value(row, "links") or []
    if isinstance(raw_links, str):
        try:
            raw_links = json.loads(raw_links)
        except (TypeError, ValueError):
            raw_links = []
    links = sorted({str(link).strip() for link in raw_links if str(link).strip()})
    if links:
        out.add("links:" + _digest(json.dumps(links, ensure_ascii=False)))

    forward_handle = _row_value(row, "forward_handle")
    forward_post_id = _row_value(row, "forward_post_id")
    if _row_value(row, "forwarded") and forward_handle and forward_post_id:
        origin = canonical_handle(str(forward_handle)) or str(forward_handle).lstrip("@").lower()
        out.add(f"origin:{origin}/{int(forward_post_id)}")
    return out


def _parse_epoch(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return iso_to_epoch(str(value))
    except (TypeError, ValueError):
        return None


def active_exclusions(channels: ChannelList, now: int) -> Dict[str, Dict[str, Any]]:
    """Unexpired autonomous-drop exclusions by handle."""
    out: Dict[str, Dict[str, Any]] = {}
    for item in channels.data.get("exclusions", []):
        handle = canonical_handle(str(item.get("handle", ""))) if isinstance(item, dict) else None
        if not handle:
            continue
        until = _parse_epoch(item.get("barred_until"))
        if until is not None and until > now:
            out[handle] = {**item, "handle": handle, "barred_until_epoch": until}
    return out


def _metrics(rows: List[Any], fingerprints: Set[str], history_complete: bool) -> Dict[str, Any]:
    lengths = [_visible_len(_row_value(r, "text") or "") for r in rows]
    n = len(rows)
    short = sum(1 for x in lengths if x < SHORT_POST_CHARS)
    long_ = sum(1 for x in lengths if x >= LONG_POST_CHARS)
    per_day: Dict[str, int] = defaultdict(int)
    for r in rows:
        day = datetime.fromtimestamp(int(_row_value(r, "published_epoch")), KST).date().isoformat()
        per_day[day] += 1
    busy_days = sum(1 for count in per_day.values() if count >= BUSY_DAY_POSTS)
    return {
        "posts_14d": n,
        "posts_per_day": round(n / OBSERVATION_DAYS, 2),
        "short_posts": short,
        "short_share": round(short / n, 4) if n else None,
        "long_posts": long_,
        "long_share": round(long_ / n, 4) if n else None,
        "busy_days": busy_days,
        "unique_fingerprints": len(fingerprints),
        "history_complete": bool(history_complete),
        "daily_posts": dict(sorted(per_day.items())),
    }


def rule_failures(metrics: Dict[str, Any]) -> List[Dict[str, str]]:
    """Heatseeker rule failures for one channel's 14-day metrics."""
    failures: List[Dict[str, str]] = []
    n = int(metrics["posts_14d"])
    if n > VOLUME_MAX_POSTS:
        failures.append({
            "code": "volume_exceeded",
            "detail": f"14일 게시물 {n}건으로 상한 {VOLUME_MAX_POSTS}건 초과 "
                      f"(하루 평균 {metrics['posts_per_day']}건)",
        })
    # The other rules judge absence or shape.  Applying them to a partial
    # backfill would punish a channel for our missing history, so they need
    # complete coverage of the observation window.
    if not metrics.get("history_complete"):
        return failures
    if n < INACTIVE_BELOW:
        failures.append({
            "code": "inactive",
            "detail": f"14일 게시물 {n}건으로 최소 {INACTIVE_BELOW}건 미만",
        })
    if n and metrics["short_share"] is not None and metrics["short_share"] > MOSTLY_SHORT_SHARE:
        failures.append({
            "code": "mostly_short",
            "detail": f"{SHORT_POST_CHARS}자 미만 짧은 글 {metrics['short_share']:.1%}로 "
                      f"{MOSTLY_SHORT_SHARE:.0%} 초과",
        })
    if (metrics["busy_days"] >= BUSY_DAYS and n and metrics["long_share"] is not None
            and metrics["long_share"] < BUSY_LONG_SHARE_BELOW):
        failures.append({
            "code": "excessive_frequency",
            "detail": f"하루 {BUSY_DAY_POSTS}건 이상인 날 {metrics['busy_days']}일, "
                      f"{LONG_POST_CHARS}자 이상 글 {metrics['long_share']:.1%}로 "
                      f"{BUSY_LONG_SHARE_BELOW:.0%} 미만",
        })
    return failures


def _candidate_items(rows: List[Any], channels: ChannelList, now: int,
                     source_handles: Set[str]) -> List[Dict[str, Any]]:
    managed = {c["handle"] for c in channels.channels}
    # Local blocks plus the repo block/mute lists: an owner-blocked
    # channel must not re-enter as a candidate on any install.
    blocked = channels.barred_handles()
    excluded = active_exclusions(channels, now)
    removed_recent = set()
    for item in channels.data.get("removed", []):
        at = _parse_epoch(item.get("at")) if isinstance(item, dict) else None
        handle = canonical_handle(str(item.get("handle", ""))) if isinstance(item, dict) else None
        if handle and at is not None and now - at < EXCLUSION_DAYS * 86400:
            removed_recent.add(handle)

    shares: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        if _row_value(row, "handle") not in source_handles:
            continue
        origin_raw = _row_value(row, "forward_handle")
        origin = canonical_handle(str(origin_raw)) if origin_raw else None
        if not origin or origin in managed or origin in blocked or origin in excluded \
                or origin in removed_recent:
            continue
        if not _has_text(_row_value(row, "text") or ""):
            continue
        item = shares.setdefault(origin, {
            "kind": "candidate",
            "handle": origin,
            "title": _row_value(row, "forward_title"),
            "originals_set": set(),
            "shares": 0,
            "sharers": set(),
            "texts": [],
            "fingerprints": set(),
        })
        if not item["title"]:
            item["title"] = _row_value(row, "forward_title")
        item["originals_set"].add(
            _row_value(row, "forward_post_id") or
            (_row_value(row, "handle"), _row_value(row, "post_id")))
        item["shares"] += 1
        item["sharers"].add(_row_value(row, "handle"))
        item["texts"].append(_row_value(row, "text") or "")
        item["fingerprints"].update(post_fingerprints(row))

    candidates: List[Dict[str, Any]] = []
    for item in shares.values():
        ratio = hangul_ratio(item["texts"])
        if channels.settings.get("korean_only", True) and (
                ratio is None or ratio < channels.settings.get("min_hangul_ratio", 0.3)):
            continue
        candidates.append({
            "kind": "candidate",
            "handle": item["handle"],
            "title": item["title"],
            "originals": len(item["originals_set"]),
            "shares": item["shares"],
            "shared_by": sorted(item["sharers"]),
            "hangul_ratio": round(ratio, 3) if ratio is not None else None,
            "fingerprints": item["fingerprints"],
            "metrics": {
                "observed_originals": len(item["originals_set"]),
                "observed_shares": item["shares"],
                "sharers": len(item["sharers"]),
                "unique_fingerprints": len(item["fingerprints"]),
                "hangul_ratio": round(ratio, 3) if ratio is not None else None,
            },
        })
    # Popular view: distinct shared originals first, then shares and breadth.
    candidates.sort(key=lambda c: (-c["originals"], -c["shares"],
                                   -len(c["shared_by"]), c["handle"]))
    for index, candidate in enumerate(candidates, start=1):
        candidate["popularity_rank"] = index
    return candidates


def forwarded_candidates(store: Store, channels: ChannelList, now: int,
                         days: int = OBSERVATION_DAYS) -> List[Dict[str, Any]]:
    """Discovery candidates in popular order, without fingerprint sets."""
    win = observation_window(now, days)
    rows = store.db.execute(
        "SELECT handle, post_id, published_epoch, text, links, forwarded, "
        "forward_handle, forward_post_id, forward_title, canonical_key, text_hash "
        "FROM messages WHERE published_epoch >= ? AND published_epoch < ?",
        (win["start"], win["end"])).fetchall()
    barred = channels.barred_handles()
    sources = {c["handle"] for c in channels.channels
               if c.get("flag", "primary") != "muted" and c.get("enabled", True)
               and c["handle"] not in barred}
    out = []
    for candidate in _candidate_items(rows, channels, now, sources):
        out.append({k: v for k, v in candidate.items() if k != "fingerprints"})
    return out


def _selection_key(item: Dict[str, Any], marginal: int) -> Tuple[Any, ...]:
    if item["kind"] == "existing":
        # Existing channels win marginal ties to avoid churn; among themselves
        # total unique content is the secondary signal.
        return (-marginal, 0, -len(item["fingerprints"]),
                -int(item["metrics"].get("posts_14d", 0)), 0, item["handle"])
    # Candidate marginals are often zero because the observed forwards are
    # already covered by their sharers.  Their secondary order is therefore
    # Heatseeker's popular view: distinct originals, shares, then breadth.
    return (-marginal, 1, -int(item.get("originals", 0)),
            -int(item.get("shares", 0)), -len(item.get("shared_by", [])),
            item["handle"])


def rank_channels(store: Store, channels: ChannelList, now: int,
                  days: int = OBSERVATION_DAYS,
                  candidate_validator: Optional[CandidateValidator] = None,
                  kept: Optional[Set[str]] = None,
                  deadline: Optional[float] = None,
                  clock: Callable[[], float] = time.time) -> Dict[str, Any]:
    """Build the exact autonomous-update plan.  Changes no stored state.

    ``candidate_validator`` is called only when greedy selection reaches a
    candidate.  It returns ``{"ok": bool, "title": ..., "reason": ...,
    "hangul_ratio": ...}``.  The CLI validator probes the public page and
    applies the Korean-only gate, so dry-run and auto make the same attempt
    order and skip decision at planning time.
    """
    if days != OBSERVATION_DAYS:
        # The rule thresholds are calibrated to 14 completed days.  Keep the
        # parameter for API compatibility but do not silently rescale them.
        raise ValueError(f"Heatseeker ranking window is fixed at {OBSERVATION_DAYS} days")
    win = observation_window(now, days)
    cap = int(channels.settings.get("max_active", 50))  # general channels only
    primary_limit = int(channels.settings.get("primary_limit", 45))
    kept = kept_handles() if kept is None else kept
    states = store.all_states()
    rows = store.db.execute(
        "SELECT handle, post_id, published_epoch, text, links, forwarded, "
        "forward_handle, forward_post_id, forward_title, canonical_key, text_hash "
        "FROM messages WHERE published_epoch >= ? AND published_epoch < ?",
        (win["start"], win["end"])).fetchall()
    by_channel: Dict[str, List[Any]] = defaultdict(list)
    for row in rows:
        by_channel[_row_value(row, "handle")].append(row)

    entries = {c["handle"]: c for c in channels.channels}
    barred = channels.barred_handles()
    blocked_entry_handles = [h for h in entries if channels.is_blocked(h)]
    muted_handles = [h for h, c in entries.items()
                     if c.get("flag", "primary") == "muted" or channels.is_repo_muted(h)]
    disabled_handles = [h for h, c in entries.items()
                        if h not in muted_handles and h not in barred
                        and not c.get("enabled", True)]
    # A blocked/muted entry still in the list is never a contender: it
    # is not scored, selected, dropped, or re-enabled by ranking.
    contenders = [h for h in entries
                  if h not in muted_handles and h not in disabled_handles
                  and h not in barred]

    existing_items: Dict[str, Dict[str, Any]] = {}
    for handle in contenders:
        entry = entries[handle]
        channel_rows = by_channel.get(handle, [])
        fingerprints: Set[str] = set()
        for row in channel_rows:
            fingerprints.update(post_fingerprints(row))
        covered = states.get(handle, {}).get("covered_since")
        complete = (covered is not None and int(covered) <= win["start"]
                    and states.get(handle, {}).get("pending_before_id") is None)
        metrics = _metrics(channel_rows, fingerprints, complete)
        inactivity_start = win["end"] - KEPT_INACTIVITY_DAYS * 86400
        metrics["posts_7d"] = sum(
            1 for row in channel_rows
            if int(_row_value(row, "published_epoch")) >= inactivity_start)
        metrics["kept_inactivity_exempt"] = handle in KEPT_INACTIVITY_EXEMPT
        metrics["kept_inactivity_min_posts"] = KEPT_INACTIVITY_MIN_POSTS
        metrics["last_success_at"] = states.get(handle, {}).get("last_success_at")
        metrics["last_error"] = states.get(handle, {}).get("last_error")
        failures = rule_failures(metrics)
        existing_items[handle] = {
            "kind": "existing",
            "handle": handle,
            "title": states.get(handle, {}).get("title") or entry.get("title"),
            "flag_now": entry.get("flag", "primary"),
            "enabled_now": bool(entry.get("enabled", True)),
            "pinned": bool(entry.get("pinned")) or handle in kept,
            "metrics": metrics,
            "rule_failures": failures,
            "rule_exempt": bool(entry.get("pinned")) or handle in kept,
            "fingerprints": fingerprints,
        }

    candidates = _candidate_items(rows, channels, now, set(contenders))
    candidate_by_handle = {c["handle"]: c for c in candidates}

    selected: List[Dict[str, Any]] = []
    covered_fingerprints: Set[str] = set()

    def select(item: Dict[str, Any], marginal: int, reason: str) -> None:
        chosen = {k: v for k, v in item.items() if k != "fingerprints"}
        chosen["selection_order"] = len(selected) + 1
        chosen["marginal_unique_fingerprints"] = marginal
        chosen["selection_reason"] = reason
        selected.append(chosen)
        covered_fingerprints.update(item["fingerprints"])

    def kept_inactive(item: Dict[str, Any]) -> bool:
        # The sole kept-removal path: below 50 messages in 7 completed days,
        # only with archive coverage over the whole window (a channel just
        # added has no archive yet and must not read as inactive) and a
        # collection that actually observed the window. A channel the
        # Korean-only gate keeps skipping (or that keeps failing) stores
        # nothing new, so its stored count falls below 50 while it may
        # be posting away — defer the judgement until a successful
        # collection after the window closed proves the archive is
        # current. last_success_at only moves on a real collection.
        if not item["pinned"] or item["handle"] in KEPT_INACTIVITY_EXEMPT:
            return False
        state = states.get(item["handle"], {})
        if (state.get("pending_before_id") is not None or
                str(state.get("last_error") or "").startswith("not_korean")):
            return False
        last_success = _parse_epoch(state.get("last_success_at"))
        if last_success is None or last_success < win["end"]:
            return False
        covered = state.get("covered_since")
        inactivity_start = win["end"] - KEPT_INACTIVITY_DAYS * 86400
        if covered is None or int(covered) > inactivity_start:
            return False
        return (item["metrics"].get("posts_7d", 0)
                < KEPT_INACTIVITY_MIN_POSTS)

    pinned = [existing_items[h] for h in contenders if existing_items[h]["pinned"]]
    pinned.sort(key=lambda item: item["handle"])
    for item in pinned:
        if kept_inactive(item):
            continue
        marginal = len(item["fingerprints"] - covered_fingerprints)
        select(item, marginal, "pinned_kept")

    pool: List[Dict[str, Any]] = [
        item for item in existing_items.values()
        if not item["pinned"] and not item["rule_failures"]
    ] + list(candidates)
    skipped_candidates: List[Dict[str, Any]] = []
    attempted_candidates: List[str] = []

    general_selected = 0
    while pool and general_selected < cap:
        scored = []
        for item in pool:
            marginal = len(item["fingerprints"] - covered_fingerprints)
            scored.append((_selection_key(item, marginal), item, marginal))
        scored.sort(key=lambda x: x[0])
        _key, item, marginal = scored[0]
        pool.remove(item)
        if item["kind"] == "candidate":
            if deadline is not None and clock() >= deadline:
                raise RankingDeadline(
                    f"candidate validation deadline exceeded at {item['handle']}")
            attempted_candidates.append(item["handle"])
            validation = candidate_validator(item) if candidate_validator else {"ok": True}
            item["validation"] = validation
            if not validation.get("ok"):
                skipped_candidates.append({
                    "handle": item["handle"],
                    "title": item.get("title"),
                    "popularity_rank": item.get("popularity_rank"),
                    "originals": item["originals"],
                    "shares": item["shares"],
                    "shared_by": item["shared_by"],
                    "reason": validation.get("reason") or "candidate_validation_failed",
                    "hangul_ratio": validation.get("hangul_ratio", item.get("hangul_ratio")),
                })
                continue
            if validation.get("title"):
                item["title"] = validation["title"]
            item["probe_hangul_ratio"] = validation.get("hangul_ratio", item.get("hangul_ratio"))
            select(item, marginal, "greedy_unique_content_candidate")
            general_selected += 1
        else:
            select(item, marginal, "greedy_unique_content")
            general_selected += 1

    selected_existing = [s for s in selected if s["kind"] == "existing"]
    selected_candidates = [s for s in selected if s["kind"] == "candidate"]
    selected_handles = {s["handle"] for s in selected_existing}

    # Flags: pinned and the earliest-selected existing channels are primary.
    # New candidates always enter as provisional, even when they fill a slot
    # left by a primary channel.
    # primary_limit counts general channels; kept channels are primary
    # on top of it.
    primary_slots = primary_limit
    non_pinned_selected = [s for s in selected_existing if not s["pinned"]]
    primary_handles = {s["handle"] for s in pinned} | {
        s["handle"] for s in non_pinned_selected[:primary_slots]}
    proposed: Dict[str, str] = {}
    for item in selected:
        if item["kind"] == "candidate":
            item["flag_proposed"] = "provisional"
            item["action"] = "add"
        else:
            item["flag_proposed"] = "primary" if item["handle"] in primary_handles else "provisional"
            item["action"] = "keep"
            proposed[item["handle"]] = item["flag_proposed"]

    barred_until = now + EXCLUSION_DAYS * 86400
    drops: List[Dict[str, Any]] = []
    for handle in contenders:
        if handle in selected_handles:
            continue
        item = existing_items[handle]
        if kept_inactive(item):
            reasons = [{
                "code": "kept_inactive",
                "detail": (f"유지 채널 비활성: 최근 7일 {item['metrics'].get('posts_7d', 0)}건"
                           f" (< {KEPT_INACTIVITY_MIN_POSTS}건)"),
            }]
            drop_kind = "kept_inactive"
        elif item["rule_failures"]:
            reasons = item["rule_failures"]
            drop_kind = "rule_failure"
        else:
            reasons = [{
                "code": "cap_eviction",
                "detail": f"일반 최대 {cap}개 선택에서 고유 콘텐츠 기여 순위가 밀림",
            }]
            drop_kind = "cap_eviction"
        proposed[handle] = "dropped"
        drops.append({
            "handle": handle,
            "title": item["title"],
            "flag_now": item["flag_now"],
            "pinned": item["pinned"],
            "drop_kind": drop_kind,
            "reasons": reasons,
            "metrics": item["metrics"],
            "exclusion": {
                "handle": handle,
                "reason": "; ".join(r["detail"] for r in reasons),
                "reason_codes": [r["code"] for r in reasons],
                "dropped_at": epoch_to_iso(now),
                "barred_until": epoch_to_iso(barred_until),
                "metrics": item["metrics"],
            },
        })
    drops.sort(key=lambda d: (0 if d["drop_kind"] == "rule_failure" else 1,
                              -d["metrics"]["posts_14d"], d["handle"]))

    candidate_status: Dict[str, str] = {}
    for item in selected_candidates:
        candidate_status[item["handle"]] = "selected"
    for item in skipped_candidates:
        candidate_status[item["handle"]] = "skipped"
    candidate_rows = []
    for candidate in candidates:
        candidate_rows.append({
            "handle": candidate["handle"],
            "title": candidate_by_handle[candidate["handle"]].get("title"),
            "popularity_rank": candidate["popularity_rank"],
            "originals": candidate["originals"],
            "shares": candidate["shares"],
            "shared_by": candidate["shared_by"],
            "hangul_ratio": candidate["hangul_ratio"],
            "unique_fingerprints": len(candidate["fingerprints"]),
            "status": candidate_status.get(candidate["handle"], "remaining"),
        })

    decisions: List[Dict[str, Any]] = []
    for item in selected:
        decisions.append({
            "action": item["action"],
            "handle": item["handle"],
            "flag_from": item.get("flag_now"),
            "flag_to": item["flag_proposed"],
            "selection_order": item["selection_order"],
            "marginal_unique_fingerprints": item["marginal_unique_fingerprints"],
            "reason": item["selection_reason"],
            "metrics": item["metrics"],
        })
    for drop in drops:
        decisions.append({
            "action": "drop",
            "handle": drop["handle"],
            "flag_from": drop["flag_now"],
            "flag_to": None,
            "reason_codes": [r["code"] for r in drop["reasons"]],
            "reasons": [r["detail"] for r in drop["reasons"]],
            "barred_until": drop["exclusion"]["barred_until"],
            "metrics": drop["metrics"],
        })
    for skipped in skipped_candidates:
        decisions.append({"action": "skip_candidate", **skipped})

    existing_rows = []
    for handle in contenders:
        item = existing_items[handle]
        existing_rows.append({
            "handle": handle,
            "title": item["title"],
            "flag_now": item["flag_now"],
            "enabled_now": item["enabled_now"],
            "pinned": item["pinned"],
            "metrics": item["metrics"],
            "rule_failures": item["rule_failures"],
            "rule_exempt": item["rule_exempt"],
            "selected": handle in selected_handles,
            "flag_proposed": proposed.get(handle),
        })
    existing_rows.sort(key=lambda r: (-r["metrics"]["posts_14d"], r["handle"]))

    return {
        "method": "heatseeker_14d_rules_greedy_unique_content",
        "window": win,
        "days": days,
        "cap": cap,
        "primary_limit": primary_limit,
        "provisional_limit": int(channels.settings.get("provisional_limit", 5)),
        "active_before": len(channels.active()),
        "active_after": len(selected),
        "general_after": sum(1 for s in selected if not s.get("pinned")),
        "kept_after": sum(1 for s in selected if s.get("pinned")),
        "selected": selected,
        "ranked": selected,  # compatibility with the previous report shape
        "existing": existing_rows,
        "drops": drops,
        "candidates": candidate_rows,
        "candidate_fill_order": [s["handle"] for s in selected_candidates],
        "candidate_attempt_order": attempted_candidates,
        "skipped_candidates": skipped_candidates,
        "disabled": [{
            "handle": h,
            "title": entries[h].get("title"),
            "pinned": bool(entries[h].get("pinned")),
        } for h in sorted(disabled_handles)],
        "muted": [{
            "handle": h,
            "title": entries[h].get("title"),
            "pinned": bool(entries[h].get("pinned")),
        } for h in sorted(muted_handles)],
        "blocked": [{
            "handle": h,
            "title": entries[h].get("title"),
            "pinned": bool(entries[h].get("pinned")),
            "repo": channels.is_repo_blocked(h),
        } for h in sorted(blocked_entry_handles)],
        "active_exclusions": [
            {k: v for k, v in item.items() if k != "barred_until_epoch"}
            for item in sorted(active_exclusions(channels, now).values(),
                               key=lambda x: x["handle"])
        ],
        "proposed": proposed,
        "decisions": decisions,
    }


def apply_ranking(channels: ChannelList, report: Dict[str, Any],
                  now: Optional[int] = None) -> List[Dict[str, Any]]:
    """Apply an autonomous plan and return the decisions actually made."""
    now = int(now if now is not None else datetime.now(timezone.utc).timestamp())
    selected_existing = {
        item["handle"]: item for item in report["selected"] if item["kind"] == "existing"}
    selected_candidates = [
        item for item in report["selected"] if item["kind"] == "candidate"]
    drop_handles = {drop["handle"] for drop in report["drops"]}

    # Existing selected channels: update flag/enabled in place.  Manual muted
    # entries are untouched because they are in neither selected nor drops.
    # A barred entry is never re-enabled, even by a stale/hand-made plan.
    barred = channels.barred_handles()
    for entry in channels.channels:
        item = selected_existing.get(entry["handle"])
        if item and entry["handle"] not in barred:
            entry["flag"] = item["flag_proposed"]
            entry["enabled"] = True
            if item.get("title"):
                entry["title"] = item["title"]

    channels.data["channels"] = [
        entry for entry in channels.channels if entry["handle"] not in drop_handles]

    exclusions = {
        item["handle"]: item for item in channels.data.get("exclusions", [])
        if isinstance(item, dict) and item.get("handle")
    }
    for drop in report["drops"]:
        exclusions[drop["handle"]] = drop["exclusion"]

    for item in selected_candidates:
        if channels.get(item["handle"]) or item["handle"] in barred:
            continue
        channels.channels.append({
            "handle": item["handle"],
            "enabled": True,
            "pinned": False,
            "flag": "provisional",
            "title": item.get("title"),
            "note": "autonomous ranking candidate",
            "added_at": epoch_to_iso(now),
        })
        exclusions.pop(item["handle"], None)
    channels.data["exclusions"] = [
        exclusions[h] for h in sorted(exclusions)]
    channels.save()
    return report["decisions"]


def append_decision_log(path: str, report: Dict[str, Any], now: int,
                        mode: str = "auto") -> str:
    """Append one JSONL record containing every decision and its metrics."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    record = {
        "at": epoch_to_iso(now),
        "mode": mode,
        "method": report["method"],
        "window": report["window"],
        "cap": report["cap"],
        "active_before": report["active_before"],
        "active_after": report["active_after"],
        "selected": [item["handle"] for item in report["selected"]],
        "candidate_fill_order": report["candidate_fill_order"],
        "decisions": report["decisions"],
    }
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    return path


def render_ranking(report: Dict[str, Any], applied: bool = False) -> str:
    win = report["window"]
    lines = [
        f"# 자율 채널 랭킹 ({win['start_date']} ~ {win['end_date']}, 한국시간 완료된 {win['days']}일)",
        f"선택 일반 {report.get('general_after', report['active_after'])}개"
        f" / 일반 최대 {report['cap']}개 + 유지 {report.get('kept_after', 0)}개 "
        f"(현재 수집 {report['active_before']}개)",
        "",
        "## 선택",
    ]
    if report["selected"]:
        for item in report["selected"]:
            metrics = item["metrics"]
            if item["kind"] == "existing":
                detail = (f"14일 {metrics['posts_14d']}건, 고유 지문 "
                          f"{metrics['unique_fingerprints']}개")
                action = "유지"
            else:
                detail = (f"전달 원글 {item['originals']}개/{item['shares']}회, "
                          f"전달 채널 {len(item['shared_by'])}개")
                action = "자동 추가"
            pin = " [고정·유지]" if item.get("pinned") else ""
            lines.append(
                f"{item['selection_order']:>3}. {item['handle']} ({item.get('title') or '-'}) "
                f"[{item['flag_proposed']}/{action}]{pin} — {detail}, "
                f"한계 고유 기여 {item['marginal_unique_fingerprints']}")
    else:
        lines.append("- 없음")

    lines += ["", "## 제외"]
    if report["drops"]:
        for drop in report["drops"]:
            metrics = drop["metrics"]
            reasons = "; ".join(r["detail"] for r in drop["reasons"])
            marker = "⚠️ " if any(r["code"] == "volume_exceeded" for r in drop["reasons"]) else ""
            lines.append(
                f"- {marker}{drop['handle']} ({drop.get('title') or '-'}): {reasons} "
                f"[14일 {metrics['posts_14d']}건, 짧은 글 "
                f"{(metrics['short_share'] or 0):.1%}, 긴 글 {(metrics['long_share'] or 0):.1%}, "
                f"바쁜 날 {metrics['busy_days']}일; 재진입 금지 "
                f"{drop['exclusion']['barred_until']}까지]")
    else:
        lines.append("- 없음")

    lines += ["", "## 후보 채우기 순서"]
    if report["candidate_fill_order"]:
        lines.append("- " + " → ".join(report["candidate_fill_order"]))
    else:
        lines.append("- 추가할 후보 없음")
    if report["skipped_candidates"]:
        lines.append("건너뛴 후보:")
        for item in report["skipped_candidates"]:
            lines.append(f"- {item['handle']}: {item['reason']}")
    remaining = [c for c in report["candidates"] if c["status"] == "remaining"][:10]
    if remaining:
        lines.append("다음 후보(서로 다른 전달 원글 순):")
        for c in remaining:
            lines.append(
                f"- {c['handle']} ({c.get('title') or '-'}): 원글 {c['originals']}개, "
                f"전달 {c['shares']}회, 전달 채널 {len(c['shared_by'])}개")

    if report.get("disabled"):
        lines += ["", "## 수동 중지 (건드리지 않음)",
                  "- " + ", ".join(m["handle"] for m in report["disabled"])]
    if report["muted"]:
        lines += ["", "## 수동 muted (건드리지 않음)",
                  "- " + ", ".join(m["handle"] for m in report["muted"])]
    if report.get("blocked"):
        lines += ["", "## 차단 (수집·랭킹 제외)",
                  "- " + ", ".join(m["handle"] for m in report["blocked"])]
    if report["active_exclusions"]:
        lines += ["", "## 재진입 금지 중"]
        for item in report["active_exclusions"]:
            lines.append(f"- {item['handle']}: {item.get('barred_until')}까지 "
                         f"({item.get('reason') or '-'})")

    lines.append("")
    if applied:
        lines.append("자율 업데이트를 적용했고 결정 로그를 남겼습니다.")
    else:
        lines.append("미리보기입니다. 실제 자율 적용은 `rank --auto`입니다.")
    return "\n".join(lines)
