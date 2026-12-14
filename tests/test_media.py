"""Media extraction: photo/album/video/GIF/link-preview addresses and hidden posts.

The HTML shapes are the ones t.me/s actually serves (checked against live pages):
a photo wrap's background-image, a grouped wrap of photo wraps for an album, a
video player whose thumb is the poster and whose <video> may be absent entirely
("Media is too big"), autoplay+muted+loop for a GIF, a link preview's image, and
the "Please open Telegram to view this post" placeholder. No network.

    python3 -m unittest discover -s tests -t .
"""
import json
import os
import sqlite3
import tempfile
import unittest

from tgcollect.parser import Post, epoch_to_iso, parse_page
from tgcollect.store import SCHEMA_VERSION, Store

from .helpers import BASE

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "sample_page.html")
CDN = "https://cdn5.telesco.pe/file/"


def page(*bodies):
    """One channel page; each body is (post_id, inner bubble HTML)."""
    posts = []
    for post_id, inner in bodies:
        posts.append(
            '<div class="tgme_widget_message_wrap js-widget_message_wrap">'
            f'<div class="tgme_widget_message text_not_supported_wrap js-widget_message" '
            f'data-post="sample_channel/{post_id}">'
            '<div class="tgme_widget_message_user"><a href="https://t.me/sample_channel">'
            f'<i class="tgme_widget_message_user_photo bgcolor4"><img src="{CDN}avatar.jpg"></i></a></div>'
            f'<div class="tgme_widget_message_bubble">{inner}'
            '<div class="tgme_widget_message_footer compact js-message_footer">'
            '<span class="tgme_widget_message_views">10</span>'
            '<span class="tgme_widget_message_meta">'
            f'<a class="tgme_widget_message_date" href="https://t.me/sample_channel/{post_id}">'
            '<time datetime="2026-12-10T09:01:02+00:00" class="time">09:01</time></a></span>'
            '</div></div></div></div>')
    return ('<html><body><section class="tgme_channel_history js-message_history">'
            + "".join(posts) + "</section></body></html>")


def text(body):
    return f'<div class="tgme_widget_message_text js-message_text" dir="auto">{body}</div>'


def photo(url, extra_class="", style_prefix=""):
    return (f'<a class="tgme_widget_message_photo_wrap {extra_class}" '
            f'href="https://t.me/sample_channel/1" '
            f'style="{style_prefix}background-image:url(\'{url}\')">'
            '<div class="tgme_widget_message_photo" style="padding-top:50%"></div></a>')


NOT_SUPPORTED = (
    '<div class="message_media_not_supported_wrap"><div class="message_media_not_supported">'
    '<div class="message_media_not_supported_label">{label}</div>'
    '<span class="message_media_view_in_telegram">VIEW IN TELEGRAM</span></div></div>')


def video_player(poster, src=None, duration=None, attrs="", label="This media is not supported in your browser"):
    video = ""
    if src is not None:
        video = (f'<div class="tgme_widget_message_video_wrap" style="width:720px;padding-top:100%">'
                 f'<video src="{src}" class="tgme_widget_message_video js-message_video" '
                 f'width="100%" height="100%"{attrs}></video></div>')
    else:
        video = '<div class="tgme_widget_message_video_wrap" style="width:1920px;padding-top:56.25%"></div>'
    duration_html = (f'<time class="message_video_duration js-message_video_duration">{duration}</time>'
                     if duration else "")
    return (f'<a class="tgme_widget_message_video_player js-message_video_player" '
            f'href="https://t.me/sample_channel/1">'
            f'<i class="tgme_widget_message_video_thumb" style="background-image:url(\'{poster}\')"></i>'
            f'{video}<div class="message_video_play js-message_video_play"></div>{duration_html}'
            + NOT_SUPPORTED.format(label=label) + "</a>")


