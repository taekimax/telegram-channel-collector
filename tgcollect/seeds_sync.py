"""Chronological seed-list sync and cross-platform conflict resolution.

Seed files (``seeds/kept.txt``, ``seeds/blocked.txt``, ``seeds/muted.txt``)
let multiple platforms / agents share channel decisions through GitHub.
Each entry can carry an ISO-8601 UTC decision timestamp in its comment:

    handle  # @2026-12-16T09:23:55Z | reason

When two platforms edit seed lists concurrently or a local ``channels.json``
decision conflicts with a repo seed list, ``resolve_seed_conflicts`` resolves
every handle by **latest decision timestamp** (chronological order), with
``blocked > muted > kept`` as the tie-breaker for identical timestamps.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .parser import canonical_handle
from .store import epoch_to_iso, iso_to_epoch

SEED_FILES: Dict[str, str] = {
    "kept": "kept.txt",
    "blocked": "blocked.txt",
    "muted": "muted.txt",
}
TIE_PRIORITY: Dict[str, int] = {
    "blocked": 3,
    "muted": 2,
    "kept": 1,
}

_AT_TS_RE = re.compile(r"@(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)")
_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_CONFLICT_MARKER_RE = re.compile(r"^(?:<<<<<<<|=======|>>>>>>>)(?:\s.*)?$")


def default_seeds_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "seeds"


def parse_decision_epoch(comment: str) -> int:
    """Extract UTC decision epoch from a seed comment (0 if undated)."""
    if not comment:
        return 0
    m = _AT_TS_RE.search(comment)
    if m:
        try:
            return iso_to_epoch(m.group(1))
        except (TypeError, ValueError):
            pass
    m_date = _DATE_RE.search(comment)
    if m_date:
        try:
            dt = datetime.strptime(m_date.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            pass
    return 0


def format_seed_line(handle: str, epoch: int, note: str = "") -> str:
    ts = epoch_to_iso(epoch) if epoch > 0 else epoch_to_iso(int(datetime.now(timezone.utc).timestamp()))
    clean_note = note.strip().lstrip("#").strip()
    clean_note = _AT_TS_RE.sub("", clean_note).strip(" |—-")
    if clean_note:
        return f"{handle:<22s} # @{ts} | {clean_note}"
    return f"{handle:<22s} # @{ts}"


@dataclass
class SeedEntry:
    kind: str
    handle: str
    epoch: int
    raw_line: str
    comment: str


def _read_seed_file(path: Path, kind: str) -> Tuple[List[str], List[SeedEntry]]:
    """Return (header_lines, entries). Strips git conflict markers if present."""
    if not path.exists():
        return [], []
    raw_lines = path.read_text(encoding="utf-8").splitlines()
    header: List[str] = []
    entries: List[SeedEntry] = []
    in_body = False
    for raw in raw_lines:
        if _CONFLICT_MARKER_RE.match(raw):
            continue
        stripped = raw.strip()
        if not in_body and (not stripped or stripped.startswith("#")):
            header.append(raw)
            continue
        in_body = True
        if not stripped or stripped.startswith("#"):
            continue
        code, _, comment = raw.partition("#")
        handle = canonical_handle(code.strip())
        if not handle:
            continue
        entries.append(
            SeedEntry(
                kind=kind,
                handle=handle,
                epoch=parse_decision_epoch(comment),
                raw_line=raw,
                comment=comment.strip(),
            )
        )
    return header, entries


def resolve_seed_conflicts(
    seeds_dir: Optional[Path] = None,
    local_channels: Any = None,
) -> Dict[str, Any]:
    """Resolve conflicts across ``kept.txt``, ``blocked.txt``, and ``muted.txt``
    by latest decision timestamp. Optionally merges newer local ``channels.json``
    block/pin decisions before resolving.
    """
    sdir = Path(seeds_dir) if seeds_dir is not None else default_seeds_dir()
    sdir.mkdir(parents=True, exist_ok=True)

    headers: Dict[str, List[str]] = {}
    candidates: Dict[str, List[SeedEntry]] = {}

    for kind, fname in SEED_FILES.items():
        hdr, entries = _read_seed_file(sdir / fname, kind)
        headers[kind] = hdr
        for e in entries:
            candidates.setdefault(e.handle, []).append(e)

    if local_channels is not None:
        for b in getattr(local_channels, "blocked", []) or []:
            h = canonical_handle(str(b.get("handle", ""))) if isinstance(b, dict) else None
            if not h:
                continue
            try:
                ep = iso_to_epoch(str(b["at"])) if b.get("at") else 0
            except (TypeError, ValueError):
                ep = 0
            reason = str(b.get("reason") or "로컬 차단 동기화")
            candidates.setdefault(h, []).append(
                SeedEntry(
                    kind="blocked",
                    handle=h,
                    epoch=ep,
                    raw_line=format_seed_line(h, ep, reason),
                    comment=reason,
                )
            )
        for c in getattr(local_channels, "channels", []) or []:
            if not isinstance(c, dict) or not c.get("pinned"):
                continue
            h = canonical_handle(str(c.get("handle", "")))
            if not h:
                continue
            ts_str = c.get("pinned_at") or c.get("added_at")
            try:
                ep = iso_to_epoch(str(ts_str)) if ts_str else 0
            except (TypeError, ValueError):
                ep = 0
            note = str(c.get("note") or c.get("title") or "로컬 고정 동기화")
            candidates.setdefault(h, []).append(
                SeedEntry(
                    kind="kept",
                    handle=h,
                    epoch=ep,
                    raw_line=format_seed_line(h, ep, note),
                    comment=note,
                )
            )

    winners: Dict[str, List[SeedEntry]] = {k: [] for k in SEED_FILES}
    conflicts_resolved: List[Dict[str, Any]] = []

    for h, entries in candidates.items():
        # Deterministic sort: latest epoch first, then tie priority (blocked > muted > kept)
        best = max(entries, key=lambda e: (e.epoch, TIE_PRIORITY[e.kind]))
        winners[best.kind].append(best)
        distinct_kinds = {e.kind for e in entries}
        if len(distinct_kinds) > 1:
            conflicts_resolved.append(
                {
                    "handle": h,
                    "winner": best.kind,
                    "winner_at": epoch_to_iso(best.epoch) if best.epoch > 0 else None,
                    "losers": sorted(distinct_kinds - {best.kind}),
                }
            )

    changed_files: List[str] = []
    for kind, fname in SEED_FILES.items():
        p = sdir / fname
        old_text = p.read_text(encoding="utf-8") if p.exists() else ""
        lines = list(headers[kind])
        if lines and lines[-1].strip():
            lines.append("")
        for e in winners[kind]:
            lines.append(e.raw_line)
        new_text = "\n".join(lines).rstrip() + "\n"
        if new_text != old_text:
            p.write_text(new_text, encoding="utf-8")
            changed_files.append(fname)

    return {
        "changed_files": changed_files,
        "conflicts_resolved": conflicts_resolved,
        "counts": {k: len(v) for k, v in winners.items()},
    }


def sync_and_push_seeds(
    repo_dir: Optional[Path] = None,
    local_channels: Any = None,
) -> Dict[str, Any]:
    """Resolve seed conflicts chronologically, rebase with remote if needed
    (auto-resolving any ``seeds/`` merge conflicts by timestamp), commit if
    changed, and push to ``origin``.
    """
    rdir = Path(repo_dir) if repo_dir is not None else default_seeds_dir().parent
    sdir = rdir / "seeds"

    def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args],
            cwd=str(rdir),
            text=True,
            capture_output=True,
            check=check,
        )

    pre = resolve_seed_conflicts(seeds_dir=sdir, local_channels=local_channels)

    # Check if there is anything in seeds/ to commit before pulling
    status_before = _git("status", "--porcelain", "seeds/").stdout.strip()
    if status_before:
        _git("add", "seeds/")
        _git("commit", "-m", "채널 시드 목록 결정 시각순 동기화")

    # Pull/rebase from origin and auto-resolve any seeds/ conflict chronologically
    pull = _git("pull", "--rebase", "origin", "HEAD", check=False)
    if pull.returncode != 0:
        unmerged = _git("diff", "--name-only", "--diff-filter=U", check=False).stdout.splitlines()
        if unmerged and all(f.startswith("seeds/") for f in unmerged):
            post = resolve_seed_conflicts(seeds_dir=sdir, local_channels=local_channels)
            pre["conflicts_resolved"].extend(post["conflicts_resolved"])
            _git("add", "seeds/")
            cont = _git("rebase", "--continue", check=False)
            if cont.returncode != 0:
                _git("rebase", "--abort", check=False)
                raise RuntimeError(f"git rebase --continue failed: {cont.stderr.strip()}")
        else:
            _git("rebase", "--abort", check=False)
            raise RuntimeError(f"git pull --rebase failed: {pull.stderr.strip() or pull.stdout.strip()}")

    # Final chronological pass after rebase
    post_final = resolve_seed_conflicts(seeds_dir=sdir, local_channels=local_channels)
    pre["conflicts_resolved"].extend(post_final["conflicts_resolved"])
    if _git("status", "--porcelain", "seeds/").stdout.strip():
        _git("add", "seeds/")
        _git("commit", "-m", "채널 시드 충돌 결정 시각순 해소")

    ahead = _git("rev-list", "--count", "@{u}..HEAD", check=False)
    pushed = False
    if ahead.returncode == 0 and int(ahead.stdout.strip() or "0") > 0:
        _git("push", "origin", "HEAD")
        pushed = True

    return {
        "pushed": pushed,
        "changed_files": sorted(set(pre["changed_files"] + post_final["changed_files"])),
        "conflicts_resolved": pre["conflicts_resolved"],
    }
