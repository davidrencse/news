"""download_library.py against a stub of the app's API. No app, no Telegram, no network."""
import http.server
import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import download_library


class StubApp:
    """Just enough of the app: library pages, the fetch endpoint, job polling, the status panel."""

    def __init__(self, articles, failing=(), gone=()):
        self.articles, self.failing, self.gone = articles, set(failing), set(gone)
        self.location, self.waiting, self.fetched, self.jobs = download_library.TELEGRAM, [], [], {}
        self.offset_cap = 1_000_000
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def reply(self, body, status=200):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == '/api/index':
                    wait = stub.waiting.pop(0) if stub.waiting else 0
                    return self.reply({'location': stub.location, 'network': {'mirror.test': {'waiting_s': wait}}})
                if self.path.startswith('/api/library/page'):
                    query = parse_qs(urlsplit(self.path).query)
                    topic, sub = query.get('topic_id', [''])[0], query.get('subtopic_id', [''])[0]
                    rows = [a for a in stub.articles if (not topic or a['topic'] == topic)
                            and (not sub or a['subtopic'] == sub)]
                    offset = min(int(query.get('offset', ['0'])[0]), stub.offset_cap)  # like the app's own cap
                    limit = int(query['limit'][0])
                    topics = {}
                    for a in stub.articles:
                        bucket = topics.setdefault(a['topic'], {'total': 0, 'subtopics': {}})
                        bucket['total'] += 1
                        bucket['subtopics'].setdefault(a['subtopic'], {'total': 0})['total'] += 1
                    return self.reply({'articles': rows[offset:offset + limit], 'total': len(rows),
                                       'counts': {'total': len(stub.articles), 'topics': topics}})
                job = stub.jobs[self.path.rsplit('/', 1)[1]]
                job['polls'] += 1
                self.reply(job['result'] if job['polls'] > 1 else {'id': job['id'], 'status': 'running'})

            def do_POST(self):
                aid = self.path.split('/')[3]
                stub.fetched.append(aid)
                article = next((a for a in stub.articles if a['id'] == aid), None)
                if article is None:
                    return self.reply({'detail': 'Article not found.'}, 404)
                if article.get('doc_url'):
                    return self.reply({'id': None, 'status': 'done', 'article': article})
                jid = f'job{len(stub.jobs)}'
                if aid in stub.gone:
                    result = {'id': jid, 'status': 'error', 'error': "Medium says this story doesn't exist (HTTP 404)."}
                elif aid in stub.failing:
                    result = {'id': jid, 'status': 'error', 'error': 'Fallbacks failed: mirror.test: HTTP 503'}
                else:
                    article['doc_url'] = f'/files/remote-articles/{aid}/content.html'
                    result = {'id': jid, 'status': 'done', 'article': dict(article, via='freedium')}
                stub.jobs[jid] = {'id': jid, 'polls': 0, 'result': result}
                self.reply({'id': jid, 'status': 'running'})

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def library(count, bulk_from=None):
    return [{'id': f'a{i:04}', 'url': f'https://medium.com/x/{i}', 'topic': 'tech', 'subtopic': 'general purpose',
             **({'source': 'bulk'} if bulk_from is not None and i >= bulk_from else {'source': 'manual'})}
            for i in range(count)]


