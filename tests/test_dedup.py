"""One post per original: the identity keys, their migration, and deduped reads.

Telegram hands the same 글 to the collector once per channel that carried it: the
original, every forward of it (each with a link to the original), and the forwards
that carry no link at all (a private channel, a person, a bot). The archive keeps
every row; a read that asks for `--dedup` answers one per 글.

    python3 -m unittest discover -s tests -t .
"""
import os
import sqlite3
import tempfile
import unittest

from tgcollect.parser import Post, canonical_key, epoch_to_iso, text_hash
from tgcollect.store import SCHEMA_VERSION, Store, dedupe_rows

from .helpers import BASE, Clock, FakeFetcher, make_posts

LONG = ("삼성전자와 SK하이닉스가 HBM4 공급 계약을 맺었다는 소식에 메모리 업종이 강세를 보였다. "
        "증권가는 내년 실적 전망을 상향 조정했다.")
NEAR = LONG + " 추가 문장이 조금 다르다."


def post(handle, post_id, epoch, text, forward=None, forward_post=None):
    """One archive row. `forward` is the origin channel a forward links to."""
    return Post(handle=handle, post_id=post_id, published_at=epoch_to_iso(epoch), text=text,
                links=[], forwarded=bool(forward), forward_handle=forward,
                forward_post_id=forward_post)


class IdentityTest(unittest.TestCase):
    def test_canonical_key_names_the_original(self):
        self.assertEqual(canonical_key("chan_b", 3, True, "chan_a", 10), "chan_a/10")
        self.assertEqual(canonical_key("chan_b", 3, True, "Chan_A", 10), "chan_a/10")
        # a forward Telegram gave no origin for stands for itself
        self.assertEqual(canonical_key("chan_b", 3, True, None, None), "chan_b/3")
        self.assertEqual(canonical_key("chan_b", 3, True, "chan_a", None), "chan_b/3")
        self.assertEqual(canonical_key("chan_b", 3, False, "chan_a", 10), "chan_b/3")

    def test_text_hash_ignores_addresses_and_noise(self):
        a = "삼성전자 HBM 공급 확대 https://example.com/aaaa"
        b = "삼성전자   HBM 공급 확대\nhttps://example.com/bbbb"
        self.assertIsNotNone(text_hash(LONG + " https://x.kr/1"))
        self.assertEqual(text_hash(LONG + " https://x.kr/1"), text_hash(LONG + " https://y.kr/2"))
        # shorter than 40 characters: no hash, so two short posts never match
        self.assertIsNone(text_hash("속보"))
        self.assertIsNone(text_hash(a[:30]))
        self.assertNotEqual(text_hash(LONG), text_hash(NEAR))


class DedupQueryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "m.sqlite3"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def add(self, *posts):
        self.store.upsert_posts(list(posts), BASE)

    def keys(self, rows):
        return [(r["handle"], r["post_id"]) for r in rows]

    def test_original_and_its_forward_are_one_post(self):
        self.add(post("chan_a", 10, BASE - 300, LONG),
                 post("chan_b", 3, BASE - 200, LONG, forward="chan_a", forward_post=10))
        plain = self.store.query(0)
        self.assertEqual(len(plain), 2)                 # both rows are kept
        self.assertEqual(self.keys(plain), [("chan_b", 3), ("chan_a", 10)])
        deduped = self.store.query(0, dedup=True)
        self.assertEqual(self.keys(deduped), [("chan_a", 10)])
        self.assertFalse(deduped[0]["forwarded"])

    def test_forward_across_channels_prefers_the_original_whatever_the_order(self):
        self.add(post("chan_a", 10, BASE - 2000, LONG),
                 post("chan_c", 9, BASE - 100, LONG, forward="chan_a", forward_post=10),
                 post("chan_b", 3, BASE - 900, LONG, forward="chan_a", forward_post=10))
        self.assertEqual(self.keys(self.store.query(0, dedup=True)), [("chan_a", 10)])

    def test_no_original_stored_keeps_the_first_forward(self):
        self.add(post("chan_b", 3, BASE - 500, LONG, forward="gone_channel", forward_post=99),
                 post("chan_c", 9, BASE - 900, LONG, forward="gone_channel", forward_post=99))
        deduped = self.store.query(0, dedup=True)
        self.assertEqual(self.keys(deduped), [("chan_c", 9)])
        self.assertTrue(deduped[0]["forwarded"])
        self.assertEqual(deduped[0]["canonical_key"], "gone_channel/99")

    def test_private_forward_matches_by_its_words(self):
        self.add(post("chan_a", 1, BASE - 900, LONG),
                 post("chan_b", 2, BASE - 300, LONG, forward=None))   # no origin link
        self.assertEqual(self.keys(self.store.query(0, dedup=True)), [("chan_a", 1)])

    def test_a_copy_typed_into_another_channel_is_the_same_post(self):
        self.add(post("chan_a", 1, BASE - 900, LONG),
                 post("chan_b", 2, BASE - 300, LONG.replace("\n", "\n\n")))
        self.assertEqual(self.keys(self.store.query(0, dedup=True)), [("chan_a", 1)])

    def test_a_short_post_is_never_matched(self):
        self.add(post("chan_a", 1, BASE - 900, "속보"),
                 post("chan_b", 2, BASE - 300, "속보"))
        self.assertEqual(len(self.store.query(0, dedup=True)), 2)

    def test_the_same_channel_posting_the_same_words_twice_keeps_both(self):
        """A repeat inside one channel is that channel's own voice, not a copy of it."""
        self.add(post("chan_a", 1, BASE - 900, LONG),
                 post("chan_a", 2, BASE - 300, LONG))
        self.assertEqual(len(self.store.query(0, dedup=True)), 2)

    def test_limit_is_honoured_after_collapsing(self):
        posts = []
        for i in range(30):
            posts.append(post("chan_a", 100 + i, BASE - 6000 + i * 60, LONG + (" %d" % i)))
        self.add(*posts)
        deduped = self.store.query(0, limit=5, dedup=True)
        self.assertEqual(len(deduped), 5)

    def test_rows_without_keys_still_dedupe_by_their_own_address(self):
        rows = [{"handle": "a", "post_id": 1, "published_epoch": 10, "text": "x"},
                {"handle": "a", "post_id": 1, "published_epoch": 10, "text": "x"}]
        self.assertEqual(len(dedupe_rows(rows)), 1)


