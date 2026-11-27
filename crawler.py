"""
Page scanner for the Bulk Downloader.

Given the HTML of a web page (or the text of a CSS file) this module works out
which files the page uses: images, videos, stylesheets, scripts, fonts and
documents. It only uses the Python standard library.

It does NOT run JavaScript, so assets that are injected by a script after the
page loads (typical for React/Vue single-page apps) are not visible to it.
"""

import json
import re
from html.parser import HTMLParser
from pathlib import PurePosixPath
from urllib.parse import urljoin, urlparse, unquote, urldefrag

# Asset "types" the user can pick in the UI.
ASSET_TYPES = ("html", "css", "js", "images", "videos", "fonts", "documents")

# Internal "kind" of each discovered URL -> UI asset type.
KIND_TO_TYPE = {
    "image": "images",
    "video": "videos",
    "embed": "videos",   # YouTube/Vimeo/... iframe (needs yt-dlp)
    "stream": "videos",  # .m3u8 / .mpd manifests (needs yt-dlp)
    "css": "css",
    "js": "js",
    "font": "fonts",
    "document": "documents",
}

IMAGE_EXTS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg", ".ico",
    ".tiff", ".tif", ".avif", ".heic", ".heif",
}
VIDEO_EXTS = {
    ".mp4", ".webm", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".m4v",
    ".mpg", ".mpeg", ".3gp", ".ogv",
    # audio is grouped with video
    ".mp3", ".m4a", ".wav", ".ogg", ".aac", ".flac", ".opus",
}
STREAM_EXTS = {".m3u8", ".mpd"}
FONT_EXTS = {".woff", ".woff2", ".ttf", ".otf", ".eot"}
DOC_EXTS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".csv",
    ".txt", ".zip", ".rar", ".7z", ".odt", ".ods", ".odp", ".epub",
}

# Hosts whose <iframe> embeds can be downloaded with yt-dlp.
EMBED_HOST_RE = re.compile(
    r"(^|\.)(youtube\.com|youtube-nocookie\.com|youtu\.be|vimeo\.com|dailymotion\.com"
    r"|wistia\.com|wistia\.net|loom\.com|streamable\.com)$"
)

# (host regex, path regex) pairs: a URL on that host is a *video page* (not just any page).
_VIDEO_PAGE_RULES = (
    (re.compile(r"(^|\.)youtube(-nocookie)?\.com$"), re.compile(r"^/(embed|shorts|v|live)/[\w-]{6,}")),
    (re.compile(r"(^|\.)youtu\.be$"), re.compile(r"^/[\w-]{6,}")),
    (re.compile(r"(^|\.)vimeo\.com$"), re.compile(r"/\d{5,}")),
    (re.compile(r"(^|\.)dailymotion\.com$"), re.compile(r"^/(embed/)?video/")),
    (re.compile(r"(^|\.)wistia\.(com|net)$"), re.compile(r"/(embed/(iframe|medias)/|medias/)\w+")),
    (re.compile(r"(^|\.)loom\.com$"), re.compile(r"^/(embed|share)/")),
    (re.compile(r"(^|\.)streamable\.com$"), re.compile(r"^/(e/)?\w{4,}$")),
)

SKIP_SCHEMES = ("data:", "javascript:", "mailto:", "tel:", "blob:", "about:", "#")

# Attributes that hold a (possibly lazy-loaded) single image URL.
IMG_SRC_ATTRS = ("src", "data-src", "data-lazy-src", "data-original", "data-lazy")
IMG_SRCSET_ATTRS = ("srcset", "data-srcset", "data-lazy-srcset")
# Attributes that may hold a lazy-loaded / custom <video> or <audio> source.
MEDIA_SRC_ATTRS = ("src", "data-src", "data-lazy-src", "data-video-src", "data-video", "data-mp4")
# Attributes that commonly hold a CSS background image.
BG_ATTRS = ("data-bg", "data-background", "data-background-image", "data-bg-src")

_CSS_URL_RE = re.compile(r"""url\(\s*(['"]?)(.*?)\1\s*\)""", re.I | re.S)
_CSS_IMPORT_RE = re.compile(r"""@import\s+(?:url\(\s*)?(['"])(.*?)\1""", re.I)
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _ext(url: str) -> str:
    return PurePosixPath(unquote(urlparse(url).path)).suffix.lower()


def kind_from_url(url: str):
    """Classify a URL by file extension. Returns a kind or None if unknown."""
    ext = _ext(url)
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in STREAM_EXTS:
        return "stream"
    if ext in FONT_EXTS:
        return "font"
    if ext in DOC_EXTS:
        return "document"
    if ext == ".css":
        return "css"
    if ext in (".js", ".mjs"):
        return "js"
    return None


def is_embed_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return bool(EMBED_HOST_RE.search(host))


def is_video_page_url(url: str) -> bool:
    """True for a URL that points at one specific video on a known video site."""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if not host:
        return False
    if re.search(r"(^|\.)youtube(-nocookie)?\.com$", host) and p.path == "/watch":
        return bool(re.search(r"(^|&)v=[\w-]{6,}", p.query))
    for host_re, path_re in _VIDEO_PAGE_RULES:
        if host_re.search(host):
            return bool(path_re.search(p.path))
    return False


