"""Offline, verified archive of settled Hypervisor observations."""

import argparse
import os
import sqlite3
import sys
from contextlib import closing, contextmanager
from pathlib import Path


@contextmanager
def ledger_lock(path):
    # Match the worker's lock file and nonblocking exclusive lock.
    with path.with_suffix('.lock').open('a+b') as lock:
        if sys.platform == 'win32':
            import msvcrt
            import pywintypes
            import win32file
            try:
                win32file.LockFile(msvcrt.get_osfhandle(lock.fileno()), 0, 0, 1, 0)
            except pywintypes.error as exc:
                raise RuntimeError('Could not acquire ledger lock; stop the worker first') from exc
        else:
            import fcntl
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError('Could not acquire ledger lock; stop the worker first') from exc
        yield


def archive_prices(db, archive=None, *, dry_run=False):
    db = Path(db).resolve(strict=True)
    if not db.is_file():
        raise ValueError('Ledger must be an existing file')
    if not dry_run and archive is None:
        raise ValueError('An archive path is required')
    with ledger_lock(db), closing(sqlite3.connect(db.as_uri() + '?mode=rw', uri=True)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        eligible = '''FROM hypervisor_prices p JOIN hypervisor_rounds r ON r.slug=p.slug
                      WHERE r.payout IS NOT NULL AND r.settled_at IS NOT NULL'''
        count, payload_bytes = conn.execute(
            'SELECT count(*), coalesce(sum(length(CAST(p.payload AS BLOB))), 0) ' + eligible).fetchone()
        page_size = conn.execute('PRAGMA page_size').fetchone()[0]
        free_before = conn.execute('PRAGMA freelist_count').fetchone()[0] * page_size
        result = {'observations': count, 'estimated_reclaimable_payload_bytes': payload_bytes,
                  'existing_reusable_bytes': free_before, 'dry_run': dry_run}
        if dry_run or not count:
            conn.rollback()
            return result
        archive = Path(archive).absolute()
        # O_EXCL prevents overwriting an earlier archive, including through symlinks.
        fd = os.open(archive, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        try:
            with closing(sqlite3.connect(archive)) as out:
                out.execute('PRAGMA synchronous=FULL')
                out.executescript('''CREATE TABLE hypervisor_rounds (
                    slug TEXT PRIMARY KEY, end REAL NOT NULL, payout TEXT, settled_at REAL,
                    next_poll REAL NOT NULL DEFAULT 0);
                    CREATE TABLE hypervisor_prices (
                    id INTEGER PRIMARY KEY, slug TEXT NOT NULL, bucket INTEGER NOT NULL,
                    payload TEXT NOT NULL, UNIQUE(slug, bucket));''')
                rounds = conn.execute('SELECT DISTINCT r.* ' + eligible + ' ORDER BY r.slug')
                out.executemany('INSERT INTO hypervisor_rounds VALUES (?,?,?,?,?)', rounds)
                rows = conn.execute('SELECT p.* ' + eligible + ' ORDER BY p.id')
                out.executemany('INSERT INTO hypervisor_prices VALUES (?,?,?,?)', rows)
                out.commit()
            with closing(sqlite3.connect(archive.as_uri() + '?mode=ro', uri=True)) as check:
                if check.execute('PRAGMA integrity_check').fetchone() != ('ok',):
                    raise RuntimeError('Archive integrity check failed')
                for source, target in [
                    ('SELECT p.* ' + eligible + ' ORDER BY p.id', 'SELECT * FROM hypervisor_prices ORDER BY id'),
                    ('SELECT DISTINCT r.* ' + eligible + ' ORDER BY r.slug',
                     'SELECT * FROM hypervisor_rounds ORDER BY slug'),
                ]:
                    a, b = conn.execute(source), check.execute(target)
                    while True:
                        left, right = a.fetchmany(512), b.fetchmany(512)
                        if left != right:
                            raise RuntimeError('Archive verification failed')
                        if not left:
                            break
            with archive.open('rb') as saved:
                os.fsync(saved.fileno())
            if os.name != 'nt':
                directory = os.open(archive.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            # Rebuild transactionally to preserve the pre-prune ID high-water mark.
            sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='hypervisor_prices'").fetchone()[0]
            if 'AUTOINCREMENT' not in sql.upper():
                extras = conn.execute("SELECT name FROM sqlite_master WHERE tbl_name='hypervisor_prices' "
                                      "AND type IN ('index','trigger') AND sql IS NOT NULL").fetchall()
                if extras:
                    raise RuntimeError('Cannot safely migrate price table with custom indexes or triggers')
                high = conn.execute('SELECT coalesce(max(id),0) FROM hypervisor_prices').fetchone()[0]
                conn.execute('ALTER TABLE hypervisor_prices RENAME TO hypervisor_prices_old')
                conn.execute('''CREATE TABLE hypervisor_prices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT NOT NULL, bucket INTEGER NOT NULL,
                    payload TEXT NOT NULL, UNIQUE(slug, bucket))''')
                conn.execute('INSERT INTO hypervisor_prices SELECT * FROM hypervisor_prices_old')
                conn.execute('DROP TABLE hypervisor_prices_old')
                if high:
                    conn.execute("UPDATE sqlite_sequence SET seq=? WHERE name='hypervisor_prices'", (high,))
            deleted = conn.execute('''DELETE FROM hypervisor_prices WHERE slug IN
                (SELECT slug FROM hypervisor_rounds WHERE payout IS NOT NULL AND settled_at IS NOT NULL)''').rowcount
            if deleted != count:
                raise RuntimeError('Prune count differs from verified archive')
            conn.commit()
            result['reusable_bytes_after_prune'] = conn.execute('PRAGMA freelist_count').fetchone()[0] * page_size
            result['archive'] = str(archive)
            return result
        except BaseException:
            conn.rollback()
            # Retain the archive for inspection or recovery after any failure.
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True, help='Path to the stopped worker ledger')
    parser.add_argument('--archive', type=Path, help='New archive SQLite file, must not already exist')
    parser.add_argument('--dry-run', action='store_true', help='Report eligible rows without exporting or pruning')
    args = parser.parse_args()
    try:
        result = archive_prices(args.db, args.archive, dry_run=args.dry_run)
    except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
        parser.exit(1, f'Archive failed: {exc}\n')
    for key, value in result.items():
        print(f'{key}: {value}')


if __name__ == '__main__':
    main()
