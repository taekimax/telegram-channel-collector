"""Channel review: a read-only view of the Heatseeker-style channel rules.

``rank`` is the autonomous selector; this command only reports rule failures,
collection problems, and forwarded-source candidates.  It changes nothing.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from .collector import FAILURE_ALERT_AFTER, URL_RE, hangul_ratio
from .parser import iso_to_epoch
from .store import ChannelList, Store

KST = timezone(timedelta(hours=9))
OBSERVATION_DAYS = 14
VOLUME_MAX_POSTS = 700
INACTIVE_BELOW = 7              # posts in the observation window
SHORT_POST_CHARS = 30           # non-whitespace characters
LONG_POST_CHARS = 90
MOSTLY_SHORT_SHARE = 0.70
BUSY_DAY_POSTS = 18
BUSY_DAYS = 6
BUSY_LONG_SHARE_BELOW = 0.30
REMOVED_COOLDOWN_DAYS = 28      # a removed channel is not suggested again for this long
CANDIDATE_LIMIT = 10
TEXT_RE = re.compile(r"[^\W_]", re.UNICODE)


def _visible_len(text: str) -> int:
    return len(re.sub(r"\s+", "", text or ""))


def _has_text(text: str) -> bool:
    return bool(TEXT_RE.search(URL_RE.sub(" ", text or "")))


def window(now: int) -> Dict[str, Any]:
    """The last OBSERVATION_DAYS completed days in Korean time."""
    today = datetime.fromtimestamp(now, KST).replace(hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=OBSERVATION_DAYS)
    return {"start": int(start.timestamp()), "end": int(today.timestamp()),
            "start_date": start.date().isoformat(), "end_date": (today - timedelta(days=1)).date().isoformat()}


def review(store: Store, channels: ChannelList, now: int) -> Dict[str, Any]:
    win = window(now)
    states = store.all_states()
    min_ratio = channels.settings["min_hangul_ratio"]
    korean_only = channels.settings["korean_only"]
    managed = {c["handle"] for c in channels.channels}
    active = channels.active()

    rows = store.db.execute(
        "SELECT handle, post_id, published_epoch, text, forwarded, forward_handle, forward_post_id, forward_title "
        "FROM messages WHERE published_epoch >= ? AND published_epoch < ?",
        (win["start"], win["end"]),
    ).fetchall()
    by_channel: Dict[str, List[Any]] = defaultdict(list)
    for row in rows:
        by_channel[row["handle"]].append(row)

    channel_reports = []
    drop = []
    problems = []
    for entry in active:
        handle = entry["handle"]
        posts = by_channel.get(handle, [])
        state = states.get(handle, {})
        covered = state.get("covered_since")
        complete = (covered is not None and covered <= win["start"]
                    and state.get("pending_before_id") is None)
        lengths = [_visible_len(r["text"]) for r in posts]
        n = len(posts)
        short = sum(1 for x in lengths if x < SHORT_POST_CHARS)
        long_ = sum(1 for x in lengths if x >= LONG_POST_CHARS)
        per_day: Dict[str, int] = defaultdict(int)
        for r in posts:
            per_day[datetime.fromtimestamp(r["published_epoch"], KST).date().isoformat()] += 1
        busy_days = sum(1 for v in per_day.values() if v >= BUSY_DAY_POSTS)
        ratio = hangul_ratio([r["text"] for r in posts])
        reasons = []
        if n > VOLUME_MAX_POSTS:
            reasons.append(f"볼륨 초과: 최근 {OBSERVATION_DAYS}일 게시물 {n}건 "
                           f"(상한 {VOLUME_MAX_POSTS}건)")
        if complete:
            if n < INACTIVE_BELOW:
                reasons.append(f"비활성: 최근 {OBSERVATION_DAYS}일 게시물 {n}건")
            if n >= INACTIVE_BELOW and short / n > MOSTLY_SHORT_SHARE:
                reasons.append(f"짧은 글 위주: {SHORT_POST_CHARS}자 미만 {short / n:.0%}")
            if busy_days >= BUSY_DAYS and n and long_ / n < BUSY_LONG_SHARE_BELOW:
                reasons.append(f"과다 게시: 하루 {BUSY_DAY_POSTS}건 이상인 날 {busy_days}일, 긴 글 {long_ / n:.0%}")
            if korean_only and ratio is not None and ratio < min_ratio:
                reasons.append(f"한국어 비중 낮음: {ratio:.0%}")
        failures = int(state.get("consecutive_failures") or 0)
        if failures >= FAILURE_ALERT_AFTER:
            problems.append({"handle": handle, "issue": f"수집 {failures}회 연속 실패 ({state.get('last_error')})"})
        elif state.get("pending_before_id") is not None or state.get("last_error") == "page_limit":
            problems.append({"handle": handle, "issue": "게시량이 많아 30일치를 다 읽지 못함"})
        report = {
            "handle": handle, "title": state.get("title") or entry.get("title"),
            "pinned": channels.is_kept(entry),
            "posts": n, "short_share": round(short / n, 3) if n else None,
            "long_share": round(long_ / n, 3) if n else None, "busy_days": busy_days,
            "hangul_ratio": round(ratio, 3) if ratio is not None else None,
            "history_complete": complete, "reasons": reasons,
        }
        channel_reports.append(report)
        # Repo-kept channels are kept even without a local pin: never
        # suggested for dropping here (ranking's inactivity rule is
        # the only kept-removal path).
        if reasons and not channels.is_kept(entry):
            drop.append({"handle": handle, "title": report["title"], "reasons": reasons})

    # Candidates: channels whose posts the managed channels forward, with real text.
    removed_recent = set()
    for item in channels.data.get("removed", []):
        try:
            if now - iso_to_epoch(item["at"]) < REMOVED_COOLDOWN_DAYS * 86400:
                removed_recent.add(item["handle"])
        except (KeyError, ValueError):
            continue
    for item in channels.data.get("exclusions", []):
        try:
            if iso_to_epoch(item["barred_until"]) > now:
                removed_recent.add(item["handle"])
        except (KeyError, ValueError):
            continue
    blocked = channels.barred_handles()
    shares: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        origin = row["forward_handle"]
        if not origin or origin in managed or origin in blocked or origin in removed_recent:
            continue
        if not _has_text(row["text"]):
            continue
        item = shares.setdefault(origin, {"handle": origin, "title": row["forward_title"], "originals": set(),
                                          "shares": 0, "sharers": set(), "texts": []})
        item["originals"].add(row["forward_post_id"] or (row["handle"], row["post_id"]))
        item["shares"] += 1
        item["sharers"].add(row["handle"])
        item["texts"].append(row["text"])
    candidates = []
    for item in shares.values():
        ratio = hangul_ratio(item["texts"])
        if korean_only and (ratio is None or ratio < min_ratio):
            continue
        candidates.append({"handle": item["handle"], "title": item["title"], "originals": len(item["originals"]),
                           "shares": item["shares"], "shared_by": sorted(item["sharers"]),
                           "hangul_ratio": round(ratio, 3) if ratio is not None else None})
    candidates.sort(key=lambda c: (-c["originals"], -c["shares"], -len(c["shared_by"]), c["handle"]))

    return {
        "window": {"start": win["start_date"], "end": win["end_date"], "days": OBSERVATION_DAYS},
        "active": len(active), "max_active": channels.settings["max_active"],
        "general_active": len(channels.general_active()),
        "kept_active": len(channels.kept_active()),
        "drop_suggestions": drop, "problems": problems,
        "add_candidates": candidates[:CANDIDATE_LIMIT], "channels": channel_reports,
    }


def render_markdown(report: Dict[str, Any]) -> str:
    w = report["window"]
    lines = [f"# 채널 점검 ({w['start']} ~ {w['end']}, 한국시간 {w['days']}일)", "",
             f"수집 중인 채널 일반 {report.get('general_active', report['active'])}개"
             f" / 일반 최대 {report['max_active']}개"
             f" + 유지 {report.get('kept_active', 0)}개", ""]
    lines.append("## 제외를 검토할 채널")
    if report["drop_suggestions"]:
        for d in report["drop_suggestions"]:
            lines.append(f"- {d['handle']} ({d['title'] or '-'}): " + "; ".join(d["reasons"]))
    else:
        lines.append("- 없음")
    lines += ["", "## 수집 문제"]
    if report["problems"]:
        for p in report["problems"]:
            lines.append(f"- {p['handle']}: {p['issue']}")
    else:
        lines.append("- 없음")
    lines += ["", "## 추가를 검토할 채널 (수집 채널들이 자주 전달한 곳)"]
    if report["add_candidates"]:
        for c in report["add_candidates"]:
            lines.append(f"- {c['handle']} ({c['title'] or '-'}): 원글 {c['originals']}개, 전달 {c['shares']}회, "
                         f"전달한 채널 {', '.join(c['shared_by'])}")
    else:
        lines.append("- 없음")
    incomplete = [c["handle"] for c in report["channels"] if not c["history_complete"]]
    if incomplete:
        lines += ["", f"관찰 기간이 {w['days']}일이 안 돼 내용 기준을 적용하지 않은 채널: {', '.join(incomplete)}"]
    lines += ["", "이 목록은 읽기 전용 점검입니다. 자율 적용은 `rank --auto`, 미리보기는 `rank`입니다."]
    return "\n".join(lines)