def normalize_embed_url(url: str) -> str:
    """Turn YouTube embed/short URLs into watch URLs so yt-dlp handles them cleanly."""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if "youtube" in host:
        m = re.match(r"^/(?:embed|v|shorts|live)/([\w-]{11})(?![\w-])", p.path)
        if m:
            return f"https://www.youtube.com/watch?v={m.group(1)}"
    elif host == "youtu.be" or host.endswith(".youtu.be"):
        m = re.match(r"^/([\w-]{11})(?![\w-])", p.path)
        if m:
            return f"https://www.youtube.com/watch?v={m.group(1)}"
    return url


def _video_page_from_id(platform: str, vid: str):
    """Build a video URL from a (data-platform, data-video-id) pair, or None."""
    platform = (platform or "").strip().lower()
    vid = (vid or "").strip()
    if not re.fullmatch(r"[\w-]{5,}", vid):
        return None
    if platform == "youtube":
        return f"https://www.youtube.com/watch?v={vid}"
    if platform == "vimeo" and vid.isdigit():
        return f"https://vimeo.com/{vid}"
    if platform == "dailymotion":
        return f"https://www.dailymotion.com/video/{vid}"
    return None


def parse_srcset(value: str):
    """Return [(url, score)] for a srcset attribute (score = width or density)."""
    out = []
    i, n = 0, len(value)
    while i < n:
        while i < n and (value[i].isspace() or value[i] == ","):
            i += 1
        j = i
        while j < n and not value[j].isspace():
            j += 1
        url = value[i:j]
        i = j
        if not url:
            break
        descriptor = ""
        if url.endswith(","):
            url = url.rstrip(",")
        else:
            k = value.find(",", i)
            if k == -1:
                k = n
            descriptor = value[i:k].strip()
            i = k + 1
        score = 0.0
        m = re.match(r"^(\d+(?:\.\d+)?)([wx])$", descriptor)
        if m:
            score = float(m.group(1)) * (1000 if m.group(2) == "x" else 1)
        out.append((url, score))
    return out


def best_srcset_url(value: str):
    """Largest candidate from a srcset (the highest-quality version)."""
    candidates = parse_srcset(value or "")
    if not candidates:
        return None
    return max(candidates, key=lambda c: c[1])[0]


def parse_css(text: str):
    """
    Pull URLs out of CSS text.
    Returns (imports, urls): @import targets, and everything inside url(...).
    """
    text = _CSS_COMMENT_RE.sub("", text or "")
    imports = [m.group(2).strip() for m in _CSS_IMPORT_RE.finditer(text)]
    urls = [m.group(2).strip() for m in _CSS_URL_RE.finditer(text)]
    # url() inside @import url(...) is also matched above; that's harmless
    # because the caller de-duplicates and classifies by kind.
    return imports, urls


# ---------------------------------------------------------------------------
# CSS rule parsing (so we can tell which rules a page actually uses)
# ---------------------------------------------------------------------------

# strings, braces, semicolons and parentheses: the only tokens that matter
_TOK = re.compile(r'''"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[{};()]''', re.S)
_BRACE = re.compile(r'''"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[{}]''', re.S)

# CSS properties whose url() is an image that is actually painted on the page.
# (cursor, filter, behavior ... are deliberately left out)
_IMG_PROP_RE = re.compile(
    r"^(?:-webkit-|-moz-|-o-|-ms-)?(?:background(?:-image)?|border-image(?:-source)?|"
    r"list-style(?:-image)?|content|mask(?:-image)?|mask-border(?:-source)?|shape-outside)$"
)
_IMAGE_SET_RE = re.compile(r"image-set\(([^)]*)\)", re.I)
_QUOTED_RE = re.compile(r"""(['"])(.*?)\1""")
_VAR_REF_RE = re.compile(r"var\(\s*(--[\w-]+)")
_AT_NAME_RE = re.compile(r"@([\w-]+)")

_RECURSE_AT_RULES = {"media", "supports", "layer", "container", "document", "scope",
                     "starting-style"}


def _parse_level(text, ctx, out):
    """
    Walk one nesting level of CSS and append to `out`:
      ("rule", selector, body)  - a normal style rule
      ("fontface", "", body)    - an @font-face block
    Rules inside @media/@supports/@layer are included; @media print, @keyframes
    and other at-rules are skipped.
    """
    n = len(text)
    start = i = paren = 0
    while True:
        m = _TOK.search(text, i)
        if not m:
            break
        t = m.group()
        i = m.end()
        if t[0] in "\"'":
            continue
        if t == "(":
            paren += 1
        elif t == ")":
            paren = max(0, paren - 1)
        elif paren:
            continue
        elif t == ";":
            start = i
        elif t == "}":
            start = i
        elif t == "{":
            prelude = text[start:m.start()].strip()
            depth, j = 1, i
            while depth:
                m2 = _BRACE.search(text, j)
                if not m2:
                    j = n + 1
                    break
                j = m2.end()
                tok = m2.group()
                if tok == "{":
                    depth += 1
                elif tok == "}":
                    depth -= 1
            body = text[i:j - 1]
            i = start = min(j, n)
            if not prelude:
                continue
            if prelude.startswith("@"):
                nm = _AT_NAME_RE.match(prelude)
                name = nm.group(1).lower() if nm else ""
                if name == "font-face":
                    out.append(("fontface", "", body))
                elif name == "media":
                    q = prelude[6:].lower()
                    if re.search(r"\bprint\b", q) and not re.search(r"\b(screen|all)\b", q):
                        continue
                    _parse_level(body, ctx, out)
                elif name in _RECURSE_AT_RULES:
                    _parse_level(body, ctx, out)
                # everything else (@keyframes, @page, @property ...) is ignored
            else:
                out.append(("rule", prelude, body))