class ParserMediaTest(unittest.TestCase):
    def parse(self, *bodies):
        return parse_page(page(*bodies), "sample_channel").posts

    def test_single_photo(self):
        p = self.parse((1, photo(CDN + "one.jpg", style_prefix="width:800px;") + text("사진 글")))[0]
        self.assertEqual(p.media, [{"type": "photo", "url": CDN + "one.jpg"}])
        self.assertTrue(p.has_photo)
        self.assertFalse(p.hidden)

    def test_album_keeps_every_photo_in_order(self):
        inner = ('<div class="tgme_widget_message_grouped_wrap js-message_grouped_wrap" style="width:453px;">'
                 '<div class="tgme_widget_message_grouped js-message_grouped" style="padding-top:100%">'
                 '<div class="tgme_widget_message_grouped_layer js-message_grouped_layer">'
                 + photo(CDN + "a.jpg", "grouped_media_wrap blured js-message_photo",
                         "left:0px;top:0px;width:223px;height:283px;")
                 + photo(CDN + "b.jpg", "grouped_media_wrap blured js-message_photo",
                         "left:225px;top:0px;width:228px;height:283px;")
                 + photo(CDN + "c.jpg", "grouped_media_wrap blured js-message_photo",
                         "left:0px;top:285px;width:150px;height:171px;")
                 + "</div></div></div>" + text("앨범"))
        p = self.parse((1, inner))[0]
        self.assertEqual(p.media, [{"type": "photo", "url": CDN + name}
                                   for name in ("a.jpg", "b.jpg", "c.jpg")])
        self.assertTrue(p.has_photo)

    def test_video_with_poster_and_duration(self):
        p = self.parse((1, video_player(CDN + "poster.jpg", CDN + "clip.mp4?token=abc", "0:20")
                        + text("영상")))[0]
        self.assertEqual(p.media, [{"type": "video", "url": CDN + "clip.mp4?token=abc",
                                    "poster": CDN + "poster.jpg", "duration": "0:20"}])
        self.assertTrue(p.has_video)
        self.assertFalse(p.hidden)

    def test_gif_is_autoplay_muted_loop(self):
        p = self.parse((1, video_player(CDN + "gif_poster.jpg", CDN + "anim.mp4",
                                        attrs=" preload muted autoplay loop playsinline")
                        + text("움짤")))[0]
        self.assertEqual(p.media, [{"type": "gif", "url": CDN + "anim.mp4",
                                    "poster": CDN + "gif_poster.jpg"}])
        self.assertTrue(p.has_video)

    def test_autoplay_alone_is_still_a_video(self):
        p = self.parse((1, video_player(CDN + "p.jpg", CDN + "v.mp4", "1:02",
                                        attrs=" autoplay muted") + text("영상")))[0]
        self.assertEqual(p.media[0]["type"], "video")
        self.assertEqual(p.media[0]["duration"], "1:02")

    def test_preview_only_video_has_null_url(self):
        p = self.parse((1, video_player(CDN + "big.jpg", src=None, duration="0:30",
                                        label="Media is too big") + text("큰 영상")))[0]
        self.assertEqual(p.media, [{"type": "video", "url": None,
                                    "poster": CDN + "big.jpg", "duration": "0:30"}])
        self.assertTrue(p.has_video)
        self.assertFalse(p.hidden)

    def test_link_preview_images(self):
        large = (text('기사 <a href="https://example.com/a">링크</a>')
                 + '<a class="tgme_widget_message_link_preview" href="https://example.com/a">'
                 f'<i class="link_preview_image" style="background-image:url(\'{CDN}large.jpg\')"></i>'
                 '<div class="link_preview_site_name accent_color">EXAMPLE</div>'
                 '<div class="link_preview_title">&quot;제목&quot;</div>'
                 '<div class="link_preview_description">설명</div></a>')
        right = (text("기사")
                 + '<a class="tgme_widget_message_link_preview" href="https://example.com/b">'
                 f'<i class="link_preview_right_image" style="background-image:url(\'{CDN}right.jpg\')"></i>'
                 '<div class="link_preview_title">제목</div></a>')
        no_image = (text("기사")
                    + '<a class="tgme_widget_message_link_preview" href="https://example.com/c">'
                    '<div class="link_preview_title">제목만</div></a>')
        posts = self.parse((1, large), (2, right), (3, no_image))
        self.assertEqual(posts[0].media, [{"type": "link_preview", "url": CDN + "large.jpg",
                                           "title": '"제목"', "site_name": "EXAMPLE",
                                           "description": "설명",
                                           "href": "https://example.com/a"}])
        self.assertEqual(posts[1].media, [{"type": "link_preview", "url": CDN + "right.jpg",
                                           "title": "제목", "href": "https://example.com/b"}])
        # no image: the preview is kept for its title alone
        self.assertEqual(posts[2].media, [{"type": "link_preview", "url": None,
                                           "title": "제목만",
                                           "href": "https://example.com/c"}])
        self.assertFalse(any(p.has_photo for p in posts))
        self.assertFalse(any(p.hidden for p in posts))

    def test_hidden_post_is_placeholder_only(self):
        hidden = NOT_SUPPORTED.format(label="Please open Telegram to view this post")
        posts = self.parse((1, hidden), (2, text("본문만 있는 글")))
        self.assertEqual(posts[0].media, [])
        self.assertTrue(posts[0].hidden)
        self.assertEqual(posts[0].text, "")
        self.assertEqual(posts[1].media, [])
        self.assertFalse(posts[1].hidden)

    def test_document_only_post_is_not_hidden_and_has_no_media_url(self):
        inner = ('<a class="tgme_widget_message_document_wrap" href="https://t.me/sample_channel/1">'
                 '<div class="tgme_widget_message_document">'
                 '<div class="tgme_widget_message_document_title accent_color">보고서.pdf</div>'
                 '<div class="tgme_widget_message_document_extra">2.4 MB</div></div></a>')
        p = self.parse((1, inner))[0]
        self.assertEqual(p.media, [])
        self.assertFalse(p.hidden)
        self.assertEqual((p.document_name, p.document_size), ("보고서.pdf", "2.4 MB"))

    def test_avatar_reactions_and_reply_thumb_are_not_media(self):
        inner = ('<div class="tgme_widget_message_reply accent_color">'
                 '<div class="tgme_widget_message_text js-message_reply_text">인용…</div>'
                 + photo(CDN + "quoted.jpg") + "</div>"
                 + text("답글 본문")
                 + '<div class="tgme_widget_message_reactions js-message_reactions">'
                 '<span class="tgme_reaction"><i class="emoji" '
                 'style="background-image:url(\'//telegram.org/img/emoji/40/E29DA4.png\')">'
                 "<b>❤</b></i>3</span></div>")
        p = self.parse((1, inner))[0]
        self.assertEqual(p.media, [])
        self.assertFalse(p.hidden)

    def test_media_follow_document_order(self):
        inner = (photo(CDN + "first.jpg") + text("본문")
                 + '<a class="tgme_widget_message_link_preview" href="https://example.com">'
                 f'<i class="link_preview_image" style="background-image:url(\'{CDN}second.jpg\')"></i></a>')
        p = self.parse((1, inner))[0]
        self.assertEqual([m["type"] for m in p.media], ["photo", "link_preview"])

    def test_background_image_quoting_variants(self):
        double = ('<a class="tgme_widget_message_photo_wrap" href="https://t.me/sample_channel/1" '
                  f'style=\'background-image:url("{CDN}double.jpg")\'></a>')
        bare = ('<a class="tgme_widget_message_photo_wrap" href="https://t.me/sample_channel/2" '
                f'style="background-image: url({CDN}bare.jpg)"></a>')
        posts = self.parse((1, double + text("a")), (2, bare + text("b")))
        self.assertEqual(posts[0].media, [{"type": "photo", "url": CDN + "double.jpg"}])
        self.assertEqual(posts[1].media, [{"type": "photo", "url": CDN + "bare.jpg"}])

    def test_sample_fixture_photo(self):
        with open(FIXTURE, encoding="utf-8") as fh:
            posts = parse_page(fh.read(), "sample_channel").posts
        self.assertEqual(posts[0].media, [])
        self.assertFalse(posts[0].hidden)
        self.assertEqual(posts[1].media, [{"type": "photo", "url": "https://cdn.example/photo.jpg"}])
        self.assertEqual(posts[2].media, [])          # the PDF: name and size only
        self.assertFalse(posts[2].hidden)


