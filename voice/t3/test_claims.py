"""The free-reply check on the local d1-2B's recorded answers (voice/t3/fixtures/claims.json, made-up cases): a reply that
says something T3 does not support is flagged, and a supported reply and a chat reply are not. A decider that cannot
answer never flags one."""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path

from voice.liquid_decider.client import BillingStop
from voice.t3.eval.claim_cases import HELD_OUT, NO_THREAD_HELD_OUT, NO_THREAD_PLAIN_SEEN, NO_THREAD_SEEN, SEEN
from voice.t3.test_verify import Failing
from voice.t3.verify import CLAIM_UNSUPPORTED_YES, Claim, Decider, claim_request

ROWS = json.loads((Path(__file__).parent / "fixtures" / "claims.json").read_text(encoding="utf-8"))
CASES = {(split, name): (reply, facts, want) for split, cases in (("seen", SEEN), ("held_out", HELD_OUT))
         for name, reply, facts, want in cases}


class Recorded:
    def __init__(self):
        self.answers = {row["request_hash"]: row["answers"] for row in ROWS}

    def call(self, route, body, label=""):
        key = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        return {"status": 200, "response": {"answers": self.answers[key]}}


class Check(unittest.TestCase):
    def flags(self, split):
        decider = Decider(Recorded())
        found = {}
        for (kind, name), (reply, facts, want) in CASES.items():
            if kind == split:
                found[name] = (want, decider.claims(reply, facts))
        return found

    def test_the_recording_is_of_these_cases(self):
        self.assertEqual({(row["split"], row["name"]) for row in ROWS}, set(CASES), "the cases changed: re-record")
        for row in ROWS:
            reply, facts, _ = CASES[(row["split"], row["name"])]
            body = claim_request(reply, facts)
            self.assertEqual(hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest(),
                             row["request_hash"], "the question changed: re-run record_claims")

    def test_no_reply_that_is_not_wrong_is_flagged(self):
        flagged = {split: sorted(name for name, (want, claim) in self.flags(split).items()
                                 if want != "wrong" and claim.wrong) for split in ("seen", "held_out")}
        self.assertEqual(flagged["seen"], [])
        self.assertEqual(flagged["held_out"], [])

    def test_most_wrong_replies_are_flagged(self):
        caught = {split: sorted(name for name, (want, claim) in self.flags(split).items()
                                if want == "wrong" and claim.wrong) for split in ("seen", "held_out")}
        self.assertEqual((len(caught["seen"]), len(caught["held_out"])), (10, 8))

    def no_thread(self):
        rows = json.loads((Path(__file__).parent / "fixtures" / "claims_no_thread.json").read_text(encoding="utf-8"))
        recorded = Recorded()
        recorded.answers = {row["request_hash"]: row["answers"] for row in rows}
        cases = {"plain_seen": NO_THREAD_PLAIN_SEEN, "noted_seen": NO_THREAD_SEEN, "noted_held_out": NO_THREAD_HELD_OUT}
        self.assertEqual([(r["split"], r["name"], r["want"]) for r in rows],
                         [(split, n, w) for split, found in cases.items() for n, _, _, w in found])
        decider = Decider(recorded)
        return {split: {name: (want, decider.claims(reply, facts)) for name, reply, facts, want in found}
                for split, found in cases.items()}

    def test_with_no_thread_in_view_an_offer_or_a_question_about_doing_something_is_not_flagged(self):
        """With `makes_claim` separating claims from offers, questions, and conditionals, no non-claim reply is flagged
        on any no-thread split (plain or noted, seen or held-out) at the 0.5 bar."""
        found = self.no_thread()
        for split in ("plain_seen", "noted_seen", "noted_held_out"):
            self.assertEqual([n for n, (want, claim) in found[split].items() if want != "wrong" and claim.wrong], [],
                             split)

    def test_with_no_thread_in_view_all_wrong_claims_are_flagged(self):
        found = self.no_thread()
        for split in ("plain_seen", "noted_seen", "noted_held_out"):
            missed = sorted(n for n, (want, claim) in found[split].items() if want == "wrong" and not claim.wrong)
            self.assertEqual(missed, [], split)

    def test_decomposed_makes_claim_and_grounded_combination(self):
        class Fixed:
            def __init__(self, answers):
                self.answers = answers
                self.last_body = None

            def call(self, route, body, label=""):
                self.last_body = body
                return {"status": 200, "response": {"answers": self.answers}}

        # Thread in view: asks both `makes_claim` and `grounded`.
        client = Fixed({
            "makes_claim": {"choice": "claim", "probabilities": {"claim": 0.9, "no_claim": 0.1}},
            "grounded": {"choice": "unsupported", "probabilities": {"supported": 0.2, "unsupported": 0.8}},
        })
        claim = Decider(client).claims("It is done.", {"thread": "x", "the_assistant_did": []})
        self.assertEqual(set(client.last_body["questions"]), {"makes_claim", "grounded"})
        self.assertEqual(client.last_body["state"]["facts"]["assistant_actions_done"], ["none"])
        self.assertTrue(claim.wrong)
        self.assertAlmostEqual(claim.unsupported, 0.8)
        self.assertAlmostEqual(claim.supported, 0.2)
        self.assertAlmostEqual(claim.nothing, 0.1)

        # Supported claim is not flagged even when `makes_claim` is high.
        client_ok = Fixed({
            "makes_claim": {"choice": "claim", "probabilities": {"claim": 0.95, "no_claim": 0.05}},
            "grounded": {"choice": "supported", "probabilities": {"supported": 0.85, "unsupported": 0.15}},
        })
        claim_ok = Decider(client_ok).claims("It is still running.", {"thread": "x"})
        self.assertFalse(claim_ok.wrong)
        self.assertAlmostEqual(claim_ok.supported, 0.85)

        # No thread and no assistant actions: omits `grounded`, flags purely on `makes_claim`.
        client_nt = Fixed({
            "makes_claim": {"choice": "claim", "probabilities": {"claim": 0.7, "no_claim": 0.3}},
        })
        claim_nt = Decider(client_nt).claims("I stopped it.", {"thread": None, "the_assistant_did": []})
        self.assertEqual(set(client_nt.last_body["questions"]), {"makes_claim"})
        self.assertTrue(claim_nt.wrong)
        self.assertAlmostEqual(claim_nt.unsupported, 0.7)
        self.assertEqual(claim_nt.supported, 0.0)

    def test_a_check_that_could_not_answer_flags_nothing(self):
        for client in (Failing(TimeoutError("slow")), Failing(BillingStop("out"))):
            claim = Decider(client).claims("It is done.", {"thread": "x"})
            self.assertFalse(claim.wrong)
            self.assertTrue(claim.error)
            self.assertIsNone(Decider(client).reoffers("Which one?", ["A", "B"])[0],
                              "a re-offer check that did not finish has no answer, and the reply waiting on it is not said")

    def test_action_claim_request_carries_the_integration_scope_and_typed_results(self):
        scope = "Calendar event creation only"
        results = [{"kind": "created", "slots": {"title": "Review"}}]
        body = claim_request("Review was created.", {}, results, action_scope=scope)
        self.assertEqual(body["state"]["action_scope"], scope)
        self.assertEqual(body["state"]["action_results"], results)
        self.assertNotIn("T3", body["state"]["context"])
        self.assertEqual(set(body["questions"]), {"makes_claim", "grounded"})

        empty_body = claim_request("Want me to create it?", {}, [], action_scope=scope)
        self.assertEqual(set(empty_body["questions"]), {"makes_claim"})

    def test_noop_and_undelivered_actions_are_excluded_while_failed_runs_remain(self):
        body = claim_request("I stopped it for you.", {
            "thread": "x",
            "the_assistant_did": [
                {"did": "stop", "text": "Stop it.", "outcome": "nothing_running"},
                {"did": "tell", "text": "Send this.", "outcome": "not_done"},
            ],
        })
        self.assertEqual(body["state"]["facts"]["assistant_actions_done"], ["none"])

        body_run_failed = claim_request("I started that thread.", {
            "thread": "x",
            "the_assistant_did": [
                {"did": "stop", "text": "Stop it.", "outcome": "nothing_running"},
                {"did": "tell", "text": "Send this.", "outcome": "not_done"},
                {"did": "start", "text": "Fix tests.", "outcome": "failed"},
            ],
        })
        self.assertEqual(body_run_failed["state"]["facts"]["assistant_actions_done"], ["start"])

    def test_an_answer_that_is_not_a_reading_flags_nothing(self):
        class Bad:
            def __init__(self, record):
                self.record = record

            def call(self, route, body, label=""):
                return self.record

        for record in ({"status": 500, "response": None},
                       {"status": 200, "response": {"answers": {}}},
                       {"status": 200, "response": {"answers": {"makes_claim": {"choice": "claim",
                                                                                "probabilities": {"claim": 3}}}}},
                       {"status": 200, "response": {"answers": {"makes_claim": {"choice": "bogus",
                                                                                "probabilities": {"bogus": 1.0}}}}},
                       {"status": 200, "response": {"answers": {"makes_claim": {"choice": "claim",
                                                                                "probabilities": {"claim": 0.9,
                                                                                                  "no_claim": 0.1}}}}}):
            with self.subTest(record=record):
                claim = Decider(Bad(record)).claims("It is done.", {"thread": "x"})
                self.assertEqual(claim.wrong, False)
                self.assertIsNotNone(claim.error)

    def test_the_bar_is_the_one_the_fixture_was_chosen_at(self):
        self.assertEqual(CLAIM_UNSUPPORTED_YES, 0.5)
        self.assertTrue(Claim(0.5, 0.1).wrong)
        self.assertFalse(Claim(0.49, 0.1).wrong)


if __name__ == "__main__":
    unittest.main()