def _split_decls(body):
    """Split a declaration block into [(property, value)]."""
    out, start, i, paren = [], 0, 0, 0

    def add(chunk):
        if ":" not in chunk:
            return
        prop, _, val = chunk.partition(":")
        m = re.search(r"(-{0,2}[\w][\w-]*)\s*$", prop)
        if m:
            out.append((m.group(1).lower(), val.strip()))

    while True:
        m = _TOK.search(body, i)
        if not m:
            break
        t = m.group()
        i = m.end()
        if t[0] in "\"'":
            continue
        if t == "(":
            paren += 1
        elif t == ")":
            paren = max(0, paren - 1)
        elif t == ";" and not paren:
            add(body[start:m.start()])
            start = i
    add(body[start:])
    return out


def _value_urls(value):
    """All url(...) targets and image-set("...") strings in a CSS value."""
    urls = [m.group(2).strip() for m in _CSS_URL_RE.finditer(value)]
    for m in _IMAGE_SET_RE.finditer(value):
        urls.extend(q.group(2).strip() for q in _QUOTED_RE.finditer(m.group(1)))
    return [u for u in urls if u]


# ---------------------------------------------------------------------------
# A tiny DOM + CSS selector matcher (standard library only)
# ---------------------------------------------------------------------------

_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
              "meta", "param", "source", "track", "wbr"}
# opening <key> implicitly closes an open <one of values> (stopping at the stop tags)
_AUTO_CLOSE = {
    "li": ({"li"}, {"ul", "ol", "menu"}),
    "dt": ({"dt", "dd"}, {"dl"}),
    "dd": ({"dt", "dd"}, {"dl"}),
    "tr": ({"tr", "td", "th"}, {"table", "thead", "tbody", "tfoot"}),
    "td": ({"td", "th"}, {"tr", "table"}),
    "th": ({"td", "th"}, {"tr", "table"}),
    "option": ({"option"}, {"select", "optgroup", "datalist"}),
}
_CLOSES_P = {"div", "p", "ul", "ol", "table", "h1", "h2", "h3", "h4", "h5", "h6",
             "section", "article", "aside", "header", "footer", "nav", "form",
             "blockquote", "pre", "hr", "dl", "figure", "main", "address", "fieldset"}


class _Node:
    __slots__ = ("tag", "attrs", "parent", "children", "pos", "classes", "inert", "has_text")

    def __init__(self, tag, attrs, parent):
        self.tag = tag
        self.attrs = attrs
        self.parent = parent
        self.children = []
        self.pos = 0
        self.inert = bool(parent and (parent.inert or parent.tag == "template"))
        self.has_text = False
        self.classes = frozenset(attrs.get("class", "").split()) if attrs else frozenset()
        if parent is not None:
            self.pos = len(parent.children)
            parent.children.append(self)


class _DomBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("#root", {}, None)
        self.cur = self.root
        self.nodes = []

    def _close_to(self, names, stops):
        n = self.cur
        while n is not None and n is not self.root:
            if n.tag in names:
                self.cur = n.parent
                return
            if n.tag in stops:
                return
            n = n.parent

    def _in_foreign(self):
        n = self.cur
        while n is not None:
            if n.tag in ("svg", "math"):
                return True
            n = n.parent
        return False

    def handle_starttag(self, tag, attrs, selfclosed=False):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag in _AUTO_CLOSE:
            self._close_to(*_AUTO_CLOSE[tag])
        if tag in _CLOSES_P:
            self._close_to({"p"}, {"div", "td", "th", "li", "body", "section", "article"})
        node = _Node(tag, a, self.cur)
        self.nodes.append(node)
        if not (tag in _VOID_TAGS or (selfclosed and self._in_foreign())):
            self.cur = node

    def handle_startendtag(self, tag, attrs):
        # In HTML, "<div/>" is just an opening tag; only void and SVG/MathML
        # elements are really self-closing.
        self.handle_starttag(tag, attrs, selfclosed=True)

    def handle_endtag(self, tag):
        n = self.cur
        while n is not None and n is not self.root:
            if n.tag == tag:
                self.cur = n.parent
                return
            n = n.parent

    def handle_data(self, data):
        if data.strip():
            self.cur.has_text = True


