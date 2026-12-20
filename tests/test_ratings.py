import itertools
import sqlite3
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace as Obj

from zina.ratings import Ratings, MSK, DAY, WEEK, monday, period, stamp

G = -10012345
W = int(datetime(2026, 12, 14, tzinfo=MSK).timestamp())


def author(uid):
    return Obj(id=uid, first_name=f'Автор {uid}', is_bot=False)


def message(mid, ts, gid=G):
    return Obj(chat=Obj(id=gid), message_id=mid, date=stamp(ts), content_type='text', text='example')


class Ledger:
    def setup_db(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = tmp.name + '/test.db'
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.r = Ratings(self.db)
        self.ids = itertools.count(100)

    def vote(self, mid, actor, icons=('👍',), ts=W+10, event=None, gid=G):
        change = message(mid, ts, gid)
        change.user = author(actor) if actor else None
        change.actor_chat = None
        change.new_reaction = [Obj(type='emoji', emoji=e) for e in icons]
        self.r.reaction(change, event or next(self.ids))

    def seed(self):
        for uid in (1, 2, 3):
            self.r.record(message(uid, W), author(uid))
            for actor in (5, 6, 7):
                self.vote(uid, actor, [('🏆', '🔥', '👍')[uid-1]])

    def result(self, **kw):
        return self.r.results(G, W, W+WEEK, **kw)


class LedgerTest(Ledger, unittest.TestCase):
    def setUp(self):
        self.setup_db()

    def test_isolated_and_durable(self):
        self.seed()
        self.r.record(message(1, W), author(1))
        self.vote(1, 1)
        self.vote(1, None)
        self.vote(1, 8, gid=G-1)
        self.vote(100, 8)
        self.vote(1, 8, ('👎',))
        other = sqlite3.connect(self.path)
        self.addCleanup(other.close)
        self.assertEqual(Ratings(other).results(G, W, W+WEEK).table(3), [[1,9], [2,6], [3,3]])
        self.assertEqual(self.result().comments[1], 1)
        self.r.clear(G)
        self.assertFalse(self.result().points)

    def test_replay_reorder_and_remove(self):
        self.r.record(message(1, W), author(1))
        self.vote(1, 9, ('👍','❤️'), event=2)
        self.vote(1, 9, ('🏆',), event=1)
        self.vote(1, 9, ('🏆',), event=2)
        self.assertEqual(self.result().points[1], 2)
        self.vote(1, 9, (), event=3)
        self.assertFalse(self.result().votes)

    def test_cap_day_and_weight(self):
        for mid in range(5):
            self.r.record(message(mid+1, W), author(1))
            self.vote(mid+1, 5, ('🏆',))
        self.assertEqual(self.result().points[1], 10)
        self.vote(5, 5, ('🏆',), W+DAY)
        self.assertEqual(self.result().points[1], 13)
        self.assertFalse(self.result().ranked())
        self.r.configure(G, weights={'🏆': 1})
        self.assertEqual(self.result().points[1], 5)

    def test_visibility_and_settings(self):
        self.seed()
        self.r.hide(G, 1, True)
        self.assertEqual(self.result(admins={2}).ranked(), [3])
        self.r.configure(G, enabled=False)
        self.vote(2, 8)
        self.assertEqual(self.result().points[2], 6)
        self.r.remove(G, 2)
        self.assertEqual(self.result().ranked(), [3])

    def test_moscow_boundaries(self):
        self.assertEqual(monday(W-1), W-WEEK)
        self.assertEqual(period('prev', W+WEEK), (W, W+WEEK))
        self.r.record(message(1, W-1), author(1))
        self.vote(1, 9, ts=W)
        self.vote(1, 9, (), ts=W+WEEK)
        self.assertEqual(self.result().points[1], 1)
        self.assertEqual(self.result().comments[1], 0)
        self.assertFalse(self.r.results(G, 0, W+WEEK+1).points)
