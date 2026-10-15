"""Download the library's link-only articles into Telegram storage, through the running app.

The app is the only writer to Telegram (two writers hang on the one login), so this script never
opens Telegram itself. It asks the running app to download one article at a time, exactly as opening
it in the reader would, and waits for that article to be saved before asking for the next.

    .venv\\Scripts\\python.exe download_library.py --dry-run          # count what there is to do
    .venv\\Scripts\\python.exe download_library.py                    # your own saves, 200 at a time
    .venv\\Scripts\\python.exe download_library.py --source all --limit 1000

Stop it with Ctrl+C or by creating download-library-state\\STOP, and run it again to carry on: every
outcome is logged, saved articles are never asked for twice, and failures are retried on the next
run (stories Medium says are gone are not). It stops by itself after several failures in a row,
because that means the sources are refusing and more requests would only make it worse.
"""
import argparse
import json
import os
from pathlib import Path
import time
import urllib.error
import urllib.request
from urllib.parse import quote

TELEGRAM = 'Telegram (no local content cache)'
SOURCES = {'mine': lambda a: a.get('source') != 'bulk', 'bulk': lambda a: a.get('source') == 'bulk',
           'all': lambda a: True}
GONE = ("doesn't exist", 'was removed')  # errors no retry will change


class Stop(Exception):
    """The run should end now; the message says why and is not a crash."""


class Api:
    def __init__(self, base):
        self.base = base.rstrip('/')

    def call(self, path, method='GET'):
        request = urllib.request.Request(self.base + path, method=method)
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            try:
                detail = json.load(exc).get('detail', '')
            except ValueError:
                detail = ''
            raise urllib.error.HTTPError(exc.url, exc.code, str(detail) or exc.reason, exc.headers, None) from None
        except (urllib.error.URLError, OSError) as exc:
            raise Stop(f'The app at {self.base} is not answering ({exc}). Start it with run.bat, then run this again.')


class State:
    """Everything a later run needs, in one folder: the queue, an append-only outcome log, a status snapshot."""

    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.queue_path, self.log_path = self.folder / 'queue.json', self.folder / 'outcomes.jsonl'
        self.status_path, self.stop_path = self.folder / 'status.json', self.folder / 'STOP'
        self.finished = set()  # ids that need no further attempt: saved, already saved, or gone for good
        self.counts = dict(saved=0, already=0, failed=0, gone=0)
        if self.log_path.exists():
            with self.log_path.open(encoding='utf-8') as stream:
                for line in stream:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue  # a line cut short by a crash
                    if entry.get('status') in ('saved', 'already', 'gone'):
                        self.finished.add(entry['id'])

    def record(self, **entry):
        entry['at'] = time.strftime('%Y-%m-%d %H:%M:%S')
        with self.log_path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + '\n')
        self.counts[entry['status']] += 1
        if entry['status'] != 'failed':
            self.finished.add(entry['id'])

    def status(self, **fields):
        snapshot = dict(fields, **self.counts, pid=os.getpid(), updated=time.strftime('%Y-%m-%d %H:%M:%S'))
        tmp = self.status_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(snapshot, indent=2), encoding='utf-8')
        tmp.replace(self.status_path)

    def stop_requested(self):
        return self.stop_path.exists()


MAX_OFFSET = 1_000_000  # the app's page endpoint goes no further into one list than this


def scan(api, source, access):
    """Ids of every article of this kind with no saved copy yet.

    Walks one subtopic at a time rather than the whole library as one list: the page endpoint stops
    at MAX_OFFSET, and a library bigger than that keeps its oldest articles (the ones saved by hand,
    before any bulk import) beyond it."""
    wanted, queue, seen, unreachable = SOURCES[source], [], set(), 0
    counts = api.call('/api/library/page?limit=1')['counts']
    for topic, bucket in counts['topics'].items():
        for subtopic, sub in bucket['subtopics'].items():
            if not topic:
                unreachable += sub['total']  # the endpoint cannot address a subtopic without a topic
                continue
            scope, offset = f'&topic_id={quote(topic)}&subtopic_id={quote(subtopic)}&access={access}', 0
            while True:
                page = api.call(f'/api/library/page?limit=100&offset={offset}{scope}')
                for a in page['articles']:
                    if a['id'] not in seen and wanted(a) and not (a.get('doc_url') or a.get('pdf_url')):
                        queue.append(a['id'])
                    seen.add(a['id'])
                offset += 100
                if offset >= page['total'] or not page['articles']:
                    break
                if offset > MAX_OFFSET:
                    unreachable += page['total'] - offset
                    break
            print(f'  scanned {len(seen):,} of {counts["total"]:,} articles, {len(queue):,} to download', flush=True)
    if unreachable:
        print(f'  {unreachable:,} articles could not be listed (no topic, or a subtopic over {MAX_OFFSET:,}).', flush=True)
    return queue, counts['total']


def load_queue(api, state, source, access, rescan):
    key = dict(source=source, access=access)
    if state.queue_path.exists() and not rescan:
        saved = json.loads(state.queue_path.read_text(encoding='utf-8'))
        if saved.get('key') == key:
            return saved['ids'], saved['total']
    print(f'Scanning the library for {source!r} articles without a saved copy...', flush=True)
    ids, total = scan(api, source, access)
    state.queue_path.write_text(json.dumps(dict(key=key, total=total, ids=ids)), encoding='utf-8')
    return ids, total