class Dom:
    """Parsed page with lookup tables for fast selector matching."""

    def __init__(self, html: str):
        b = _DomBuilder()
        try:
            b.feed(html)
            b.close()
        except Exception:
            pass
        self.root = b.root
        self.nodes = [n for n in b.nodes if not n.inert]
        self.by_id, self.by_class, self.by_tag = {}, {}, {}
        for n in self.nodes:
            if n.attrs.get("id"):
                self.by_id.setdefault(n.attrs["id"], []).append(n)
            for c in n.classes:
                self.by_class.setdefault(c, []).append(n)
            self.by_tag.setdefault(n.tag, []).append(n)

    def candidates(self, compound):
        if compound["id"] is not None:
            return self.by_id.get(compound["id"], [])
        if compound["classes"]:
            return min((self.by_class.get(c, []) for c in compound["classes"]), key=len)
        if compound["tag"]:
            return self.by_tag.get(compound["tag"], [])
        return self.nodes

    def _possible(self, complex_sel) -> bool:
        """Cheap test: every id / class / tag the selector needs exists on the page."""
        for _, c in complex_sel:
            if c["id"] is not None and c["id"] not in self.by_id:
                return False
            if c["tag"] and c["tag"] not in self.by_tag:
                return False
            for cl in c["classes"]:
                if cl not in self.by_class:
                    return False
        return True

    def matches_any(self, complex_sel) -> bool:
        if not self._possible(complex_sel):
            return False
        return any(_match_from(n, complex_sel, len(complex_sel) - 1)
                   for n in self.candidates(complex_sel[-1][1]))


# ---- selector parsing -----------------------------------------------------

_IDENT_RE = re.compile(r"(?:[-\w\u0080-\uffff]|\\(?:[0-9a-fA-F]{1,6}\s?|.))+", re.S)
_ATTR_RE = re.compile(
    r"""^\s*([^\s~|^$*=\]]+)\s*(?:([~|^$*]?=)\s*("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s\]]+)\s*([iIsS])?)?\s*$""",
    re.S)
_STATE_FALSE = {"hover", "focus", "active", "focus-within", "focus-visible", "visited",
                "target", "target-within", "fullscreen", "modal", "popover-open",
                "user-invalid", "current", "past", "future", "playing", "paused"}
_PSEUDO_ELEMENTS_1COLON = {"before", "after", "first-line", "first-letter"}


def _unescape(s):
    if "\\" not in s:
        return s

    def rep(m):
        if m.group(1):
            try:
                return chr(int(m.group(1), 16))
            except (ValueError, OverflowError):
                return "\ufffd"
        return m.group(2)
    return re.sub(r"\\(?:([0-9a-fA-F]{1,6})\s?|(.))", rep, s, flags=re.S)


def _parse_nth(text):
    t = text.strip().lower().replace(" ", "")
    if t == "odd":
        return 2, 1
    if t == "even":
        return 2, 0
    m = re.fullmatch(r"([+-]?\d*)n([+-]\d+)?", t)
    if m:
        a = m.group(1)
        a = -1 if a == "-" else 1 if a in ("", "+") else int(a)
        return a, int(m.group(2) or 0)
    return 0, int(t)


class _SelParser:
    def __init__(self, s):
        self.s, self.i, self.n = s, 0, len(s)

    def ws(self):
        j = self.i
        while self.i < self.n and self.s[self.i].isspace():
            self.i += 1
        return self.i > j

    def parse_list(self):
        sels = []
        while True:
            sels.append(self.parse_complex())
            self.ws()
            if self.i < self.n and self.s[self.i] == ",":
                self.i += 1
                continue
            return sels

    def parse_complex(self):
        parts, comb = [], " "
        self.ws()
        while self.i < self.n and self.s[self.i] not in ",)":
            comp = self.parse_compound()
            parts.append((comb, comp))
            had_ws = self.ws()
            if self.i >= self.n or self.s[self.i] in ",)":
                break
            c = self.s[self.i]
            if c in ">+~":
                comb = c
                self.i += 1
                self.ws()
            elif had_ws:
                comb = " "
            else:
                raise ValueError("bad selector")
        if not parts:
            raise ValueError("empty selector")
        return parts

    def read_paren(self):
        """At '(' : return the inner text and move past the matching ')'."""
        depth, j = 0, self.i
        while j < self.n:
            c = self.s[j]
            if c in "\"'":
                m = _TOK.match(self.s, j)
                j = m.end() if m else j + 1
                continue
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    inner = self.s[self.i + 1:j]
                    self.i = j + 1
                    return inner
            j += 1
        raise ValueError("unbalanced")

    def parse_compound(self):
        s, n = self.s, self.n
        comp = {"tag": None, "id": None, "classes": [], "attrs": [], "pseudos": []}
        start = self.i
        if self.i < n and s[self.i] == "*":
            self.i += 1
        else:
            m = _IDENT_RE.match(s, self.i)
            if m:
                comp["tag"] = _unescape(m.group()).lower()
                self.i = m.end()
        while self.i < n:
            c = s[self.i]
            if c == "#" or c == ".":
                m = _IDENT_RE.match(s, self.i + 1)
                if not m:
                    raise ValueError("bad ident")
                val = _unescape(m.group())
                if c == "#":
                    comp["id"] = val
                else:
                    comp["classes"].append(val)
                self.i = m.end()
            elif c == "[":
                end = s.find("]", self.i)
                while end != -1 and s[self.i:end].count('"') % 2 or (end != -1 and s[self.i:end].count("'") % 2):
                    end = s.find("]", end + 1)
                if end == -1:
                    raise ValueError("bad attr")
                m = _ATTR_RE.match(s[self.i + 1:end])
                if not m or "|" in m.group(1):
                    raise ValueError("bad attr")
                val = m.group(3)
                if val and val[0] in "\"'":
                    val = val[1:-1]
                comp["attrs"].append((m.group(1).lower(), m.group(2), _unescape(val) if val else val,
                                      (m.group(4) or "").lower() == "i"))
                self.i = end + 1
            elif c == ":":
                dbl = s.startswith("::", self.i)
                self.i += 2 if dbl else 1
                m = _IDENT_RE.match(s, self.i)
                if not m:
                    raise ValueError("bad pseudo")
                name = m.group().lower()
                self.i = m.end()
                arg = None
                if self.i < n and s[self.i] == "(":
                    arg = self.read_paren()
                if dbl or name in _PSEUDO_ELEMENTS_1COLON:
                    continue  # ::before etc.: the originating element is what counts
                comp["pseudos"].append(self._pseudo(name, arg))
            else:
                break
        if self.i == start:
            raise ValueError("empty compound")
        return comp

    @staticmethod
    def _pseudo(name, arg):
        if name in ("not", "is", "where", "matches", "any", "-webkit-any", "-moz-any"):
            sub = _SelParser(arg or "")
            sels = sub.parse_list()
            sub.ws()
            if sub.i != sub.n:
                raise ValueError("bad pseudo arg")
            return (name if name == "not" else "is", sels)
        if name in ("nth-child", "nth-last-child", "nth-of-type", "nth-last-of-type"):
            expr = re.split(r"\s+of\s+", arg or "", maxsplit=1, flags=re.I)[0]
            return (name, _parse_nth(expr))
        return (name, None)