def make_post(post_id=1, text="본문", media=None, hidden=False, has_photo=False, has_video=False):
    return Post(handle="chan_a", post_id=post_id, published_at=epoch_to_iso(BASE - 100),
                text=text, links=[], media=media or [], hidden=hidden,
                has_photo=has_photo, has_video=has_video)


PHOTO = [{"type": "photo", "url": CDN + "one.jpg"}]
VIDEO = [{"type": "video", "url": None, "poster": CDN + "p.jpg", "duration": "0:30"}]


class StoreMediaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "m.sqlite3"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def row(self, post_id=1):
        return self.store.query(0)[0] if post_id is None else \
            [r for r in self.store.query(0) if r["post_id"] == post_id][0]

    def test_insert_and_query_decode_media(self):
        self.store.upsert_posts([make_post(media=PHOTO, has_photo=True),
                                 make_post(2, text="", hidden=True)], BASE)
        first, second = self.row(1), self.row(2)
        self.assertEqual(first["media"], PHOTO)
        self.assertEqual(json.loads(first["media_json"]), PHOTO)
        self.assertEqual(first["hidden"], 0)
        self.assertEqual(second["media"], [])
        self.assertEqual(second["media_json"], "[]")
        self.assertEqual(second["hidden"], 1)

    def test_reread_refreshes_media(self):
        self.store.upsert_posts([make_post(media=PHOTO, has_photo=True)], BASE)
        self.store.upsert_posts([make_post(media=VIDEO, has_video=True)], BASE + 60)
        row = self.row()
        self.assertEqual(row["media"], VIDEO)
        self.assertEqual((row["has_photo"], row["has_video"]), (0, 1))

    def test_empty_reread_does_not_erase_stored_media(self):
        self.store.upsert_posts([make_post(media=PHOTO, has_photo=True)], BASE)
        # a later reading that sees no media (and even calls the post hidden)
        # must not wipe what an earlier reading stored
        self.store.upsert_posts([make_post(text="", media=[], hidden=True)], BASE + 60)
        row = self.row()
        self.assertEqual(row["media"], PHOTO)
        self.assertEqual(row["hidden"], 0)
        self.assertEqual(row["has_photo"], 1)

    def test_empty_reread_over_no_media_records_empty_and_hidden(self):
        self.store.upsert_posts([make_post(media=[])], BASE)
        self.store.upsert_posts([make_post(text="", media=[], hidden=True)], BASE + 60)
        row = self.row()
        self.assertEqual(row["media_json"], "[]")
        self.assertEqual(row["hidden"], 1)
        # and a post that becomes visible again clears the flag
        self.store.upsert_posts([make_post(text="다시 보임", media=[], hidden=False)], BASE + 120)
        self.assertEqual(self.row()["hidden"], 0)


