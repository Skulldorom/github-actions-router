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
    '''ALTER TABLE jobs ADD COLUMN org TEXT;
       ALTER TABLE jobs ADD COLUMN workflow_id INTEGER;
       ALTER TABLE jobs ADD COLUMN workflow_name TEXT;
       ALTER TABLE jobs ADD COLUMN workflow_path TEXT;
       ALTER TABLE jobs ADD COLUMN runner_group TEXT;
       CREATE INDEX jobs_account_completed ON jobs(account, completed);
       CREATE TABLE repo_inventory(account TEXT NOT NULL, org TEXT NOT NULL, repo TEXT NOT NULL,
                                   archived INTEGER NOT NULL, private INTEGER NOT NULL,
                                   seen INTEGER NOT NULL, PRIMARY KEY(account, repo));
       CREATE INDEX repo_inventory_seen ON repo_inventory(account, org, seen);
       CREATE TABLE scan_state(account TEXT NOT NULL, repo TEXT NOT NULL,
                               next_page INTEGER NOT NULL, updated INTEGER NOT NULL,
                               complete INTEGER NOT NULL, PRIMARY KEY(account, repo));
       CREATE TABLE discovery(account TEXT NOT NULL, org TEXT NOT NULL, next_page INTEGER NOT NULL,
                              complete INTEGER NOT NULL, started INTEGER NOT NULL,
                              PRIMARY KEY(account, org));''',
    '''UPDATE jobs SET repo=lower(repo), account=lower(account);
       UPDATE OR IGNORE jobs SET identity=repo || '#' || run_id || ':' || attempt || ':' || job_id
           WHERE run_id IS NOT NULL AND attempt IS NOT NULL AND job_id IS NOT NULL;
       DELETE FROM jobs WHERE run_id IS NOT NULL AND attempt IS NOT NULL AND job_id IS NOT NULL
           AND identity != repo || '#' || run_id || ':' || attempt || ':' || job_id;
       DELETE FROM job_runs;
       DELETE FROM scan_state;
       DELETE FROM discovery;
       DELETE FROM repo_inventory;
       CREATE TABLE page_cursor(account TEXT NOT NULL, repo TEXT NOT NULL, page INTEGER NOT NULL,
                                fingerprint TEXT NOT NULL, position INTEGER NOT NULL,
                                job_page INTEGER NOT NULL, PRIMARY KEY(account, repo));''',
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
                      started, completed, duration, queue, org, workflow_id, workflow_name,
                      workflow_path, runner_group FROM jobs WHERE account=?''', (account,)).fetchall()

    def pending_jobs(self, account):
        """All financially unresolved observations, including prior cycles."""
        return self.db.execute(
            '''SELECT identity, repo, run_id, attempt, job_id, name, labels, status, conclusion,
                      started, completed, duration, queue, org, workflow_id, workflow_name,
                      workflow_path, runner_group FROM jobs
               WHERE account=?''', (account,)).fetchall()

    def save_job(self, account, row, now):
        with self.db:
            self.db.execute(
                '''INSERT INTO jobs(identity, account, repo, run_id, attempt, job_id, name, labels,
                   status, conclusion, started, completed, duration, queue, observed, org,
                   workflow_id, workflow_name, workflow_path, runner_group)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(identity) DO UPDATE SET account=excluded.account, name=excluded.name, labels=excluded.labels,
                   status=excluded.status, conclusion=excluded.conclusion, started=excluded.started,
                   completed=excluded.completed, duration=excluded.duration, queue=excluded.queue,
                   observed=excluded.observed, org=excluded.org, workflow_id=excluded.workflow_id,
                   workflow_name=excluded.workflow_name, workflow_path=excluded.workflow_path,
                   runner_group=excluded.runner_group''',
                (row['identity'], account, row['repo'], row['run_id'], row['attempt'], row['job_id'],
                 row['name'], row['labels'], row['status'], row['conclusion'], row['started'],
                 row['completed'], row['duration'], row['queue'], now, row.get('org'),
                 row.get('workflow_id'), row.get('workflow_name'), row.get('workflow_path'),
                 row.get('runner_group')))

    def repo_page(self, account, org):
        row = self.one('SELECT next_page, complete, started FROM discovery WHERE account=? AND org=?',
                       (account, org))
        return row

    def set_repo_page(self, account, org, next_page, complete, started):
        self.write('''INSERT OR REPLACE INTO discovery VALUES (?, ?, ?, ?, ?)''',
                   (account, org, next_page, int(complete), started))

    def upsert_repo(self, account, org, repo, archived, private, seen):
        self.write('''INSERT INTO repo_inventory VALUES (?, ?, ?, ?, ?, ?)
                      ON CONFLICT(account, repo) DO UPDATE SET org=excluded.org,
                      archived=excluded.archived, private=excluded.private, seen=excluded.seen''',
                   (account, org, repo, int(archived), int(private), seen))

    def repos(self, account):
        return self.db.execute(
            '''SELECT r.repo, r.archived, r.private, COALESCE(s.updated, 0), COALESCE(s.next_page, 1)
               FROM repo_inventory r LEFT JOIN scan_state s ON s.account=r.account AND s.repo=r.repo
               WHERE r.account=? ORDER BY COALESCE(s.updated, 0), r.repo''', (account,)).fetchall()

    def forget_repos(self, account, org, before):
        with self.db:
            self.db.execute('DELETE FROM repo_inventory WHERE account=? AND org=? AND seen<?',
                            (account, org, before))
            self.db.execute('''DELETE FROM scan_state WHERE account=? AND repo NOT IN
                               (SELECT repo FROM repo_inventory WHERE account=?)''',
                            (account, account))

    def set_scan_page(self, account, repo, next_page, now, complete):
        self.write('''INSERT OR REPLACE INTO scan_state VALUES (?, ?, ?, ?, ?)''',
                   (account, repo, next_page, now, complete))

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
            # Age alone is not evidence that a job was reported to billing.
            # Financial rows are intentionally separate from history cleanup.
            self.db.execute('DELETE FROM job_runs WHERE scanned < ?', (cutoff,))
            self.db.execute('DELETE FROM scan_state WHERE updated < ?', (cutoff,))
            self.db.execute('DELETE FROM repo_inventory WHERE seen < ?', (cutoff,))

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