# ---- selector matching ----------------------------------------------------

def _attr_ok(node, name, op, val, ci):
    have = node.attrs.get(name)
    if have is None:
        return False
    if op is None:
        return True
    if ci:
        have, val = have.lower(), val.lower()
    if op == "=":
        return have == val
    if op == "~=":
        return val in have.split()
    if op == "|=":
        return have == val or have.startswith(val + "-")
    if not val:
        return False
    if op == "^=":
        return have.startswith(val)
    if op == "$=":
        return have.endswith(val)
    if op == "*=":
        return val in have
    return True


def _siblings(node):
    return node.parent.children if node.parent is not None else [node]


def _match_pseudo(node, p):
    name, arg = p
    if name == "not":
        return not any(_match_from(node, c, len(c) - 1) for c in arg)
    if name == "is":
        return any(_match_from(node, c, len(c) - 1) for c in arg)
    if name in _STATE_FALSE:
        return False
    if name == "root":
        return node.parent is not None and node.parent.tag == "#root"
    if name in ("first-child", "last-child", "only-child"):
        sib = _siblings(node)
        first, last = sib[0] is node, sib[-1] is node
        return first if name == "first-child" else last if name == "last-child" else first and last
    if name in ("first-of-type", "last-of-type", "only-of-type"):
        same = [s for s in _siblings(node) if s.tag == node.tag]
        first, last = same[0] is node, same[-1] is node
        return first if name == "first-of-type" else last if name == "last-of-type" else first and last
    if name.startswith("nth-"):
        sib = _siblings(node)
        if name.endswith("of-type"):
            sib = [s for s in sib if s.tag == node.tag]
        if "last" in name:
            sib = sib[::-1]
        pos = next(i for i, s in enumerate(sib) if s is node) + 1
        a, b = arg
        if a == 0:
            return pos == b
        d = pos - b
        return d % a == 0 and d // a >= 0
    if name == "empty":
        return not node.children and not node.has_text
    if name in ("link", "any-link"):
        return node.tag in ("a", "area") and "href" in node.attrs
    if name == "checked":
        return "checked" in node.attrs or "selected" in node.attrs
    if name == "disabled":
        return "disabled" in node.attrs
    if name == "enabled":
        return node.tag in ("input", "select", "textarea", "button") and "disabled" not in node.attrs
    if name == "required":
        return "required" in node.attrs
    if name == "optional":
        return node.tag in ("input", "select", "textarea") and "required" not in node.attrs
    return True  # :has(), :lang(), :host, unknown ... -> assume it can match


def _match_compound(node, c):
    if c["tag"] and c["tag"] != node.tag:
        return False
    if c["id"] is not None and node.attrs.get("id") != c["id"]:
        return False
    if c["classes"] and not node.classes.issuperset(c["classes"]):
        return False
    for name, op, val, ci in c["attrs"]:
        if not _attr_ok(node, name, op, val, ci):
            return False
    for p in c["pseudos"]:
        if not _match_pseudo(node, p):
            return False
    return True


def _match_from(node, cplx, i):
    comb, comp = cplx[i]
    if not _match_compound(node, comp):
        return False
    if i == 0:
        return True
    par = node.parent
    if comb == ">":
        return par is not None and par.tag != "#root" and _match_from(par, cplx, i - 1)
    if comb == " ":
        while par is not None and par.tag != "#root":
            if _match_from(par, cplx, i - 1):
                return True
            par = par.parent
        return False
    sib = _siblings(node)
    if comb == "+":
        return node.pos > 0 and _match_from(sib[node.pos - 1], cplx, i - 1)
    if comb == "~":
        return any(_match_from(sib[k], cplx, i - 1) for k in range(node.pos))
    return False


def _selector_used(selector: str, dom: Dom, cache: dict) -> bool:
    """Does any element of the page match this selector list?"""
    hit = cache.get(selector)
    if hit is None:
        try:
            p = _SelParser(selector)
            sels = p.parse_list()
            p.ws()
            if p.i != p.n:
                raise ValueError("trailing text")
            hit = any(dom.matches_any(c) for c in sels)
        except Exception:
            hit = True  # a selector we can't read: keep its images rather than lose them
        cache[selector] = hit
    return hit


