"""Regression tests for the code-review fixes: repo block/mute lists,
normalisation, Korean-gate kept inactivity, --since, deadline, apply
isolation, CLI lock/typos, and post-text."""

import contextlib
import io
import json
import os
import tempfile
import unittest

from tgcollect.cli import App, main
from tgcollect.collector import RunLock, collect_channel, run_collection
from tgcollect.fetch import FetchError, parse_proxy_url
from tgcollect.parser import Post, epoch_to_iso, iso_to_epoch
from tgcollect.ranking import RankingDeadline, apply_ranking, rank_channels
from tgcollect.review import review
from tgcollect.store import (ChannelList, Store, blocked_handles,
                             muted_handles)

from .helpers import BASE, Clock, FakeFetcher, make_posts

DAY = 86400
KO = "반도체 업황과 수출 데이터를 정리했습니다. 메모리 가격이 오릅니다. " * 2


def cli(app, *argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = main(list(argv), app=app)
    return code, buf.getvalue()


class RepoListsTest(unittest.TestCase):
    def test_owner_block_and_mute_ship_with_repo(self):
        self.assertEqual(blocked_handles(), {
            "butler_works", "hibulls", "ked_epic_ai",
            "awake_realtimecheck", "chartbooknews", "chartbookx",
            "btcpentagon",
        })
        self.assertEqual(muted_handles(), {"stocknews24h"})

    def test_blocked_entry_in_channels_is_neutralised(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "channels.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"channels": [
                    {"handle": "butler_works", "enabled": True, "pinned": True},
                    {"handle": "stocknews24h", "enabled": True, "flag": "primary"},
                    {"handle": "good_one", "enabled": True},
                ], "blocked": [{"handle": "@Good_Two"}]}, fh)
            channels = ChannelList(path)
            by_handle = {c["handle"]: c for c in channels.channels}
            self.assertFalse(by_handle["butler_works"]["enabled"])
            self.assertFalse(by_handle["stocknews24h"]["enabled"])
            self.assertEqual(by_handle["stocknews24h"]["flag"], "muted")
            self.assertEqual([c["handle"] for c in channels.active()], ["good_one"])
            self.assertTrue(channels.is_blocked("good_two"))   # normalised
            self.assertFalse(channels.is_kept(by_handle["butler_works"]))

    def test_validate_normalises_and_dedupes(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels = ChannelList(os.path.join(tmp, "channels.json"))
            channels.data["blocked"] = [
                {"handle": "@Foo_Bar", "reason": "first"},
                {"handle": "t.me/foo_bar", "reason": "dupe"},
                "Bare_Name",
            ]
            channels.data["removed"] = [
                {"handle": "gone", "at": epoch_to_iso(BASE - 40 * DAY)},
                {"handle": "@GONE", "at": "2025-12-05T09:00:00+09:00"},
            ]
            channels.data["exclusions"] = [{
                "handle": "Barred_One",
                "barred_until": "2027-01-09T04:12:07+09:00",
            }]
            channels.validate()
            self.assertEqual([b["handle"] for b in channels.blocked],
                             ["foo_bar", "bare_name"])
            self.assertEqual(channels.blocked[0]["reason"], "first")
            self.assertEqual(len(channels.data["removed"]), 1)
            self.assertEqual(channels.data["removed"][0]["at"],
                             epoch_to_iso(iso_to_epoch("2025-12-05T09:00:00+09:00")))
            self.assertEqual(channels.exclusions[0]["handle"], "barred_one")
            self.assertEqual(channels.exclusions[0]["barred_until"],
                             epoch_to_iso(iso_to_epoch("2027-01-09T04:12:07+09:00")))

    def test_invalid_barred_until_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels = ChannelList(os.path.join(tmp, "channels.json"))
            channels.data["exclusions"] = [
                {"handle": "barred_one", "barred_until": "next week"}]
            with self.assertRaises(ValueError):
                channels.validate()

    def test_iso_to_epoch_accepts_offsets(self):
        self.assertEqual(iso_to_epoch("2026-12-15T09:00:00+09:00"),
                         iso_to_epoch("2026-12-15T00:00:00Z"))


class SinceTest(unittest.TestCase):
    def test_unchanged_reread_does_not_resurface(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(os.path.join(tmp, "m.sqlite3"))
            posts = make_posts(5, BASE - 10 * DAY, 3600, KO)
            fetcher = FakeFetcher({"chan_a": posts})
            collect_channel(store, fetcher, "chan_a", 30, BASE)
            # an hour later, same page again: nothing changed
            r = collect_channel(store, fetcher, "chan_a", 30, BASE + 3600)
            self.assertEqual((r.new, r.updated), (0, 0))
            rows = store.query(BASE + 1800, updated_since=epoch_to_iso(BASE + 1800))
            self.assertEqual(rows, [])
            # an edit does resurface, and only the edited post
            posts[-1]["text"] = "고친 본문입니다. " + KO
            r = collect_channel(store, fetcher, "chan_a", 30, BASE + 7200)
            self.assertEqual(r.updated, 1)
            rows = store.query(BASE + 1800, updated_since=epoch_to_iso(BASE + 1800))
            self.assertEqual([row["post_id"] for row in rows], [5])
            store.close()


class RankingBlockedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "m.sqlite3"))
        self.channels = ChannelList(os.path.join(self.tmp.name, "channels.json"))
        from tgcollect.ranking import observation_window
        self.win = observation_window(BASE)
        self.start = self.win["start"] + 3600

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def add(self, handle, posts=10, **kwargs):
        self.channels.channels.append({"handle": handle, **kwargs})
        self.channels.validate()
        self.store.save_state({
            "handle": handle, "title": handle, "newest_post_id": 1,
            "covered_since": self.win["start"] - DAY,
            "consecutive_failures": 0, "last_success_at": epoch_to_iso(BASE),
            "last_attempt_at": None, "last_error": None})
        self.store.upsert_posts([
            Post(handle=handle, post_id=i + 1,
                 published_at=epoch_to_iso(self.start + i * 3600),
                 text=f"{handle} 고유{i} " + KO, links=[])
            for i in range(posts)], BASE)

    def test_blocked_entry_not_contender_or_candidate(self):
        self.add("good")
        self.add("butler_works", posts=20, pinned=True)     # repo-blocked
        self.add("local_blocked", posts=20)
        self.channels.blocked.append({"handle": "local_blocked"})
        self.channels.validate()
        # forwards pointing at blocked/muted origins
        self.store.upsert_posts([
            Post(handle="good", post_id=900 + i,
                 published_at=epoch_to_iso(self.start + i),
                 text="전달 글 " + KO, links=[], forwarded=True,
                 forward_handle=origin, forward_post_id=1,
                 forward_title=origin)
            for i, origin in enumerate(
                ("hibulls", "stocknews24h", "fresh_src"))], BASE)
        report = rank_channels(self.store, self.channels, BASE)
        self.assertEqual([s["handle"] for s in report["selected"]],
                         ["good", "fresh_src"])
        self.assertEqual(report["drops"], [])
        self.assertEqual({b["handle"] for b in report["blocked"]},
                         {"butler_works", "local_blocked"})
        self.assertEqual([c["handle"] for c in report["candidates"]],
                         ["fresh_src"])
        # apply must not re-enable the blocked entries either
        apply_ranking(self.channels, report, now=BASE)
        by_handle = {c["handle"]: c for c in self.channels.channels}
        self.assertFalse(by_handle["butler_works"]["enabled"])
        self.assertFalse(by_handle["local_blocked"]["enabled"])

    def test_kept_inactivity_deferred_when_gate_skips(self):
        # A kept channel the Korean gate keeps skipping stores nothing,
        # so a low stored count must not read as inactivity.
        self.add("tnbfolio", posts=3, pinned=True)
        self.add("good")
        st = self.store.state("tnbfolio")
        st["last_error"] = "not_korean (hangul 5%)"
        st["last_success_at"] = epoch_to_iso(self.win["start"])
        self.store.save_state(st)
        report = rank_channels(self.store, self.channels, BASE)
        self.assertIn("tnbfolio", [s["handle"] for s in report["selected"]])
        self.assertEqual(report["drops"], [])
        # Once collection succeeds after the window, judgement resumes.
        st["last_error"] = None
        st["last_success_at"] = epoch_to_iso(BASE)
        self.store.save_state(st)
        report = rank_channels(self.store, self.channels, BASE)
        self.assertEqual([(d["handle"], d["drop_kind"]) for d in report["drops"]],
                         [("tnbfolio", "kept_inactive")])

    def test_candidate_deadline_aborts_plan(self):
        self.channels.settings["max_active"] = 2
        self.add("good")
        self.store.upsert_posts([
            Post(handle="good", post_id=900,
                 published_at=epoch_to_iso(self.start),
                 text="전달 글 " + KO, links=[], forwarded=True,
                 forward_handle="fresh_src", forward_post_id=1,
                 forward_title="fresh_src")], BASE)
        with self.assertRaises(RankingDeadline):
            rank_channels(self.store, self.channels, BASE,
                          candidate_validator=lambda c: {"ok": True},
                          deadline=BASE - 1, clock=lambda: float(BASE))

    def test_review_never_suggests_dropping_repo_kept(self):
        self.add("hanachina", posts=1)          # repo-kept, no local pin
        self.add("quiet_one", posts=1)
        report = review(self.store, self.channels, BASE)
        drop = [d["handle"] for d in report["drop_suggestions"]]
        self.assertNotIn("hanachina", drop)
        self.assertIn("quiet_one", drop)


class CollectorFixesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "m.sqlite3"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_deadline_checked_between_pages(self):
        posts = make_posts(100, BASE - 60, 60, KO)
        fetcher = FakeFetcher({"chan_a": posts})
        clock = Clock(BASE)
        real_get = fetcher.get

        def slow_get(url):
            clock.now += 600                    # each page takes 10 minutes
            return real_get(url)

        fetcher.get = slow_get
        channels = ChannelList(os.path.join(self.tmp.name, "channels.json"))
        channels.channels.append({"handle": "chan_a"})
        channels.validate()
        summary = run_collection(self.store, channels, fetcher, now=BASE,
                                 deadline_seconds=1500, clock=clock, workers=1)
        detail = summary["detail"]["chan_a"]
        self.assertEqual((detail["status"], detail["error"]),
                         ("skipped", "run_deadline"))
        self.assertLess(detail["pages"], 5)     # stopped mid-walk
        count = self.store.db.execute(
            "SELECT COUNT(*) FROM messages WHERE handle='chan_a'").fetchone()[0]
        self.assertEqual(count, 0)              # partial pages discarded

    def test_apply_failure_isolated_to_one_channel(self):
        channels = ChannelList(os.path.join(self.tmp.name, "channels.json"))
        channels.channels.extend([{"handle": "chan_a"}, {"handle": "chan_b"}])
        channels.validate()
        fetcher = FakeFetcher({
            "chan_a": make_posts(5, BASE - 60, 60, KO),
            "chan_b": make_posts(5, BASE - 60, 60, KO)})
        real_upsert = self.store.upsert_posts

        def broken_upsert(posts, seen_at):
            posts = list(posts)
            if posts and posts[0].handle == "chan_a":
                raise RuntimeError("boom")
            return real_upsert(posts, seen_at)

        self.store.upsert_posts = broken_upsert
        summary = run_collection(self.store, channels, fetcher, now=BASE,
                                 clock=Clock(BASE), workers=1)
        self.assertEqual(summary["status"], "partial")
        self.assertEqual(summary["detail"]["chan_a"]["status"], "failed")
        self.assertIn("internal", summary["detail"]["chan_a"]["error"])
        self.assertEqual(summary["detail"]["chan_b"]["status"], "ok")
        self.assertEqual(self.store.state("chan_a")["consecutive_failures"], 1)
        runs = self.store.last_runs(1)
        self.assertEqual(runs[0]["status"], "partial")   # run record finished


class CliFixesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = Clock(BASE)
        self.fetcher = FakeFetcher({
            "ko_one": make_posts(10, BASE - 600, 3600, KO),
            "hanachina": make_posts(10, BASE - 600, 3600, KO),
        })
        self.app = App(self.tmp.name, fetcher=self.fetcher, clock=self.clock)

    def tearDown(self):
        self.tmp.cleanup()

    def test_repo_blocked_add_refused_even_with_force(self):
        for handle in ("butler_works", "hibulls", "stocknews24h"):
            code, text = cli(self.app, "channels", "add", handle,
                             "--skip-check", "--force")
            self.assertEqual(code, 1, handle)
            self.assertIn("seeds/", text)
        code, text = cli(self.app, "channels", "unblock", "hibulls")
        self.assertEqual(code, 1)
        self.assertIn("seeds/blocked.txt", text)

    def test_local_block_force_add_unblocks(self):
        cli(self.app, "channels", "block", "ko_one", "--reason", "광고")
        code, _ = cli(self.app, "channels", "add", "ko_one")
        self.assertEqual(code, 1)
        code, text = cli(self.app, "channels", "add", "ko_one", "--force")
        self.assertEqual(code, 0, text)
        channels = ChannelList(self.app.channels_path)
        self.assertEqual(channels.blocked, [])
        self.assertEqual([c["handle"] for c in channels.active()], ["ko_one"])

    def test_repo_kept_remove_and_block_need_force(self):
        cli(self.app, "channels", "add", "hanachina")
        code, text = cli(self.app, "channels", "remove", "hanachina")
        self.assertEqual(code, 1)
        self.assertIn("seeds/kept.txt", text)
        code, _ = cli(self.app, "channels", "block", "hanachina")
        self.assertEqual(code, 1)
        code, _ = cli(self.app, "channels", "remove", "hanachina", "--force")
        self.assertEqual(code, 0)

    def test_run_channel_typo_fails(self):
        cli(self.app, "channels", "add", "ko_one")
        code, text = cli(self.app, "run", "--channel", "ko_on")
        self.assertEqual(code, 1)
        self.assertIn("ko_on", text)
        code, _ = cli(self.app, "run", "--channel", "ko_one")
        self.assertEqual(code, 0)

    def test_channels_edit_takes_run_lock(self):
        with RunLock(self.app.lock_path):
            code, text = cli(self.app, "channels", "add", "ko_one")
            self.assertEqual(code, 1)
            self.assertIn("실행 중", text)
            code, _ = cli(self.app, "channels", "list")   # read-only: fine
            self.assertEqual(code, 0)
        self.assertEqual(ChannelList(self.app.channels_path).channels, [])

    def test_post_text(self):
        code, text = cli(self.app, "post-text", "ko_one", "10")
        self.assertEqual(code, 0)
        row = json.loads(text)
        self.assertEqual(row["handle"], "ko_one")
        self.assertIn("반도체", row["text"])
        code, text = cli(self.app, "post-text", "ko_one", "999")
        self.assertEqual(json.loads(text)["text"], "")
        self.fetcher.fail["ko_one"] = "preview_unavailable"
        code, text = cli(self.app, "post-text", "ko_one", "10")
        row = json.loads(text)
        self.assertEqual((row["text"], row["error"]), ("", "preview_unavailable"))
        code, _ = cli(self.app, "post-text", "bad-name", "10")
        self.assertEqual(code, 1)


class ProxyErrorTest(unittest.TestCase):
    def test_proxy_error_carries_no_credentials(self):
        for raw in ("http://user:s3cret@:8080", "http://user:s3cret@host:notaport"):
            with self.assertRaises(FetchError) as ctx:
                parse_proxy_url(raw)
            self.assertNotIn("s3cret", str(ctx.exception))
            self.assertNotIn("user", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