class MigrationTest(unittest.TestCase):
    OLD_SCHEMA = """
    CREATE TABLE messages (
        handle TEXT NOT NULL, post_id INTEGER NOT NULL, published_at TEXT NOT NULL,
        published_epoch INTEGER NOT NULL, text TEXT NOT NULL, links TEXT NOT NULL,
        forwarded INTEGER NOT NULL DEFAULT 0, forward_handle TEXT, forward_post_id INTEGER,
        forward_title TEXT, has_photo INTEGER NOT NULL DEFAULT 0, has_video INTEGER NOT NULL DEFAULT 0,
        has_audio INTEGER NOT NULL DEFAULT 0, document_name TEXT, document_size TEXT, views TEXT,
        edited INTEGER NOT NULL DEFAULT 0, first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
        PRIMARY KEY (handle, post_id)
    );
    CREATE INDEX messages_time ON messages (published_epoch);
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    INSERT INTO meta(key, value) VALUES ('schema_version', '1');
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "old.sqlite3")
        con = sqlite3.connect(self.path)
        con.executescript(self.OLD_SCHEMA)
        stamp = epoch_to_iso(BASE)
        con.execute("INSERT INTO messages (handle, post_id, published_at, published_epoch, text, links,"
                    " forwarded, forward_handle, forward_post_id, first_seen_at, last_seen_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   ("chan_a", 10, stamp, BASE - 500, LONG, "[]", 0, None, None, stamp, stamp))
        con.execute("INSERT INTO messages (handle, post_id, published_at, published_epoch, text, links,"
                    " forwarded, forward_handle, forward_post_id, first_seen_at, last_seen_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   ("chan_b", 3, stamp, BASE - 400, LONG, "[]", 1, "chan_a", 10, stamp, stamp))
        con.commit()
        con.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_an_existing_database_is_upgraded_in_place(self):
        store = Store(self.path)
        try:
            self.assertEqual(store.db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0],
                             str(SCHEMA_VERSION))
            rows = {r["handle"]: dict(r) for r in store.db.execute("SELECT * FROM messages")}
            self.assertEqual(rows["chan_a"]["canonical_key"], "chan_a/10")
            self.assertEqual(rows["chan_b"]["canonical_key"], "chan_a/10")
            self.assertEqual(rows["chan_a"]["text_hash"], text_hash(LONG))
            self.assertEqual(rows["chan_a"]["text_hash"], rows["chan_b"]["text_hash"])
            # the rows themselves are untouched: the cursor keys still name them
            self.assertEqual(rows["chan_b"]["post_id"], 3)
            self.assertEqual(store.query(0, dedup=True)[0]["handle"], "chan_a")
            index = {r[1] for r in store.db.execute("PRAGMA index_list(messages)")}
            self.assertIn("idx_messages_canonical", index)
            self.assertIn("idx_messages_text_hash", index)
        finally:
            store.close()

    def test_reopening_does_not_rewrite_the_keys(self):
        store = Store(self.path)
        store.db.execute("UPDATE messages SET canonical_key='kept' WHERE handle='chan_a'")
        store.db.commit()
        store.close()
        store = Store(self.path)
        try:
            self.assertEqual(store.db.execute(
                "SELECT canonical_key FROM messages WHERE handle='chan_a'").fetchone()[0], "kept")
        finally:
            store.close()

    def test_an_edit_moves_the_text_hash(self):
        store = Store(self.path)
        try:
            store.upsert_posts([Post(handle="chan_a", post_id=10, published_at=epoch_to_iso(BASE - 500),
                                     text=NEAR, links=[])], BASE)
            row = store.db.execute("SELECT text_hash FROM messages WHERE handle='chan_a' AND post_id=10").fetchone()
            self.assertEqual(row[0], text_hash(NEAR))
        finally:
            store.close()


class CliDedupTest(unittest.TestCase):
    def test_recent_dedup_answers_one_post_per_original(self):
        import contextlib
        import io
        import json

        from tgcollect.cli import App, main

        tmp = tempfile.TemporaryDirectory()
        try:
            original = make_posts(1, BASE - 500, 60, LONG, start_id=10)[0]
            fetcher = FakeFetcher({
                "chan_a": [original],
                "chan_b": [{"id": 3, "epoch": BASE - 400, "text": LONG, "forward": "chan_a/10"}],
            })
            app = App(tmp.name, fetcher=fetcher, clock=Clock())
            for argv in (["channels", "add", "chan_a", "chan_b"], ["run"]):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(main(argv, app=app), 0)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                main(["recent", "--hours", "24", "--format", "json", "--dedup"], app=app)
            rows = json.loads(buf.getvalue())
            self.assertEqual([(r["handle"], r["post_id"]) for r in rows], [("chan_a", 10)])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                main(["recent", "--hours", "24", "--format", "json"], app=app)
            self.assertEqual(len(json.loads(buf.getvalue())), 2)
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