# ---------------------------------------------------------------------------
# HTML parsing
# ---------------------------------------------------------------------------

_VIDEO_EXT_ALT = "|".join(re.escape(e.lstrip(".")) for e in sorted(VIDEO_EXTS | STREAM_EXTS))
_VIDEO_HINT_RE = re.compile(
    r"youtu|vimeo|dailymotion|wistia|loom\.com|streamable|\.(?:%s)(?![\w])" % _VIDEO_EXT_ALT, re.I)
# absolute / protocol-relative URLs, or rooted/relative paths that end in a video extension
_URL_TOKEN_RE = re.compile(
    r"""(?:https?:)?//[^\s"'<>\\()\[\]{},|]+"""
    r"""|(?:\.{0,2}/)[^\s"'<>\\(),|]*\.(?:%s)(?:\?[^\s"'<>\\(),|]*)?""" % _VIDEO_EXT_ALT,
    re.I)
# attributes that never hold a video URL worth looking at
_ATTR_SKIP = {"class", "id", "style", "alt", "title", "d", "points", "viewbox", "transform",
              "srcset", "data-srcset", "sizes", "name", "type", "rel", "lang", "dir"}


def find_video_urls(text: str):
    """URLs in free text / attribute values that look like videos or video-site pages."""
    if not text or not _VIDEO_HINT_RE.search(text):
        return []
    text = text.replace("\\/", "/")
    return [m.group().rstrip(".;:") for m in _URL_TOKEN_RE.finditer(text)]


def _walk_json_video(obj, out):
    """Collect video URLs from JSON-LD (VideoObject / AudioObject)."""
    if isinstance(obj, list):
        for o in obj:
            _walk_json_video(o, out)
    elif isinstance(obj, dict):
        t = obj.get("@type")
        t = " ".join(t) if isinstance(t, list) else str(t or "")
        if "VideoObject" in t or "AudioObject" in t or "MediaObject" in t:
            for k in ("contentUrl", "contentURL"):
                if isinstance(obj.get(k), str):
                    out.append((obj[k], "video"))
            for k in ("embedUrl", "embedURL"):
                if isinstance(obj.get(k), str):
                    out.append((obj[k], "vidurl"))
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _walk_json_video(v, out)


