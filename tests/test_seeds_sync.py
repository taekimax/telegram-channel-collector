"""Tests for chronological seed-list conflict resolution across platforms."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tgcollect.seeds_sync import resolve_seed_conflicts
from tgcollect.store import ChannelList


class SeedsSyncTests(unittest.TestCase):
    def test_newer_block_wins_over_older_keep(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td)
            (sdir / "kept.txt").write_text(
                "# header\nalpha  # @2026-12-15T10:00:00Z | kept earlier\n",
                encoding="utf-8",
            )
            (sdir / "blocked.txt").write_text(
                "# header\nalpha  # @2026-12-16T09:23:55Z | blocked later\n",
                encoding="utf-8",
            )
            (sdir / "muted.txt").write_text("# header\n", encoding="utf-8")

            res = resolve_seed_conflicts(seeds_dir=sdir)
            self.assertEqual(len(res["conflicts_resolved"]), 1)
            self.assertEqual(res["conflicts_resolved"][0]["winner"], "blocked")
            self.assertNotIn("alpha", (sdir / "kept.txt").read_text(encoding="utf-8"))
            self.assertIn("alpha", (sdir / "blocked.txt").read_text(encoding="utf-8"))

    def test_newer_keep_wins_over_older_block(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td)
            (sdir / "kept.txt").write_text(
                "# header\nbeta  # @2026-12-16T12:00:00Z | re-kept\n",
                encoding="utf-8",
            )
            (sdir / "blocked.txt").write_text(
                "# header\nbeta  # @2026-12-15T08:00:00Z | old block\n",
                encoding="utf-8",
            )
            (sdir / "muted.txt").write_text("# header\n", encoding="utf-8")

            res = resolve_seed_conflicts(seeds_dir=sdir)
            self.assertEqual(res["conflicts_resolved"][0]["winner"], "kept")
            self.assertIn("beta", (sdir / "kept.txt").read_text(encoding="utf-8"))
            self.assertNotIn("beta", (sdir / "blocked.txt").read_text(encoding="utf-8"))

    def test_strips_git_conflict_markers_and_picks_latest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td)
            (sdir / "kept.txt").write_text("# header\n", encoding="utf-8")
            (sdir / "muted.txt").write_text("# header\n", encoding="utf-8")
            (sdir / "blocked.txt").write_text(
                "# header\n"
                "<<<<<<< HEAD\n"
                "gamma  # @2026-12-16T01:00:00Z | platform A\n"
                "=======\n"
                "gamma  # @2026-12-16T05:00:00Z | platform B\n"
                ">>>>>>> origin/main\n",
                encoding="utf-8",
            )

            resolve_seed_conflicts(seeds_dir=sdir)
            text = (sdir / "blocked.txt").read_text(encoding="utf-8")
            self.assertNotIn("<<<<<<<", text)
            self.assertIn("platform B", text)
            self.assertNotIn("platform A", text)

    def test_local_newer_block_overrides_repo_kept(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td) / "seeds"
            sdir.mkdir()
            (sdir / "kept.txt").write_text(
                "# header\ndelta  # @2026-12-13T00:00:00Z | kept\n",
                encoding="utf-8",
            )
            (sdir / "blocked.txt").write_text("# header\n", encoding="utf-8")
            (sdir / "muted.txt").write_text("# header\n", encoding="utf-8")

            cpath = Path(td) / "channels.json"
            cpath.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "settings": {},
                        "channels": [],
                        "blocked": [{"handle": "delta", "at": "2026-12-16T09:24:00Z", "reason": "owner block"}],
                        "removed": [],
                        "exclusions": [],
                    }
                ),
                encoding="utf-8",
            )
            cl = ChannelList(str(cpath))
            res = resolve_seed_conflicts(seeds_dir=sdir, local_channels=cl)
            self.assertEqual(res["conflicts_resolved"][0]["winner"], "blocked")
            self.assertNotIn("delta", (sdir / "kept.txt").read_text(encoding="utf-8"))
            self.assertIn("delta", (sdir / "blocked.txt").read_text(encoding="utf-8"))
            self.assertIn("@2026-12-16T09:24:00Z", (sdir / "blocked.txt").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
