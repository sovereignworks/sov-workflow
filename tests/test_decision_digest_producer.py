import unittest
from copy import deepcopy

from decision_digest.producer import build_snapshot
from decision_digest.snapshot import render_snapshot

WINTER = 1767330000
SUMMER = 1782964800
NOW = SUMMER + 900


def _source(*items):
    return {"complete": True, "fetched": NOW, "items": list(items)}


def _area(node, *events):
    return {"node": node, "items": list(events)}


def _event(**changes):
    return {
        "id": "x1", "owner": "HQ", "status": "waiting-mark", "updated": "2026-01-02",
        "next step": " Buy widget A? ", "item": " Fallback ",
        "flags": ["unrelated", "kind: purchase ", "default: No "],
    } | changes


def _handoff(**changes):
    return {
        "id": "x1", "sender_id": "Ops", "status": "open", "updated_at": "2026-07-02T06:00:00+02:00",
        "needs_human_approval": True, "topic": "Grant access?", "kind": "access",
        "body": "private", "reply_text": "private", "links": ["private"], "default": "private",
        "extra": {"private": [1]},
    } | changes


def _render(snapshot):
    payload = snapshot.copy()
    payload.pop("schema_version")
    return render_snapshot(payload, NOW)


class ProducerTests(unittest.TestCase):
    def test_public_projection_approval_and_no_mutation(self):
        board = _source(_area("hq", _event()))
        inbox = _source(_handoff(), {}, *({"needs_human_approval": value} for value in (False, 1, "true", None)))
        before = deepcopy((board, inbox))
        snapshot = build_snapshot(board, inbox, NOW)
        self.assertEqual((board, inbox), before)
        self.assertEqual(snapshot, {
            "schema_version": 1, "generated": NOW, "resolved": [],
            "rows": [
                {"id": "board:hq/x1", "source": "board", "state": "waiting-mark", "owner": "HQ",
                 "question": "Buy widget A?", "updated": WINTER, "kind": "purchase", "default": "No"},
                {"id": "inbox:x1", "source": "inbox", "state": "waiting-mark", "owner": "Ops",
                 "question": "Grant access?", "updated": SUMMER, "kind": "access", "default": "Hold for Mark"},
            ],
        })
        self.assertIn("Pending 2", _render(snapshot))

    def test_source_boundaries_and_empty_snapshot(self):
        for age in (-1, 0, 900, 901):
            older = _source() | {"fetched": NOW - age}
            for sources in ((older, _source()), (_source(), older)):
                with self.subTest(sources=sources):
                    snapshot = build_snapshot(*sources, NOW)
                    if age in (0, 900):
                        self.assertEqual(snapshot, {
                            "schema_version": 1, "generated": NOW - age, "rows": [], "resolved": [],
                        })
                        self.assertIn("No decisions pending", _render(snapshot))
                    else:
                        self.assertIsNone(snapshot)
        zero = _source() | {"fetched": 0}
        self.assertEqual(build_snapshot(zero, zero, 0)["generated"], 0)
        for now in (-1, True, False, 0.0, None, "0"):
            self.assertIsNone(build_snapshot(zero, zero, now))

    def test_invalid_sources(self):
        valid = _source() | {"fetched": 0}
        invalid = [None, [], *({k: v for k, v in valid.items() if k != field} for field in valid)]
        for field, values in {
            "complete": (False, 1, "yes", None), "items": (None, (), {}),
            "fetched": (-1, False, True, 0.0, None, "0"),
        }.items():
            invalid.extend(valid | {field: value} for value in values)
        for source in invalid:
            with self.subTest(source=source):
                self.assertIsNone(build_snapshot(source, valid, 1))
                self.assertIsNone(build_snapshot(valid, source, 1))

    def test_area_order_summer_fallback_and_id_namespaces(self):
        board = _source(
            _area("hq", *(_event(status=s) for s in ("todo", "doing", "blocked")), _event(),
                  _event(id="a", updated="2026-07-02", flags=["kind:design"], **{"next step": " "})),
            _area("ops", _event()),
        )
        snapshot = build_snapshot(board, _source(_handoff(), _handoff(id="b")), NOW)
        rows = snapshot["rows"]
        self.assertEqual([row["id"] for row in rows],
                         ["board:hq/x1", "board:hq/a", "board:ops/x1", "inbox:x1", "inbox:b"])
        self.assertEqual(rows[1]["updated"], SUMMER)
        self.assertEqual(rows[1]["question"], "Fallback")
        self.assertEqual(rows[1]["default"], "Hold for Mark")
        self.assertEqual(snapshot["resolved"], [])
        self.assertIn("Pending 5", _render(snapshot))

    def test_untyped_rows_disclose_only_count(self):
        missing = _event()
        del missing["flags"]
        board = _source(_area("hq", missing, _event(flags=["kind:scope", "kind:design"]),
                              _event(flags=["kind:other"]), _event(flags=["text kind:scope"])))
        untyped = _handoff(topic="kind:purchase", body="kind:scope")
        del untyped["kind"]
        inbox = _source(untyped, _handoff(kind="other"), _handoff(kind=["access", "delete"]))
        snapshot = build_snapshot(board, inbox, NOW)
        self.assertEqual(snapshot["rows"], [{}] * 7)
        document = _render(snapshot)
        self.assertIn("<pre>Not shown: 7 (unrecognized)</pre>", document)
        self.assertNotIn("No decisions pending", document)

    def test_resolution_order_and_reopening(self):
        board = _source(
            _area("hq", _event(status="done"), _event(updated="2026-07-02")),
            _area("ops", _event(), _event(status="dropped")),
        )
        inbox = _source(_handoff(), _handoff(status="replied", updated_at="2026-07-02T04:00:00Z"),
                        _handoff(id="b"), _handoff(id="b", status="replied", needs_human_approval=False),
                        _handoff(id="a", status="replied"))
        snapshot = build_snapshot(board, inbox, NOW)
        self.assertEqual(snapshot["resolved"], [
            {"id": "board:hq/x1", "updated": WINTER}, {"id": "board:ops/x1", "updated": WINTER},
            {"id": "inbox:x1", "updated": SUMMER}, {"id": "inbox:a", "updated": SUMMER},
        ])
        document = _render(snapshot)
        self.assertIn("Pending 2", document)
        self.assertIn("board:hq/x1", document)
        self.assertIn("inbox:b", document)

    def test_malformed_resolution_in_later_area_discards_prior_rows(self):
        board = _source(_area("hq", _event()), _area("ops", _event(status="done", updated="2026-02-29")))
        before = deepcopy(board)
        self.assertIsNone(build_snapshot(board, _source(_handoff()), NOW))
        self.assertEqual(board, before)

    def test_invalid_areas_and_events_discard_entire_snapshot(self):
        for area in (None, {}, {"node": "hq"}, _area(""), _area(" "), _area(1), {"node": "hq", "items": {}}):
            self.assertIsNone(build_snapshot(_source(area), _source(), NOW))
        invalid = [None, _event(**{"next step": " ", "item": None}), _event(status="todo", owner="")]
        for field in ("id", "owner", "status", "updated"):
            event = _event()
            del event[field]
            invalid.extend([event, _event(**{field: " "}), _event(**{field: 1})])
        invalid.extend(_event(status=status) for status in ("Done", "unknown", "DROPPED"))
        invalid.extend(_event(updated=value) for value in (
            "2026-02-29", "2026-1-02", "20260102", "2026-01-02T00:00:00", "2026-01-02Z",
        ))
        invalid.extend(_event(flags=flags) for flags in (
            None, "kind:scope", [1], ["default: "], ["default:Yes", "default:No"],
        ))
        for event in invalid:
            with self.subTest(event=event):
                self.assertIsNone(build_snapshot(_source(_area("hq", _event(), event)), _source(), NOW))

    def test_invalid_eligible_handoffs_discard_entire_snapshot(self):
        invalid = [None, _handoff(status="replied", topic="")]
        for field in ("id", "sender_id", "topic", "status", "updated_at"):
            handoff = _handoff()
            del handoff[field]
            invalid.extend([handoff, _handoff(**{field: " "}), _handoff(**{field: 1})])
        invalid.extend(_handoff(status=status) for status in ("Replied", "unknown"))
        invalid.extend(_handoff(updated_at=value) for value in (
            "bad", "2026-01-01", "2026-01-01T10:30:00", "2026-02-30T00:00Z", "2026-01-01T12:00+25:00",
            "2026-01-01T00:00+01:60", "2026-01-01X00:00Z",
        ))
        for handoff in invalid:
            with self.subTest(handoff=handoff):
                self.assertIsNone(build_snapshot(_source(_area("hq", _event())), _source(handoff), NOW))
