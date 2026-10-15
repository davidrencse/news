"""The Freedium fallback, offline: mirror selection, telling a story from a refusal, and the allowlist
every mirror page is rebuilt through. No network, no browser."""
import time
import unittest
from unittest.mock import patch

import freedium

MIRROR = "https://mirror.test"
STORY = MIRROR + "/https://medium.com/@ann/a-story-abcdef123456"

# The classic Freedium page as its server sends it: html5lib leaves optional end tags and attribute
# quotes out, and the story is one of several blocks in the body, with site chrome before and after.
CLASSIC = """<!DOCTYPE html><html lang=en><head><meta charset=UTF-8>
<title>Locked story - Freedium</title><script>window._resizeIframe = function (obj) {};</script></head>
<nav id=header><ul><li><a href=https://ko-fi.com/x>ko-fi<li><a href=https://patreon.com/x>patreon</ul></nav>
<div class="notification-container hidden"><p>Important Notice: DMCA Resolution<p>Dear Freedium users,</div>
<body><div class="container w-full"><div class="font-sans">
<p><a href="https://medium.com/@ann/a-story-abcdef123456#bypass">&lt; Go to the original</a>
<img alt="Preview image" src=https://miro.medium.com/v2/resize:fit:700/1*cover.png>
<h1 class="pt-6 pb-2">Locked story</h1><h2 class=pt-1>The standfirst of a member-only piece.</h2></div>
<div class="m-2 mt-5"><a href=https://medium.com/@ann class="relative block"><img src=https://miro.medium.com/v2/resize:fill:88:88/1*avatar.png alt="Ann Author"></a>
<a href=https://medium.com/@ann class="block font-semibold">Ann Author</a>
<button><a href=https://medium.com/@ann>Follow</a></button>
<span>~4 min read</span><span>·</span><span>September 14, 2026 (Updated: September 15, 2026)</span></div>
<div class="mt-8 main-content"><h2>First section</h2>
<p class=mt-7>A paragraph with <b>bold</b>, <i>italic</i> and a <a href=https://example.com/ref target=_blank>link</a>.
<p class=mt-7>A second paragraph, never closed.
<div class=mt-7><img loading=eager alt="a figure" src=https://miro.medium.com/v2/resize:fit:700/1*zz.png></div>
<pre class="flex flex-col"><button class=hljs-copy>Copy</button><code class="hljs language-python"><span class=hljs-keyword>def</span> f():
    return 1 &lt; 2
</code></pre>
<ul><li>one<li>two</ul>
<blockquote><p>Quoted line.</blockquote>
<div class=mt-7><iframe src=https://example.com/embed width=700></iframe></div>
</div>
<div class="flex flex-wrap"><a href=https://medium.com/tag/python>#python</a></div></div>
<div id=problemModal><h1>Reporting a Problem</h1><p>Sometimes we have problems displaying some Medium posts.
<form><textarea>Describe your problem here...</textarea></form></div>
<script>const openModalButton = document.getElementById('openProblemModal');</script>
</body></html>"""

# The other layout: an <article> whose <header> carries the fields, with the story in .prose.
ARTICLE = """<!doctype html><html><head><title>Locked story - Freedium</title></head><body>
<article><nav><button>Close</button></nav>
  <header><h1>Locked story</h1><div>By Paywalled Author</div>
    <p>Sep 14, 2026</p><p>The standfirst of a member-only piece.</p></header>
  <div class="prose max-w-none"><h2>First section</h2><p>Body text.</p>
    <table><tr><td>cell</td></tr></table></div>
</article></body></html>"""

HOSTILE = """<p onclick="steal()">Hi <a href="javascript:steal()">there</a> <a href="https://ok.test/?a=1&b=2">ok</a></p>
<script>steal()</script><style>p{background:url(//evil.test)}</style><svg onload="steal()"><title>x</title></svg>
<img src="x" onerror="steal()"><img src="https://evil.test/pixel.png"><img src="http://192.168.1.1/cgi?reboot=1">
<img src="http://127.0.0.1:8765/api/library"><img src='https://miro.medium.com/v2/1*a.png" onerror="steal()'>
<iframe src="javascript:steal()"><p>inside</p></iframe><form action="/x"><input name="q"></form><b>unclosed
<math><mtext><script>steal()</script></mtext></math><object data="x"></object>
<b><i>crossed</b></i></div></article><p>tail &lt;script&gt;steal()&lt;/script&gt;"""


