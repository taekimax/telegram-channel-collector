import os
import unittest

from tgcollect.fetch import ALLOWED_URL, preview_url
from tgcollect.parser import ParseError, canonical_handle, parse_forward_origin, parse_page

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "sample_page.html")


class ParserTest(unittest.TestCase):
    def setUp(self):
        with open(FIXTURE, encoding="utf-8") as fh:
            self.html = fh.read()

    def test_parses_posts_and_header(self):
        page = parse_page(self.html, "sample_channel")
        self.assertEqual([p.post_id for p in page.posts], [101, 102, 103])
        self.assertEqual(page.channel_title, "샘플 리서치 채널")
        self.assertEqual(page.header_handle, "sample_channel")
        self.assertTrue(page.has_history)
        self.assertTrue(page.has_more)

    def test_text_links_time(self):
        p = parse_page(self.html, "sample_channel").posts[0]
        self.assertEqual(p.text, "반도체 업황 점검\nHBM 공급 부족이 이어집니다. 보고서")
        self.assertEqual(p.links, ["https://example.com/report?id=1"])
        self.assertEqual(p.published_at, "2026-12-10T09:01:02Z")
        self.assertEqual(p.views, "1.2K")
        self.assertFalse(p.edited)

    def test_forward_photo_edited(self):
        p = parse_page(self.html, "sample_channel").posts[1]
        self.assertTrue(p.forwarded)
        self.assertEqual((p.forward_handle, p.forward_post_id, p.forward_title), ("origin_channel", 55, "원본 채널"))
        self.assertTrue(p.has_photo)
        self.assertTrue(p.edited)

    def test_document_is_metadata_only_and_offset_converted(self):
        p = parse_page(self.html, "sample_channel").posts[2]
        self.assertEqual(p.document_name, "기업분석_리포트.pdf")
        self.assertEqual(p.document_size, "2.4 MB")
        self.assertEqual(p.text, "")
        self.assertEqual(p.published_at, "2026-12-10T02:00:00Z")

    def test_reply_quote_is_not_taken_for_the_body(self):
        # t.me puts the replied-to quote (cut with ...) before the body, and both
        # carry .tgme_widget_message_text. The body marker must win.
        html = self.html.replace(
            '<div class="tgme_widget_message_text js-message_text" dir="auto">반도체',
            '<div class="tgme_widget_message_reply accent_color">'
            '<a class="tgme_widget_message_author_name" href="https://t.me/sample_channel/99">샘플</a>'
            '<div class="tgme_widget_message_text js-message_reply_text" dir="auto">앞 글의 인용 미리보기…</div>'
            '</div>'
            '<div class="tgme_widget_message_text js-message_text" dir="auto">반도체',
        )
        p = parse_page(html, "sample_channel").posts[0]
        self.assertEqual(p.text, "반도체 업황 점검\nHBM 공급 부족이 이어집니다. 보고서")
        self.assertEqual(p.links, ["https://example.com/report?id=1"])

    def test_quote_alone_is_not_the_body(self):
        html = self.html.replace(
            '<div class="tgme_widget_message_text js-message_text" dir="auto">수출 데이터 요약: 12월 1~10일 반도체 수출 증가</div>',
            '<div class="tgme_widget_message_reply">'
            '<div class="tgme_widget_message_text js-message_reply_text">원문 인용…</div></div>',
        )
        p = parse_page(html, "sample_channel").posts[1]
        self.assertEqual(p.text, "")

    def test_quote_container_without_js_markers_is_skipped(self):
        html = self.html.replace(
            '<div class="tgme_widget_message_text js-message_text" dir="auto">반도체',
            '<div class="tgme_widget_message_reply">'
            '<div class="tgme_widget_message_text" dir="auto">옛 형식 인용…</div></div>'
            '<div class="tgme_widget_message_text" dir="auto">반도체',
        )
        p = parse_page(html, "sample_channel").posts[0]
        self.assertEqual(p.text, "반도체 업황 점검\nHBM 공급 부족이 이어집니다. 보고서")

    def test_script_content_ignored(self):
        page = parse_page(self.html, "sample_channel")
        self.assertNotIn("evil", [p.handle for p in page.posts])

    def test_foreign_post_rejected(self):
        with self.assertRaises(ParseError) as ctx:
            parse_page(self.html, "other_channel")
        self.assertEqual(ctx.exception.code, "preview_identity")

    def test_one_broken_post_is_skipped_not_the_whole_page(self):
        # One post with no usable time must not sink the channel: the
        # other posts parse and the skip is reported as a warning.
        broken = self.html.replace('datetime="2026-12-10T09:01:02+00:00"', "")
        page = parse_page(broken, "sample_channel")
        self.assertEqual([p.post_id for p in page.posts], [102, 103])
        self.assertEqual(len(page.warnings), 1)
        self.assertIn("preview_time", page.warnings[0])

    def test_every_post_broken_still_rejected(self):
        # All posts broken = layout change / wrong channel, not one bad
        # post: refuse the page instead of an empty "success".
        import re
        broken = re.sub(r'datetime="[^"]*"', "", self.html)
        with self.assertRaises(ParseError) as ctx:
            parse_page(broken, "sample_channel")
        self.assertEqual(ctx.exception.code, "preview_time")

    def test_only_http_links_are_stored(self):
        html = self.html.replace(
            "https://example.com/report?id=1", "javascript:alert(1)")
        page = parse_page(html, "sample_channel")
        self.assertEqual(page.posts[0].links, [])

    def test_handles(self):
        for raw in ("@Sample_Channel", "https://t.me/sample_channel", "t.me/s/sample_channel", "sample_channel"):
            self.assertEqual(canonical_handle(raw), "sample_channel")
        for raw in ("https://t.me/c/123/4", "t.me/+abcdef", "a", "bad-name", "https://t.me/joinchat/x/y"):
            self.assertIsNone(canonical_handle(raw))
        self.assertEqual(parse_forward_origin("https://t.me/c/123/4"), (None, None))

    def test_only_preview_pages_allowed(self):
        self.assertTrue(ALLOWED_URL.match(preview_url("sample_channel")))
        self.assertTrue(ALLOWED_URL.match(preview_url("sample_channel", 42)))
        for url in ("https://t.me/sample_channel/103", "https://cdn4.telesco.pe/file/x.pdf",
                    "https://t.me/s/sample_channel?before=1&x=2", "http://t.me/s/sample_channel"):
            self.assertIsNone(ALLOWED_URL.match(url))


if __name__ == "__main__":
    unittest.main()
