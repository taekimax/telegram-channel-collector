"""Parse Telegram public channel preview pages (https://t.me/s/<handle>).

Standard library only. The page is turned into a small element tree and the
posts are read by CSS class, the same selectors a browser would use:

- post:       .tgme_widget_message[data-post="<handle>/<post_id>"]
- time:       time[datetime] inside the post (UTC, ISO 8601)
- text:       the post body .tgme_widget_message_text.js-message_text (never the
               .js-message_reply_text quote preview above it)
- forward:    .tgme_widget_message_forwarded_from_name (href https://t.me/<handle>/<id>)
- photo:      .tgme_widget_message_photo_wrap
- document:   .tgme_widget_message_document (title + size text only; never downloaded)

Attachments are recorded as flags and names. Nothing but the HTML page is fetched.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Dict, Iterator, List, Optional, Tuple

VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}

HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{3,64}$")
HASH_MIN_CHARS = 40              # a shorter body is too common to identify a post by
HASH_URL_RE = re.compile(r"https?://\S+|www\.\S+|t\.me/\S+")
HASH_NOISE_RE = re.compile(r"[^0-9A-Za-z가-힣]")


class ParseError(Exception):
    """A page that does not have the expected shape. `code` is stable for logs."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


# ---------------------------------------------------------------------------
# Minimal element tree
# ---------------------------------------------------------------------------


@dataclass
class Element:
    tag: str
    attrs: Dict[str, str]
    children: List[object] = field(default_factory=list)  # Element | str
    parent: Optional[Element] = None

    @property
    def classes(self) -> List[str]:
        return self.attrs.get("class", "").split()

    def has_class(self, name: str) -> bool:
        return name in self.classes

    def iter(self) -> Iterator[Element]:
        for child in self.children:
            if isinstance(child, Element):
                yield child
                yield from child.iter()

    def find_all(self, cls: Optional[str] = None, tag: Optional[str] = None) -> List[Element]:
        return [
            el for el in self.iter()
            if (cls is None or el.has_class(cls)) and (tag is None or el.tag == tag)
        ]

    def find(self, cls: Optional[str] = None, tag: Optional[str] = None) -> Optional[Element]:
        for el in self.iter():
            if (cls is None or el.has_class(cls)) and (tag is None or el.tag == tag):
                return el
        return None

    def raw_text(self) -> str:
        parts: List[str] = []
        self._collect(parts)
        return "".join(parts)

    def _collect(self, parts: List[str]) -> None:
        for child in self.children:
            if isinstance(child, str):
                parts.append(child)
            elif child.tag == "br":
                parts.append("\n")
            else:
                child._collect(parts)


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Element("#root", {})
        self.stack: List[Element] = [self.root]

    def handle_starttag(self, tag, attrs):
        el = Element(tag, {k: (v or "") for k, v in attrs}, parent=self.stack[-1])
        self.stack[-1].children.append(el)
        if tag not in VOID_TAGS:
            self.stack.append(el)

    def handle_startendtag(self, tag, attrs):
        el = Element(tag, {k: (v or "") for k, v in attrs}, parent=self.stack[-1])
        self.stack[-1].children.append(el)

    def handle_endtag(self, tag):
        if tag in VOID_TAGS:
            return
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return
        # Stray end tag: ignore.

    def handle_data(self, data):
        if self.stack[-1].tag in ("script", "style"):
            return
        self.stack[-1].children.append(data)


def build_tree(html: str) -> Element:
    builder = _TreeBuilder()
    builder.feed(html)
    builder.close()
    return builder.root


# ---------------------------------------------------------------------------
# Posts
# ---------------------------------------------------------------------------


@dataclass
class Post:
    handle: str
    post_id: int
    published_at: str  # UTC "YYYY-MM-DDTHH:MM:SSZ"
    text: str
    links: List[str]
    forwarded: bool = False
    forward_handle: Optional[str] = None
    forward_post_id: Optional[int] = None
    forward_title: Optional[str] = None
    has_photo: bool = False
    has_video: bool = False
    has_audio: bool = False
    document_name: Optional[str] = None
    document_size: Optional[str] = None
    views: Optional[str] = None
    edited: bool = False

    @property
    def url(self) -> str:
        return f"https://t.me/{self.handle}/{self.post_id}"

    @property
    def published_epoch(self) -> int:
        return iso_to_epoch(self.published_at)

    @property
    def canonical_key(self) -> str:
        return canonical_key(self.handle, self.post_id, self.forwarded,
                             self.forward_handle, self.forward_post_id)