class Rebuild(unittest.TestCase):
    def test_hostile_markup_comes_out_inert(self):
        out = freedium.sanitize(HOSTILE, STORY)
        for bad in ("<script", "<style", "<svg", "<iframe", "<form", "<input", "<object", "onclick", 'onerror="',
                    "onload", "javascript:", "evil.test", "192.168.1.1", "127.0.0.1"):
            self.assertNotIn(bad, out)
        self.assertIn('<a href="https://ok.test/?a=1&amp;b=2">ok</a>', out)
        self.assertIn("&lt;script&gt;steal()", out)  # text stays text
        # an attribute cannot be broken out of: the quote is escaped, so the handler is part of the URL
        self.assertIn('<img src="https://miro.medium.com/v2/1*a.png&quot; onerror=&quot;steal()" alt="">', out)
        self.assertEqual(out, freedium.sanitize(out.replace('<div class="card">', "<div>"), STORY))  # a fixed point

    def test_output_is_always_closed(self):
        out = freedium.sanitize("<ul><li>one<li><b>two<p>para<table><tr><td>a<td>b<tr><td>c", STORY)
        self.assertEqual(out, "<ul><li>one</li><li><strong>two<p>para</p><table><tr><td>a</td><td>b</td></tr>"
                              "<tr><td>c</td></tr></table></strong></li></ul>")

    def test_images_come_only_from_medium_or_the_mirror(self):
        out = freedium.sanitize('<img src="/@miro/v2/1*a.png" alt=\'a "b"\'>'
                                '<img data-src="https://cdn-images-1.medium.com/max/800/1*b.png">'
                                '<img src="data:image/gif;base64,AAAA" srcset="https://miro.medium.com/1*c.png 640w, '
                                'https://miro.medium.com/1*d.png 1400w">'
                                '<img src="https://medium.com.evil.test/1*e.png">', STORY)
        self.assertEqual(out, '<img src="https://mirror.test/@miro/v2/1*a.png" alt="a &quot;b&quot;">'
                              '<img src="https://cdn-images-1.medium.com/max/800/1*b.png" alt="">'
                              '<img src="https://miro.medium.com/1*d.png" alt="">')


class Extract(unittest.TestCase):
    def test_classic_page(self):
        meta = freedium.extract(CLASSIC, STORY)
        self.assertEqual(meta["title"], "Locked story")
        self.assertEqual(meta["author"], "Ann Author")
        self.assertEqual(meta["date_text"], "September 14, 2026")
        self.assertEqual(meta["subtitle"], "The standfirst of a member-only piece.")
        body = meta["body"]
        self.assertTrue(body.startswith("<h2>First section</h2>"), body[:80])
        self.assertIn("<strong>bold</strong>, <em>italic</em> and a <a href=\"https://example.com/ref\">link</a>.", body)
        self.assertIn("</p><p>A second paragraph, never closed.\n</p>", body)
        self.assertIn('<img src="https://miro.medium.com/v2/resize:fit:700/1*zz.png" alt="a figure">', body)
        self.assertIn('<pre data-lang="python"><code>def f():\n    return 1 &lt; 2</code></pre>', body)
        self.assertIn("<ul><li>one</li><li>two</li></ul>", body)
        self.assertIn("<blockquote><p>Quoted line.</p></blockquote>", body)
        self.assertIn('<div class="card">&#9654; Embedded content (open online) '
                      '<a href="https://example.com/embed">https://example.com/embed</a></div>', body)
        for chrome in ("Copy", "DMCA", "Reporting a Problem", "Sometimes we have problems", "Follow", "ko-fi",
                       "avatar", "cover.png", "#python", "Go to the original", "openModalButton"):
            self.assertNotIn(chrome, body)

    def test_article_page(self):
        meta = freedium.extract(ARTICLE, STORY)
        self.assertEqual((meta["title"], meta["author"], meta["date_text"], meta["subtitle"]),
                         ("Locked story", "Paywalled Author", "Sep 14, 2026", "The standfirst of a member-only piece."))
        self.assertIn("<h2>First section</h2><p>Body text.</p>", meta["body"])
        self.assertIn("<table><tr><td>cell</td></tr></table>", meta["body"])
        self.assertNotIn("Close", meta["body"])

    def test_an_article_without_a_story_container_is_read_whole(self):
        meta = freedium.extract("<title>T - Freedium</title><article><h1>T</h1><p>Words.</p></article>", STORY)
        self.assertEqual(meta["body"], "<h2>T</h2><p>Words.</p>")

    def test_pages_that_are_not_the_story_are_refused(self):
        shell = "<html><head><title>{}</title></head><body><div class='main-content'><p>{}</p></div></body></html>"
        for title, text, why in (
                ("Opppps.. - Freedium", "No post data returned", "could not load"),
                ("Breaking Medium paywall! - Freedium", "Your paywall breakthrough", "homepage"),
                ("Just a moment...", "Checking your browser", "Cloudflare"),
                ("Attention Required! | Cloudflare", "Sorry, you have been blocked", "Cloudflare"),
                ("A story - Freedium", "Error loading content", "could not load"),
                ("A story - Freedium", "   ", "no article body"),
        ):
            with self.assertRaises(freedium.MirrorError) as caught:
                freedium.extract(shell.format(title, text), STORY)
            self.assertIn(why, str(caught.exception))
        with self.assertRaises(freedium.MirrorError):
            freedium.extract("<html><body><p>A parked domain with plenty of words.</p></body></html>", STORY)
        with self.assertRaises(freedium.MirrorError):
            freedium.extract("x" * (freedium.MAX_PAGE_BYTES + 1), STORY)
        # an empty story container is an empty story, not a reason to fall back to the page around it
        with self.assertRaises(freedium.MirrorError):
            freedium.extract("<article><h1>Nothing here</h1><div class='prose'>   </div></article>", STORY)

    def test_fetch_caps_the_download(self):
        with patch.object(freedium.polite, "get", return_value=ARTICLE.encode()) as get:
            meta = freedium.fetch(MIRROR, "https://medium.com/@ann/a-story-abcdef123456")
        self.assertEqual(meta["title"], "Locked story")
        self.assertEqual(get.call_args.args[0], STORY)
        self.assertEqual(get.call_args.kwargs["max_bytes"], freedium.MAX_PAGE_BYTES)


