"""Single-host state, process lock, and durable publication intent."""
import fcntl
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .config import require

MIGRATIONS = (
    '''CREATE TABLE events(at INTEGER NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL, data TEXT NOT NULL);
       CREATE INDEX events_at ON events(at);
       CREATE TABLE active(key TEXT PRIMARY KEY, provider TEXT NOT NULL, value TEXT NOT NULL, changed INTEGER NOT NULL);
       CREATE TABLE intent(key TEXT PRIMARY KEY, before TEXT NOT NULL, after TEXT NOT NULL);
       CREATE TABLE notifications(key TEXT PRIMARY KEY, status TEXT NOT NULL, sent INTEGER NOT NULL);
       CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);''',
    '''CREATE TABLE overrides(key TEXT PRIMARY KEY, provider TEXT NOT NULL, until INTEGER NOT NULL);''',
    '''CREATE TABLE simulated(key TEXT PRIMARY KEY, provider TEXT NOT NULL, value TEXT NOT NULL, changed INTEGER NOT NULL);
       CREATE TABLE jobs(identity TEXT PRIMARY KEY, account TEXT NOT NULL, repo TEXT NOT NULL,
                         run_id INTEGER, attempt INTEGER, job_id INTEGER, name TEXT, labels TEXT,
                         status TEXT, conclusion TEXT, started INTEGER, completed INTEGER,
                         duration INTEGER, queue INTEGER, observed INTEGER NOT NULL);
       CREATE INDEX jobs_account_started ON jobs(account, started);
       CREATE TABLE job_runs(account TEXT NOT NULL, repo TEXT NOT NULL, run_id INTEGER NOT NULL,
                              attempt INTEGER NOT NULL, scanned INTEGER NOT NULL,
                              PRIMARY KEY(account, repo, run_id, attempt));''',
)


class Locked(OSError):
    pass


@contextmanager
def lock(path):
    # Never unlink this file. All cooperating writers must use the same volume and DB path.
    with Path(str(Path(path).resolve()) + '.lock').open('a') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Locked('router already running') from None
        yield


class State:
    def __init__(self, path, readonly=False):
        self.db = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True) if readonly else sqlite3.connect(path)
        self.db.execute('PRAGMA busy_timeout=5000')
        if readonly:
            return
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('PRAGMA busy_timeout=5000')
        version = self.db.execute('PRAGMA user_version').fetchone()[0]
        require(version <= len(MIGRATIONS))
        for next_version, sql in enumerate(MIGRATIONS[version:], version + 1):
            self.db.executescript(f'BEGIN IMMEDIATE; {sql} PRAGMA user_version={next_version}; COMMIT;')

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    def one(self, sql, args=()):
        return self.db.execute(sql, args).fetchone()

    def write(self, sql, args=()):
        with self.db:
            self.db.execute(sql, args)

    def event(self, now, kind, key, data):
        self.write('INSERT INTO events VALUES (?, ?, ?, ?)', (now, kind, key, json.dumps(data, default=str)))

    def active(self, key):
        return self.one('SELECT provider, value, changed FROM active WHERE key=?', (key,))

    def simulated(self, key):
        return self.one('SELECT provider, value, changed FROM simulated WHERE key=?', (key,))

    def simulate(self, key, provider, value, now):
        """Dry-run state is stored separately and is never read by the publisher."""
        with self.db:
            self.db.execute('''INSERT INTO simulated VALUES (?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET
                provider=excluded.provider, value=excluded.value, changed=excluded.changed
                WHERE simulated.provider != excluded.provider OR simulated.value != excluded.value''',
                            (key, provider, value, now))

    def jobs(self, account):
        return self.db.execute(
            '''SELECT identity, repo, run_id, attempt, job_id, name, labels, status, conclusion,
                      started, completed, duration, queue FROM jobs WHERE account=?''', (account,)).fetchall()

    def save_job(self, account, row, now):
        with self.db:
            self.db.execute(
                '''INSERT INTO jobs(identity, account, repo, run_id, attempt, job_id, name, labels,
                   status, conclusion, started, completed, duration, queue, observed)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(identity) DO UPDATE SET name=excluded.name, labels=excluded.labels,
                   status=excluded.status, conclusion=excluded.conclusion, started=excluded.started,
                   completed=excluded.completed, duration=excluded.duration, queue=excluded.queue,
                   observed=excluded.observed''',
                (row['identity'], account, row['repo'], row['run_id'], row['attempt'], row['job_id'],
                 row['name'], row['labels'], row['status'], row['conclusion'], row['started'],
                 row['completed'], row['duration'], row['queue'], now))

    def run_scanned(self, account, repo, run_id, attempt):
        row = self.one('SELECT 1 FROM job_runs WHERE account=? AND repo=? AND run_id=? AND attempt=?',
                       (account, repo, run_id, attempt))
        return row is not None

    def mark_run(self, account, repo, run_id, attempt, now):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO job_runs VALUES (?, ?, ?, ?, ?)',
                            (account, repo, run_id, attempt, now))

    def clean_jobs(self, now, days):
        cutoff = now - days * 86400
        with self.db:
            self.db.execute('DELETE FROM jobs WHERE COALESCE(started, observed) < ?', (cutoff,))
            self.db.execute('DELETE FROM job_runs WHERE scanned < ?', (cutoff,))

    def complete(self, key, provider, value, now):
        with self.db:
            self.db.execute('''INSERT INTO active VALUES (?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET
                provider=excluded.provider, value=excluded.value, changed=excluded.changed
                WHERE active.provider != excluded.provider OR active.value != excluded.value''',
                            (key, provider, value, now))
            self.db.execute('DELETE FROM intent WHERE key=?', (key,))

    def meta(self, key):
        row = self.one('SELECT value FROM meta WHERE key=?', (key,))
        return row[0] if row else None

    def set_meta(self, key, value):
        self.write('INSERT OR REPLACE INTO meta VALUES (?, ?)', (key, str(value)))

    def clean(self, now, days):
        if now - int(self.meta('cleanup') or 0) < 86400:
            return
        cutoff = now - days * 86400
        with self.db:
            self.db.execute('DELETE FROM events WHERE at < ?', (cutoff,))
            self.db.execute('DELETE FROM notifications WHERE sent < ?', (cutoff,))
            self.db.execute('DELETE FROM overrides WHERE until <= ?', (now,))
        self.set_meta('cleanup', now)
        self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')


def secure_creation():
    os.umask(0o077)
