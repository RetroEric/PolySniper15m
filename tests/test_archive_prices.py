import sqlite3

import pytest

from terminal.archive_prices import archive_prices, ledger_lock
from terminal.hypervisor import PriceJournal


def setup_db(path):
    with sqlite3.connect(path) as conn:
        PriceJournal(conn)
        conn.execute('CREATE TABLE ledger (mode TEXT PRIMARY KEY, journal TEXT NOT NULL)')
        conn.execute("INSERT INTO ledger VALUES ('live', 'trading records')")
        conn.executemany('INSERT INTO hypervisor_rounds VALUES (?,?,?,?,?)', [
            ('settled', 1, '1', 2, 0), ('pending', 3, None, None, 0),
            ('incomplete', 4, '0', None, 0)])
        conn.executemany('INSERT INTO hypervisor_prices VALUES (?,?,?,?)', [
            (1, 'settled', 1, '{"a":1}'), (2, 'pending', 2, '{}'),
            (3, 'settled', 3, '{"a":3}'), (4, 'incomplete', 4, '{}')])


def test_archive_recovery_and_cursor(tmp_path):
    db, archive = tmp_path / 'ledger.sqlite', tmp_path / 'archive.sqlite'
    setup_db(db)
    result = archive_prices(db, dry_run=True)
    assert result['observations'] == 2 and result['estimated_reclaimable_payload_bytes'] == 14
    assert not archive.exists()
    assert archive_prices(db, archive)['observations'] == 2
    with sqlite3.connect(db) as conn, sqlite3.connect(archive) as saved:
        assert conn.execute('SELECT id FROM hypervisor_prices ORDER BY id').fetchall() == [(2,), (4,)]
        assert conn.execute('SELECT * FROM ledger').fetchall() == [('live', 'trading records')]
        assert conn.execute('SELECT count(*) FROM hypervisor_rounds').fetchone() == (3,)
        # Recovery into a disposable copy retains the exact original rows.
        conn.executemany('INSERT INTO hypervisor_prices VALUES (?,?,?,?)',
                         saved.execute('SELECT * FROM hypervisor_prices'))
        assert conn.execute('SELECT id FROM hypervisor_prices ORDER BY id').fetchall() == [(1,), (2,), (3,), (4,)]
        conn.execute("INSERT INTO hypervisor_prices(slug,bucket,payload) VALUES ('pending', 5, '{}')")
        assert conn.execute('SELECT max(id) FROM hypervisor_prices').fetchone()[0] == 5


def test_pruning_highest_id_does_not_reuse_cursor(tmp_path):
    db = tmp_path / 'ledger.sqlite'
    setup_db(db)
    with sqlite3.connect(db) as conn:
        conn.execute('DELETE FROM hypervisor_prices WHERE id=4')
    archive_prices(db, tmp_path / 'archive.sqlite')
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO hypervisor_prices(slug,bucket,payload) VALUES ('pending', 5, '{}')")
        assert conn.execute('SELECT max(id) FROM hypervisor_prices').fetchone()[0] == 4


def test_archive_exists_and_worker_lock_preserve_data(tmp_path):
    db, archive = tmp_path / 'ledger.sqlite', tmp_path / 'archive.sqlite'
    setup_db(db)
    archive.write_text('untouched')
    with pytest.raises(FileExistsError):
        archive_prices(db, archive)
    with ledger_lock(db), pytest.raises(RuntimeError, match='lock'):
        archive_prices(db, dry_run=True)
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT count(*) FROM hypervisor_prices').fetchone() == (4,)
    assert archive.read_text() == 'untouched'


def test_failed_verification_rolls_back(tmp_path, monkeypatch):
    db = tmp_path / 'ledger.sqlite'
    setup_db(db)
    original = sqlite3.connect

    def fail_check(*args, **kwargs):
        if 'mode=ro' in str(args[0]):
            raise sqlite3.DatabaseError('verification failure')
        return original(*args, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', fail_check)
    with pytest.raises(sqlite3.DatabaseError):
        archive_prices(db, tmp_path / 'archive.sqlite')
    with original(db) as conn:
        assert conn.execute('SELECT count(*) FROM hypervisor_prices').fetchone() == (4,)
