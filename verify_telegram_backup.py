"""Prove that local files are safely stored in Telegram before anyone deletes them.

Read-only: it never uploads, never changes the TGFS index, and never deletes anything. Run it with
TGFS's Python against the receipt migrate_telegram_cache.py wrote:

    <TGFS_PROJECT>\\.venv\\Scripts\\python.exe verify_telegram_backup.py --receipt .tmp-telegram-retirement.json

For every file under each receipted folder it checks, in order:

  1. local    the file is in the receipt and still has the receipted size and SHA-256
  2. index    the TGFS index holds a file with exactly that size and SHA-256
  3. present  every Telegram message holding that file's chunks still exists
  4. content  the chunks, downloaded from Telegram and decrypted, hash to the same SHA-256

A folder is reported SAFE TO DELETE only when every file in it passed every check. Checks 1-3 take
minutes; check 4 downloads every distinct file once (nothing is written to disk) and can take hours,
so it is resumable: files already proven are remembered in the report and skipped on the next run.
"""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys
import time


def digest(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def say(text):
    print(time.strftime('%H:%M:%S'), text, flush=True)


# Written by sync_telegram.py as a size/mtime -> hash cache. It holds no data of its own and is
# rewritten on every sync, so a newer copy than the receipt's is expected and needs no backup.
DISPOSABLE = ('.tgfs-fingerprints.json',)


def check_local(records):
    """{root: {'files': [(path, size, sha256)], 'problems': [...]}} for every receipted folder."""
    receipted = {os.path.normcase(r['path']): r for r in records}
    roots = {}
    for root in sorted({r['root'] for r in records}):
        entry = roots[root] = {'files': [], 'problems': []}
        folder = Path(root)
        if not folder.is_dir():
            entry['problems'].append('folder is not on this computer')
            continue
        for local in sorted(folder.rglob('*')):
            if local.is_symlink():
                entry['problems'].append(f'{local}: a link, which the receipt cannot cover')
            elif local.is_file():
                record = receipted.get(os.path.normcase(str(local)))
                size = local.stat().st_size
                if local.name in DISPOSABLE and local.parent == folder:
                    say(f'local    {local}: a regenerated hash cache, not data; no backup needed')
                elif record is None:
                    entry['problems'].append(f'{local}: not in the receipt (created after it)')
                elif size != record['size'] or digest(local) != record['sha256']:
                    entry['problems'].append(f'{local}: changed since the receipt')
                else:
                    entry['files'].append((str(local), size, record['sha256']))
        say(f'local    {root}: {len(entry["files"])} files match the receipt, {len(entry["problems"])} problems')
    return roots


async def verify(receipt, report_path, download):
    records = json.loads(Path(receipt).read_text(encoding='utf-8'))['files']
    try:
        report = json.loads(Path(report_path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        report = {}
    proven = report.get('content_verified', {})  # sha256 -> what was downloaded and when
    roots = await asyncio.to_thread(check_local, records)
    wanted = {(size, sha) for entry in roots.values() for _, size, sha in entry['files']}
    failed = {}  # (size, sha256) -> why this content is not safely in Telegram

    def save():
        summary = {}
        for root, entry in roots.items():
            problems = entry['problems'] + [f'{path}: {failed[(size, sha)]}'
                                            for path, size, sha in entry['files'] if (size, sha) in failed]
            unproven = sum(1 for _, size, sha in entry['files']
                           if (size, sha) not in failed and sha not in proven) if download else 0
            summary[root] = dict(files=len(entry['files']), bytes=sum(size for _, size, _ in entry['files']),
                                 problems=problems, content_checks_pending=unproven,
                                 safe_to_delete=bool(entry['files']) and not problems and not unproven and download)
        report.update(checked_at=time.strftime('%Y-%m-%d %H:%M:%S'), receipt=str(receipt),
                      content_downloaded=download, roots=summary, content_verified=proven)
        tmp = Path(str(report_path) + '.tmp')
        tmp.write_text(json.dumps(report, indent=2), encoding='utf-8')
        tmp.replace(report_path)
        return summary

    project = Path(os.environ.get('TGFS_PROJECT', Path.home() / 'Desktop' / 'telegram-file-storage-system'))
    sys.path.insert(0, str(project / 'src'))
    from tgfs.config import Config
    from tgfs.session import open_storage
    from tgfs.system import keyring_get
    cfg = Config.load()
    secret = keyring_get() if cfg.encrypt else None
    if cfg.encrypt and not secret:
        raise RuntimeError('Missing encryption key')
    # shared=True: the TGFS UI or the library app may be holding the session; this only reads.
    async with open_storage(cfg, lambda _: secret or '', with_cipher=cfg.encrypt, shared=True) as storage:
        known = {}

        def walk(node):
            if node.is_dir:
                for child in storage.index.children(node.id):
                    walk(child)
            else:
                known.setdefault((node.size, node.sha256), node)

        walk(storage.index.require('/'))
        stored = {}  # (size, sha256) -> (node, chunks)
        for key in sorted(wanted):
            node = known.get(key)
            chunks = storage.index.chunks(node.id) if node else []
            if node is None:
                failed[key] = 'the TGFS index has no file with this content'
            elif sum(c.size for c in chunks) != node.size:
                failed[key] = 'the TGFS index lists incomplete chunks for it'
            else:
                stored[key] = (node, chunks)
        say(f'index    {len(stored)} of {len(wanted)} distinct files are in the TGFS index')

        client, chat = storage.backend.client, await storage.backend._peer()
        mids = sorted({c.message_id for _, chunks in stored.values() for c in chunks})
        present = set()
        for start in range(0, len(mids), 100):
            batch = mids[start:start + 100]
            messages = await client.get_messages(chat, ids=batch)
            present.update(m.id for m in messages if m is not None and getattr(m, 'document', None))
        for key, (_, chunks) in list(stored.items()):
            if any(c.message_id not in present for c in chunks):
                failed[key] = 'Telegram no longer has every message holding its chunks'
                del stored[key]
        say(f'present  {len(present)} of {len(mids)} Telegram messages exist')
        save()

        if download:
            todo = sorted((key for key in stored if key[1] not in proven), key=lambda k: k[0])
            total, done = sum(size for size, _ in todo), 0
            say(f'content  downloading {len(todo)} distinct files, {total / 1e9:.2f} GB '
                f'({len(stored) - len(todo)} already proven in an earlier run)')
            began = time.monotonic()
            for count, key in enumerate(todo, 1):
                node, chunks = stored[key]
                started, result = time.monotonic(), hashlib.sha256()
                try:
                    for chunk in chunks:
                        result.update(await storage.read_chunk(chunk))
                    if result.hexdigest() != key[1]:
                        failed[key] = 'the content downloaded from Telegram does not match'
                except Exception as exc:
                    failed[key] = f'download failed ({type(exc).__name__}: {exc})'
                if key not in failed:
                    proven[key[1]] = dict(size=key[0], remote=storage.index.path_of(node.id),
                                          messages=[c.message_id for c in chunks],
                                          verified_at=time.strftime('%Y-%m-%d %H:%M:%S'))
                done += key[0]
                save()
                rate = done / max(time.monotonic() - began, 1e-6)
                say(f'content  {count}/{len(todo)} {"ok  " if key not in failed else "FAIL"} {key[0] / 1e6:9.1f} MB '
                    f'in {time.monotonic() - started:5.0f}s  {storage.index.path_of(node.id)}  '
                    f'[{done / 1e9:.2f}/{total / 1e9:.2f} GB, {rate / 1e6:.1f} MB/s, '
                    f'~{(total - done) / max(rate, 1) / 60:.0f} min left]')

    summary = save()
    print()
    for root, entry in summary.items():
        verdict = 'SAFE TO DELETE' if entry['safe_to_delete'] else 'KEEP'
        print(f'{verdict:14}  {root}  ({entry["files"]} files, {entry["bytes"] / 1e9:.2f} GB)')
        for problem in entry['problems'][:20]:
            print(f'                - {problem}')
        if len(entry['problems']) > 20:
            print(f'                - and {len(entry["problems"]) - 20} more (see {report_path})')
        if entry['content_checks_pending']:
            print(f'                - {entry["content_checks_pending"]} files not downloaded yet; run again')
        if not download:
            print('                - content was not downloaded (--download none), so this is not proof')
    return all(entry['safe_to_delete'] for entry in summary.values())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--receipt', required=True, help='written by migrate_telegram_cache.py')
    parser.add_argument('--report', default='.tmp-telegram-verification.json')
    parser.add_argument('--download', choices=('all', 'none'), default='all',
                        help='"none" stops after the index and message checks; it cannot report a folder safe')
    args = parser.parse_args()
    raise SystemExit(0 if asyncio.run(verify(args.receipt, args.report, args.download == 'all')) else 1)
