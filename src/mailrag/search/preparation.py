"""Conservative derived-text processing. Never rewrite the archived body or MIME."""

import re
from contextlib import suppress
from email import policy
from email.parser import BytesParser
from urllib.parse import urlsplit, urlunsplit

from mailrag.search.core import VisibleText


class Lines(VisibleText):
    def __init__(self):
        super().__init__()
        self.depth = 0

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if tag == "blockquote":
            self.depth += 1
        if tag in {"blockquote", "div", "br", "p", "li", "tr"} and not self.hidden:
            self.parts.append("\n" + ("> " if self.depth else ""))

    def handle_endtag(self, tag):
        if tag == "blockquote":
            self.depth = max(0, self.depth - 1)
            self.parts.append("\n")
        super().handle_endtag(tag)


def untrack(match):
    value = match.group()
    try:
        url = urlsplit(value)
        query = "&".join(
            p for p in url.query.split("&") if not p.lower().startswith("utm_")
        )
        return urlunsplit(url._replace(query=query)) if query != url.query else value
    except ValueError:
        return value


def cleaned_reply(db, key, body, raw):
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    refs = re.findall(
        r"<[^<>]{1,512}>", str(msg.get("In-Reply-To") or msg.get("References") or "")
    )
    if not refs or re.match(r"(?i)^\s*(?:fw|fwd|tr)\s*:", str(msg.get("Subject", ""))):
        return body
    # Match only an unambiguous direct parent, never an unrelated message
    # containing the same signature or legal notice.
    matches = db.execute(
        """SELECT a.body FROM main.mail m JOIN archive.originals a USING(digest)
        WHERE m.message_id=? AND m.digest!=? LIMIT 2""",
        (refs[-1], key),
    ).fetchall()
    if len(matches) != 1:
        return body
    parent = matches[0][0]
    part = msg.get_body(preferencelist=("plain", "html"))
    if not part:
        return body
    text = part.get_content()
    if not isinstance(text, str):
        return body
    if part.get_content_type() == "text/html":
        parser = Lines()
        parser.feed(text)
        parser.close()
        text = " ".join(parser.parts)
    if re.search(
        r"(?im)^\s*-+\s*(?:forwarded message|message transféré|original message)", text
    ):
        return body
    kept = []
    removed = False
    for line in text.splitlines():
        stripped = line.lstrip()
        quote = " ".join(stripped[1:].split()) if stripped.startswith(">") else ""
        if len(quote) >= 24 and quote in parent:
            removed = True
        else:
            kept.append(line)
    result = " ".join(" ".join(kept).split())
    # Retain quote-only replies and any unique or unverified material.
    return result if removed and result.strip("> ") else body


def prepare(db, key, body, raw=None):
    if not body:
        return body
    # Avoid reparsing large attachments. Only bounded replies are candidates.
    limit = 4 * 1024 * 1024
    if raw is None:
        row = db.execute(
            "SELECT raw FROM archive.originals WHERE digest=? AND length(raw)<=?",
            (key, limit),
        ).fetchone()
        raw = row[0] if row else None
    if (
        raw
        and len(raw) <= limit
        and re.search(rb"(?im)^(?:in-reply-to|references):", raw[:32768])
    ):
        # Keep the full body if a malformed reply cannot be simplified.
        with suppress(ValueError, LookupError, TypeError, RecursionError):
            body = cleaned_reply(db, key, body, raw)
    return re.sub(r"https?://\S+", untrack, body, flags=re.IGNORECASE)
