import unittest

from itr_engine.policies import (
    DecisionStatus,
    PolicyDecision,
    PolicySet,
    load_policy_set,
)


class PolicyTests(unittest.TestCase):
    def test_unapproved_policy_creates_named_blocker(self):
        policies = PolicySet(
            version="policy:test",
            decisions=(
                PolicyDecision(
                    decision_id="rule115-conversion",
                    status=DecisionStatus.PROPOSED,
                    value="implement-both-block-selection",
                    rationale="Legal interpretation remains open",
                ),
            ),
        )

        blockers = policies.approval_blockers("2026-27")

        self.assertEqual(blockers[0].blocker_id, "policy:rule115-conversion")

    def test_approved_policy_is_retrievable(self):
        policies = load_policy_set(
            {
                "version": "policy:approved",
                "decisions": [
                    {
                        "decision_id": "fa-peak-policy",
                        "status": "approved",
                        "value": "closing-price",
                        "rationale": "Explicit user policy",
                        "approver": "synthetic-reviewer",
                        "approved_at": "2026-07-13",
                        "ay_scope": ["2026-27"],
                        "evidence_refs": ["policy-review"],
                        "alternatives": ["intraday-high"],
                        "review_trigger": "new official guidance",
                    }
                ],
            }
        )

        self.assertEqual(
            policies.require_approved("fa-peak-policy", "2026-27"),
            "closing-price",
        )

    def test_policy_set_rejects_duplicate_decision_ids(self):
        with self.assertRaises(ValueError):
            PolicySet(
                version="policy:bad",
                decisions=(
                    PolicyDecision(
                        decision_id="duplicate",
                        status=DecisionStatus.APPROVED,
                        value="a",
                        rationale="a",
                    ),
                    PolicyDecision(
                        decision_id="duplicate",
                        status=DecisionStatus.APPROVED,
                        value="b",
                        rationale="b",
                    ),
                ),
            )


if __name__ == "__main__":
    unittest.main()