class Mirrors(unittest.TestCase):
    def test_settings(self):
        self.assertEqual(freedium.configured({}), ([freedium.DEFAULT_BASE, freedium.DEFAULT_FALLBACK], []))
        self.assertEqual(freedium.configured({"FREEDIUM_BASE": "http://localhost:6752/"}),
                         (["http://localhost:6752", freedium.DEFAULT_FALLBACK], []))
        # FREEDIUM_MIRRORS replaces the public fallback; duplicates collapse
        self.assertEqual(freedium.configured({"FREEDIUM_BASE": "http://127.0.0.1:1",
                                              "FREEDIUM_MIRRORS": "http://127.0.0.1:2/, http://127.0.0.1:1"}),
                         (["http://127.0.0.1:1", "http://127.0.0.1:2"], []))

    def test_a_bad_setting_is_dropped_not_replaced_by_a_public_mirror(self):
        mirrors, ignored = freedium.configured({
            "FREEDIUM_BASE": "localhost:6752",
            "FREEDIUM_MIRRORS": "file:///etc/passwd, https://user:pw@m.test, https://m.test/?x=1, "
                                "javascript:alert(1), https://m.test:port, https://ok.test"})
        self.assertEqual(mirrors, ["https://ok.test"])
        self.assertEqual(len(ignored), 6)
        self.assertEqual(freedium.configured({"FREEDIUM_BASE": "nonsense"})[0], [freedium.DEFAULT_FALLBACK])
        self.assertEqual(freedium.configured({"FREEDIUM_BASE": "nonsense", "FREEDIUM_MIRRORS": "also nonsense"})[0], [])

    def test_private_hosts(self):
        for host in ("localhost", "app.localhost", "127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254",
                     "::1", "[::1]", "fe80::1", "100.64.0.1", "0.0.0.0"):
            self.assertTrue(freedium.is_private_host(host), host)
        for host in ("8.8.8.8", "2606:4700:4700::1111"):
            self.assertFalse(freedium.is_private_host(host), host)
        with patch.object(freedium.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("192.168.0.9", 0))]):
            self.assertTrue(freedium.is_private_host("rebound.test"))
        with patch.object(freedium.socket, "getaddrinfo", side_effect=OSError("no such host")):
            self.assertFalse(freedium.is_private_host("unresolvable.test"))

    def test_an_unreachable_mirror_is_tried_last_and_recovers(self):
        mirrors = ["https://a.test", "https://b.test", "https://c.test"]
        try:
            self.assertIn("a.test: DNS", freedium.failure(
                "https://a.test", freedium.urllib.error.URLError(freedium.socket.gaierror(11001, "nope"))))
            # the mirror answered, so these are not reachability failures
            freedium.failure("https://b.test", freedium.urllib.error.HTTPError("u", 404, "Not Found", None, None))
            self.assertEqual(freedium.failure("https://b.test", freedium.MirrorError("no article body")),
                             "b.test: no article body")
            self.assertEqual(list(freedium.candidates(mirrors, [])), ["https://b.test", "https://c.test", "https://a.test"])
            freedium.reachable("https://a.test")
            self.assertEqual(list(freedium.candidates(mirrors, [])), mirrors)
        finally:
            for m in mirrors:
                freedium.reachable(m)

    def test_a_mirror_that_asked_for_a_long_wait_is_skipped(self):
        mirrors = ["https://cooling.test", "https://fine.test"]
        limiter = freedium.polite.limiter(mirrors[0])
        limiter.pause_until = time.time() + 3600
        try:
            problems = []
            self.assertEqual(list(freedium.candidates(mirrors, problems)), ["https://fine.test"])
            self.assertEqual(len(problems), 1)
            self.assertRegex(problems[0], r"^cooling\.test: asked the app to wait \d+s$")
            limiter.pause_until = time.time() + 2  # short enough to sit out
            self.assertEqual(list(freedium.candidates(mirrors, [])), mirrors)
        finally:
            limiter.pause_until = 0.0


if __name__ == "__main__":
    unittest.main()