class _PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.base_href = None
        self.found = []          # [(raw_url, kind_or_None)] - things shown on the page
        self.meta_found = []     # favicons / og:image etc. - not shown on the page
        self.style_blocks = []   # [(css text, media)] from <style> elements
        self._media_stack = []   # open <picture>/<video>/<audio>
        self._style = None       # (media, [chunks]) while inside <style>
        self._script = None      # (type, [chunks]) while inside an inline <script>

    def _add(self, raw, kind=None, meta=False):
        raw = (raw or "").strip()
        if raw:
            (self.meta_found if meta else self.found).append((raw, kind))

    def _add_inline_style(self, value):
        """url(...) in a style="" attribute - only properties that paint an image."""
        for prop, val in _split_decls(value):
            if prop.startswith("--") or _IMG_PROP_RE.match(prop):
                for u in _value_urls(val):
                    self._add(u, "cssimg")

    def _add_bg_value(self, value):
        for u in _value_urls(value):
            self._add(u, "cssimg")

    def _scan_attr_videos(self, tag, a):
        """Find videos declared in any attribute (data-oe-expression, data-bg-video-src ...)."""
        pg = _video_page_from_id(a.get("data-platform"), a.get("data-video-id"))
        if pg:
            self._add(pg, "vidurl")
        for name, val in a.items():
            if name in _ATTR_SKIP or not val or len(val) > 4000:
                continue
            if tag == "a" and name == "href":
                continue  # plain links are handled separately (files only)
            for u in find_video_urls(val):
                self._add(u, "vidurl")

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}

        if tag == "base" and a.get("href") and not self.base_href:
            self.base_href = a["href"]

        elif tag == "style":
            self._style = (a.get("media", ""), [])

        elif tag == "script":
            if a.get("src"):
                self._add(a["src"], "js")
            else:
                self._script = (a.get("type", "").lower(), [])

        elif tag in ("picture", "video", "audio"):
            self._media_stack.append(tag)
            if tag in ("video", "audio"):
                for name in MEDIA_SRC_ATTRS:
                    self._add(a.get(name), "video")
            if a.get("poster"):
                self._add(a["poster"], "image")

        elif tag == "img":
            best = None
            for name in IMG_SRCSET_ATTRS:
                best = best or best_srcset_url(a.get(name, ""))
            if best:
                self._add(best, "image")
            else:
                for name in IMG_SRC_ATTRS:
                    if a.get(name):
                        self._add(a[name], "image")

        elif tag == "source":
            parent = self._media_stack[-1] if self._media_stack else None
            mtype = a.get("type", "").lower()
            if parent == "picture" or mtype.startswith("image/"):
                best = None
                for name in IMG_SRCSET_ATTRS:
                    best = best or best_srcset_url(a.get(name, ""))
                self._add(best or a.get("src"), "image")
            elif parent in ("video", "audio") or mtype.startswith(("video/", "audio/")):
                for name in ("src", "data-src", "data-lazy-src"):
                    self._add(a.get(name), "video")
            else:
                self._add(a.get("src"), None)

        elif tag == "track":
            self._add(a.get("src"), "document")

        elif tag == "link":
            rel = a.get("rel", "").lower().split()
            href = a.get("href", "")
            if "stylesheet" in rel:
                media = a.get("media", "").strip().lower()
                if "alternate" not in rel and media != "print":
                    self._add(href, "css")
            elif "modulepreload" in rel:
                self._add(href, "js")
            elif any(r in rel for r in (
                    "icon", "shortcut", "apple-touch-icon",
                    "apple-touch-icon-precomposed", "mask-icon", "image_src")):
                self._add(href, "image", meta=True)   # not visible on the page
            elif "preload" in rel or "prefetch" in rel:
                as_kind = {
                    "image": "image", "style": "css", "script": "js",
                    "font": "font", "video": "video", "audio": "video",
                }.get(a.get("as", "").lower())
                self._add(href, as_kind)

        elif tag == "meta":
            key = (a.get("property") or a.get("name") or a.get("itemprop") or "").lower()
            content = a.get("content", "")
            if key in ("og:image", "og:image:url", "og:image:secure_url",
                       "twitter:image", "twitter:image:src"):
                self._add(content, "image", meta=True)
            elif key in ("og:video", "og:video:url", "og:video:secure_url",
                         "og:audio", "twitter:player:stream", "contenturl"):
                self._add(content, "vidurl")
            elif key in ("embedurl", "twitter:player"):
                self._add(content, "vidurl")

        elif tag == "iframe":
            self._add(a.get("src") or a.get("data-src") or a.get("data-lazy-src"), "iframe")

        elif tag == "a":
            self._add(a.get("href"), "alink")   # only kept if the extension is known

        elif tag == "input" and a.get("type", "").lower() == "image":
            self._add(a.get("src"), "image")

        elif tag == "image":  # SVG <image>
            self._add(a.get("href") or a.get("xlink:href"), "image")

        elif tag == "object":
            self._add(a.get("data"), None)

        elif tag == "embed":
            self._add(a.get("src"), None)

        # Any element can carry an inline background-image ...
        if a.get("style"):
            self._add_inline_style(a["style"])
        for name in BG_ATTRS:
            if a.get(name):
                if "url(" in a[name]:
                    self._add_bg_value(a[name])
                else:
                    self._add(a[name], "image")
        # ... and any element can declare a video in an attribute
        self._scan_attr_videos(tag, a)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == "style" and self._style is not None:
            media, chunks = self._style
            self.style_blocks.append(("".join(chunks), media))
            self._style = None
        elif tag == "script" and self._script is not None:
            stype, chunks = self._script
            self._script = None
            self._scan_script(stype, "".join(chunks))
        elif tag in ("picture", "video", "audio") and tag in self._media_stack:
            while self._media_stack:
                if self._media_stack.pop() == tag:
                    break

    def handle_data(self, data):
        if self._style is not None:
            self._style[1].append(data)
        elif self._script is not None:
            self._script[1].append(data)

    def _scan_script(self, stype, text):
        if not text.strip():
            return
        if "json" in stype:
            try:
                found = []
                _walk_json_video(json.loads(text), found)
                for u, k in found:
                    self._add(u, k)
            except ValueError:
                pass
            if "ld+json" in stype:
                return
        if stype in ("", "text/javascript", "module", "application/javascript") or "json" in stype:
            for u in find_video_urls(text):
                self._add(u, "vidurl")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _resolve(base: str, raw: str):
    raw = raw.strip()
    if not raw or raw.lower().startswith(SKIP_SCHEMES):
        return None
    try:
        url = urldefrag(urljoin(base, raw))[0]
    except ValueError:
        return None
    if urlparse(url).scheme not in ("http", "https"):
        return None
    return url


def _finalise(base: str, pairs):
    """Resolve, classify and de-duplicate [(raw_url, kind_or_None)]."""
    seen, result = set(), []
    for raw, kind in pairs:
        url = _resolve(base, raw)
        if not url:
            continue

        if kind == "iframe":
            if not is_embed_url(url):
                continue
            url, kind = normalize_embed_url(url), "embed"
        elif kind == "alink":
            kind = kind_from_url(url)
            if kind is None:
                continue
        elif kind == "cssimg":
            kind = kind_from_url(url) or "image"
        elif kind == "vidurl":
            k = kind_from_url(url)
            if k in ("video", "stream"):
                kind = k
            elif is_video_page_url(url):
                url, kind = normalize_embed_url(url), "embed"
            else:
                continue
        elif kind is None:
            kind = kind_from_url(url)
            if kind is None:
                if is_embed_url(url) and "/embed" in url:
                    url, kind = normalize_embed_url(url), "embed"
                else:
                    continue
        elif kind in ("image", "video") and _ext(url) in STREAM_EXTS:
            kind = "stream"

        key = (url, kind)
        if key not in seen:
            seen.add(key)
            result.append((url, kind))
    return result


def _css_url_assets(css_url, urls, skip=(), default_kind="image"):
    """Classify url(...) targets from CSS. Unknown extensions get `default_kind`."""
    skip = set(skip)
    out, known = [], set()
    for url, kind in _finalise(css_url, [(u, None) for u in urls]):
        if url not in skip:
            out.append((url, kind))
            known.add(url)
    for raw in urls:
        url = _resolve(css_url, raw)
        if url and url not in known and url not in skip:
            out.append((url, default_kind))
            known.add(url)
    return out


