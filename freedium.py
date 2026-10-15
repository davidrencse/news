"""The Freedium fallback: which mirrors to ask, whether an answer is really the story, and the
allowlist every mirror page goes through before any of it is stored.

A mirror is someone else's server relaying whatever a Medium author wrote, and public mirror domains
lapse and change hands, so nothing on its page is trusted. The browser (local mode) or polite.get
(Telegram mode) only fetches the page. This module decides what the page is and rebuilds the story
from a fixed set of tags, in Python, where the page's own scripts cannot interfere.
"""
import html
import ipaddress
import os
import re
import socket
import time
import urllib.error
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import polite

DEFAULT_BASE = "https://freedium-mirror.cfd"
DEFAULT_FALLBACK = "https://freedium.cfd"
MIRROR_GAP_S = 3.0                 # between requests to a public mirror; a self-hosted one keeps polite's default
MAX_PAGE_BYTES = 8 * 1024 * 1024
MAX_COOLDOWN_S = 10                # a mirror that asked for longer than this is skipped, not waited out
DEMOTE_S = 300                     # a mirror that could not be reached is tried last for this long
STORY_SELECTOR = "article h1, .main-content, .prose"  # what the browser waits for; see _is_body/_is_article


class MirrorError(ValueError):
    """The mirror answered, but not with the story. The message is safe to show: no URL, no page text."""


# ---------------------------------------------------------------- which mirrors

def mirror_origin(value):
    """A mirror setting as a clean http(s) base, or None when it can't be one."""
    value = (value or "").strip().rstrip("/")
    try:
        p = urlsplit(value)
        p.port  # raises on a port that isn't a number
    except ValueError:
        return None
    ok = p.scheme in ("http", "https") and p.hostname and not (p.username or p.password or p.query or p.fragment)
    return value if ok else None


def configured(env=None):
    """(mirrors in the order to try them, settings that were ignored) from FREEDIUM_BASE and
    FREEDIUM_MIRRORS. Mirrors come and go, so one dead host must not end the paywalled route: the
    built-in public fallback follows FREEDIUM_BASE unless FREEDIUM_MIRRORS (comma-separated) replaces
    it. A setting that isn't an http(s) address is dropped rather than swapped for a public mirror,
    so the app never asks a host that wasn't chosen."""
    env = os.environ if env is None else env
    base, extra = env.get("FREEDIUM_BASE", "").strip(), env.get("FREEDIUM_MIRRORS", "").strip()
    wanted = [base or DEFAULT_BASE] + ([m for m in extra.split(",") if m.strip()] if extra else [DEFAULT_FALLBACK])
    mirrors = [mirror_origin(m) for m in wanted]
    ignored = [m.strip() for m, ok in zip(wanted, mirrors) if not ok]
    return list(dict.fromkeys(m for m in mirrors if m)), ignored


MIRRORS, _IGNORED = configured()
BASE = MIRRORS[0] if MIRRORS else DEFAULT_BASE
for _bad in _IGNORED:
    print(f"\n  Ignoring Freedium mirror {_bad!r}: it must look like http://host:port or https://host")


def article_url(base, medium_url):
    return f"{base.rstrip('/')}/{medium_url}"


def _private_ip(text):
    """True/False for an IP literal, None when it isn't one."""
    try:
        return not ipaddress.ip_address(text.strip("[]").split("%")[0]).is_global
    except ValueError:
        return None


def _local_name(host):
    """This machine or a private network, judged by the spelling alone (no lookup)."""
    return host == "localhost" or host.endswith(".localhost") or bool(_private_ip(host))


_resolved = {}  # hostname -> whether it resolved to this machine or network


def is_private_host(host):
    """True when a hostname is, or resolves to, this machine or a private network. A name that won't
    resolve is False: the request fails without help, and the answer isn't cached in case it resolves later."""
    host = (host or "").lower().rstrip(".")
    if _local_name(host) or _private_ip(host) is not None:
        return _local_name(host)
    if host not in _resolved:
        try:
            infos = socket.getaddrinfo(host, None)
        except OSError:
            return False
        if len(_resolved) >= 512:
            _resolved.clear()
        _resolved[host] = any(_private_ip(info[4][0]) for info in infos)
    return _resolved[host]


for _mirror in MIRRORS:  # the README's 3-second gap, for every public mirror rather than one hostname
    if not _local_name(urlsplit(_mirror).hostname):
        polite.BASE_GAP.setdefault(polite.site_of(urlsplit(_mirror).netloc), MIRROR_GAP_S)