@dataclass
class Page:
    posts: List[Post]
    channel_title: Optional[str]
    header_handle: Optional[str]
    has_history: bool
    has_more: bool


def canonical_handle(value: str) -> Optional[str]:
    value = (value or "").strip()
    for prefix in ("https://", "http://"):
        if value.lower().startswith(prefix):
            value = value[len(prefix):]
    for host in ("t.me/s/", "t.me/", "telegram.me/s/", "telegram.me/"):
        if value.lower().startswith(host):
            value = value[len(host):]
    value = value.split("?")[0].split("#")[0].strip("/").lstrip("@")
    if "/" in value or not HANDLE_RE.match(value):
        return None
    return value.lower()


def iso_to_epoch(value: str) -> int:
    return int(datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())


def epoch_to_iso(value: float) -> str:
    return datetime.fromtimestamp(int(value), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_utc(value: str) -> str:
    """Telegram writes `2026-12-10T09:01:02+00:00`. Accept any offset, return UTC Z."""
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ParseError("preview_time", value) from exc
    if parsed.tzinfo is None:
        raise ParseError("preview_time", value)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_text(raw: str) -> str:
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.replace("\u00a0", " ").split("\n")]
    return "\n".join(line for line in lines if line)


# ---------------------------------------------------------------------------
# Identity of a post: which original it is, and what its body says
# ---------------------------------------------------------------------------

def canonical_key(handle: str, post_id: int, forwarded: bool = False,
                  forward_handle: Optional[str] = None,
                  forward_post_id: Optional[int] = None) -> str:
    """The original post a row stands for, as `<channel>/<post_id>`.

    A forward carries a link to the post it copied, so every forward of the same
    original — in one channel or ten — answers with that original's address. A
    post that is not a forward (or a forward Telegram gave no origin for: a
    private channel, a person, a bot) stands for itself. Two rows with the same
    key are the same 글; keeping the key on each row is what lets the stored rows
    stay as they are (the incremental cursor and the 30-day statistics read them)
    while a reader sees one post.
    """
    if forwarded and forward_handle and forward_post_id:
        origin = canonical_handle(str(forward_handle)) or str(forward_handle).strip().lstrip("@").lower()
        return "%s/%s" % (origin, int(forward_post_id))
    return "%s/%s" % (handle, int(post_id))


def text_hash(raw: str) -> Optional[str]:
    """A fingerprint of a body, for the copies that carry no origin link.

    A forward from a private channel, a person or a bot has no address to match
    on, and channels copy each other by hand. Those posts are the same 글 when
    their words are the same, which is what this answers: the body with its
    addresses, spaces, line breaks and punctuation taken out, hashed to 16 hex
    characters. A body shorter than HASH_MIN_CHARS gets no hash — '속보' or a
    link is not distinctive, and matching two of them would hide one of them.
    """
    body = HASH_NOISE_RE.sub("", HASH_URL_RE.sub(" ", raw or ""))
    if len(body) < HASH_MIN_CHARS:
        return None
    return hashlib.sha1(body.encode("utf-8")).hexdigest()[:16]


def _parse_data_post(value: str) -> Tuple[str, int]:
    if "/" not in value:
        raise ParseError("preview_identity", value)
    raw_handle, raw_id = value.rsplit("/", 1)
    handle = canonical_handle(raw_handle)
    try:
        post_id = int(raw_id)
    except ValueError as exc:
        raise ParseError("preview_identity", value) from exc
    if handle is None or post_id <= 0:
        raise ParseError("preview_identity", value)
    return handle, post_id


def parse_forward_origin(href: str) -> Tuple[Optional[str], Optional[int]]:
    """`https://t.me/<handle>/<id>` -> (handle, id). Private links give (None, None)."""
    match = re.match(r"^https?://(?:t|telegram)\.me/(?:s/)?([^/?#]+)(?:/(\d+))?", href or "")
    if not match:
        return None, None
    name = match.group(1)
    if name in ("c", "joinchat") or name.startswith("+"):
        return None, None
    handle = canonical_handle(name)
    post_id = int(match.group(2)) if match.group(2) else None
    return handle, post_id


def message_text_el(node: Element) -> Optional[Element]:
    """The post's own body, never the replied-to quote above it.

    A t.me preview renders a reply quote as
    `.tgme_widget_message_text.js-message_reply_text` (cut short with `…`) and the
    post body as `.tgme_widget_message_text.js-message_text`. The quote comes first
    in document order, so a plain class lookup returns the truncated quote. Prefer
    the body marker and skip the quote marker; fall back to the first text element
    that is not a quote (older pages without the js- markers).
    """
    fallback = None
    for el in node.iter():
        if not el.has_class("tgme_widget_message_text"):
            continue
        if el.has_class("js-message_text"):
            return el
        if el.has_class("js-message_reply_text") or _inside_reply_quote(el):
            continue
        if fallback is None:
            fallback = el
    return fallback


