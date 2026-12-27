import sqlite3
import unittest

from delivery_evidence.bus_lookup import parse_ids, select_by_ids


def _id(number):
    return f"{number:012x}"


class ParseIdsTests(unittest.TestCase):
    def test_first_seen_order_and_distinct_bound(self):
        ids = tuple(map(_id, range(200)))
        self.assertEqual(parse_ids("abcdef123456"), ("abcdef123456",))
        self.assertEqual(parse_ids(",".join([ids[3], *ids, ids[0]])), (ids[3], *ids[:3], *ids[4:]))
        with self.assertRaises(ValueError):
            parse_ids(",".join([*ids, _id(200)]))

    def test_invalid_input_has_one_generic_error(self):
        valid = "abcdef123456"
        invalid = (
            None,
            "",
            ",",
            valid + ",",
            "," + valid,
            f"{valid},,{valid}",
            valid.upper(),
            valid[:-1],
            valid + "0",
            "g" + valid[1:],
            " " + valid,
            valid + "\n",
            valid + ",\t" + valid,
            "０" * 12,
            ",".join(map(_id, range(201))),
        )
        for value in invalid:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "^Invalid message IDs$"):
                parse_ids(value)


class LookupTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE msg (
                id TEXT PRIMARY KEY, frm TEXT, rcpt TEXT, ts REAL, summary TEXT, body TEXT,
                reply_to TEXT, state TEXT, acked_ts REAL, kind TEXT NOT NULL DEFAULT 'msg'
            )
        """)
        self.db.executemany(
            "INSERT INTO msg VALUES (?, 'sender', 'reader', ?, 'old', 'body', NULL, 'acked', ?, 'msg')",
            ((_id(i), i, i + 1) for i in range(501)),
        )
        self.db.executemany(
            "INSERT INTO msg VALUES (?, 'sender', ?, ?, 'title', 'content', ?, ?, ?, ?)",
            [
                (_id(502), "reader", 600, None, "unread", None, "msg"),
                (_id(501), "reader", 600, None, "unread", None, "note"),
                (_id(503), "reader", 700, _id(501), "acked", 701, "note"),
                (_id(504), "Reader", 800, None, "acked", 801, "note"),
            ],
        )
        self.ids = parse_ids(",".join(map(_id, [503, 505, 502, 504, 501, 0, 503])))

    def test_old_and_new_messages_scoped_and_ordered(self):
        rows = select_by_ids(self.db, "reader", self.ids)
        self.assertEqual([row["id"] for row in rows], list(map(_id, [0, 501, 502, 503])))
        expected = {
            "id": _id(503),
            "from": "sender",
            "to": "reader",
            "ts": 700.0,
            "summary": "title",
            "body": "content",
            "reply_to": _id(501),
            "state": "acked",
            "kind": "note",
        }
        self.assertEqual(list(rows[-1].items()), list(expected.items()))
        for number in (504, 505):
            self.assertEqual(select_by_ids(self.db, "reader", (_id(number),)), [])

    def test_filters_and_literal_parameters(self):
        for state, kind, numbers in [
            ("all", "note", [501, 503]),
            ("acked", None, [0, 503]),
            ("unread", None, [501, 502]),
            ("unread", "note", [501]),
            ("acked", "note", [503]),
            ("all", "", []),
            ("all", "' OR 1=1 --", []),
        ]:
            with self.subTest(state=state, kind=kind):
                rows = select_by_ids(self.db, "reader", self.ids, state, kind)
                self.assertEqual([row["id"] for row in rows], list(map(_id, numbers)))
        self.assertEqual(select_by_ids(self.db, "reader' OR 1=1 --", self.ids), [])
        with self.assertRaises(ValueError):
            select_by_ids(self.db, "reader", self.ids, state="other")

    def test_id_bounds_and_direct_validation(self):
        ids = tuple(map(_id, range(200)))
        rows = select_by_ids(self.db, "reader", ids)
        self.assertEqual(tuple(row["id"] for row in rows), ids)
        for invalid in ((), (*ids, _id(200)), ("bad",), (None,), _id(0)):
            with self.subTest(ids=invalid), self.assertRaises(ValueError):
                select_by_ids(self.db, "reader", invalid)

    def test_preserves_pending_transaction_and_connection_settings(self):
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA query_only = ON")
        changes = self.db.total_changes
        rows = select_by_ids(self.db, "reader", (_id(502),))
        self.assertIsInstance(rows[0], dict)
        self.assertEqual(rows[0]["state"], "unread")
        self.assertIs(self.db.row_factory, sqlite3.Row)
        self.assertEqual(self.db.execute("PRAGMA query_only").fetchone()[0], 1)
        self.assertEqual(self.db.total_changes, changes)
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertEqual(self.db.execute("SELECT count(*) FROM msg").fetchone()[0], 0)