_unreachable = {}  # mirror -> time.monotonic() when a connection to it last failed


def unreachable(base):
    _unreachable[base] = time.monotonic()


def reachable(base):
    _unreachable.pop(base, None)


def candidates(mirrors, problems):
    """The mirrors worth asking now, in order. One that couldn't be reached a moment ago goes to the
    back, so a dead first mirror isn't paid for on every story; one that told the app to stay away
    is noted in `problems` and skipped, because sleeping out a long Retry-After would hold a download
    slot for as long as the mirror likes."""
    now = time.monotonic()
    for base in sorted(mirrors, key=lambda m: now - _unreachable.get(m, float("-inf")) < DEMOTE_S):
        wait = polite.limiter(base).pause_until - time.time()
        if wait > MAX_COOLDOWN_S:
            problems.append(f"{urlsplit(base).netloc}: asked the app to wait {round(wait)}s")
        else:
            yield base


def failure(base, exc):
    """One line for the job error saying how this mirror failed, without a URL or any page text.
    Also remembers a mirror that couldn't be reached at all."""
    if isinstance(exc, MirrorError):
        return f"{urlsplit(base).netloc}: {exc}"
    if isinstance(exc, OSError) and not isinstance(exc, urllib.error.HTTPError):
        unreachable(base)
    return f"{urlsplit(base).netloc}: {polite.describe_error(exc)}"


# ---------------------------------------------------------------- is it the story

_NOT_THE_STORY = {
    "just a moment...": "blocked by a Cloudflare challenge",
    "attention required! | cloudflare": "blocked by Cloudflare",
    "access denied": "blocked by the mirror's host",
    "opppps..": "the mirror could not load the story",
    "breaking medium paywall!": "the mirror returned its homepage, not the story",
}


def refusal(title):
    """Why a page with this <title> is not a story, or None. Mirrors answer a blocked or unknown
    story with a full page (sometimes with HTTP 200), which must not be saved as the article."""
    return _NOT_THE_STORY.get(re.sub(r"\s*-\s*freedium\s*$", "", " ".join((title or "").split()).lower()))


# ---------------------------------------------------------------- rebuilding the story

_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_DROP = frozenset("script style button svg noscript form input nav dialog select template textarea "
                  "object embed math audio video canvas".split())
_RENAME = {"b": "strong", "i": "em", "h1": "h2", "h2": "h2", "h3": "h2", "h4": "h3", "h5": "h3", "h6": "h3"}
_KEEP = frozenset("p blockquote ul ol li em strong code sup sub s del figure figcaption "
                  "table thead tbody tr td th".split())
_WRAPPERS = frozenset("div section article main header footer".split())
# Pages are served with optional end tags left out, so a start tag can close what came before it:
# start tag -> (the open elements it ends, the elements that search stops at).
_P_ENDERS = frozenset("address article aside blockquote div dl fieldset figcaption figure footer h1 h2 h3 h4 h5 "
                      "h6 header hr main nav ol p pre section table ul".split())
_CELLS, _ROWS, _SECTIONS = ({"td", "th"}, {"tr", "table"}), ({"tr"}, {"table", "tbody", "thead", "tfoot"}), \
    ({"tbody", "thead", "tfoot"}, {"table"})
_ENDS = {"li": ({"li"}, {"ul", "ol"}), "td": _CELLS, "th": _CELLS, "tr": _ROWS,
         "tbody": _SECTIONS, "thead": _SECTIONS, "tfoot": _SECTIONS}
_P_BOUNDS = {"table", "td", "th", "caption"}


def _http(url):
    url = (url or "").strip()
    return url if re.match(r"https?://", url, re.I) else ""