def extract_css_assets(css_text: str, css_url: str, dom: "Dom" = None):
    """
    Scan CSS text. Returns (imports, assets):
      imports - absolute URLs of @import-ed stylesheets
      assets  - [(absolute_url, kind)] for url(...) references (images, fonts...)

    With `dom` (see Dom / PageScan) only images used by rules that match an
    element on the page are returned; fonts from @font-face are always kept.
    Without it every url(...) in the file is returned.
    """
    text = _CSS_COMMENT_RE.sub("", css_text or "")
    imports = [m.group(2).strip() for m in _CSS_IMPORT_RE.finditer(text)]
    import_urls = [u for u, _ in _finalise(css_url, [(i, "css") for i in imports])]
    import_set = set(import_urls)

    if dom is None:
        urls = [m.group(2).strip() for m in _CSS_URL_RE.finditer(text)]
        return import_urls, _css_url_assets(css_url, urls, skip=import_set)

    rules = []
    _parse_level(text, (), rules)
    cache, image_urls, font_urls = {}, [], []
    var_defs, var_refs = {}, set()
    for kind, selector, body in rules:
        if kind == "fontface":
            for prop, val in _split_decls(body):
                if prop == "src":
                    font_urls.extend(_value_urls(val))
            continue
        found, defs, refs = [], {}, set()
        for prop, val in _split_decls(body):
            if prop.startswith("--"):
                u = _value_urls(val)
                if u:
                    defs[prop] = u
            elif _IMG_PROP_RE.match(prop):
                found.extend(_value_urls(val))
                refs.update(_VAR_REF_RE.findall(val))
        if not (found or defs or refs):
            continue   # nothing image-related: no need to test the selector
        if not _selector_used(selector, dom, cache):
            continue
        image_urls.extend(found)
        var_defs.update(defs)
        var_refs |= refs
    for name in var_refs:
        image_urls.extend(var_defs.get(name, []))

    assets = _css_url_assets(css_url, font_urls, skip=import_set, default_kind="font")
    seen = {u for u, _ in assets}
    for url, kind in _css_url_assets(css_url, image_urls, skip=import_set):
        if url not in seen:
            seen.add(url)
            assets.append((url, kind))
    return import_urls, assets


class PageScan:
    """
    Everything found in one HTML page.

      .assets  [(absolute_url, kind)] in document order, de-duplicated
      .dom     parsed page, used to test which CSS rules apply to it
      .used_only  True  -> only what is actually shown on the page: images in
                           CSS rules that no element uses, and favicons /
                           og:image meta images, are left out.
                  False -> every url() in every stylesheet plus meta images.
    """

    def __init__(self, html: str, page_url: str, used_only: bool = True):
        parser = _PageParser()
        try:
            parser.feed(html)
            parser.close()
        except Exception:
            pass  # malformed HTML: keep whatever was found before the error

        self.used_only = used_only
        self.base = urljoin(page_url, parser.base_href) if parser.base_href else page_url
        self.dom = Dom(html) if used_only else None

        pairs = list(parser.found)
        if not used_only:
            pairs.extend(parser.meta_found)
        for css, media in parser.style_blocks:
            if media.strip().lower() == "print":
                continue
            imports, assets = extract_css_assets(css, self.base, self.dom)
            pairs.extend((u, "css") for u in imports)
            pairs.extend(assets)
        self.assets = _finalise(self.base, pairs)


def extract_page_assets(html: str, page_url: str, used_only: bool = True):
    """
    Scan HTML and return [(absolute_url, kind)] in document order, de-duplicated.
    kind is one of: image, video, embed, stream, css, js, font, document.
    """
    return PageScan(html, page_url, used_only).assets


# ---------------------------------------------------------------------------
# Does this page build its content with JavaScript?
# ---------------------------------------------------------------------------

_JS_SHELL_RE = re.compile(
    r"""s_dynamic_snippet|o_dynamic_empty|data-snippet="s_dynamic"""                      # Odoo product carousels etc.
    r"""|<(?:div|main|section)[^>]+id=["'](?:root|app|__next|__nuxt|___gatsby)["'][^>]*>\s*</(?:div|main|section)>"""
    r"""|<app-root|ng-version=|data-reactroot|data-server-rendered|window\.__NUXT__"""    # Angular / React / Vue / Nuxt shells
    r"""|<noscript[^>]*>[^<]{0,200}(?:enable|requires?)\s+javascript""",
    re.I)
_SCRIPT_STYLE_RE = re.compile(r"<(script|style|noscript|template)\b.*?</\1>", re.I | re.S)
_TAG_RE = re.compile(r"<[^>]+>")


def looks_js_dependent(html: str) -> bool:
    """
    Guess whether a page fills itself in with JavaScript, so that a plain download
    misses content (product carousels, single-page apps ...). Used by the "Auto"
    mode of "JavaScript pages".
    """
    if not html:
        return False
    if _JS_SHELL_RE.search(html):
        return True
    # an almost empty body that ships scripts is a JavaScript shell
    body = _SCRIPT_STYLE_RE.sub(" ", html)
    text = " ".join(_TAG_RE.sub(" ", body).split())
    return len(text) < 250 and "<script" in html.lower() and "<img" not in body.lower()
