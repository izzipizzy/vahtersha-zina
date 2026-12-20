"""Per-group rating ledger. Event time is Telegram time, not polling time."""

import json
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

MSK = timezone(timedelta(hours=3))
DAY = 86400
WEEK = 7 * DAY
WEIGHTS = {'👍': 1, '🤣': 1, '❤': 2, '🔥': 2, '👏': 2, '🤝': 2, '💯': 3, '🏆': 3}
DEFAULTS = dict(enabled=True, weekly=True, limit=10, minimum=3, hour=12, weekday=0,
                stats=True, best=True, moves=True, weights=WEIGHTS, channel=False)


def stamp(ts):
    return datetime.fromtimestamp(ts, MSK)


def monday(ts):
    today = stamp(ts).replace(hour=0, minute=0, second=0, microsecond=0)
    return int((today - timedelta(days=today.weekday())).timestamp())


def period(kind, now):
    week = monday(now)
    if kind == 'prev':
        return week - WEEK, week
    if kind == 'week':
        return week, now + 1
    if kind == 'month':
        return int(stamp(now).replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()), now + 1
    if kind == 'all':
        return 0, now + 1
    raise ValueError(kind)


def dates(start, end):
    return f'{stamp(start):%d.%m.%Y} – {stamp(end - 1):%d.%m.%Y}'


@dataclass
class Result:
    names: dict = field(default_factory=dict)
    comments: Counter = field(default_factory=Counter)
    points: Counter = field(default_factory=Counter)
    votes: Counter = field(default_factory=Counter)
    voters: Counter = field(default_factory=Counter)
    posts: Counter = field(default_factory=Counter)

    def ranked(self):
        return sorted((u for u in self.points if self.points[u] and self.voters[u] >= 3),
                      key=lambda u: (-self.points[u], -self.voters[u], u))

    def table(self, limit):
        return [[u, self.points[u]] for u in self.ranked()[:limit]]