def _inside_reply_quote(el: Element) -> bool:
    parent = el.parent
    while parent is not None:
        if parent.has_class("tgme_widget_message_reply"):
            return True
        parent = parent.parent
    return False


def parse_page(html: str, expected_handle: str) -> Page:
    """Parse one preview page. Raises ParseError when a post does not belong to the channel."""
    expected = canonical_handle(expected_handle)
    root = build_tree(html)
    posts: List[Post] = []
    seen = set()
    for node in root.iter():
        if not node.has_class("tgme_widget_message") or "data-post" not in node.attrs:
            continue
        handle, post_id = _parse_data_post(node.attrs["data-post"])
        if handle != expected or post_id in seen:
            raise ParseError("preview_identity", node.attrs["data-post"])
        seen.add(post_id)

        time_el = None
        date_el = node.find("tgme_widget_message_date")
        if date_el is not None:
            time_el = date_el.find(tag="time")
        if time_el is None:
            time_el = next((el for el in node.iter() if el.tag == "time" and el.attrs.get("datetime")), None)
        if time_el is None or not time_el.attrs.get("datetime"):
            raise ParseError("preview_time", f"{handle}/{post_id}")
        published_at = canonical_utc(time_el.attrs["datetime"])

        text_el = message_text_el(node)
        text = normalize_text(text_el.raw_text()) if text_el is not None else ""
        links: List[str] = []
        if text_el is not None:
            for a in text_el.find_all(tag="a"):
                href = a.attrs.get("href")
                if href and href not in links:
                    links.append(href)

        forward_el = node.find("tgme_widget_message_forwarded_from_name")
        forward_handle = forward_post_id = forward_title = None
        if forward_el is not None:
            forward_handle, forward_post_id = parse_forward_origin(forward_el.attrs.get("href", ""))
            title = " ".join(forward_el.raw_text().split())
            forward_title = title or None
        forwarded = node.find("tgme_widget_message_forwarded_from") is not None or forward_el is not None

        doc_name = doc_size = None
        doc_el = node.find("tgme_widget_message_document")
        if doc_el is not None:
            title_el = doc_el.find("tgme_widget_message_document_title")
            extra_el = doc_el.find("tgme_widget_message_document_extra")
            if title_el is not None:
                doc_name = normalize_text(title_el.raw_text()) or None
            if extra_el is not None:
                doc_size = normalize_text(extra_el.raw_text()) or None

        views_el = node.find("tgme_widget_message_views")
        meta_el = node.find("tgme_widget_message_meta")
        edited = False
        if meta_el is not None:
            own_text = "".join(c for c in meta_el.children if isinstance(c, str))
            edited = "edited" in own_text.lower() or meta_el.find("tgme_widget_message_edited") is not None

        posts.append(Post(
            handle=handle,
            post_id=post_id,
            published_at=published_at,
            text=text,
            links=links,
            forwarded=forwarded,
            forward_handle=forward_handle,
            forward_post_id=forward_post_id,
            forward_title=forward_title,
            has_photo=node.find("tgme_widget_message_photo_wrap") is not None,
            has_video=node.find("tgme_widget_message_video_player") is not None
            or node.find("tgme_widget_message_video") is not None,
            has_audio=node.find("tgme_widget_message_voice") is not None
            or node.find("tgme_widget_message_audio") is not None,
            document_name=doc_name,
            document_size=doc_size,
            views=normalize_text(views_el.raw_text()) if views_el is not None else None,
            edited=edited,
        ))

    title_el = root.find("tgme_channel_info_header_title")
    channel_title = normalize_text(title_el.raw_text()) if title_el is not None else None
    header_handle = None
    username_el = root.find("tgme_channel_info_header_username")
    if username_el is not None:
        link = username_el.find(tag="a")
        href = link.attrs.get("href", "") if link is not None else ""
        header_handle, _ = parse_forward_origin(href)
        if header_handle is None:
            header_handle = canonical_handle(username_el.raw_text())
    has_history = any(
        el.has_class("tgme_channel_history") for el in root.iter()
    )
    has_more = any(
        el.has_class("tme_messages_more") or el.has_class("js-messages_more") for el in root.iter()
    )
    return Page(
        posts=posts,
        channel_title=channel_title or None,
        header_handle=header_handle,
        has_history=has_history,
        has_more=has_more,
    )