class _Story(HTMLParser):
    """Rebuilds a story from a fixed set of tags. Text is escaped; every attribute is dropped except
    http(s) links, image sources on Medium's or the mirror's own host, and a code block's language;
    and whatever the page left open is closed. The result is well-formed and inert whatever went in.

    With `root`, only the inside of the first element it accepts is read."""

    def __init__(self, base_url, root=None):
        super().__init__(convert_charrefs=True)
        self.base = base_url
        self.netloc = urlsplit(base_url).netloc.lower()
        self.root, self.inside = root, root is None
        self.root_tag, self.root_depth = None, 0
        self.out, self.open = [], []  # open: (source tag, closing markup) for each element not yet closed
        self.skip = None              # [tag, depth] while inside a dropped element
        self.pre = None               # [language, text parts] while inside <pre>
        self.empty = True             # until there is something to read or look at

    def _image(self, a):
        srcset = (a.get("srcset") or "").split(",")[-1].split()
        for candidate in (a.get("src"), a.get("data-src"), srcset[0] if srcset else ""):
            url = _http(urljoin(self.base, (candidate or "").strip())) if candidate else ""
            host = (urlsplit(url).hostname or "").lower() if url else ""
            # Medium re-hosts every story image, so any other host is the page asking this machine to
            # fetch something: the image stage would request it, and so would the PDF browser.
            if host and (host == "medium.com" or host.endswith(".medium.com")
                         or urlsplit(url).netloc.lower() == self.netloc):
                return url
        return ""

    def _implied(self, tag):
        ends, bounds = _ENDS.get(tag) or (({"p"}, _P_BOUNDS) if tag in _P_ENDERS else (set(), set()))
        for i in range(len(self.open) - 1, -1, -1):
            if self.open[i][0] in ends:
                self._close(i)
                return
            if not ends or self.open[i][0] in bounds:
                return

    def _close(self, index):
        while len(self.open) > index:
            self.out.append(self.open.pop()[1])

    def _push(self, tag, opening, closing):
        self.out.append(opening)
        self.open.append((tag, closing))

    def _end_pre(self):
        lang, parts = self.pre
        self.pre = None
        code = html.escape(re.sub(r"\n$", "", "".join(parts)), quote=False)
        attr = f' data-lang="{html.escape(lang)}"' if lang else ""
        self.out.append(f"<pre{attr}><code>{code}</code></pre>")

    @staticmethod
    def _lang(a):
        m = re.search(r"(?:language|lang)-([\w+#-]+)", a.get("class") or "")
        return m.group(1) if m else ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if self.root:
            if not self.inside:
                if self.root_tag is None and tag not in _VOID and self.root(tag, (a.get("class") or "").split()):
                    self.inside, self.root_tag, self.root_depth = True, tag, 1
                return
            if tag == self.root_tag:
                self.root_depth += 1
        if self.skip:
            self.skip[1] += tag == self.skip[0]
        elif tag in _DROP:
            if tag not in _VOID:
                self.skip = [tag, 1]
        elif self.pre is not None:
            if tag == "br":
                self.pre[1].append("\n")
            self.pre[0] = self.pre[0] or self._lang(a)
        elif tag == "pre":
            self._implied(tag)
            self.pre = [self._lang(a), []]
        elif tag == "img":
            src = self._image(a)
            if src:
                self.empty = False
                self.out.append(f'<img src="{html.escape(src)}" alt="{html.escape(a.get("alt") or "")}">')
        elif tag == "br":
            self.out.append("<br>")
        elif tag == "hr":
            self._implied(tag)
            self.out.append('<hr class="section">')
        elif tag == "iframe":
            src = _http(urljoin(self.base, (a.get("src") or "").strip())) if a.get("src") else ""
            if src:
                self.out.append('<div class="card">&#9654; Embedded content (open online) '
                                f'<a href="{html.escape(src)}">{html.escape(src)}</a></div>')
            self.skip = [tag, 1]
        elif tag not in _VOID:
            self._implied(tag)
            if tag == "a":
                href = _http(a.get("href"))
                self._push(tag, f'<a href="{html.escape(href)}">' if href else "", "</a>" if href else "")
            elif tag in _RENAME or tag in _KEEP:
                name = _RENAME.get(tag, tag)
                self._push(tag, f"<{name}>", f"</{name}>")
            else:  # unknown wrappers (div, span, section…) are unwrapped
                self._push(tag, "", "\n" if tag in _WRAPPERS else "")

    def handle_endtag(self, tag):
        if self.root:
            if not self.inside:
                return
            if tag == self.root_tag:
                self.root_depth -= 1
                if not self.root_depth:
                    self.inside = False
                    return
        if self.skip:
            self.skip[1] -= tag == self.skip[0]
            if not self.skip[1]:
                self.skip = None
        elif self.pre is not None:
            if tag == "pre":
                self._end_pre()
        else:
            for i in range(len(self.open) - 1, -1, -1):
                if self.open[i][0] == tag:
                    self._close(i)
                    break

    def handle_data(self, data):
        if not self.inside or self.skip:
            return
        self.empty = self.empty and not data.strip()
        if self.pre is not None:
            self.pre[1].append(data)
        else:
            self.out.append(html.escape(data, quote=False))

    def result(self):
        if self.pre is not None:
            self._end_pre()
        self._close(0)
        return "" if self.empty else "".join(self.out).strip()


