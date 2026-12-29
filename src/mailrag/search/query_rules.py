"""Bounded, local search syntax. No eval, shell, SQL or raw FTS expressions."""

import calendar
import re
from datetime import date, timedelta
from email.utils import parseaddr

from mailrag.insights.mail_stats import language

LANG = {
    "en": "Likely English",
    "fr": "Likely French",
    "ar": "Arabic script",
    "unknown": "Other / uncertain",
}
FILES = {"filetype", "filename", "larger", "smaller"}
OPTIONS = {
    "has": ("attachment", "no-attachment", "unknown"),
    "sort": ("newest", "oldest", "relevance"),
    "group": ("thread", "message"),
    "in": ("documents", "emails", "all"),
    "is": ("bookmarked",),
    "lang": tuple(LANG),
}
TOKEN = re.compile(
    r'(?<!\S)(-?(?:from|to|subject|domain)|after|before|has|sort|group|year|month|newer|older|lang|is|in|filetype|filename|larger|smaller):("[^"]*"|[^\s"]*)(?=\s|$)',
    re.IGNORECASE,
)
NATURAL = re.compile(
    r'"[^"]*"|(?<!\w)(last month|le mois dernier|الشهر الماضي|للشهر الماضي|last year|l[’\']année dernière|العام الماضي|للعام الماضي|السنة الماضية|للسنة الماضية|last summer|l[’\']été dernier|الصيف الماضي|للصيف الماضي)(?!\w)',
    re.IGNORECASE,
)


def month_start(today, delta):
    y, m = divmod(today.year * 12 + today.month - 1 + delta, 12)
    return date(y, m + 1, 1)


def interval(today, key, value):
    try:
        if key == "year" and re.fullmatch("[0-9]{4}", value):
            year = int(value)
            return date(year, 1, 1), date(year + 1, 1, 1)
        if key == "month" and re.fullmatch("[0-9]{4}-[0-9]{2}", value):
            start = date.fromisoformat(value + "-01")
            return start, month_start(start, 1)
        if key in ("newer", "older") and re.fullmatch("[1-9][0-9]{0,3}[dwmy]", value):
            n = int(value[:-1])
            unit = value[-1]
            if unit in "dw":
                boundary = today - timedelta(days=n * (7 if unit == "w" else 1))
            else:
                start = month_start(today, -n * (12 if unit == "y" else 1))
                boundary = start.replace(
                    day=min(today.day, calendar.monthrange(start.year, start.month)[1])
                )
            return (boundary, None) if key == "newer" else (None, boundary)
        if key in ("after", "before"):
            day = date.fromisoformat(value)
            if day.isoformat() == value:
                return (day, None) if key == "after" else (None, day)
    except (ValueError, OverflowError):
        pass
    raise ValueError(
        f"Invalid {key}: date. Use YYYY-MM-DD, year:2025, month:2025-06 or newer:30d."
    )


def parse_filters(query, today):
    f = {}
    seen = set()
    notices = []

    def bound(low, high):
        if low:
            f["after"] = max(low, f.get("after", date.min))
        if high:
            f["before"] = min(high, f.get("before", date.max))

    def operator(m):
        key, value = m.groups()
        key = key.casefold()
        value = value.strip('"').strip().casefold()
        if key in seen or not value:
            raise ValueError(f"Use one nonempty {key}: filter.")
        seen.add(key)
        if key in OPTIONS and value not in OPTIONS[key]:
            raise ValueError(f"Use {key}: with " + ", ".join(OPTIONS[key]))
        if key in ("after", "before", "year", "month", "newer", "older"):
            bound(*interval(today, key, value))
        else:
            if key in ("larger", "smaller"):
                size = re.fullmatch(r"([0-9]{1,10})(b|kb|mb|gb)?", value)
                if not size:
                    raise ValueError("Use a size such as larger:5MB.")
                value = int(size[1]) * 1024 ** ("b", "kb", "mb", "gb").index(
                    size[2] or "b"
                )
            f[key] = value
        return " "

    def natural(m):
        if not m[1]:
            return m[0]
        term = m[1].casefold()
        if term.startswith("لل"):
            term = "ال" + term[2:]
        if term in ("last month", "le mois dernier", "الشهر الماضي"):
            bound(month_start(today, -1), month_start(today, 0))
        elif term in ("last summer", "l'été dernier", "l’été dernier", "الصيف الماضي"):
            year = today.year - int(today.month < 9)
            bound(date(year, 6, 1), date(year, 9, 1))
        else:
            bound(date(today.year - 1, 1, 1), date(today.year, 1, 1))
        return " "

    if query.count('"') % 2:
        raise ValueError("Close the double quotation marks.")
    # Quoted phrases are opaque, including things that look like operators.
    pattern = re.compile(r'"[^"]*"|' + TOKEN.pattern, re.IGNORECASE)
    text = pattern.sub(lambda m: operator(m) if m[1] else m[0], query)
    text = NATURAL.sub(natural, text).strip()
    if "after" in f and "before" in f and f["after"] >= f["before"]:
        raise ValueError("The start date must precede the end date.")
    if (
        seen & {"year", "month", "older", "newer"}
        or text != pattern.sub(" ", query).strip()
    ):
        notices.extend(f"{k}:{f[k]}" for k in ("after", "before") if k in f)
    if seen:
        text = re.sub(r"^AND\s+|\s+AND$", "", text).strip()
    return f, text, notices


