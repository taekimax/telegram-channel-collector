"""Command line interface. Run `python3 tgcollect.py --help`."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from . import __version__
from .collector import (FAILURE_ALERT_AFTER, WORKERS, LockBusy, PageError, RunLock, fetch_page,
                        hangul_ratio, run_collection)
from .fetch import HttpFetcher
from .parser import canonical_handle, epoch_to_iso
from .ranking import (RankingDeadline, active_exclusions, append_decision_log,
                      apply_ranking, rank_channels, render_ranking)
from .review import render_markdown, review
from .seeds_sync import resolve_seed_conflicts, sync_and_push_seeds
from .store import (CHANNEL_FLAGS, ChannelList, Store, blocked_handles,
                    kept_handles, muted_handles)

KST = timezone(timedelta(hours=9))
STALE_AFTER_SECONDS = 3 * 3600


def default_home() -> str:
    """The data folder: $TGCOLLECT_HOME, or `data/telegram-channel-collector` in
    the workspace this repo is installed into.

    Installed as a skill (`<workspace>/skills/telegram-channel-collector`), the
    workspace is the folder two levels above this file, so the collector's data
    lands beside the skills folder without naming a home directory or a user. A
    checkout somewhere else keeps its data in the same place it always has.
    """
    env = os.environ.get("TGCOLLECT_HOME")
    if env:
        return os.path.expanduser(env)
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # …/skills/telegram-channel-collector
    skills = os.path.dirname(repo)
    workspace = os.path.dirname(skills)
    if os.path.basename(skills) == "skills" and os.path.isdir(workspace):
        return os.path.join(workspace, "data", "telegram-channel-collector")
    workspace = os.path.expanduser("~/workspace")
    if os.path.isdir(workspace):
        return os.path.join(workspace, "data", "telegram-channel-collector")
    return os.path.expanduser("~/.local/share/telegram-channel-collector")


class App:
    def __init__(self, home: str, fetcher=None, clock=time.time):
        self.home = home
        self.clock = clock
        self.fetcher = fetcher
        self.channels_path = os.path.join(home, "channels.json")
        self.db_path = os.path.join(home, "messages.sqlite3")
        self.lock_path = os.path.join(home, ".run.lock")
        self.ranking_log_path = os.path.join(home, "ranking-decisions.jsonl")

    def get_fetcher(self):
        if self.fetcher is None:
            self.fetcher = HttpFetcher()
        return self.fetcher

    def channels(self) -> ChannelList:
        return ChannelList(self.channels_path)

    def store(self) -> Store:
        return Store(self.db_path)

    def now(self) -> int:
        return int(self.clock())


def kst(epoch: Optional[int]) -> str:
    if epoch is None:
        return "-"
    return datetime.fromtimestamp(epoch, KST).strftime("%Y-%m-%d %H:%M")


def out(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------------
# collection
# ---------------------------------------------------------------------------

def cmd_run(app: App, args) -> int:
    try:
        with RunLock(app.lock_path):
            # Loaded under the lock: a channels edit cannot land between
            # reading the list and collecting from it.
            channels = app.channels()
            only = None
            if args.channel:
                # A typo here must fail loudly: silently matching no
                # channel would report success collecting nothing.
                only = []
                active_handles = {c["handle"] for c in channels.active()}
                for raw in args.channel:
                    handle = canonical_handle(raw)
                    if handle is None or handle not in active_handles:
                        print(f"--channel {raw}: 수집 중인 채널이 아닙니다. "
                              "`channels list`로 이름을 확인하세요.")
                        return 1
                    if handle not in only:
                        only.append(handle)
            if not channels.active():
                print(f"수집할 채널이 없습니다. `channels add <handle>`로 추가하세요. "
                      f"(목록 파일: {app.channels_path})")
                return 1
            store = app.store()
            summary = run_collection(store, channels, app.get_fetcher(), now=app.now(),
                                     deadline_seconds=args.deadline_minutes * 60, prune=not args.no_prune,
                                     clock=app.clock, only=only, workers=args.workers)
            if summary["pruned"] and datetime.fromtimestamp(app.now(), KST).hour == 4:
                store.vacuum()
            store.close()
    except LockBusy:
        print("이전 수집이 아직 실행 중이라 이번 실행은 건너뜁니다.")
        return 0
    if args.json:
        out(summary)
    else:
        print(f"수집 완료: 채널 {summary['channels']}개, 새 글 {summary['new']}건, 수정 {summary['updated']}건, "
              f"페이지 {summary['pages']}개, 30일 지나 삭제 {summary['pruned']}건")
        for handle, d in summary["detail"].items():
            if d["status"] != "ok" or d["warnings"]:
                print(f"- {handle}: {d['status']} {d['error'] or ''} {' '.join(d['warnings'])}".rstrip())
    return 0 if summary["status"] == "ok" else 2


def cmd_prune(app: App, args) -> int:
    try:
        with RunLock(app.lock_path):
            channels = app.channels()
            store = app.store()
            removed = store.prune(channels.settings["retention_days"], app.now())
            store.vacuum()
            store.close()
    except LockBusy:
        print("수집이 실행 중이라 prune을 건너뜁니다. 잠시 후 다시 실행하세요.")
        return 1
    print(f"보관 기간({channels.settings['retention_days']}일)이 지난 글 {removed}건을 지웠습니다.")
    return 0


def cmd_loop(app: App, args) -> int:
    """Fallback scheduler for machines without cron or an agent scheduler."""
    print(f"{args.interval}초마다 수집합니다. 멈추려면 이 프로세스를 끝내세요.", flush=True)
    while True:
        started = time.time()
        code = cmd_run(app, args)
        print(f"[{kst(int(time.time()))}] 종료 코드 {code}", flush=True)
        time.sleep(max(60, args.interval - (time.time() - started)))


# ---------------------------------------------------------------------------
# channels
# ---------------------------------------------------------------------------

def probe(app: App, handle: str) -> Dict[str, Any]:
    page = fetch_page(app.get_fetcher(), handle)
    texts = [p.text for p in page.posts]
    newest = max((p.published_epoch for p in page.posts), default=None)
    return {"handle": handle, "title": page.channel_title, "posts_on_page": len(page.posts),
            "newest_post_kst": kst(newest), "hangul_ratio": hangul_ratio(texts),
            "sample": [{"time_kst": kst(p.published_epoch), "text": p.text[:200], "url": p.url}
                       for p in sorted(page.posts, key=lambda p: -p.post_id)[:3]]}


def cmd_channels(app: App, args) -> int:
    """Channel list edits take the run lock, like collection and ranking.

    Without it an edit could land between a run reading channels.json
    and ranking applying its plan, and one of the two writes would
    silently lose the other. ``list`` is read-only and needs no lock.
    """
    if args.action == "list":
        return _cmd_channels(app, args)
    try:
        with RunLock(app.lock_path):
            return _cmd_channels(app, args)
    except LockBusy:
        print("수집/랭킹이 실행 중이라 채널 목록을 바꾸지 않았습니다. "
              "잠시 후 다시 실행하세요.")
        return 1


def _cmd_channels(app: App, args) -> int:
    channels = app.channels()
    action = args.action
    if action == "sync-seeds":
        local_src = None if getattr(args, "no_local", False) else channels
        if getattr(args, "push", False):
            result = sync_and_push_seeds(local_channels=local_src)
        else:
            result = resolve_seed_conflicts(local_channels=local_src)
        if args.json:
            out(result)
        else:
            print(f"시드 동기화 완료: 변경 {result.get('changed_files') or '없음'}, "
                  f"충돌 해소 {len(result.get('conflicts_resolved', []))}건"
                  + (" (GitHub 푸시 완료)" if result.get("pushed") else ""))
        return 0
    if action == "list":
        store = app.store()
        states = store.all_states()
        counts = store.counts()["per_channel"]
        rows = []
        for c in channels.channels:
            st = states.get(c["handle"], {})
            rows.append({**c, "title": st.get("title") or c.get("title"), "stored": counts.get(c["handle"], 0),
                         "last_success_at": st.get("last_success_at"), "failures": st.get("consecutive_failures", 0),
                         "last_error": st.get("last_error")})
        store.close()
        if args.json:
            out({"settings": channels.settings, "channels": rows, "blocked": channels.blocked,
                 "repo_blocked": sorted(blocked_handles()),
                 "repo_muted": sorted(muted_handles()),
                 "exclusions": channels.exclusions})
            return 0
        print(f"수집 중 일반 {len(channels.general_active())}개"
              f" / 일반 최대 {channels.settings['max_active']}개"
              f" + 유지 {len(channels.kept_active())}개")
        for r in rows:
            flags = [r.get("flag", "primary")]
            if not r["enabled"] and r.get("flag") != "muted":
                flags.append("중지")
            if r["pinned"]:
                flags.append("고정")
            elif r["handle"] in kept_handles():
                flags.append("유지(저장소)")
            if channels.is_blocked(r["handle"]):
                flags.append("차단")
            elif channels.is_repo_muted(r["handle"]):
                flags.append("muted(저장소)")
            if r["failures"]:
                flags.append(f"실패 {r['failures']}회")
            print(f"- {r['handle']} ({r['title'] or '-'}) 저장 {r['stored']}건"
                  + (f" [{', '.join(flags)}]" if flags else "") + (f" 메모: {r['note']}" if r.get("note") else ""))
        if channels.blocked:
            print("차단: " + ", ".join(b["handle"] for b in channels.blocked))
        if blocked_handles():
            print("차단(저장소 seeds/blocked.txt): " + ", ".join(sorted(blocked_handles())))
        if muted_handles():
            print("muted(저장소 seeds/muted.txt): " + ", ".join(sorted(muted_handles())))
        barred = active_exclusions(channels, app.now())
        if barred:
            print("재진입 금지: " + ", ".join(
                f"{h}({item.get('barred_until')}까지)" for h, item in sorted(barred.items())))
        return 0

    raw_items = list(args.handles)
    notes: Dict[str, str] = {}
    if args.file:
        with open(os.path.expanduser(args.file), encoding="utf-8") as fh:
            for line in fh:
                item, _, comment = line.partition("#")
                item = item.strip()
                if item:
                    raw_items.append(item)
                    if canonical_handle(item):
                        notes[canonical_handle(item)] = comment.strip()
    handles = []
    for raw in raw_items:
        h = canonical_handle(raw)
        if h is None:
            print(f"채널 주소를 이해하지 못했습니다: {raw} (공개 채널 @이름 또는 t.me/이름만 됩니다)")
            return 1
        handles.append(h)
    if not handles:
        print("채널을 하나 이상 적어 주세요.")
        return 1
    now_iso = epoch_to_iso(app.now())
    code = 0

    if action == "add":
        for h in handles:
            if channels.is_repo_blocked(h):
                print(f"- {h}: 저장소 차단 목록(seeds/blocked.txt)에 있습니다. "
                      "--force로도 추가할 수 없습니다. 차단을 풀려면 그 파일에서 줄을 지우고 커밋하세요.")
                code = 1
                continue
            if channels.is_repo_muted(h):
                print(f"- {h}: 저장소 muted 목록(seeds/muted.txt)에 있습니다. "
                      "--force로도 추가할 수 없습니다. 되살리려면 그 파일에서 줄을 지우고 커밋하세요.")
                code = 1
                continue
            if channels.get(h):
                print(f"- {h}: 이미 목록에 있습니다.")
                continue
            if channels.block_entry(h) and not args.force:
                print(f"- {h}: 차단 목록에 있습니다. `channels unblock {h}` 후 다시 추가하세요.")
                code = 1
                continue
            exclusion = active_exclusions(channels, app.now()).get(h)
            if exclusion and not args.force:
                print(f"- {h}: 자율 랭킹 제외 기간입니다 ({exclusion.get('barred_until')}까지). "
                      "소유자가 직접 되돌리려면 --force를 붙이세요.")
                code = 1
                continue
            active = len(channels.general_active())
            replace = canonical_handle(args.replace) if args.replace else None
            is_kept = bool(args.pin) or h in kept_handles()
            if not is_kept and active >= channels.settings["max_active"] and not replace:
                print(f"- {h}: 이미 일반 {active}개라 더 넣을 수 없습니다. `--replace <뺄 채널>`로 바꾸거나 먼저 빼세요.")
                code = 1
                continue
            title = None
            if not args.skip_check:
                try:
                    info = probe(app, h)
                except PageError as exc:
                    print(f"- {h}: 공개 미리보기를 읽지 못해 추가하지 않았습니다 ({exc.code}).")
                    code = 1
                    continue
                ratio = info["hangul_ratio"]
                if channels.settings["korean_only"] and (ratio is None or ratio < channels.settings["min_hangul_ratio"]):
                    shown = "글 없음" if ratio is None else f"{ratio:.0%}"
                    print(f"- {h}: 한국어 채널이 아닌 것 같아 추가하지 않았습니다 (한글 비중 {shown}). "
                          "확실하면 --skip-check로 추가하세요.")
                    code = 1
                    continue
                title = info["title"]
            if replace:
                old = channels.get(replace)
                if old is None:
                    print(f"- {replace}: 목록에 없어 바꿀 수 없습니다.")
                    code = 1
                    continue
                if channels.is_kept(old) and not args.force:
                    print(f"- {replace}: 유지 채널이라 --replace로 뺄 수 없습니다. "
                          "정말 빼려면 --force를 붙이세요.")
                    code = 1
                    continue
                channels.channels.remove(old)
                channels.data.setdefault("removed", []).append({"handle": replace, "at": now_iso,
                                                                "reason": f"replaced by {h}"})
                print(f"- {replace}: 뺐습니다.")
            if channels.block_entry(h):
                # --force on a locally blocked channel is the owner
                # unblocking it: remove the block so the channel is
                # not left blocked-and-listed (never collected/ranked).
                channels.data["blocked"] = [b for b in channels.blocked
                                            if b["handle"] != h]
                print(f"- {h}: 차단을 풀었습니다 (--force).")
            channels.channels.append({"handle": h, "enabled": True, "pinned": bool(args.pin),
                                      "flag": args.flag, "title": title,
                                      "note": args.note or notes.get(h) or None, "added_at": now_iso})
            channels.data["removed"] = [r for r in channels.data.get("removed", []) if r["handle"] != h]
            channels.data["exclusions"] = [
                r for r in channels.data.get("exclusions", []) if r.get("handle") != h]
            print(f"- {h}: 추가했습니다 ({title or '-'}). 다음 수집 때 최근 30일치를 가져옵니다.")
        channels.save()
        return code

    for h in handles:
        entry = channels.get(h)
        if action in ("remove", "block"):
            if entry is not None:
                if channels.is_kept(entry) and not args.force:
                    where = "고정" if entry.get("pinned") else "저장소 유지(seeds/kept.txt)"
                    print(f"- {h}: {where} 채널입니다. 빼려면 --force를 붙이세요.")
                    code = 1
                    continue
                channels.channels.remove(entry)
                channels.data.setdefault("removed", []).append({"handle": h, "at": now_iso, "reason": args.reason})
            if action == "block" and not channels.block_entry(h):
                channels.blocked.append({"handle": h, "reason": args.reason, "at": now_iso})
            if args.purge:
                store = app.store()
                store.db.execute("DELETE FROM messages WHERE handle=?", (h,))
                store.db.execute("DELETE FROM channel_state WHERE handle=?", (h,))
                store.db.commit()
                store.close()
            print(f"- {h}: {'차단했습니다' if action == 'block' else '뺐습니다'}"
                  + (" (저장된 글도 지움)" if args.purge else " (저장된 글은 30일 보관 후 지워짐)"))
        elif action == "unblock":
            before = len(channels.blocked)
            channels.data["blocked"] = [b for b in channels.blocked if b["handle"] != h]
            if channels.is_repo_blocked(h):
                print(f"- {h}: 저장소 차단 목록(seeds/blocked.txt)에 있어 로컬에서는 풀 수 없습니다. "
                      "그 파일에서 줄을 지우고 커밋하세요.")
                code = 1
            elif channels.is_repo_muted(h):
                print(f"- {h}: 저장소 muted 목록(seeds/muted.txt)에 있어 로컬에서는 풀 수 없습니다. "
                      "그 파일에서 줄을 지우고 커밋하세요.")
                code = 1
            else:
                print(f"- {h}: " + ("차단을 풀었습니다." if len(channels.blocked) < before else "차단 목록에 없습니다."))
        elif entry is None:
            print(f"- {h}: 목록에 없습니다.")
            code = 1
        elif action in ("enable", "pin") and h in channels.barred_handles():
            print(f"- {h}: 차단/muted 채널이라 {'다시 켤' if action == 'enable' else '고정할'} 수 없습니다. "
                  "먼저 차단을 푸세요 (저장소 목록이면 seeds 파일을 고쳐야 합니다).")
            code = 1
        elif action in ("enable", "disable"):
            if (action == "enable" and not entry["enabled"]
                    and not channels.is_kept(entry)
                    and len(channels.general_active()) >= channels.settings["max_active"]):
                print(f"- {h}: 이미 일반 최대 개수라 다시 켤 수 없습니다.")
                code = 1
                continue
            entry["enabled"] = action == "enable"
            if action == "enable" and entry.get("flag") == "muted":
                # The owner reviving a muted channel: it re-enters as provisional
                # and must earn primary back through the ranking.
                entry["flag"] = "provisional"
            print(f"- {h}: {'다시 수집합니다' if entry['enabled'] else '수집을 멈췄습니다'}"
                  + (f" [{entry.get('flag', 'primary')}]" if action == "enable" else "") + ".")
        elif action in ("pin", "unpin"):
            entry["pinned"] = action == "pin"
            if action == "pin":
                entry["pinned_at"] = now_iso
            else:
                entry.pop("pinned_at", None)
            if action == "unpin" and h in kept_handles():
                print(f"- {h}: 로컬 고정은 풀었지만 저장소 유지 목록(seeds/kept.txt)에 있어 "
                      "여전히 유지 채널입니다.")
            else:
                print(f"- {h}: {'고정했습니다' if entry['pinned'] else '고정을 풀었습니다'}.")
        elif action == "note":
            entry["note"] = args.note
            print(f"- {h}: 메모를 바꿨습니다.")
    channels.save()
    return code


def cmd_probe(app: App, args) -> int:
    h = canonical_handle(args.handle)
    if h is None:
        print("채널 주소를 이해하지 못했습니다.")
        return 1
    try:
        info = probe(app, h)
    except PageError as exc:
        print(f"{h}: 공개 미리보기를 읽지 못했습니다 ({exc.code}).")
        return 2
    if args.json:
        out(info)
        return 0
    ratio = info["hangul_ratio"]
    print(f"{h} ({info['title'] or '-'}): 첫 페이지 글 {info['posts_on_page']}건, 최신 {info['newest_post_kst']}, "
          f"한글 비중 {'-' if ratio is None else f'{ratio:.0%}'}")
    for s in info["sample"]:
        print(f"- {s['time_kst']} {s['text'][:120]!s} {s['url']}")
    return 0


# ---------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------

def parse_since(value: str) -> int:
    """`--since` reads an ISO 8601 time: 2026-12-12T11:00:00+09:00, ...Z, or a bare
    local time (2026-12-12 11:00, read as KST)."""
    text = str(value or "").strip()
    if not text:
        raise ValueError("--since needs a time like 2026-12-12T11:00:00+09:00")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"--since is not an ISO 8601 time: {value}") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=KST)
    return int(parsed.timestamp())


def cmd_post_text(app: App, args) -> int:
    """One post's text off its channel's public page (a forward's source).

    Read-only: nothing is stored. The page ending at the post is fetched
    through the same fetcher/parser as collection, so t.me is parsed in
    exactly one place. An unreadable or textless post answers empty text.
    """
    h = canonical_handle(args.handle)
    if h is None or int(args.post_id) <= 0:
        print("채널 주소나 글번호를 이해하지 못했습니다.")
        return 1
    try:
        page = fetch_page(app.get_fetcher(), h, before=int(args.post_id) + 1)
    except PageError as exc:
        out({"handle": h, "post_id": int(args.post_id), "text": "", "error": exc.code})
        return 0
    post = next((x for x in page.posts if x.post_id == int(args.post_id)), None)
    out({"handle": h, "post_id": int(args.post_id),
         "text": post.text if post else "",
         "hidden": bool(post.hidden) if post else False})
    return 0


def cmd_recent(app: App, args) -> int:
    store = app.store()
    since = app.now() - int(args.hours * 3600)
    updated_since = None
    if getattr(args, "since", None):
        # an explicit cut-off wins over the rolling window: the caller knows what it saw
        since = parse_since(args.since)
        updated_since = epoch_to_iso(since)
    handles = None
    if args.channel:
        handles = []
        for raw in args.channel:
            handle = canonical_handle(raw)
            if handle is None:
                print(f"--channel {raw}: 채널 주소를 이해하지 못했습니다.")
                store.close()
                return 1
            handles.append(handle)
    rows = store.query(since, handles, args.grep, args.limit, updated_since=updated_since,
                       dedup=args.dedup)
    titles = {h: s.get("title") for h, s in store.all_states().items()}
    store.close()
    if args.format == "json":
        out(rows)
    elif args.format == "jsonl":
        for r in rows:
            print(json.dumps(r, ensure_ascii=False))
    else:
        if not rows:
            print("해당 기간에 저장된 글이 없습니다.")
            return 0
        current = None
        for r in sorted(rows, key=lambda r: (r["handle"], -r["published_epoch"])):
            if r["handle"] != current:
                current = r["handle"]
                print(f"\n## {current} ({titles.get(current) or '-'})")
            text = r["text"].replace("\n", " ")
            if len(text) > args.chars:
                text = text[:args.chars] + "…"
            extra = []
            if r["forward_handle"] or r["forwarded"]:
                extra.append(f"전달: {r['forward_handle'] or r['forward_title'] or '?'}")
            if r["document_name"]:
                extra.append(f"첨부: {r['document_name']}")
            print(f"- {kst(r['published_epoch'])} {text or '(본문 없음)'}"
                  + (f" [{'; '.join(extra)}]" if extra else "") + f" {r['url']}")
    return 0


def cmd_stats(app: App, args) -> int:
    store = app.store()
    counts = store.counts()
    runs = store.last_runs(1)
    store.close()
    result = {"data_dir": app.home, "messages": counts["messages"], "oldest_kst": kst(counts["oldest_epoch"]),
              "newest_kst": kst(counts["newest_epoch"]), "per_channel": counts["per_channel"],
              "last_run": runs[0] if runs else None}
    if args.json:
        out(result)
    else:
        print(f"저장 위치: {app.home}")
        print(f"저장된 글 {result['messages']}건 ({result['oldest_kst']} ~ {result['newest_kst']}, 한국시간)")
        if runs:
            r = runs[0]
            print(f"마지막 수집: {r['started_at']} UTC, 상태 {r['status']}, 새 글 {r['new_posts']}건")
    return 0


def check_status(app: App) -> Dict[str, Any]:
    channels = app.channels()
    store = app.store()
    now = app.now()
    problems: List[str] = []
    runs = store.last_runs(1)
    last_ok = store.db.execute(
        "SELECT MAX(finished_at) FROM runs WHERE status IN ('ok','partial')").fetchone()[0]
    if not channels.active():
        problems.append("수집할 채널이 없습니다.")
    if last_ok is None:
        problems.append("성공한 수집 기록이 아직 없습니다.")
    else:
        age = now - int(datetime.strptime(last_ok, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())
        if age > STALE_AFTER_SECONDS:
            problems.append(f"마지막 성공 수집이 {age // 3600}시간 전입니다. 예약 실행을 확인하세요.")
    states = store.all_states()
    for c in channels.active():
        st = states.get(c["handle"], {})
        if int(st.get("consecutive_failures") or 0) >= FAILURE_ALERT_AFTER:
            problems.append(f"{c['handle']}: {st['consecutive_failures']}회 연속 실패 ({st.get('last_error')})")
        if st.get("pending_before_id") is not None or st.get("last_error") == "page_limit":
            problems.append(f"{c['handle']}: 저장 범위가 아직 완전하지 않습니다 (page_limit).")
        if st.get("last_error") == "run_deadline":
            problems.append(f"{c['handle']}: 제한 시간 안에 수집하지 못했습니다 (run_deadline).")
    counts = store.counts()
    limit = now - channels.settings["retention_days"] * 86400 - 3600
    if counts["oldest_epoch"] is not None and counts["oldest_epoch"] < limit:
        problems.append("보관 기간이 지난 글이 남아 있습니다. `prune`을 실행하세요.")
    store.close()
    return {"ok": not problems, "problems": problems, "last_run": runs[0] if runs else None,
            "active_channels": len(channels.active()), "messages": counts["messages"]}


def cmd_status(app: App, args) -> int:
    result = check_status(app)
    if args.json:
        out(result)
    elif result["ok"]:
        r = result["last_run"]
        print(f"정상: 채널 {result['active_channels']}개, 저장된 글 {result['messages']}건, "
              f"마지막 수집 {r['started_at'] if r else '-'} UTC")
    else:
        print("문제가 있습니다:")
        for p in result["problems"]:
            print(f"- {p}")
    return 0 if result["ok"] or not args.strict else 3


def cmd_review(app: App, args) -> int:
    store = app.store()
    report = review(store, app.channels(), app.now())
    store.close()
    if args.json:
        out(report)
    else:
        print(render_markdown(report))
    return 0


def _candidate_validator(app: App, channels: ChannelList):
    """Live public-page + Korean-only gate used identically by dry-run/auto."""
    def validate(candidate: Dict[str, Any]) -> Dict[str, Any]:
        try:
            info = probe(app, candidate["handle"])
        except PageError as exc:
            return {"ok": False, "reason": f"probe_failed:{exc.code}",
                    "hangul_ratio": None}
        ratio = info["hangul_ratio"]
        if channels.settings.get("korean_only", True) and (
                ratio is None or ratio < channels.settings.get("min_hangul_ratio", 0.3)):
            shown = "글 없음" if ratio is None else f"{ratio:.0%}"
            return {"ok": False, "title": info["title"],
                    "reason": f"korean_gate_failed:{shown}", "hangul_ratio": ratio}
        return {"ok": True, "title": info["title"], "hangul_ratio": ratio}
    return validate


def cmd_rank(app: App, args) -> int:
    """Heatseeker-style ranking.  Dry-run by default; --auto applies it."""
    auto = bool(getattr(args, "auto", False) or getattr(args, "apply", False))

    def build_and_maybe_apply():
        channels = app.channels()
        store = app.store()
        try:
            now = app.now()
            report = rank_channels(
                store, channels, now,
                candidate_validator=_candidate_validator(app, channels),
                deadline=now + args.deadline_minutes * 60, clock=app.clock)
        finally:
            store.close()
        changes = []
        log_path = None
        if auto:
            changes = apply_ranking(channels, report, now=now)
            log_path = append_decision_log(app.ranking_log_path, report, now, mode="auto")
        return report, changes, log_path

    try:
        if auto:
            try:
                # Same lock as hourly collection: channel state never changes
                # underneath a collection run.
                with RunLock(app.lock_path):
                    report, changes, log_path = build_and_maybe_apply()
            except LockBusy:
                print("수집이 실행 중이라 자율 랭킹 업데이트를 건너뜁니다.")
                return 0
        else:
            report, changes, log_path = build_and_maybe_apply()
    except RankingDeadline:
        # Nothing was applied: a half-selected plan would drop every
        # channel the greedy loop had not reached yet.
        print("후보 검증이 시간 제한을 넘겨 랭킹을 적용하지 않았습니다. "
              "다음 실행에서 다시 시도합니다.")
        return 2

    if args.json:
        out({**report, "applied": auto, "changes": changes, "log_path": log_path})
    else:
        print(render_ranking(report, applied=auto))
        if auto:
            print(f"결정 로그: {log_path}")
    return 0


def cmd_selftest(app: App, args) -> int:
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    suite = unittest.defaultTestLoader.discover(os.path.join(here, "tests"), top_level_dir=here)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    return 0 if result.wasSuccessful() else 1


# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tgcollect", description="공개 텔레그램 채널 수집기 (t.me/s 미리보기)")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--home", default=None, help="데이터 폴더 (기본: $TGCOLLECT_HOME 또는 <워크스페이스>/data/telegram-channel-collector)")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("run", help="한 번 수집하고 30일 지난 글을 지움 (예약 실행용)")
    s.add_argument("--channel", nargs="*", help="이 채널들만 수집")
    s.add_argument("--deadline-minutes", type=int, default=50)
    s.add_argument("--workers", type=int, default=WORKERS, help="동시에 읽을 채널 수 (기본 6)")
    s.add_argument("--no-prune", action="store_true")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("loop", help="예약 기능이 없을 때: 주기적으로 run 반복")
    s.add_argument("--interval", type=int, default=3600)
    s.add_argument("--channel", nargs="*")
    s.add_argument("--deadline-minutes", type=int, default=50)
    s.add_argument("--workers", type=int, default=WORKERS)
    s.add_argument("--no-prune", action="store_true")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_loop)

    s = sub.add_parser("prune", help="보관 기간 지난 글 삭제")
    s.set_defaults(func=cmd_prune)

    s = sub.add_parser("channels", help="채널 목록 보기·추가·빼기")
    s.add_argument("action", choices=["list", "add", "remove", "enable", "disable", "pin", "unpin",
                                      "block", "unblock", "note", "sync-seeds"])
    s.add_argument("handles", nargs="*", help="@이름, t.me/이름 또는 이름 (여러 개 가능)")
    s.add_argument("--file", help="한 줄에 채널 하나씩 적은 파일 (# 뒤는 메모)")
    s.add_argument("--replace", help="add: 이 채널을 빼고 그 자리에 추가")
    s.add_argument("--pin", action="store_true", help="add: 고정 채널로 추가 (점검에서 제외 제안 안 함)")
    s.add_argument("--flag", choices=list(CHANNEL_FLAGS), default="provisional",
                   help="add: 시작 플래그 (기본 provisional — 랭킹으로 primary를 얻음)")
    s.add_argument("--note", default=None)
    s.add_argument("--reason", default=None, help="remove/block 사유")
    s.add_argument("--purge", action="store_true", help="remove/block: 저장된 글도 바로 삭제")
    s.add_argument("--skip-check", action="store_true", help="add: 공개 페이지·한국어 확인 생략")
    s.add_argument("--force", action="store_true")
    s.add_argument("--push", action="store_true", help="sync-seeds: 충돌 해소 후 GitHub에 커밋·푸시")
    s.add_argument("--no-local", action="store_true", help="sync-seeds: 로컬 channels.json 병합 생략")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_channels)

    s = sub.add_parser("probe", help="채널 첫 페이지만 읽어 확인 (저장 안 함)")
    s.add_argument("handle")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_probe)

    s = sub.add_parser("post-text", help="공개 페이지에서 글 하나의 본문 읽기 (저장 안 함)")
    s.add_argument("handle")
    s.add_argument("post_id", type=int)
    s.set_defaults(func=cmd_post_text)
    s = sub.add_parser("recent", help="저장된 글 읽기")
    s.add_argument("--hours", type=float, default=24)
    s.add_argument("--since", default=None,
                   help="이 시각(ISO 8601, 예: 2026-12-12T11:00:00+09:00) 이후 새 글·수정된 글만. --hours보다 우선")
    s.add_argument("--channel", nargs="*")
    s.add_argument("--grep", help="본문·첨부 이름에 이 단어가 있는 글만")
    s.add_argument("--limit", type=int, default=300)
    s.add_argument("--chars", type=int, default=300, help="md 출력에서 글당 최대 글자 수")
    s.add_argument("--format", choices=["md", "json", "jsonl"], default="md")
    s.add_argument("--dedup", action="store_true",
                   help="같은 원본 글(포워드·복붙 포함)은 대표 1건만 — 원본 우선, 없으면 가장 먼저 발행된 글")
    s.set_defaults(func=cmd_recent)

    s = sub.add_parser("stats", help="저장 현황")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_stats)

    s = sub.add_parser("status", help="수집이 제대로 도는지 점검")
    s.add_argument("--strict", action="store_true", help="문제가 있으면 종료 코드 3")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("review", help="최근 14일 기준 채널 점검과 추가 후보")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_review)

    s = sub.add_parser("rank", help="Heatseeker식 14일 규칙·고유 콘텐츠 자율 랭킹 (기본 미리보기)")
    s.add_argument("--auto", action="store_true",
                   help="확인 없이 제외·후보 추가·플래그 변경을 적용하고 결정 로그 기록")
    s.add_argument("--apply", action="store_true", help="--auto의 이전 이름")
    s.add_argument("--deadline-minutes", type=int, default=20,
                   help="후보 검증 시간 제한 (넘기면 아무것도 적용하지 않음, 기본 20)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_rank)

    s = sub.add_parser("selftest", help="내장 테스트 실행 (네트워크 없이)")
    s.set_defaults(func=cmd_selftest)
    return p


def main(argv: Optional[List[str]] = None, app: Optional[App] = None) -> int:
    args = build_parser().parse_args(argv)
    if app is None:
        app = App(os.path.expanduser(args.home) if args.home else default_home())
    try:
        return args.func(app, args)
    except ValueError as exc:
        print(f"설정 오류: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