class Ratings:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        db.executescript('''
            CREATE TABLE IF NOT EXISTS rating_settings (
                gid INTEGER PRIMARY KEY, started INTEGER NOT NULL, config TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS rating_users (
                gid INTEGER, uid INTEGER, name TEXT NOT NULL, hidden INTEGER DEFAULT 0,
                PRIMARY KEY(gid,uid)) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS rating_messages (
                gid INTEGER, mid INTEGER, uid INTEGER NOT NULL, ts INTEGER NOT NULL,
                PRIMARY KEY(gid,mid)) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS rating_dates ON rating_messages(gid,ts);
            CREATE INDEX IF NOT EXISTS rating_authors ON rating_messages(gid,uid);
            CREATE TABLE IF NOT EXISTS rating_events (
                gid INTEGER, event INTEGER, mid INTEGER NOT NULL, actor INTEGER NOT NULL,
                ts INTEGER NOT NULL, emoji TEXT NOT NULL, PRIMARY KEY(gid,event)) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS rating_period ON rating_events(gid,ts);
            CREATE TABLE IF NOT EXISTS rating_reports (
                gid INTEGER, week INTEGER, status TEXT NOT NULL, board TEXT NOT NULL,
                body TEXT NOT NULL, version TEXT NOT NULL, due INTEGER NOT NULL,
                dest INTEGER NOT NULL, owner INTEGER NOT NULL, sent_id INTEGER,
                PRIMARY KEY(gid,week)) WITHOUT ROWID;
        ''')

    def config(self, gid):
        row = self.db.execute('SELECT config FROM rating_settings WHERE gid=?', (gid,)).fetchone()
        return {**DEFAULTS, 'weights': WEIGHTS.copy(), **(json.loads(row[0]) if row else {})}

    def start(self, gid):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO rating_settings VALUES(?,?,'{}')", (gid, int(time.time())))
        return self.db.execute('SELECT started FROM rating_settings WHERE gid=?', (gid,)).fetchone()[0]

    def configure(self, gid, **changes):
        self.start(gid)
        with self.db:
            self.db.execute('UPDATE rating_settings SET config=? WHERE gid=?',
                            (json.dumps({**self.config(gid), **changes}), gid))
            self.invalidate(gid)

    def invalidate(self, gid):
        # Never publish an old snapshot after a privacy or configuration change.
        self.db.execute("DELETE FROM rating_reports WHERE gid=? AND status IN ('draft','later')", (gid,))

    def has_author(self, gid, uid):
        return self.db.execute('SELECT 1 FROM rating_users WHERE gid=? AND uid=?', (gid, uid)).fetchone() is not None

    def hidden(self, gid, uid):
        row = self.db.execute('SELECT hidden FROM rating_users WHERE gid=? AND uid=?', (gid, uid)).fetchone()
        return bool(row and row[0])

    def hide(self, gid, uid, value):
        with self.db:
            self.db.execute("INSERT INTO rating_users VALUES(?,?,'',?) ON CONFLICT(gid,uid) "
                            'DO UPDATE SET hidden=excluded.hidden', (gid, uid, int(value)))
            # Invalidate affected drafts without re-triggering automatic delivery.
            if value:
                rows = self.db.execute("SELECT week,board FROM rating_reports WHERE gid=? "
                                       "AND status IN ('draft','later')", (gid,)).fetchall()
                for week, board in rows:
                    if any(author == uid for author, _ in json.loads(board)):
                        self.db.execute("UPDATE rating_reports SET status='stale',body='',board='[]' "
                                        "WHERE gid=? AND week=?", (gid, week))

    def record(self, message, user):
        gid = message.chat.id
        if not self.config(gid)['enabled'] or user.is_bot or message.message_id <= 0:
            return
        if message.content_type not in ('text', 'photo', 'video', 'audio', 'animation', 'document',
                                        'sticker', 'voice', 'video_note', 'poll', 'dice'):
            return
        if (message.text or '').startswith('/'):
            return
        # No message content, usernames or profiles. Keep one short display name.
        name = ''.join(c for c in user.first_name if c.isprintable())
        name = ' '.join(name.split())[:32].replace('@', '＠') or 'Участник'
        with self.db:
            self.db.execute('INSERT INTO rating_users(gid,uid,name) VALUES(?,?,?) ON CONFLICT(gid,uid) '
                            'DO UPDATE SET name=excluded.name', (gid, user.id, name))
            self.db.execute('INSERT OR IGNORE INTO rating_messages VALUES(?,?,?,?)',
                            (gid, message.message_id, user.id, int(message.date.timestamp())))

    def known(self, gid, mid):
        return self.db.execute('SELECT 1 FROM rating_messages WHERE gid=? AND mid=?', (gid, mid)).fetchone() is not None

    def remove(self, gid, mid):
        with self.db:
            self.db.execute('DELETE FROM rating_messages WHERE gid=? AND mid=?', (gid, mid))

    def reaction(self, change, update_id):
        gid = change.chat.id
        user = change.user
        if not user or user.is_bot or change.actor_chat or not self.config(gid)['enabled']:
            return
        emojis = sorted({r.emoji.replace('\ufe0f', '') for r in change.new_reaction if r.type == 'emoji'})
        # A removal is an empty snapshot, not another vote. The join also excludes old posts.
        with self.db:
            self.db.execute('''INSERT OR IGNORE INTO rating_events(gid,event,mid,actor,ts,emoji)
                SELECT gid,?,mid,?,?,? FROM rating_messages WHERE gid=? AND mid=? AND uid<>?''',
                (update_id, user.id, int(change.date.timestamp()), json.dumps(emojis),
                 gid, change.message_id, user.id))

    def results(self, gid, start, end, admins=(), personal=None):
        """Last snapshot per actor/message by period end. Apply the daily cap in event order."""
        weights = self.config(gid)['weights']
        out = Result()
        excluded = set(admins)
        for uid, name, hidden in self.db.execute('SELECT uid,name,hidden FROM rating_users WHERE gid=?', (gid,)):
            if uid not in excluded and (not hidden or uid == personal):
                out.names[uid] = name
        for uid, n in self.db.execute('SELECT uid,count(*) FROM rating_messages '
                                      'WHERE gid=? AND ts>=? AND ts<? GROUP BY uid', (gid, start, end)):
            if uid in out.names:
                out.comments[uid] = n
        rows = self.db.execute('''WITH snapshots AS (
              SELECT mid,actor,ts,event,emoji,row_number() OVER (
                PARTITION BY mid,actor ORDER BY ts DESC,event DESC) AS seq
              FROM rating_events WHERE gid=? AND ts>=? AND ts<?)
            SELECT m.uid,s.mid,s.actor,s.ts,s.emoji FROM snapshots s
            JOIN rating_messages m ON m.gid=? AND m.mid=s.mid
            WHERE seq=1 AND s.emoji!='[]' ORDER BY s.ts,s.event''', (gid, start, end, gid))
        spent = Counter()
        seen = set()
        for uid, mid, actor, ts, emojis in rows:
            if uid not in out.names or actor == uid:
                continue
            weight = max((weights.get(e, 0) for e in json.loads(emojis)), default=0)
            key = ((ts + 10800) // DAY, actor, uid)
            score = min(weight, 10 - spent[key])
            if score <= 0:
                continue
            spent[key] += score
            out.points[uid] += score
            out.votes[uid] += 1
            out.posts[uid, mid] += score
            if (uid, actor) not in seen:
                seen.add((uid, actor))
                out.voters[uid] += 1
        return out

    def previous(self, gid, week):
        row = self.db.execute("SELECT board FROM rating_reports WHERE gid=? AND week<? AND status='published' "
                              'ORDER BY week DESC LIMIT 1', (gid, week)).fetchone()
        return json.loads(row[0]) if row else []

    def report(self, gid, week):
        cur = self.db.execute('SELECT * FROM rating_reports WHERE gid=? AND week=?', (gid, week))
        row = cur.fetchone()
        return dict(zip((c[0] for c in cur.description), row)) if row else None

    def save_draft(self, gid, week, board, text, version, dest, owner):
        with self.db:
            return self.db.execute('''INSERT INTO rating_reports(gid,week,status,board,body,version,due,dest,owner)
                VALUES(?,?,'draft',?,?,?,0,?,?) ON CONFLICT(gid,week) DO UPDATE SET
                board=excluded.board,body=excluded.body,version=excluded.version,dest=excluded.dest,
                owner=excluded.owner,status='draft',due=0 WHERE status IN ('draft','later','stale')''',
                (gid, week, json.dumps(board), text, version, dest, owner)).rowcount

    def transition(self, report, status, *, due=0, sent_id=None):
        with self.db:
            return self.db.execute('''UPDATE rating_reports SET status=?,due=?,sent_id=?
                WHERE gid=? AND week=? AND status=? AND version=?''',
                (status, due, sent_id, report['gid'], report['week'], report['status'], report['version'])).rowcount

    def clear(self, gid):
        with self.db:
            for table in ('settings', 'users', 'messages', 'events', 'reports'):
                self.db.execute(f'DELETE FROM rating_{table} WHERE gid=?', (gid,))