class MediaMigrationTest(unittest.TestCase):
    # A schema 2 file: identity columns present, no media columns.
    OLD_SCHEMA = """
    CREATE TABLE messages (
        handle TEXT NOT NULL, post_id INTEGER NOT NULL, published_at TEXT NOT NULL,
        published_epoch INTEGER NOT NULL, text TEXT NOT NULL, links TEXT NOT NULL,
        forwarded INTEGER NOT NULL DEFAULT 0, forward_handle TEXT, forward_post_id INTEGER,
        forward_title TEXT, canonical_key TEXT, text_hash TEXT,
        has_photo INTEGER NOT NULL DEFAULT 0, has_video INTEGER NOT NULL DEFAULT 0,
        has_audio INTEGER NOT NULL DEFAULT 0, document_name TEXT, document_size TEXT, views TEXT,
        edited INTEGER NOT NULL DEFAULT 0, first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
        PRIMARY KEY (handle, post_id)
    );
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    INSERT INTO meta(key, value) VALUES ('schema_version', '2');
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "old.sqlite3")
        con = sqlite3.connect(self.path)
        con.executescript(self.OLD_SCHEMA)
        stamp = epoch_to_iso(BASE)
        con.execute("INSERT INTO messages (handle, post_id, published_at, published_epoch, text, links,"
                    " has_photo, canonical_key, first_seen_at, last_seen_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                   ("chan_a", 1, stamp, BASE - 100, "사진 글", "[]", 1, "chan_a/1", stamp, stamp))
        con.commit()
        con.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_schema2_database_gains_media_columns_in_place(self):
        store = Store(self.path)
        try:
            self.assertEqual(SCHEMA_VERSION, 4)
            self.assertEqual(store.db.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], "4")
            columns = {r[1]: r[2] for r in store.db.execute("PRAGMA table_info(messages)")}
            self.assertEqual(columns["media_json"], "TEXT")
            self.assertEqual(columns["hidden"], "INTEGER")
            row = store.query(0)[0]
            # stored before media extraction: unknown yet, not "no media"
            self.assertIsNone(row["media_json"])
            self.assertEqual(row["media"], [])
            self.assertEqual(row["hidden"], 0)
            self.assertEqual(row["text"], "사진 글")
        finally:
            store.close()

    def test_reread_fills_media_of_a_migrated_row(self):
        store = Store(self.path)
        try:
            store.upsert_posts([make_post(text="사진 글", media=PHOTO, has_photo=True)], BASE + 60)
            row = store.query(0)[0]
            self.assertEqual(row["media"], PHOTO)
            self.assertEqual(row["hidden"], 0)
        finally:
            store.close()
        # reopening keeps the filled values and does not re-migrate
        store = Store(self.path)
        try:
            self.assertEqual(store.query(0)[0]["media"], PHOTO)
        finally:
            store.close()

    def test_reread_without_media_marks_a_migrated_row_empty(self):
        store = Store(self.path)
        try:
            store.upsert_posts([make_post(text="사진 글", media=[])], BASE + 60)
            self.assertEqual(store.query(0)[0]["media_json"], "[]")
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