class Expression:
    """Text-only AND/OR with parentheses. Metadata predicates always intersect."""

    def __init__(self, text):
        self.phrases = [s.casefold() for s in re.findall(r'"([^"]*)"', text)]
        if any(not p.strip() for p in self.phrases):
            raise ValueError("Enter some text between the quotes.")
        self.tree = None
        self.text = text.replace('"', "").strip()
        if not re.search(r"\b(?:AND|OR)\b", re.sub(r'"[^"]*"', "", text)):
            return
        tokens = re.findall(r'"[^"]+"|[()]|[^()\s"]+', text)
        if len(tokens) > 80:
            raise ValueError("Too many Boolean terms.")
        self.text = " ".join(
            t.strip('"') for t in tokens if t not in ("AND", "OR", "(", ")")
        )
        self.phrases = []
        stack = []
        ops = []

        def reduce():
            if len(stack) < 2:
                raise ValueError("Invalid Boolean expression.")
            right = stack.pop()
            stack.append((ops.pop(), stack.pop(), right))

        need = True
        for t in tokens:
            if t == "(" and need:
                ops.append(t)
            elif t == ")" and not need:
                while ops and ops[-1] != "(":
                    reduce()
                if not ops:
                    raise ValueError("Unmatched parenthesis.")
                ops.pop()
            elif t in ("AND", "OR") and not need:
                while ops and ops[-1] != "(" and (t == "OR" or ops[-1] == "AND"):
                    reduce()
                ops.append(t)
                need = True
            elif t not in ("(", ")", "AND", "OR") and need:
                stack.append(t.strip('"').casefold())
                need = False
            else:
                raise ValueError(
                    "Use AND or OR between terms. Quote multi-word phrases."
                )
        if need or "(" in ops:
            raise ValueError("Incomplete Boolean expression.")
        while ops:
            reduce()
        self.tree = stack[0]

    def matches(self, text):
        text = text.casefold()

        def test(node):
            if isinstance(node, str):
                return node in text
            op, left, right = node
            return (
                (test(left) and test(right))
                if op == "AND"
                else (test(left) or test(right))
            )

        return test(self.tree) if self.tree else all(p in text for p in self.phrases)


def headers(f, sender, recipient, subject):
    for field, value in [("from", sender), ("to", recipient), ("subject", subject)]:
        value = (value or "").casefold()
        if f.get(field, "") not in value or (
            "-" + field in f and f["-" + field] in value
        ):
            return False
    if "domain" in f or "-domain" in f:
        try:
            host = parseaddr(sender or "")[1].rpartition("@")[2].casefold()
        except (ValueError, IndexError):
            host = ""
        for key in ("domain", "-domain"):
            if key in f and (host == f[key] or host.endswith("." + f[key])) != (
                key == "domain"
            ):
                return False
    return True


def file_matches(f, name, size):
    name = name.casefold()
    return (
        f.get("filename", "") in name
        and ("filetype" not in f or name.endswith("." + f["filetype"].lstrip(".")))
        and size > f.get("larger", -1)
        and size < f.get("smaller", 2**63)
    )


def language_matches(f, text):
    return "lang" not in f or language(text) == LANG[f["lang"]]
