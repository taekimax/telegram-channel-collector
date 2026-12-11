"""Synthetic t.me/s pages and a fake fetcher, so tests never touch the network."""

from __future__ import annotations

import html
import re
from typing import Dict, List, Optional

from tgcollect.fetch import ALLOWED_URL, FetchError, Response
from tgcollect.parser import epoch_to_iso

BASE = 1_765_000_000  # fixed clock for tests (2025-12-06 UTC)


def post_html(handle: str, post_id: int, epoch: int, text: str, forward: Optional[str] = None) -> str:
    fwd = ""
    if forward:
        fwd = (f'<div class="tgme_widget_message_forwarded_from">Forwarded from '
               f'<a class="tgme_widget_message_forwarded_from_name" href="https://t.me/{forward}">'
               f'<span>{forward} 제목</span></a></div>')
    iso = epoch_to_iso(epoch).replace("Z", "+00:00")
    return (f'<div class="tgme_widget_message_wrap"><div class="tgme_widget_message js-widget_message" '
            f'data-post="{handle}/{post_id}"><div class="tgme_widget_message_bubble">{fwd}'
            f'<div class="tgme_widget_message_text">{html.escape(text)}</div>'
            f'<div class="tgme_widget_message_footer"><span class="tgme_widget_message_meta">'
            f'<a class="tgme_widget_message_date" href="https://t.me/{handle}/{post_id}">'
            f'<time datetime="{iso}">x</time></a></span></div></div></div></div>')


def page_html(handle: str, posts: List[dict], has_more: bool, header: Optional[str] = None,
              title: str = "테스트 채널") -> str:
    header = header or handle
    more = f'<div class="tme_messages_more js-messages_more" data-before="{posts[0]["id"]}"></div>' if has_more else ""
    body = "".join(post_html(handle, p["id"], p["epoch"], p["text"], p.get("forward")) for p in posts)
    return (f'<html><body><div class="tgme_channel_info_header">'
            f'<div class="tgme_channel_info_header_title">{html.escape(title)}</div>'
            f'<div class="tgme_channel_info_header_username"><a href="https://t.me/{header}">@{header}</a></div></div>'
            f'<section class="tgme_channel_history js-message_history">{more}{body}</section></body></html>')


class FakeFetcher:
    """Serves channels as Telegram does: 20 posts per page, oldest first, `before=` pages back."""

    def __init__(self, channels: Dict[str, List[dict]], page_size: int = 20):
        self.channels = channels
        self.page_size = page_size
        self.requests: List[str] = []
        self.fail: Dict[str, str] = {}
        self.stall: set = set()

    def get(self, url: str) -> Response:
        if not ALLOWED_URL.match(url):
            raise FetchError("url_not_allowed", url)
        self.requests.append(url)
        m = re.match(r"^https://t\.me/s/([A-Za-z0-9_]+)(?:\?before=(\d+))?$", url)
        handle, before = m.group(1), m.group(2)
        if handle in self.fail:
            raise FetchError(self.fail[handle], url)
        posts = sorted(self.channels.get(handle, []), key=lambda p: p["id"])
        if before is not None and handle not in self.stall:
            posts = [p for p in posts if p["id"] < int(before)]
        chunk = posts[-self.page_size:]
        has_more = len(posts) > len(chunk)
        return Response(url=url, final_url=url, status=200, content_type="text/html; charset=utf-8",
                        body=page_html(handle, chunk, has_more))


def make_posts(count: int, newest_epoch: int, spacing: int, text: str = "한국어 본문입니다 테스트",
               start_id: int = 1) -> List[dict]:
    """`count` posts, newest at `newest_epoch`, `spacing` seconds apart, ids ascending with time."""
    return [{"id": start_id + i, "epoch": newest_epoch - (count - 1 - i) * spacing, "text": text}
            for i in range(count)]


class Clock:
    def __init__(self, now: int = BASE):
        self.now = now

    def __call__(self) -> float:
        return float(self.now)
