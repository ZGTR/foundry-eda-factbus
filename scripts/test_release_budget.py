"""release_budget: the owner-approved same-day slot (owner, 3 Dec 2026)."""
import sys

sys.dont_write_bytecode = True  # the release build refuses a dirty tree
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_budget as rb  # noqa: E402

FIRST = {"n": 1, "sha": "a", "tree": "t1", "day": "d", "tag": "release/d.1"}


class OwnerApproved(unittest.TestCase):
    def test_takes_the_next_slot_with_a_reason(self):
        self.assertEqual(rb.decide([FIRST], "b", tree="t2", owner_approved="approved")["n"], 2)

    def test_without_approval_the_used_day_refuses(self):
        with self.assertRaises(rb.Refused):
            rb.decide([FIRST], "b", tree="t2")

    def test_a_blank_reason_or_urgent_too_is_refused(self):
        for kwargs in ({"owner_approved": " "}, {"owner_approved": "ok", "urgent_app": "amal"}):
            with self.assertRaises(rb.Refused):
                rb.decide([FIRST], "b", tree="t2", **kwargs)

    def test_the_hard_cap_still_holds(self):
        day = [FIRST, {**FIRST, "n": 2, "sha": "x", "tree": "tx"}, {**FIRST, "n": 3, "sha": "y", "tree": "ty"}]
        with self.assertRaises(rb.Refused):
            rb.decide(day, "b", tree="t2", owner_approved="ok")

    def test_ci_accepts_a_recorded_approval_and_refuses_an_unrecorded_extra(self):
        second = {"n": 2, "sha": "b", "day": "d", "tag": "release/d.2",
                  "meta": {"owner_approved": True, "reason": "approved"}}
        self.assertEqual(rb.validate([FIRST, second], "b")["tag"], "release/d.2")
        with self.assertRaises(rb.Refused):
            rb.validate([FIRST, {**second, "meta": {}}], "b")


class TrainDecision(unittest.TestCase):
    """The train never waits for a quiet develop (owner, 2026-12-07): receipts are per tree."""

    MORNING = datetime(2026, 12, 7, 9, tzinfo=timezone.utc)

    def test_active_work_does_not_hold_the_train(self):
        self.assertEqual(rb.train_decision(["feat: x"], ["branch busy", "PR #1 y"], self.MORNING, 18), "release")

    def test_nothing_high_value_still_skips(self):
        self.assertEqual(rb.train_decision([], ["branch busy"], self.MORNING, 18), "skip")


if __name__ == "__main__":
    unittest.main()
