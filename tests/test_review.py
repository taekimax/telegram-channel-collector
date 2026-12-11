import os
import tempfile
import unittest

from tgcollect.parser import Post, epoch_to_iso
from tgcollect.review import render_markdown, review, window
from tgcollect.store import ChannelList, Store

from .helpers import BASE

DAY = 86400
LONG_KO = "반도체 업황 점검: 메모리 가격 상승이 이어지고 있으며 HBM 공급 부족이 내년까지 지속될 것으로 봅니다. " * 2


def post(handle, pid, epoch, text, fwd=None, fwd_id=None):
    return Post(handle=handle, post_id=pid, published_at=epoch_to_iso(epoch), text=text, links=[],
                forwarded=bool(fwd), forward_handle=fwd, forward_post_id=fwd_id, forward_title=fwd)


class ReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "m.sqlite3"))
        self.channels = ChannelList(os.path.join(self.tmp.name, "channels.json"))
        for h in ("good", "quiet", "chatty", "english", "pinned_quiet"):
            self.channels.channels.append({"handle": h, "pinned": h == "pinned_quiet"})
        self.channels.data["removed"] = [{"handle": "recently_removed", "at": epoch_to_iso(BASE - DAY)}]
        self.channels.blocked.append({"handle": "blocked_src", "reason": "x", "at": epoch_to_iso(BASE)})
        self.channels.validate()
        win = window(BASE)
        start = win["start"] + 3600
        posts = []
        pid = 0
        for day in range(14):
            t = start + day * DAY
            for i in range(2):
                pid += 1
                posts.append(post("good", pid, t + i * 60, LONG_KO))
            for i in range(20):
                pid += 1
                posts.append(post("chatty", pid, t + i * 60, "급등 ㄱㄱ"))
            pid += 1
            posts.append(post("english", pid, t, "Fed holds rates steady; equities rally into the close. " * 3))
        posts.append(post("quiet", 1, start, LONG_KO))
        posts.append(post("pinned_quiet", 1, start, LONG_KO))
        # forwards from managed channels
        for i, sharer in enumerate(("good", "chatty", "quiet")):
            posts.append(post(sharer, 900 + i, start + 5, LONG_KO, fwd="new_ko", fwd_id=10 + i))
        posts.append(post("good", 950, start + 6, LONG_KO, fwd="new_ko2", fwd_id=1))
        posts.append(post("good", 951, start + 7, "English only commentary on macro data and rates.", fwd="new_en", fwd_id=1))
        posts.append(post("good", 952, start + 8, "https://example.com/only-a-link", fwd="link_only", fwd_id=1))
        posts.append(post("good", 953, start + 9, LONG_KO, fwd="blocked_src", fwd_id=1))
        posts.append(post("good", 954, start + 10, LONG_KO, fwd="recently_removed", fwd_id=1))
        posts.append(post("good", 955, start + 11, LONG_KO, fwd="chatty", fwd_id=1))
        self.store.upsert_posts(posts, BASE)
        for h in ("good", "quiet", "chatty", "english", "pinned_quiet"):
            self.store.save_state({"handle": h, "title": h, "newest_post_id": 1, "covered_since": BASE - 30 * DAY,
                                   "consecutive_failures": 0, "last_success_at": None, "last_attempt_at": None,
                                   "last_error": None})

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_rules(self):
        r = review(self.store, self.channels, BASE)
        drop = {d["handle"]: " ".join(d["reasons"]) for d in r["drop_suggestions"]}
        self.assertNotIn("good", drop)
        self.assertIn("비활성", drop["quiet"])
        self.assertIn("짧은 글 위주", drop["chatty"])
        self.assertIn("과다 게시", drop["chatty"])
        self.assertIn("한국어 비중", drop["english"])
        self.assertNotIn("pinned_quiet", drop)

    def test_candidates(self):
        r = review(self.store, self.channels, BASE)
        handles = [c["handle"] for c in r["add_candidates"]]
        self.assertEqual(handles, ["new_ko", "new_ko2"])
        self.assertEqual(r["add_candidates"][0]["originals"], 3)
        self.assertEqual(r["add_candidates"][0]["shared_by"], ["chatty", "good", "quiet"])

    def test_incomplete_history_skips_content_rules(self):
        st = self.store.state("quiet")
        st["covered_since"] = BASE - DAY
        self.store.save_state(st)
        r = review(self.store, self.channels, BASE)
        self.assertNotIn("quiet", [d["handle"] for d in r["drop_suggestions"]])
        self.assertIn("quiet", render_markdown(r))

    def test_failures_reported(self):
        st = self.store.state("good")
        st.update(consecutive_failures=3, last_error="http_404")
        self.store.save_state(st)
        r = review(self.store, self.channels, BASE)
        self.assertEqual(r["problems"][0]["handle"], "good")


if __name__ == "__main__":
    unittest.main()