class _Fields(HTMLParser):
    """The header around the story: title, author, date and subtitle, for the page layouts mirrors
    serve (an <article> with a <header> above .prose, or the classic page built around .main-content).
    Everything is best effort and plain text; the caller escapes it."""
    _TEXT = frozenset("title h1 h2 p span a div".split())

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []  # [tag, attrs, text parts or None, inside <header>, directly inside it] per open element
        self.done = self.classic = False
        self.page_title = self.h1 = self.h2 = self.author = self.updated = ""
        self.header_ps = []

    def handle_starttag(self, tag, attrs):
        if self.done or tag in _VOID:
            return
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if _is_body(tag, classes):
            self.done, self.classic = True, "main-content" in classes  # the header is always above the story
            return
        in_header = any(e[0] == "header" for e in self.stack)
        direct = bool(self.stack) and self.stack[-1][0] == "header"
        parts = [] if tag in self._TEXT and (tag != "div" or in_header) else None
        self.stack.append([tag, a, parts, in_header, direct])

    def handle_endtag(self, tag):
        if self.done or not any(e[0] == tag for e in self.stack):
            return
        while self.stack:
            name, a, parts, in_header, direct = self.stack.pop()
            text = " ".join("".join(parts).split()) if parts else ""
            if text:
                self._closed(name, a, text, in_header, direct)
            if name == tag:
                break

    def handle_data(self, data):
        if self.done or (self.stack and self.stack[-1][0] in ("script", "style")):
            return
        for entry in self.stack:
            if entry[2] is not None:
                entry[2].append(data)

    def _closed(self, tag, a, text, in_header, direct):
        if tag == "title":
            self.page_title = self.page_title or text
        elif tag == "h1":
            self.h1 = self.h1 or text
        elif tag == "h2":
            self.h2 = self.h2 or (text if self.h1 else "")
        elif tag == "span" and "(Updated:" in text:
            self.updated = self.updated or text.split("(Updated:")[0].strip()
        elif tag == "a" and re.fullmatch(r"https://medium\.com/@[^/?#]+/?", a.get("href") or "") and text != "Follow":
            self.author = self.author or text
        elif in_header and re.match(r"By\s+\S", text):
            self.author = self.author or re.sub(r"^By\s+", "", text)
        elif tag == "p" and in_header and "font-semibold" in (a.get("class") or "").split():
            self.author = self.author or text
        if tag == "p" and direct:
            self.header_ps.append(text)

    def result(self):
        ps = self.header_ps + ["", ""]
        title = self.h1 or re.sub(r"\s*-\s*Freedium\s*$", "", self.page_title, flags=re.I)
        return {"title": title[:500], "author": self.author[:200],
                "date_text": (self.updated if self.classic else ps[0])[:100],
                "subtitle": (self.h2 if self.classic else ps[1])[:1000]}


def _is_body(tag, classes):
    return "prose" in classes or "main-content" in classes


def _is_article(tag, classes):
    return tag == "article"


def _feed(parser, text):
    try:
        parser.feed(text)
        parser.close()
    except Exception:
        pass  # a truncated or malformed page still yields whatever parsed before the break
    return parser


def sanitize(fragment, base_url):
    """An untrusted HTML fragment as inert, well-formed article HTML."""
    return _feed(_Story(base_url), fragment).result()


def extract(page, url):
    """{title, author, date_text, subtitle, body} from the page a mirror served at `url`.
    Raises MirrorError saying why when the page is not the story."""
    if len(page) > MAX_PAGE_BYTES:
        raise MirrorError("the page is too large")
    fields = _feed(_Fields(), page)
    why = refusal(fields.page_title)
    if why:
        raise MirrorError(why)
    story = _feed(_Story(url, _is_body), page)
    if story.root_tag is None:  # no dedicated story container: the whole <article> is the story
        story = _feed(_Story(url, _is_article), page)
    body = story.result()
    if not body:
        raise MirrorError("no article body")
    if html.unescape(re.sub(r"<[^>]+>", " ", body)).strip() == "Error loading content":
        raise MirrorError("the mirror could not load the story")
    return dict(fields.result(), body=body)


def fetch(base, medium_url):
    """The story from one mirror over plain HTTP, for Telegram mode, which has no browser."""
    url = article_url(base, medium_url)
    raw = polite.get(url, timeout=20, priority=True, max_bytes=MAX_PAGE_BYTES)
    return extract(raw.decode("utf-8", "replace"), url)
