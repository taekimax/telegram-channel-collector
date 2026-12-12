import contextlib
import io
import json
import os
import tempfile
import unittest

from tgcollect.cli import App, main
from tgcollect.store import ChannelList, Store

from .helpers import BASE, Clock, FakeFetcher, make_posts

DAY = 86400
KO = "반도체 업황과 수출 데이터를 정리했습니다. 메모리 가격이 오릅니다."


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = Clock(BASE)
        self.fetcher = FakeFetcher({
            "ko_one": make_posts(30, BASE - 600, 3600, KO),
            "ko_two": make_posts(10, BASE - 600, 7200, KO),
            "en_only": make_posts(10, BASE - 600, 3600, "Markets rallied after the Fed decision today."),
        })
        self.app = App(self.tmp.name, fetcher=self.fetcher, clock=self.clock)

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = main(list(argv), app=self.app)
        return code, buf.getvalue()

    def test_add_checks_korean_and_cap(self):
        code, text = self.cli("channels", "add", "@ko_one", "t.me/en_only", "https://t.me/s/ko_two")
        self.assertEqual(code, 1)
        self.assertIn("한국어 채널이 아닌 것 같아", text)
        handles = [c["handle"] for c in ChannelList(self.app.channels_path).channels]
        self.assertEqual(handles, ["ko_one", "ko_two"])
        cl = ChannelList(self.app.channels_path)
        cl.settings["max_active"] = 2
        cl.save()
        code, text = self.cli("channels", "add", "ko_three", "--skip-check")
        self.assertEqual(code, 1)
        self.assertIn("--replace", text)
        code, text = self.cli("channels", "add", "ko_three", "--skip-check", "--replace", "ko_two")
        self.assertEqual(code, 0)
        cl = ChannelList(self.app.channels_path)
        self.assertEqual([c["handle"] for c in cl.channels], ["ko_one", "ko_three"])
        self.assertEqual(cl.data["removed"][0]["handle"], "ko_two")

    def test_add_from_file_keeps_notes(self):
        path = os.path.join(self.tmp.name, "seed.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("# 메모\nko_one   # 첫 채널\n\nko_two\n")
        code, _ = self.cli("channels", "add", "--file", path)
        self.assertEqual(code, 0)
        cl = ChannelList(self.app.channels_path)
        self.assertEqual([(c["handle"], c["note"]) for c in cl.channels], [("ko_one", "첫 채널"), ("ko_two", None)])

    def test_unreachable_channel_not_added(self):
        self.fetcher.fail["ko_two"] = "preview_unavailable"
        code, text = self.cli("channels", "add", "ko_two")
        self.assertEqual(code, 1)
        self.assertIn("preview_unavailable", text)

    def test_run_recent_status_and_remove(self):
        self.cli("channels", "add", "ko_one", "ko_two")
        code, text = self.cli("run")
        self.assertEqual(code, 0, text)
        self.assertIn("새 글 40건", text)
        code, text = self.cli("recent", "--hours", "5", "--format", "json")
        rows = json.loads(text)
        self.assertTrue(rows and all(r["published_epoch"] >= BASE - 5 * 3600 for r in rows))
        self.assertTrue(rows[0]["url"].startswith("https://t.me/"))
        code, text = self.cli("recent", "--hours", "48", "--grep", "메모리", "--channel", "ko_two")
        self.assertIn("## ko_two", text)
        self.assertNotIn("## ko_one", text)
        code, text = self.cli("status", "--strict")
        self.assertEqual(code, 0, text)
        self.clock.now = BASE + 4 * 3600
        code, text = self.cli("status", "--strict")
        self.assertEqual(code, 3)
        self.assertIn("예약 실행을 확인", text)
        code, text = self.cli("channels", "remove", "ko_two", "--purge", "--reason", "테스트")
        self.assertEqual(code, 0)
        store = Store(self.app.db_path)
        self.assertEqual(store.db.execute("SELECT COUNT(*) FROM messages WHERE handle='ko_two'").fetchone()[0], 0)
        store.close()

    def test_recent_since_reads_only_new_posts(self):
        from tgcollect.parser import epoch_to_iso
        self.cli("channels", "add", "ko_one")
        self.assertEqual(self.cli("run")[0], 0)
        cut = BASE - 3 * 3600
        code, text = self.cli("recent", "--since", epoch_to_iso(cut), "--format", "json")
        self.assertEqual(code, 0, text)
        rows = json.loads(text)
        self.assertTrue(rows)
        self.assertEqual(rows[0]["post_id"], 30)                 # newest first
        # a post published after the cut is there …
        self.assertTrue(any(r["published_epoch"] >= cut for r in rows), rows[:1])
        # … and so is one just collected/edited since then (that is the point of --since)
        self.assertTrue(all(r["published_epoch"] >= cut or r["last_seen_at"] >= epoch_to_iso(cut)
                            for r in rows), rows[:1])
        # without an update window (the plain --hours read) only published time counts
        store = Store(self.app.db_path)
        older = store.query(cut)
        store.close()
        self.assertTrue(all(r["published_epoch"] >= cut for r in older), older[:1])
        code, text = self.cli("recent", "--since", epoch_to_iso(BASE + 3600), "--format", "json")
        self.assertEqual(json.loads(text), [])
        code, _text = self.cli("recent", "--since", "not-a-time")
        self.assertEqual(code, 1)

    def test_failing_channel_reported(self):
        self.cli("channels", "add", "ko_one", "ko_two")
        self.fetcher.fail["ko_two"] = "http_404"
        for i in range(3):
            self.clock.now = BASE + i * 3600
            code, text = self.cli("run")
            self.assertEqual(code, 2)
        code, text = self.cli("status", "--strict")
        self.assertEqual(code, 3)
        self.assertIn("ko_two: 3회 연속 실패", text)

    def test_pinned_needs_force(self):
        self.cli("channels", "add", "ko_one", "--pin")
        code, text = self.cli("channels", "remove", "ko_one")
        self.assertEqual(code, 1)
        code, text = self.cli("channels", "remove", "ko_one", "--force")
        self.assertEqual(code, 0)

    def test_block_prevents_add(self):
        self.cli("channels", "block", "ko_one", "--reason", "광고")
        code, text = self.cli("channels", "add", "ko_one")
        self.assertEqual(code, 1)
        self.assertIn("차단", text)

    def test_empty_list_run(self):
        code, text = self.cli("run")
        self.assertEqual(code, 1)
        self.assertIn("channels add", text)


if __name__ == "__main__":
    unittest.main()