class DownloadLibrary(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        sleeper = patch.object(download_library.time, 'sleep')  # no real waiting in tests
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def run_script(self, app, *extra):
        out = io.StringIO()
        with redirect_stdout(out):
            code = download_library.main(['--base', app.base, '--state', self.state.name, *extra])
        return code, out.getvalue()

    def outcomes(self):
        log = Path(self.state.name, 'outcomes.jsonl')
        return [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()] if log.exists() else []

    def stub(self, *args, **kwargs):
        app = StubApp(*args, **kwargs)
        self.addCleanup(app.close)
        return app

    def test_downloads_only_own_articles_without_a_copy_and_resumes(self):
        articles = library(250, bulk_from=130)  # 130 of the user's own, then bulk imports
        articles[3]['doc_url'] = '/files/x/content.html'  # already saved: never requested
        app = self.stub(articles, failing={'a0010'}, gone={'a0011'})
        code, out = self.run_script(app, '--limit', '20')
        self.assertEqual(code, 0, out)
        self.assertEqual(len(app.fetched), 20)
        self.assertNotIn('a0003', app.fetched)
        self.assertEqual([o['status'] for o in self.outcomes() if o['id'] in ('a0010', 'a0011')], ['failed', 'gone'])
        self.assertEqual(json.loads(Path(self.state.name, 'status.json').read_text())['saved'], 18)

        app.fetched.clear()
        app.failing.clear()  # the source recovered
        code, out = self.run_script(app, '--limit', '0')
        self.assertEqual(code, 0, out)
        self.assertIn('a0010', app.fetched)        # the earlier failure is retried
        self.assertNotIn('a0011', app.fetched)     # a story that is gone is not
        self.assertEqual(len(app.fetched), 129 - 20 + 1)  # the rest of the user's 129, plus the retry
        self.assertFalse(any(aid >= 'a0130' for aid in app.fetched))  # bulk imports were not asked for

        app.fetched.clear()
        code, out = self.run_script(app)
        self.assertEqual(app.fetched, [])  # nothing left: a third run asks for nothing
        self.assertIn('this run takes 0', out)

    def test_own_articles_past_the_page_endpoints_reach_are_still_found(self):
        # The live library: 1.39M links, the user's own saves oldest and so last, and a page endpoint
        # that goes no further than a fixed offset into one list. One flat walk never saw them.
        bulk = [dict(a, source='bulk') for a in library(900)]
        mine = [{'id': f'm{i:03}', 'url': f'https://medium.com/m/{i}', 'topic': 'ai', 'subtopic': 'agents',
                 'source': 'manual'} for i in range(7)]
        app = self.stub(bulk + mine)
        app.offset_cap = 400
        with patch.object(download_library, 'MAX_OFFSET', 400):
            code, out = self.run_script(app, '--dry-run')
        self.assertIn('7 still to do', out)

    def test_stops_after_failures_in_a_row(self):
        app = self.stub(library(40), failing={f'a{i:04}' for i in range(2, 40)})
        code, out = self.run_script(app, '--max-errors', '4')
        self.assertEqual(len(app.fetched), 6)  # two saved, then four failures in a row
        self.assertIn('paused after 4 failures in a row', out)

    def test_stop_file_dry_run_and_cooldown(self):
        app = self.stub(library(5))
        code, out = self.run_script(app, '--dry-run')
        self.assertEqual(app.fetched, [])
        self.assertIn('5 still to do', out)
        Path(self.state.name, 'STOP').write_text('')
        code, out = self.run_script(app)
        self.assertEqual((code, app.fetched), (1, []))
        Path(self.state.name, 'STOP').unlink()
        app.waiting = [0, 120, 40, 0]  # the first article's turn finds a source asking for a wait
        code, out = self.run_script(app, '--limit', '1')
        self.assertEqual(app.fetched, ['a0000'])
        self.assertIn('asked the app to wait 120s', out)

    def test_refuses_an_app_that_would_save_to_disk_or_is_not_running(self):
        app = self.stub(library(3))
        app.location = 'E:\\storage\\medium-library'
        code, out = self.run_script(app)
        self.assertEqual((code, app.fetched), (1, []))
        self.assertIn('not in Telegram storage mode', out)
        out = io.StringIO()
        with redirect_stdout(out):
            code = download_library.main(['--base', 'http://127.0.0.1:1', '--state', self.state.name])
        self.assertEqual(code, 1)
        self.assertIn('is not answering', out.getvalue())


class DirectRouteBreaker(unittest.TestCase):
    def test_a_refusing_medium_is_not_asked_again_until_its_gap_recovers(self):
        import medium_render
        asked = []
        with patch.object(medium_render.polite, 'get_text', side_effect=lambda *a, **k: asked.append(a) or ''):
            with patch.object(medium_render.polite, 'status', return_value={'medium.com': {'gap_s': 60.0}}):
                route = medium_render.prepare('https://medium.com/x/story')
            self.assertEqual((route['route'], asked), ('freedium', []))
            with patch.object(medium_render.polite, 'status', return_value={'medium.com': {'gap_s': 3.0}}):
                medium_render.prepare('https://medium.com/x/story')
            self.assertEqual(len(asked), 1)


if __name__ == '__main__':
    unittest.main()
