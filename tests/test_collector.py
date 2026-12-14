import os
from unittest.mock import patch
from tgcollect.cli import App, main
import tempfile
import unittest

from tgcollect.collector import LockBusy, RunLock, collect_channel, hangul_ratio, run_collection
from tgcollect.store import ChannelList, Store

from .helpers import BASE, Clock, FakeFetcher, make_posts

DAY = 86400


class CollectorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "m.sqlite3"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def count(self, handle="chan_a"):
        return self.store.db.execute("SELECT COUNT(*) FROM messages WHERE handle=?", (handle,)).fetchone()[0]

    def test_backfill_keeps_only_30_days(self):
        posts = make_posts(100, BASE - 60, DAY // 2)  # 50 days of posts, two per day
        fetcher = FakeFetcher({"chan_a": posts})
        r = collect_channel(self.store, fetcher, "chan_a", 30, BASE)
        self.assertEqual(r.status, "ok")
        expected = sum(1 for p in posts if p["epoch"] >= BASE - 30 * DAY)
        self.assertEqual(self.count(), expected)
        # stops once a page reaches past the cutoff: 100 posts / 20 per page, 61 in window -> 4 pages
        self.assertEqual(r.pages, 4)
        st = self.store.state("chan_a")
        self.assertEqual(st["newest_post_id"], 100)
        self.assertEqual(st["covered_since"], BASE - 30 * DAY)

    def test_incremental_reads_only_new_pages(self):
        posts = make_posts(100, BASE - 3600, 600)
        fetcher = FakeFetcher({"chan_a": posts})
        collect_channel(self.store, fetcher, "chan_a", 30, BASE)
        fetcher.requests.clear()
        posts.extend({"id": 100 + i, "epoch": BASE + i * 60, "text": "새 글"} for i in range(1, 6))
        r = collect_channel(self.store, fetcher, "chan_a", 30, BASE + 3600)
        self.assertEqual((r.status, r.new, r.pages), ("ok", 5, 1))
        self.assertEqual(self.store.state("chan_a")["newest_post_id"], 105)

    def test_incremental_spanning_pages(self):
        posts = make_posts(30, BASE - 3600, 60)
        fetcher = FakeFetcher({"chan_a": posts})
        collect_channel(self.store, fetcher, "chan_a", 30, BASE)
        posts.extend({"id": 30 + i, "epoch": BASE + i, "text": "새 글"} for i in range(1, 46))
        r = collect_channel(self.store, fetcher, "chan_a", 30, BASE + 3600)
        self.assertEqual(r.new, 45)
        self.assertEqual(r.pages, 3)
        self.assertEqual(self.count(), 75)

    def test_edit_updates_text(self):
        posts = make_posts(5, BASE - 100, 10)
        fetcher = FakeFetcher({"chan_a": posts})
        collect_channel(self.store, fetcher, "chan_a", 30, BASE)
        posts[-1]["text"] = "고친 본문입니다"
        r = collect_channel(self.store, fetcher, "chan_a", 30, BASE + 3600)
        self.assertEqual(r.updated, 1)
        text = self.store.db.execute("SELECT text FROM messages WHERE post_id=5").fetchone()[0]
        self.assertEqual(text, "고친 본문입니다")

    def test_failure_keeps_state_and_counts(self):
        posts = make_posts(10, BASE - 100, 10)
        fetcher = FakeFetcher({"chan_a": posts})
        collect_channel(self.store, fetcher, "chan_a", 30, BASE)
        fetcher.fail["chan_a"] = "http_500"
        for i in range(3):
            r = collect_channel(self.store, fetcher, "chan_a", 30, BASE + (i + 1) * 3600)
            self.assertEqual((r.status, r.error), ("failed", "http_500"))
        st = self.store.state("chan_a")
        self.assertEqual(st["consecutive_failures"], 3)
        self.assertEqual(st["newest_post_id"], 10)
        del fetcher.fail["chan_a"]
        r = collect_channel(self.store, fetcher, "chan_a", 30, BASE + 5 * 3600)
        self.assertEqual(r.status, "ok")
        self.assertEqual(self.store.state("chan_a")["consecutive_failures"], 0)

    def test_cursor_stall_detected(self):
        fetcher = FakeFetcher({"chan_a": make_posts(50, BASE - 100, 10)})
        fetcher.stall.add("chan_a")
        r = collect_channel(self.store, fetcher, "chan_a", 30, BASE)
        self.assertEqual(r.error, "preview_cursor_stalled")

    def test_page_limit_is_partial(self):
        fetcher = FakeFetcher({"chan_a": make_posts(200, BASE - 100, 60)})
        r = collect_channel(self.store, fetcher, "chan_a", 30, BASE, max_pages=3)
        self.assertEqual((r.status, r.warnings, self.count()), ("partial", ["page_limit"], 60))

    def test_empty_channel_and_layout_change(self):
        fetcher = FakeFetcher({"chan_a": []})
        r = collect_channel(self.store, fetcher, "chan_a", 30, BASE)
        self.assertEqual(r.status, "ok")

        class Broken(FakeFetcher):
            def get(self, url):
                resp = super().get(url)
                resp.body = "<html><body>new layout</body></html>"
                return resp

        r = collect_channel(self.store, Broken({"chan_b": make_posts(3, BASE, 10)}), "chan_b", 30, BASE)
        self.assertEqual(r.error, "preview_empty_unverified")

    def test_run_prunes_and_records(self):
        posts = make_posts(40, BASE - 100, DAY)
        fetcher = FakeFetcher({"chan_a": posts, "chan_b": make_posts(3, BASE, 60)})
        channels = ChannelList(os.path.join(self.tmp.name, "channels.json"))
        channels.channels.extend([{"handle": "chan_a"}, {"handle": "chan_b"}])
        channels.validate()
        clock = Clock()
        s = run_collection(self.store, channels, fetcher, now=BASE, clock=clock)
        self.assertEqual(s["status"], "ok")
        self.assertEqual(self.count("chan_a"), 30)
        # 10 days later, the oldest 10 days fall out of the window
        clock.now = BASE + 10 * DAY
        s = run_collection(self.store, channels, fetcher, now=clock.now, clock=clock)
        self.assertEqual(s["pruned"], 10)
        self.assertEqual(self.count("chan_a"), 20)

    def test_page_limit_resumes_from_disk_and_keeps_the_verified_head(self):
        posts = make_posts(110, BASE - 100, 60)
        fetcher = FakeFetcher({"chan_a": posts})
        first = collect_channel(self.store, fetcher, "chan_a", 30, BASE, max_pages=3)
        self.assertEqual((first.status, self.count()), ("partial", 60))
        st = self.store.state("chan_a")
        self.assertIsNone(st["newest_post_id"])
        self.assertIsNone(st["last_success_at"])
        self.assertEqual(st["pending_before_id"], 51)
        self.store.close()
        self.store = Store(os.path.join(self.tmp.name, "m.sqlite3"))
        fetcher.requests.clear()
        posts.append({"id": 111, "epoch": BASE + 120, "text": "새 글"})
        second = collect_channel(self.store, fetcher, "chan_a", 30, BASE + 3600, max_pages=3)
        self.assertEqual((second.status, second.new, second.pages), ("ok", 50, 3))
        self.assertTrue(fetcher.requests[0].endswith("?before=51"))
        self.assertEqual(self.store.state("chan_a")["newest_post_id"], 110)
        third = collect_channel(self.store, fetcher, "chan_a", 30, BASE + 7200, max_pages=3)
        self.assertEqual((third.status, third.new, third.pages, self.count()), ("ok", 1, 1, 111))

    def test_legacy_visible_page_limit_replays_with_no_false_stop(self):
        posts = make_posts(120, BASE - 100, 60)
        fetcher = FakeFetcher({"chan_a": posts})
        st = self.store.state("chan_a")
        st.update(last_error="page_limit", newest_post_id=120)
        self.store.save_state(st)
        first = collect_channel(self.store, fetcher, "chan_a", 30, BASE, max_pages=2)
        self.assertEqual((first.status, self.count()), ("partial", 40))
        second = collect_channel(self.store, fetcher, "chan_a", 30, BASE + 3600, max_pages=2)
        self.assertEqual((second.status, self.count()), ("partial", 80))
        third = collect_channel(self.store, fetcher, "chan_a", 30, BASE + 7200, max_pages=2)
        self.assertEqual((third.status, self.count()), ("ok", 120))

    def test_incremental_gap_keeps_original_stop_until_resumed(self):
        posts = make_posts(30, BASE - 30, 60)
        fetcher = FakeFetcher({"chan_a": posts})
        collect_channel(self.store, fetcher, "chan_a", 30, BASE)
        posts.extend({"id": i, "epoch": BASE + i, "text": "새 글"} for i in range(31, 76))
        first = collect_channel(self.store, fetcher, "chan_a", 30, BASE + 3600, max_pages=1)
        self.assertEqual((first.status, self.store.state("chan_a")["newest_post_id"]), ("partial", 30))
        next_run = collect_channel(self.store, fetcher, "chan_a", 30, BASE + 7200, max_pages=2)
        self.assertEqual((next_run.status, self.count()), ("ok", 75))
        self.assertEqual(self.store.state("chan_a")["newest_post_id"], 75)

    def test_run_and_strict_status_signal_partial_till_gap_closes(self):
        posts = make_posts(61, BASE - 30, 60)
        fetcher = FakeFetcher({"chan_a": posts})
        app = App(self.tmp.name, fetcher=fetcher, clock=Clock())
        channels = app.channels()
        channels.channels.append({"handle": "chan_a"})
        channels.save()
        from tgcollect.collector import read_channel
        def capped(*args, **kwargs):
            return read_channel(*args, **kwargs, max_pages=2, sleep=lambda _: None)
        with patch("tgcollect.collector.read_channel", side_effect=capped):
            self.assertEqual(main(["run", "--json", "--workers", "1"], app=app), 2)
            self.assertEqual(main(["status", "--json", "--strict"], app=app), 3)
            self.assertEqual(main(["run", "--json", "--workers", "1"], app=app), 0)
            self.assertEqual(main(["status", "--json", "--strict"], app=app), 0)

    def test_parallel_run_writes_every_channel(self):
        """Reading channels at the same time must leave exactly what a sequential walk leaves."""
        channels = ChannelList(os.path.join(self.tmp.name, "channels.json"))
        handles = ["chan_%d" % i for i in range(6)]
        channels.channels.extend({"handle": h} for h in handles)
        channels.validate()
        fetcher = FakeFetcher({h: make_posts(45 + i * 10, BASE - 100, 60) for i, h in enumerate(handles)})
        clock = Clock()
        summary = run_collection(self.store, channels, fetcher, now=BASE, clock=clock, workers=6)
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["channels"], 6)
        for i, h in enumerate(handles):
            self.assertEqual(self.count(h), 45 + i * 10)
            self.assertEqual(self.store.state(h)["consecutive_failures"], 0)

        # the same work sequentially, in its own store, lands identically
        other = Store(os.path.join(self.tmp.name, "seq.sqlite3"))
        try:
            seq = run_collection(other, channels, fetcher, now=BASE, clock=clock, workers=1)
            self.assertEqual(seq["new"], summary["new"])
            self.assertEqual(seq["pages"], summary["pages"])
            for h in handles:
                self.assertEqual(
                    other.db.execute("SELECT COUNT(*) FROM messages WHERE handle=?", (h,)).fetchone()[0],
                    self.count(h))
        finally:
            other.close()

    def test_parallel_run_survives_a_failing_channel(self):
        channels = ChannelList(os.path.join(self.tmp.name, "channels.json"))
        channels.channels.extend([{"handle": "chan_a"}, {"handle": "chan_b"}])
        channels.validate()
        fetcher = FakeFetcher({"chan_a": make_posts(10, BASE, 60), "chan_b": make_posts(10, BASE, 60)})
        fetcher.fail["chan_b"] = "http_429"
        summary = run_collection(self.store, channels, fetcher, now=BASE, clock=Clock(), workers=4)
        self.assertEqual(summary["status"], "partial")
        self.assertEqual(summary["detail"]["chan_b"]["status"], "failed")
        self.assertEqual(self.count("chan_a"), 10)

    def test_lock(self):
        path = os.path.join(self.tmp.name, ".lock")
        with RunLock(path):
            with self.assertRaises(LockBusy):
                with RunLock(path):
                    pass
        with RunLock(path):
            pass

    def test_hangul_ratio(self):
        self.assertGreater(hangul_ratio(["삼성전자 HBM 공급 확대 https://example.com/aaaaaa"]), 0.5)
        self.assertLess(hangul_ratio(["Fed holds rates steady, markets rally"]), 0.1)
        self.assertIsNone(hangul_ratio(["https://example.com 123"]))

    def test_korean_only_skips_non_korean_channel(self):
        posts = make_posts(5, BASE - 100, 10, text="Fed holds rates steady, markets rally")
        fetcher = FakeFetcher({"chan_a": posts})
        r = collect_channel(self.store, fetcher, "chan_a", 30, BASE,
                            korean_only=True, min_hangul_ratio=0.3)
        self.assertEqual((r.status, r.error), ("skipped", "not_korean"))
        self.assertEqual(self.count(), 0)
        st = self.store.state("chan_a")
        self.assertEqual(st["consecutive_failures"], 0)
        self.assertIn("not_korean", st["last_error"])

    def test_korean_only_allows_korean_channel(self):
        posts = make_posts(5, BASE - 100, 10)
        fetcher = FakeFetcher({"chan_a": posts})
        r = collect_channel(self.store, fetcher, "chan_a", 30, BASE,
                            korean_only=True, min_hangul_ratio=0.3)
        self.assertEqual(r.status, "ok")
        self.assertEqual(self.count(), 5)


if __name__ == "__main__":
    unittest.main()