def wait_out_cooldowns(api, state):
    """Sit out any wait a site asked the app for, instead of spending attempts on certain refusals."""
    while True:
        waiting = max((site.get('waiting_s', 0) for site in api.call('/api/index').get('network', {}).values()),
                      default=0)
        if waiting <= 5:
            return
        if state.stop_requested():
            raise Stop('Stopped by the STOP file.')
        print(f'  a source asked the app to wait {waiting}s; waiting', flush=True)
        time.sleep(min(waiting, 30))


def download_one(api, aid, deadline_s=1800):
    """('saved' | 'already' | 'failed' | 'gone', detail) for one article, once its job has ended."""
    for attempt in range(30):
        try:
            job = api.call(f'/api/articles/{aid}/fetch', 'POST')
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return 'gone', 'was removed from the library'
            if exc.code != 503:
                return 'failed', f'HTTP {exc.code}: {exc.reason}'
            time.sleep(10)  # the app's own queue is full; it empties by itself
    else:
        return 'failed', 'the app stayed too busy to take the download'
    deadline = time.monotonic() + deadline_s
    while job['status'] == 'running':
        if time.monotonic() > deadline:
            raise Stop(f'Article {aid} was still downloading after {deadline_s // 60} minutes; stopped asking for more.')
        time.sleep(2)
        job = api.call('/api/jobs/' + job['id'])
    if job['status'] != 'done':
        error = str(job.get('error') or 'unknown error')[:400]
        return ('gone' if any(text in error for text in GONE) else 'failed'), error
    article = job.get('article') or {}
    if not (article.get('doc_url') or article.get('pdf_url')):
        return 'failed', 'the app reported success but the article has no saved copy'
    return ('saved' if job.get('id') else 'already'), article.get('via') or ''


def run(args):
    api, state = Api(args.base), State(args.state)
    info = api.call('/api/index')
    if info.get('location') != TELEGRAM:
        raise Stop(f'The app at {args.base} is not in Telegram storage mode (it reports {info.get("location")!r}), '
                   'so downloads would land on a local disk. Start it with run.bat.')
    ids, total = load_queue(api, state, args.source, args.access, args.rescan)
    todo = [aid for aid in ids if aid not in state.finished]
    batch = todo[:args.limit] if args.limit else todo
    print(f'{total:,} articles in the library; {len(ids):,} {args.source!r} articles had no saved copy at the last '
          f'scan; {len(todo):,} still to do; this run takes {len(batch):,}.', flush=True)
    if args.dry_run or not batch:
        return
    if state.stop_requested():
        raise Stop(f'{state.stop_path} exists; delete it to run.')
    began, errors_in_a_row, outcome = time.monotonic(), 0, 'complete'
    try:
        for number, aid in enumerate(batch, 1):
            if state.stop_requested():
                outcome = 'stopped by the STOP file'
                break
            wait_out_cooldowns(api, state)
            state.status(status='running', source=args.source, current=aid, number=number, batch=len(batch),
                         remaining=len(todo) - number + 1)
            started = time.monotonic()
            status, detail = download_one(api, aid)
            state.record(id=aid, status=status, detail=detail, seconds=round(time.monotonic() - started, 1))
            print(f'[{number}/{len(batch)}] {status:7} {time.monotonic() - started:5.1f}s  {aid}  {detail[:150]}', flush=True)
            errors_in_a_row = errors_in_a_row + 1 if status == 'failed' else 0
            if errors_in_a_row >= args.max_errors:
                outcome = f'paused after {errors_in_a_row} failures in a row'
                break
            time.sleep(args.pause)
    except KeyboardInterrupt:
        outcome = 'interrupted'
    except Stop as exc:
        outcome = str(exc)
    done = sum(state.counts.values())
    hours = (time.monotonic() - began) / 3600
    state.status(status=outcome, source=args.source, remaining=len(todo) - done,
                 per_hour=round(done / hours) if hours > 0 else 0)
    print(f'\n{outcome}: {state.counts["saved"]} saved, {state.counts["already"]} already saved, '
          f'{state.counts["failed"]} failed, {state.counts["gone"]} gone; {len(todo) - done:,} left.', flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--base', default=f'http://127.0.0.1:{os.environ.get("PORT", "8765")}')
    parser.add_argument('--source', choices=sorted(SOURCES), default='mine',
                        help='"mine": everything except bulk imports (default); "bulk": only those; "all"')
    parser.add_argument('--access', choices=('all', 'free', 'locked'), default='all')
    parser.add_argument('--limit', type=int, default=200, help='articles to attempt this run; 0 for no limit')
    parser.add_argument('--pause', type=float, default=3.0, help='seconds to rest between articles')
    parser.add_argument('--max-errors', type=int, default=5, help='failures in a row before stopping')
    parser.add_argument('--state', default='download-library-state')
    parser.add_argument('--rescan', action='store_true', help='rebuild the queue from the library')
    parser.add_argument('--dry-run', action='store_true', help='scan and count only')
    args = parser.parse_args(argv)
    try:
        run(args)
    except Stop as exc:
        print(exc, flush=True)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
