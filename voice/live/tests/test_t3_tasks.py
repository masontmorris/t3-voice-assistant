"""The T3 task service confirms writes, resolves reads, and attaches evidence to thread updates."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from voice.live.t3_tasks import (EARLIER_MAX_S, ANSWER, APPROVE, ASK, CONFIRM_TTL_S, DENY, START, STOP, T3_TOOLS, T3_WAITING, TELL, Script, T3Registry, T3TaskService,
                                 T3Tasks, Question, status_act, tell_parts, transcript_rows)
from voice.prototype.run import say_acts, task_note
from voice.prototype.tests.test_run_shared_session import Scripted
from voice.live.transcript import CallTranscript
from voice.t3 import fakes as F
from voice.t3 import lifecycle as L
from voice.t3 import local_summary as LS
from voice.t3 import types as T
from voice.t3.acts import QUESTIONS, RULES, Act, act, check
from voice.t3.acts import Kind as S
from voice.t3.journal import Kind, Status, T3Journal, launch_title
from voice.t3.speech import RENDER_SYSTEM, Lane, Speech, kept_exact
from voice.t3.test_replies import Recorded
from voice.t3.verify import (ELSEWHERE, OWN_WORDS, UNCLEAR, Chosen, Decider, NO_THREAD_NOTE, Picked, Verdict, judge_reading,
                            reading_request)
from voice.segmentation.gate import PLAN_A
from voice.segmentation.tasks import Orchestrator
from voice.segmentation.tests.test_orchestrator import step
from voice.segmentation.contract import TranscriptUpdate
from voice.segmentation.hybrid import HybridSegmenter
from voice.segmentation.tests.test_hybrid import FakeDecider
from voice.tools import registry as tool_registry

TWO_PROJECTS = (("p1", "Voice sandbox", ("sandbox", "voice sandbox")),
                ("p2", "Voice server", ("voice server", "the server")))
THREADS = (("t5", "Add a clamp helper"), ("t6", "Fix the flaky ASR test"), ("t7", "Upgrade the toolchain"),
           ("t8", "Write the release notes"))


class ReplayReading(F.Reader):
    """The speech decider, with reply readings replayed from the recorded d1.2 answers (voice/t3/test_replies.py)."""

    def __init__(self):
        super().__init__({})
        self.reader = Decider(Recorded())

    def reads(self, said, reply, options=()):
        return self.reader.reads(said, reply, options)


# How the scripted decider reads the replies these tests say. Anything else reads as unrelated, which answers nothing.
READINGS = {"yes": "yes", "Yes.": "yes", "Yes, send it.": "yes", "Yes, stop it.": "yes", "Yes, start it.": "yes",
            "Yes, go ahead.": "yes", "No.": "no", "No, don't.": "no", "No, never mind.": "no",
            "No, the toolchain one.": "no", "What do you mean?": "question", "The voice server.": "yes",
            "yes, start it in the voice server": "other", "start it in the other project": ("other", "Voice server"),
            "yes please": "yes", "Okay, thanks.": "thanks"}


def tasks_over(test: unittest.TestCase, seam: F.FakeSeam, model=None, path: Path | None = None,
               decider=None) -> T3Tasks:
    if path is None:
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "journal.json"
    return T3Tasks(L.Follow(T3Journal(path), F.Connector(seam)), model, decider or F.Reader(READINGS))


def said(update) -> list[tuple]:
    """Each act as its kind, the named facts its line must say, and its status, op or reason."""
    return [(a.kind.value, *[a.slots[n] for n in RULES[a.kind].named if n in a.slots],
             *[a.slots[n] for n in ("status", "op", "reason") if n in a.slots]) for a in update.acts]


class FakeText:
    """The voice's text model: a line built from the acts' exact facts, which passes the slot check."""

    model = "fake/text:free"
    GIST = "It added the helper."

    def __init__(self, line=None):
        self.line, self.calls = line, 0
        self.summarised = threading.Event()

    def complete(self, messages):
        self.calls += 1
        self.seen = [*getattr(self, "seen", []), *messages]
        if messages[0]["content"] != RENDER_SYSTEM:
            self.summarised.set()
            return {"text": self.GIST, "ms": 1, "tokens": {}}
        body = json.loads(messages[1]["content"])
        if self.line is not None:
            return {"text": self.line, "ms": 1, "tokens": {}}
        return {"text": self.wording(body["keep_exact"], body["ask"]), "ms": 1, "tokens": {}}

    @staticmethod
    def wording(exact, ask):
        facts = ", ".join(exact) or "your threads"
        return f"About {facts}, any thoughts?" if ask else f"About {facts}, noted."


class AccountText(FakeText):
    """The text model, which also says what a thread was started for from the request that started it."""

    ACCOUNTS = {"pantry": "sorting the pantry list", "lantern": "tidying the lantern config files"}

    def complete(self, messages):
        if messages[0]["content"] == LS.ACCOUNT_SYSTEM:
            request = json.loads(messages[-1]["content"].split("\n")[0])["request"]
            account = next(said for word, said in self.ACCOUNTS.items() if word in request)
            self.accounted = [*getattr(self, "accounted", []), request]
            return {"text": json.dumps({"gist": account}), "ms": 1, "tokens": {}}
        return super().complete(messages)


class FakeGate:
    """The approval gate: every description is doubted `doubt` much, and the requests it was asked about are kept."""

    def __init__(self, doubt=0.01):
        self.doubt_of, self.asked, self.accounts = doubt, [], []

    def doubts_account(self, instruction, account):
        self.accounts.append((instruction, account))
        return self.doubt_of

    def doubt(self, need, description):
        self.asked.append((need, description))
        return self.doubt_of


def worded(t3: T3Tasks, text: FakeText, gate=FakeGate()) -> T3Tasks:
    t3.lane = Lane(text)
    t3.speech = Speech(t3.lane, t3._read_quiet, F.Agree(), gate=gate)
    return t3


def listing(*rows, truncated=False, as_of=77):
    threads = tuple(T.ThreadSummary(tid, "p1", title, T.ThreadActivity.WORKING, "2026-11-17T10:00:00Z", False)
                    for tid, title in rows)
    return T.ThreadList(threads, len(threads) + (5 if truncated else 0), truncated, as_of)


def busy_seam(read_as_of=150) -> F.FakeSeam:
    seam = F.FakeSeam(read=F.state(thread="t5", title="Add a clamp helper", as_of=read_as_of))
    seam.listing = listing(*THREADS)
    return seam.answer("send", F.busy())


def held_follow_up(test, seam, path=None) -> T3Tasks:
    t3 = tasks_over(test, seam, path=path)
    t3.about("c1", TELL, "Tell the clamp helper thread to also add a test.", 0)
    test.assertEqual(said(t3.answer("Yes, send it.", 1)), [("held_followup", "Add a clamp helper")])
    return t3


class TwinA(unittest.TestCase):
    def test_a_launch_without_a_named_project_defaults_to_a_confirmation(self):
        seam = F.FakeSeam()
        t3 = tasks_over(self, seam, decider=ReplayReading())
        request = "Start a thread to fix the flaky test"
        asked = t3.start("k1", request, 0)
        self.assertEqual((said(asked), asked.status), ([("confirm_launch", "Voice sandbox")], "needs_clarification"))
        self.assertEqual(seam.ops("launch"), [])
        self.assertEqual(said(t3.answer("Please do.", 1)), [("launched", "Voice sandbox")])
        self.assertEqual(seam.ops("launch")[0][2:], ("p1", LS.framed(request)))

    def test_the_new_thread_is_handed_the_work_and_never_the_bare_request(self):
        class BriefText(FakeText):
            def __init__(self, briefs):
                super().__init__()
                self.briefs, self.written = list(briefs), []

            def complete(self, messages):
                if messages[0]["content"] == LS.BRIEF_SYSTEM:
                    request = json.loads(messages[len(LS.brief_messages("x")) - 1]["content"].split("\n")[0])["request"]
                    text = self.briefs.pop(0) if self.briefs else ""
                    self.written.append((request, text, len(messages)))
                    return {"text": json.dumps({"gist": text}), "ms": 1, "tokens": {}}
                return super().complete(messages)

        class BriefGate(FakeGate):
            def __init__(self, passing):
                super().__init__()
                self.passing, self.checked = set(passing), []

            def brief_refusals(self, instruction, brief):
                self.checked.append((instruction, brief))
                return () if brief in self.passing else ("starts",)

        request = "Um, can you start a thread to fix the flaky test?"
        for briefs, passing, sent, handed in (
                (["Fix the flaky test."], {"Fix the flaky test."}, "Fix the flaky test.", "brief"),
                (["Start a thread to fix it.", "Fix the flaky test."], {"Fix the flaky test."}, "Fix the flaky test.",
                 "retried brief"),
                (["Start a thread to fix it.", "Open a thread for it."], set(), LS.framed(request), "framed request")):
            with self.subTest(handed):
                seam, gate, text = F.FakeSeam(), BriefGate(passing), BriefText(briefs)
                t3 = worded(tasks_over(self, seam, decider=ReplayReading()), text, gate)
                t3.start("k1", request, 0)
                launched = t3.answer("Please do.", 1)
                self.assertEqual(said(launched), [("launched", "Voice sandbox")])
                self.assertEqual((seam.ops("launch")[0][3], launched.evidence()["handed"]), (sent, handed))
                self.assertNotEqual(seam.ops("launch")[0][3], request, "never the bare request")
                self.assertEqual({c[0] for c in gate.checked}, {request}, "checked against the request it came from")
                if handed != "brief":
                    self.assertGreater(text.written[1][2], text.written[0][2], "the retry is told what was refused")

    def test_a_brief_of_the_request_before_a_correction_is_never_used(self):
        class Briefs(FakeText):
            def complete(self, messages):
                if messages[0]["content"] == LS.BRIEF_SYSTEM:
                    request = json.loads(messages[-1]["content"].split("\n")[0])["request"]
                    return {"text": json.dumps({"gist": f"Do this: {request}"}), "ms": 1, "tokens": {}}
                return super().complete(messages)

        class Passes(FakeGate):
            def brief_refusals(self, instruction, brief):
                return ()

        first, corrected = "Start a thread to tidy the save slots.", "Start a thread to tidy the save screen."
        seam = F.FakeSeam()
        t3 = worded(tasks_over(self, seam, decider=ReplayReading()), Briefs(), Passes())
        t3.start("conv_turn_001:task_1", first, 0)
        t3.bind_request("conv_turn_001:", first)
        t3.question.brief = t3.speech.brief(first)
        self.assertEqual(t3.question.brief.text, f"Do this: {first}")
        t3.bind_request("conv_turn_001:", corrected)
        t3.answer("Please do.", 1)
        self.assertEqual(seam.ops("launch")[0][3], f"Do this: {corrected}", "the brief is the corrected request's")

    UNLISTED = "Start a thread for a little project that makes game exports cleaner, with long pauses and hedging."

    def test_an_unmatched_project_with_one_available_is_asked_as_a_yes_or_no(self):
        """The 2026-11-18 call: the request said "project" but named none, and the voice only stated that nothing
        matched, so the person's "please do" had nothing to answer."""
        seam = F.FakeSeam()
        t3 = tasks_over(self, seam, decider=ReplayReading())
        asked = t3.start("k1", self.UNLISTED, 0)
        self.assertEqual((said(asked), asked.status), ([("confirm_launch", "Voice sandbox")], "needs_clarification"))
        self.assertEqual(seam.ops("launch"), [])
        self.assertEqual(said(t3.answer("Please do?", 1)), [("launched", "Voice sandbox")])
        self.assertEqual(seam.ops("launch")[0][2:], ("p1", LS.framed(self.UNLISTED)))

    def test_a_no_to_the_only_available_project_starts_nothing(self):
        seam = F.FakeSeam()
        t3 = tasks_over(self, seam)
        t3.start("k1", self.UNLISTED, 0)
        self.assertEqual(said(t3.answer("No, never mind.", 1)), [("cancelled", "start")])
        self.assertEqual(seam.ops("launch"), [])
        self.assertIsNone(t3.question)

    def test_an_unrelated_reply_to_the_only_available_project_drops_the_question_without_asking_again(self):
        seam = F.FakeSeam()
        t3 = tasks_over(self, seam)
        t3.start("k1", self.UNLISTED, 0)
        self.assertIsNone(t3.answer("What's the weather like?", 1))
        self.assertIsNone(t3.question)
        self.assertIsNone(t3.answer("Yes, please do.", 2), "a yes after an unrelated turn answers nothing")
        self.assertEqual(seam.ops("launch"), [])

    def test_an_unmatched_project_with_several_available_asks_which_and_the_answer_is_confirmed(self):
        seam = F.FakeSeam(projects=TWO_PROJECTS)
        t3 = tasks_over(self, seam)
        asked = t3.start("k1", self.UNLISTED, 0)
        self.assertEqual((said(asked), asked.status),
                         ([("ask_which", ["Voice sandbox", "Voice server"])], "needs_clarification"))
        self.assertEqual(said(t3.answer("The voice server.", 1)), [("confirm_launch", "Voice server")])
        self.assertEqual(seam.ops("launch"), [])
        self.assertEqual(said(t3.answer("Yes.", 2)), [("launched", "Voice server")])
        self.assertEqual(seam.ops("launch")[0][2:], ("p2", LS.framed(self.UNLISTED)))

    def test_an_unmatched_project_with_none_available_says_so_and_waits_for_nothing(self):
        t3 = tasks_over(self, F.FakeSeam(projects=()))
        update = t3.start("k1", self.UNLISTED, 0)
        self.assertEqual(([a.kind.value for a in update.acts], update.status), (["no_project"], "failed"))
        self.assertEqual(update.acts[0].slots, {})
        self.assertIsNone(t3.question)

    def test_the_decider_reads_the_shapes_of_yes_and_nothing_else_launches(self):
        yes = ["Please do.", "Please do?", "Yeah, go ahead.", "Sure.", "Yes, do it.", "Go for it.", "Yep."]
        never = ["No.", "Wait.", "What do you mean?", "How long will it take?", "Start it in the voice server instead.",
                 "Yes, but in the server project.", "What's the weather like?", "Maybe later.", "Thanks."]
        for reply, launches in [(r, True) for r in yes] + [(r, False) for r in never]:
            with self.subTest(reply=reply):
                seam = F.FakeSeam()
                t3 = tasks_over(self, seam, decider=ReplayReading())
                t3.start("k1", "Add a clamp helper in the sandbox project", 0)
                t3.answer(reply, 1)
                self.assertEqual(len(seam.ops("launch")), int(launches))

    def test_a_yes_with_a_changed_target_is_not_a_yes_and_never_launches_the_old_project(self):
        seam = F.FakeSeam(projects=TWO_PROJECTS)
        t3 = tasks_over(self, seam, decider=ReplayReading())
        t3.start("k1", "Add a clamp helper in the sandbox project", 0)
        again = t3.answer("The other project please.", 1)
        self.assertEqual(seam.ops("launch"), [], "the old project was not committed before the target was chosen")
        self.assertEqual(said(again), [("confirm_launch", "Voice server")], "the retarget asks its own question")

    def test_a_no_that_points_at_the_only_other_project_asks_about_that_one(self):
        # Scripted: the recorded d1.2 read of these words now points elsewhere at 0.67, under the 0.7 a change needs
        # (voice/t3/test_replies.py lists it as a misread), and this is about what a no that points away does.
        seam = F.FakeSeam(projects=TWO_PROJECTS)
        t3 = tasks_over(self, seam, decider=F.Reader({"No, the other one.": ("no", ELSEWHERE)}))
        t3.start("k1", "Add a clamp helper in the sandbox project", 0)
        self.assertEqual(said(t3.answer("No, the other one.", 1)), [("confirm_launch", "Voice server")])
        self.assertEqual(seam.ops("launch"), [])

    def test_a_change_with_several_other_projects_asks_which(self):
        seam = F.FakeSeam(projects=(*TWO_PROJECTS, ("p3", "Docs site", ("docs site",))))
        t3 = tasks_over(self, seam, decider=ReplayReading())
        t3.start("k1", "Add a clamp helper in the sandbox project", 0)
        again = t3.answer("The other one.", 1)
        self.assertEqual(said(again), [("ask_which", ["Voice server", "Docs site"])])
        self.assertEqual((t3.question.kind, seam.ops("launch")), ("project", []))

    def test_without_a_decider_that_reads_no_reply_acts(self):
        seam = F.FakeSeam()
        t3 = tasks_over(self, seam, decider=F.Agree())
        t3.start("k1", "Add a clamp helper in the sandbox project", 0)
        self.assertIsNone(t3.answer("Yes.", 1))
        self.assertEqual(seam.ops("launch"), [])

    def test_a_yes_whose_change_the_decider_cannot_place_launches_nothing(self):
        seam = F.FakeSeam(projects=TWO_PROJECTS)
        t3 = tasks_over(self, seam, decider=ReplayReading())
        t3.start("k1", "Add a clamp helper in the sandbox project", 0)
        asked = t3.answer("Yes, but in the other project.", 1)
        self.assertTrue(asked is None or [a.kind for a in asked.acts] == [S.CONFIRM_LAUNCH], asked)
        self.assertEqual(seam.ops("launch"), [], "a change that is placed is confirmed first, and one that is not is dropped")

    def test_a_conditional_yes_launches_nothing(self):
        for reply in ("Yes, but only after the tests pass.", "Okay, if it's quick.", "Yeah, but make it about the build instead."):
            with self.subTest(reply=reply):
                seam = F.FakeSeam()
                t3 = tasks_over(self, seam, decider=ReplayReading())
                t3.start("k1", "Add a clamp helper in the sandbox project", 0)
                self.assertIsNone(t3.answer(reply, 1))
                self.assertEqual(seam.ops("launch"), [])

    def test_a_reply_the_decider_cannot_read_answers_nothing(self):
        class Silent(F.Agree):
            def reads(self, said, reply, options=()):
                from voice.t3.verify import Reading as Read
                return Read(None, error="TimeoutError: timed out")

        seam = F.FakeSeam()
        t3 = tasks_over(self, seam, decider=Silent())
        t3.start("k1", "Add a clamp helper in the sandbox project", 0)
        self.assertIsNone(t3.answer("Please do?", 1))
        self.assertEqual(seam.ops("launch"), [], "a reply nothing can read answers nothing, and the question is gone")
        self.assertIsNone(t3.answer("Yes, go ahead.", 2))

    def test_a_lone_match_is_asked_back_before_any_launch(self):
        seam = F.FakeSeam()
        t3 = tasks_over(self, seam)
        asked = t3.start("k1", "Add a clamp helper in the sandbox project", 0)
        self.assertEqual((said(asked), asked.status), ([("confirm_launch", "Voice sandbox")], "needs_clarification"))
        self.assertEqual(asked.sequences, (1,))
        self.assertEqual(seam.ops("launch"), [])
        started = t3.answer("Yes, go ahead.", 1)
        self.assertEqual(said(started), [("launched", "Voice sandbox")])
        self.assertEqual((started.status, started.sequences, started.thread_id), ("running", (93,), "t1"))
        self.assertEqual(seam.ops("launch")[0][2:], ("p1", LS.framed("Add a clamp helper in the sandbox project")))
        self.assertEqual(seam.ops("watch"), [("watch", "t1", 93, "r1")])
        self.assertEqual(t3.take(), [])

    def test_no_starts_nothing(self):
        seam = F.FakeSeam()
        t3 = tasks_over(self, seam)
        t3.start("k1", "Add a clamp helper in the sandbox project", 0)
        self.assertEqual(said(t3.answer("No, don't.", 1)), [("cancelled", "start")])
        self.assertEqual(seam.ops("launch"), [])
        self.assertIsNone(t3.question)

    def test_an_unclear_reply_drops_the_request_and_is_never_asked_again(self):
        seam = F.FakeSeam()
        t3 = tasks_over(self, seam)
        t3.start("k1", "Add a clamp helper in the sandbox project", 0)
        self.assertIsNone(t3.answer("What do you mean?", 1))
        self.assertIsNone(t3.answer("yes", 2))
        self.assertEqual(seam.ops("launch"), [])

    def test_a_confirmation_can_be_retargeted_but_still_needs_a_yes(self):
        for reply in ("start it in the other project", "yes, start it in the voice server"):
            with self.subTest(reply=reply):
                seam = F.FakeSeam(projects=TWO_PROJECTS)
                t3 = tasks_over(self, seam)
                t3.start("k1", "Add a clamp helper in the sandbox project", 0)

                again = t3.answer(reply, 1)
                self.assertEqual((said(again), again.status), ([("confirm_launch", "Voice server")],
                                                               "needs_clarification"))
                self.assertEqual(seam.ops("launch"), [])
                self.assertEqual(said(t3.answer("yes please", 2)), [("launched", "Voice server")])
                self.assertEqual(seam.ops("launch")[0][2], "p2")

    def test_a_project_named_in_the_answer_is_still_confirmed(self):
        seam = F.FakeSeam(projects=TWO_PROJECTS)
        t3 = tasks_over(self, seam)
        asked = t3.start("k1", "Start a thread that fixes the flaky test", 0)
        self.assertEqual(said(asked), [("ask_which", ["Voice sandbox", "Voice server"])])
        again = t3.answer("The voice server.", 1)
        self.assertEqual(said(again), [("confirm_launch", "Voice server")])
        self.assertEqual(seam.ops("launch"), [])
        self.assertEqual(said(t3.answer("yes", 2)), [("launched", "Voice server")])
        self.assertEqual(seam.ops("launch")[0][2], "p2")

    def test_a_refused_launch_says_why(self):
        seam = F.FakeSeam().answer("launch", F.refusal("refused", "T3 refused it.", reason="Model is off."))
        t3 = tasks_over(self, seam)
        t3.start("k1", "Add a clamp helper in the sandbox project", 0)
        failed = t3.answer("yes", 1)
        self.assertEqual((said(failed), failed.status), ([("refused", "start", "Model is off.")], "failed"))

    def test_a_dead_seam_says_so_and_launches_nothing(self):
        t3 = tasks_over(self, F.FakeSeam())
        t3.follow = L.Follow(t3.follow.journal, F.Connector(T.UPGRADE_404))
        update = t3.start("k1", "Add a clamp helper in the sandbox project", 0)
        self.assertEqual((said(update), update.status), ([("seam_down", "seam_off")], "failed"))




class Wordings:
    """A text model that answers renders from a script, one wording per request, and keeps each request body."""

    model = "fake/text:free"

    def __init__(self, *lines):
        self.lines, self.bodies = list(lines), []

    def complete(self, messages):
        self.bodies.append(json.loads(messages[1]["content"]))
        return {"text": self.lines.pop(0)}


class Retries(unittest.TestCase):
    def test_unnamed_no_pending_reply_does_not_read_retry_feedback_as_a_thread_title(self):
        line = "There is no pending request to answer."
        leaked = "Earlier draft problems isn't waiting on any request."

        class Writer(FakeText):
            def complete(self, messages):
                self.calls += 1
                body = json.loads(messages[-1]["content"].removeprefix("New record: "))
                return {"text": leaked if "earlier draft problems" in body else line}

        class RejectFirst(F.Agree):
            def verify(self, acts, text, *, fresh=0):
                if fresh == 2 or text == leaked:
                    return Verdict(True)
                return Verdict(False, problems=("unsupported",))

        seam = F.FakeSeam()
        seam.listing = listing(("t5", "Add a clamp helper"))
        t3 = tasks_over(self, seam)
        writer = Writer()
        t3.speech.writer = Lane(writer)
        t3.speech.decider = RejectFirst()
        update = t3.about("k1", APPROVE, "I approve.", 0)
        self.assertEqual(update.acts, (act(S.NOTHING_PENDING),))
        self.assertIsNone(t3.say(update).line)
        self.assertEqual((update.tries, update.problems, update.refused), (1, ("unsupported",), (line,)))
        draft = t3.say(update)
        self.assertEqual(draft.text, line)
        self.assertEqual(writer.calls, 0)
        self.assertIsNone(t3.speech.recite(draft.line, leaked).line)
        self.assertEqual(t3.speech.recite(draft.line, line).text, line)

    def test_a_refused_act_is_asked_again_differently_each_time(self):
        """Measured in the smoke run: a retry sent the request its refusal came from, so the model's cache gave the
        same line back, the decider's cache the same refusal, and the act never left the journal."""
        refused = "I've stopped Add a clamp helper."
        text = Wordings(refused, refused, "Want me to stop Add a clamp helper?")
        t3 = worded(tasks_over(self, F.FakeSeam()), FakeText())
        t3.speech.lane = Lane(text)
        update = L.Update("k1", (act(S.CONFIRM_STOP, thread="Add a clamp helper"),), "needs_clarification")
        self.assertEqual([t3.say(update).text for _ in range(3)], [None, None, "Want me to stop Add a clamp helper?"])
        self.assertEqual(len({json.dumps(body, sort_keys=True) for body in text.bodies}), 3,
                         "no retry repeats an earlier request")
        self.assertEqual([body.get("refused wordings") for body in text.bodies], [None, [refused], [refused]])
        restored = L.Update.from_json(json.loads(json.dumps(update.to_json())))
        self.assertEqual((restored.tries, restored.refused), (2, (refused,)), "a restart keeps counting")

    def test_a_refused_wording_is_read_again_once_for_the_whole_line_across_routes_and_drafts(self):
        line = "Should I stop Add a clamp helper?"

        class Refuses:
            def __init__(self):
                self.asked = []

            def verify(self, acts, text, *, fresh=0):
                self.asked.append(fresh)
                return Verdict(False, problems=("the line says something the facts do not support.",))

        class Says:
            model = "fake/text:free"

            def complete(self, messages):
                return {"text": line}

        decider = Refuses()
        t3 = worded(tasks_over(self, F.FakeSeam()), FakeText())
        t3.speech.decider = decider
        t3.speech.writer, t3.speech.lane = Lane(Says()), Lane(Says())
        update = L.Update("k1", (act(S.CONFIRM_STOP, thread="Add a clamp helper"),), "needs_clarification")
        for _ in range(3):
            self.assertIsNone(t3.say(update).line)
        self.assertEqual(decider.asked, [0, 2, 0, 0, 0, 0],
                         "one fresh round for the wording, not one per route or per draft")
        restored = L.Update.from_json(json.loads(json.dumps(update.to_json())))
        self.assertEqual(restored.reread, update.reread)
        self.assertEqual(len(update.reread), 1, "a restart does not give it another")

    def test_what_each_route_wrote_is_kept_as_refused_so_either_one_repeating_is_read_again(self):
        t3 = worded(tasks_over(self, F.FakeSeam()), FakeText())
        t3.speech.writer = Lane(type("Writer", (), {"model": "fake/text:free",
                                                    "complete": lambda self, messages: {"text": "I've stopped Add a clamp helper."}})())
        t3.speech.lane = Lane(Wordings("It was stopped."))
        update = L.Update("k1", (act(S.CONFIRM_STOP, thread="Add a clamp helper"),), "needs_clarification")
        self.assertIsNone(t3.say(update).line)
        self.assertEqual(set(update.refused), {"I've stopped Add a clamp helper.", "It was stopped."})


class RefusesReplies(FakeText):
    """The text model, except that every wording of a replied act fails the slot check, so it waits."""

    def complete(self, messages):
        if messages[0]["content"] == RENDER_SYSTEM and any(
                a["act"] == "replied" for a in json.loads(messages[1]["content"])["acts"]):
            return {"text": ""}
        return super().complete(messages)


class Superseded(unittest.TestCase):
    """PM 2, 2026-11-18: nothing about a thread is ever spoken after a later act about that thread."""

    def service(self, t3):
        return T3TaskService(SimpleNamespace(records=lambda: [], dispatch_log=[]), "conv_turn_001", 0.0, None,
                             holds_side_effects=False, t3=t3)

    def waiting_reply(self, path):
        seam = F.FakeSeam()
        t3 = worded(tasks_over(self, seam, path=path), RefusesReplies())
        t3.start("a1", "Add a clamp helper in the sandbox project", 0)
        t3.ack_news(t3.answer("yes", 1))
        seam.push(F.reply(150, text="I added clamp next to sum. The tests pass."))
        t3.poll(2)
        turn = self.service(t3)
        entry, = turn.take_updates()
        self.assertIsNone(turn.say(entry).line, "the reply's wording is refused, so it waits")
        turn.close()
        return seam, t3

    def kinds(self, entries):
        return [[a["kind"] for a in entry["acts"]] for entry in entries]

    def test_a_waiting_reply_followed_by_done_speaks_only_done(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        seam, t3 = self.waiting_reply(Path(tmp.name) / "journal.json")
        seam.push(F.done(160))
        t3.poll(3)
        self.assertEqual(self.kinds(self.service(t3).take_updates()), [["done"]])
        self.assertFalse(t3.has_news(idle=True), "the waiting reply is never said after its thread's done")
        replied, = [u for u in t3.follow.journal.pending_lines if u.acts[0].kind is S.REPLIED]
        self.assertTrue(replied.superseded, "kept in the journal, marked, never deleted")

    def test_a_superseded_act_survives_a_restart_and_is_not_replayed(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "journal.json"
        seam, t3 = self.waiting_reply(path)
        seam.push(F.done(160))
        t3.poll(3)
        saved = T3Journal(path)
        self.assertEqual([(u.acts[0].kind, u.superseded) for u in saved.pending_lines],
                         [(S.REPLIED, True), (S.DONE, False)])
        restarted = worded(tasks_over(self, F.FakeSeam(), path=path), FakeText())
        self.assertEqual([[a.kind for a in u.acts] for u in restarted.take()], [[S.DONE]])

    def test_a_reply_in_flight_when_done_arrives_is_never_given_back(self):
        seam = F.FakeSeam()
        t3 = worded(tasks_over(self, seam), RefusesReplies())
        t3.start("a1", "Add a clamp helper in the sandbox project", 0)
        t3.ack_news(t3.answer("yes", 1))
        seam.push(F.reply(150, text="I added clamp next to sum. The tests pass."))
        t3.poll(2)
        turn = self.service(t3)
        entry, = turn.take_updates()
        seam.push(F.done(160))
        t3.poll(3)
        self.assertIsNone(turn.say(entry).line)
        turn.close()
        self.assertEqual(self.kinds(self.service(t3).take_updates()), [["done"]],
                         "a later act arrived while the reply was being worded, so the reply is not retried")


class TwinB(unittest.TestCase):
    def test_a_lone_pick_is_asked_back_and_a_yes_reads_it(self):
        seam = F.FakeSeam(read=F.state(thread="t5", title="Add a clamp helper", as_of=140,
                                       activity=T.ThreadActivity.FINISHED,
                                       last_reply=T.LastReply("Done. I added clamp. Tests pass.", "m1", None,
                                                              "r1", "2026-11-17T10:00:00Z")))
        seam.listing = listing(("t5", "Add a clamp helper"), ("t6", "Fix the flaky ASR test"))
        t3 = tasks_over(self, seam)
        asked = t3.about("k2", ASK, "How is the clamp helper thread going?", 0)
        self.assertEqual((said(asked), asked.sequences), ([("confirm_thread", "Add a clamp helper")], (77,)))
        self.assertEqual(seam.ops("read"), [])
        update = t3.answer("yes", 1)
        self.assertEqual(said(update), [("thread_status", "Add a clamp helper", "finished")])
        self.assertEqual((update.sequences, update.status), ((140,), "completed"))
        self.assertEqual(seam.ops("watch"), [])

    def test_none_depends_on_truncation(self):
        for truncated, expected in ((False, act(S.NO_THREAD)), (True, act(S.NO_THREAD, recent=1))):
            seam = F.FakeSeam()
            seam.listing = listing(("t6", "Fix the flaky ASR test"), truncated=truncated)
            update = tasks_over(self, seam).about("k2", ASK, "How is the billing thread going?", 0)
            self.assertEqual((update.acts, update.sequences), ((expected,), (77,)))

    def test_a_tie_asks_and_the_answer_reads(self):
        seam = F.FakeSeam(read=F.state(thread="t6", title="Fix the flaky ASR test", as_of=150))
        seam.listing = listing(("t5", "Fix the flaky UI test"), ("t6", "Fix the flaky ASR test"))
        t3 = tasks_over(self, seam)
        asked = t3.about("k2", ASK, "How is the flaky test thread going?", 0)
        self.assertEqual(asked.status, "needs_clarification")
        self.assertIn("Fix the flaky ASR test", asked.acts[0].slots["candidates"])
        answered = t3.answer("The ASR one.", 1)
        self.assertEqual((said(answered), answered.sequences),
                         ([("thread_status", "Fix the flaky ASR test", "working")], (150,)))

    def flaky(self, readings=None, picking=None, *more):
        seam = F.FakeSeam(read=F.state(thread="t6", title="Fix the flaky ASR test", as_of=150))
        seam.listing = listing(("t5", "Fix the flaky UI test"), ("t6", "Fix the flaky ASR test"), *more)
        t3 = tasks_over(self, seam, decider=F.Reader(readings or {}, picking))
        return seam, t3, t3.about("k2", ASK, "How is the flaky test thread going?", 0)

    def test_which_thread_is_never_asked_twice(self):
        """A reply that chooses none, or that asks for another thread in words fitting both again, drops the question."""
        for reply, label in (("Hold on.", "unrelated"), ("What are those?", "question"), ("None of those.", "no"),
                             ("The flaky test.", ("other", ELSEWHERE))):
            with self.subTest(reply=reply):
                seam, t3, asked = self.flaky({reply: label})
                self.assertEqual(asked.status, "needs_clarification")

                self.assertIsNone(t3.answer(reply, 1))

                self.assertIsNone(t3.live_question())
                self.assertEqual(seam.ops("read"), [])

    def test_which_thread_takes_the_one_the_decider_reads(self):
        """ "The second one" names no title: the decider's choice among the titles it was given is the answer."""
        seam, t3, asked = self.flaky({"The second one.": ("other", "Fix the flaky ASR test")})

        answered = t3.answer("The second one.", 1)

        self.assertEqual(t3.decider.asked[-1][2], tuple(asked.acts[0].slots["candidates"]))
        self.assertEqual(said(answered), [("thread_status", "Fix the flaky ASR test", "working")])

    def test_which_thread_answered_with_another_thread_confirms_that_one(self):
        seam, t3, _ = self.flaky({"I was after the checkout button one.": ("other", ELSEWHERE)},
                                 {"I was after the checkout button one.": "t7"},
                                 ("t7", "Add Checkout Button"))

        again = t3.answer("I was after the checkout button one.", 1)

        self.assertEqual(again.acts, (act(S.CONFIRM_THREAD, thread="Add Checkout Button"),))
        self.assertEqual(seam.ops("read"), [])

    def test_threads_with_one_title_are_one_choice(self):
        """Three threads called the same thing cannot be told apart by voice: the newest is confirmed, not listed."""
        seam = F.FakeSeam(read=F.state(thread="t3", title="Add Clamp Helper", as_of=150))
        seam.listing = listing(("t3", "Add Clamp Helper"), ("t2", "Add clamp helper"), ("t1", "Add Clamp Helper"),
                               ("t0", "Add Sum Helper"))
        t3 = tasks_over(self, seam)

        asked = t3.about("k2", ASK, "How is the clamp helper thread going?", 0)

        self.assertEqual((asked.acts, asked.thread_id), ((act(S.CONFIRM_THREAD, thread="Add Clamp Helper"),), "t3"))
        self.assertEqual(t3.answer("yes", 1).thread_id, "t3")

    def test_a_read_names_a_pending_need(self):
        state = F.state(activity=T.ThreadActivity.WAITING_ON_YOU, pending=F.need(prompt="Run the tests?"))
        self.assertEqual(status_act(state), act(S.THREAD_STATUS, thread="Fix the flaky test", status="waiting_on_you",
                                                need="command_approval", pending="Run the tests?",
                                                waiting_for="approval"))


class BlockingPicks(F.Reader):
    """A decider whose pick waits until the test lets it go."""

    def __init__(self, picking):
        super().__init__(READINGS, picking)
        self.entered, self.release = threading.Event(), threading.Event()

    def picks(self, request, threads, recent=None):
        self.entered.set()
        self.release.wait(5)
        return super().picks(request, threads, recent)


class Silent(F.Reader):
    """A decider that gives no pick: a timeout, a spend stop, a dropped connection."""

    def picks(self, request, threads, recent=None):
        self.picked.append((request, tuple(threads), recent))
        return Picked(None, error="TimeoutError: timed out")


class Summarisers(unittest.TestCase):
    """The model that writes thread summaries can be changed while the server runs."""

    class Text:
        def __init__(self, model):
            self.model = model

        def complete(self, messages):
            return {"text": self.model, "ms": 1, "tokens": {}}

    def test_choosing_one_swaps_the_model_behind_the_lane_and_an_unknown_one_changes_nothing(self):
        first, second = self.Text("first:free"), self.Text("second:free")
        t3 = tasks_over(self, F.FakeSeam(), first)
        t3.summarisers = {"first:free": ("First", lambda: first), "second:free": ("Second", lambda: second)}
        self.assertEqual(t3.summariser(), "first:free")
        self.assertTrue(t3.use_summariser("second:free"))
        self.assertEqual((t3.summariser(), t3.lane.submit([]).result(timeout=2)["text"]), ("second:free", "second:free"))
        self.assertFalse(t3.use_summariser("third"))
        self.assertEqual(t3.summariser(), "second:free")

    def test_a_server_that_started_with_no_text_model_gets_one_when_chosen(self):
        t3 = tasks_over(self, F.FakeSeam())
        t3.summarisers = {"first:free": ("First", lambda: self.Text("first:free"))}
        self.assertIsNone(t3.summariser())
        self.assertTrue(t3.use_summariser("first:free"))
        self.assertIs(t3.speech.lane, t3.lane)
        self.assertEqual(t3.summariser(), "first:free")

    def test_the_local_model_is_offered_only_when_its_server_is_up(self):
        from voice.live.t3_tasks import LOCAL_SUMMARISER, summariser_choices

        with patch.dict("os.environ", {"OPENROUTER_API_KEY": "", "VOICE_ENV_FILE": ""}):
            self.assertEqual(list(summariser_choices(None)), [])
            self.assertEqual(list(summariser_choices("http://127.0.0.1:1")), [LOCAL_SUMMARISER])


class DeciderPick(unittest.TestCase):
    """The decider picks the thread a request means. No title has to match a word of it."""

    MISS = "How is the clamping work coming along?"

    def seam(self):
        seam = F.FakeSeam(read=F.state(thread="t7", title="Upgrade the toolchain", as_of=160))
        seam.listing = listing(*THREADS)
        return seam

    def over(self, seam, picking=None, decider=None):
        return tasks_over(self, seam, decider=decider or F.Reader(READINGS, picking or {self.MISS: "t5"}))

    def test_a_pick_it_leans_to_is_asked_back(self):
        seam = self.seam()
        t3 = self.over(seam)
        asked = t3.about("k3", ASK, self.MISS, 0)
        self.assertEqual((said(asked), asked.status), ([("confirm_thread", "Add a clamp helper")],
                                                       "needs_clarification"))
        request, threads, recent = t3.decider.picked[0]
        self.assertEqual((request, [t.title for t in threads], recent), (self.MISS, [t for _, t in THREADS], None))
        self.assertEqual(seam.ops("read"), [])
        self.assertEqual(said(t3.answer("Yes.", 1)), [("thread_status", "Upgrade the toolchain", "working")])
        self.assertEqual(seam.ops("read"), [("read", "t5")])

    def test_the_summary_a_yes_will_say_starts_while_do_you_mean_is_asked(self):
        seam = self.seam()
        text = FakeText()
        t3 = worded(self.over(seam), text)
        t3.about("k3", ASK, self.MISS, 0)
        self.assertTrue(text.summarised.wait(2), "the summary starts with the question, not after the yes")
        status = t3.answer("Yes.", 1)
        t3.say(status)
        self.assertEqual(status.acts[0].slots["summary"], FakeText.GIST)
        self.assertEqual(text.calls, 2, "one summary, written once, and the line")

    def test_a_pick_the_words_name_by_title_is_answered_at_once(self):
        seam = self.seam()
        t3 = self.over(seam, {self.MISS: {"t5": 0.72, "t6": 0.15, "unclear": 0.05}})
        t3.decider.naming[self.MISS] = 0.95
        self.assertEqual(said(t3.about("k3", ASK, self.MISS, 0)), [("thread_status", "Upgrade the toolchain", "working")])
        t3.decider.naming[self.MISS] = 0.3
        self.assertEqual(said(t3.about("k4", ASK, self.MISS, 1))[0][0], "confirm_thread", "not said by title: asked back")
        t3.decider.naming[self.MISS] = 0.95
        self.assertEqual(said(t3.about("k5", TELL, f"Tell {self.MISS} to add tests.", 2))[0][0], "confirm_tell",
                         "only a question is answered unasked")

    def test_the_thread_just_spoken_about_is_marked_in_the_pick(self):
        t3 = self.over(self.seam())
        t3.spoke(L.Update("k1", (act(S.NEEDS_YOU, thread="Add a clamp helper", need="permission"),), "live",
                          "needs_you", "t5"))
        t3.about("k3", ASK, self.MISS, 0)
        self.assertEqual(t3.decider.spoken[-1], "t5", "the pick is told, by id, which thread the news was about")

    def test_a_pick_it_is_sure_of_answers_a_question_at_once(self):
        """Only a question, only when very sure, and never when another thread has the title."""
        twin = ("t9", "Add a clamp helper")
        for op, share, rows, reads in ((ASK, 0.95, (), True), (ASK, 0.85, (), False), (STOP, 0.95, (), False),
                                       (ASK, 0.95, (twin,), False)):
            with self.subTest(op=op, share=share, rows=rows):
                seam = self.seam()
                seam.listing = listing(*THREADS, *rows)
                update = self.over(seam, {self.MISS: {"t5": share}}).about("k3", op, self.MISS, 0)
                self.assertEqual(update.status == "needs_clarification", not reads)
                self.assertEqual(seam.ops("read"), [("read", "t5")] if reads else [])

    def test_a_message_or_a_stop_for_a_title_two_threads_share_is_not_offered(self):
        """The question could only name the title, so a yes to it could act on the wrong one of them."""
        for op, words in ((STOP, "Stop the clamp helper thread."), (TELL, "Tell the clamp helper thread to rerun.")):
            with self.subTest(op=op):
                seam = self.seam()
                seam.listing = listing(*THREADS, ("t9", "Add a Clamp Helper"))
                t3 = self.over(seam, {words: {"t5": 0.97}, "the clamp helper thread": {"t5": 0.97}})
                update = t3.about("k3", op, words, 0)
                self.assertEqual([a.kind for a in update.acts], [S.SAME_TITLE])
                self.assertEqual((update.acts[0].slots["thread"], update.status), ("Add a clamp helper", "completed"))
                self.assertIsNone(t3.live_question())
                self.assertIsNone(t3.answer("Yes.", 1))
                self.assertEqual((seam.ops("interrupt"), seam.ops("send")), ([], []))

    def test_not_listed_says_how_many_it_checked_when_it_did_not_see_them_all(self):
        seam = self.seam()
        seam.listing = listing(*[(f"t{i}", f"Thread number {i}") for i in range(45)])
        update = self.over(seam, {self.MISS: "none"}).about("k3", ASK, self.MISS, 0)
        self.assertEqual(update.acts, (act(S.NO_THREAD, recent=40),))

    def test_a_pick_that_comes_back_after_the_call_ended_asks_and_reads_nothing(self):
        seam, decider = self.seam(), BlockingPicks({self.MISS: {"t5": 0.97}})
        t3 = self.over(seam, decider=decider)
        t3.begin_call()
        with ThreadPoolExecutor(max_workers=1) as workers:
            pick = workers.submit(t3.about, "k3", ASK, self.MISS, 0)
            try:
                self.assertTrue(decider.entered.wait(2))
                t3.end_call()
                t3.begin_call()
            finally:
                decider.release.set()
            self.assertEqual(pick.result(timeout=2).status, "failed")
        self.assertEqual(seam.ops("read"), [])
        self.assertIsNone(t3.live_question())

    def test_words_that_fit_several_ask_which_of_those(self):
        seam = self.seam()
        fits = {"unclear": 0.5, "t7": 0.3, "t5": 0.15, "t6": 0.04}
        asked = self.over(seam, {self.MISS: fits}).about("k3", ASK, self.MISS, 0)
        self.assertEqual(said(asked), [("ask_which", ["Upgrade the toolchain", "Add a clamp helper"])])
        self.assertEqual(seam.ops("read"), [])

    def test_a_thread_that_is_not_listed_is_said_to_be_missing(self):
        asked = self.over(self.seam(), {self.MISS: "none"}).about("k3", ASK, self.MISS, 0)
        self.assertEqual((asked.acts, asked.status), ((act(S.NO_THREAD),), "completed"))

    def test_it_means_the_thread_the_call_last_spoke_about(self):
        seam = self.seam()
        t3 = self.over(seam)
        t3.about("k3", ASK, self.MISS, 0)
        status = t3.answer("Yes.", 1)
        t3.about("k4", STOP, "Stop it.", 2)
        self.assertIsNone(t3.decider.picked[-1][2], "a status the caller never heard does not become 'it'")
        t3.spoke(status)
        asked = t3.about("k5", STOP, "Stop it.", 3)
        self.assertEqual(t3.decider.picked[-1][2], "Add a clamp helper")
        self.assertEqual(said(asked), [("confirm_stop", "Add a clamp helper")])

    def test_a_no_asks_which_one_by_up_to_three_other_titles(self):
        seam = self.seam()
        t3 = self.over(seam)
        t3.about("k3", ASK, self.MISS, 0)
        which = t3.answer("No.", 1)
        self.assertEqual(said(which), [("ask_which", ["Fix the flaky ASR test", "Upgrade the toolchain",
                                                      "Write the release notes"])])
        self.assertNotIn("Add a clamp helper", [t.title for t in t3.decider.picked[-1][1]])
        self.assertEqual(seam.ops("read"), [])
        self.assertEqual(said(t3.answer("The toolchain one.", 2)),
                         [("thread_status", "Upgrade the toolchain", "working")])
        self.assertEqual(seam.ops("read"), [("read", "t7")])

    def test_a_no_that_names_another_thread_asks_that_one_back(self):
        t3 = self.over(self.seam())
        t3.about("k3", ASK, self.MISS, 0)
        self.assertEqual(said(t3.answer("No, the toolchain one.", 1)), [("confirm_thread", "Upgrade the toolchain")])

    def test_a_lifecycle_event_is_saved_while_the_decider_is_picking(self):
        seam, decider = self.seam(), BlockingPicks({self.MISS: "t5"})
        t3 = self.over(seam, decider=decider)
        t3.start("k1", "Add a clamp helper in the sandbox project", 0)
        t3.ack_news(t3.answer("yes", 1))
        running = next(iter(t3.follow.journal.tasks.values()))

        with ThreadPoolExecutor(max_workers=2) as workers:
            pick = workers.submit(t3.about, "k3", ASK, self.MISS, 2)
            try:
                self.assertTrue(decider.entered.wait(2))
                seam.push(F.done(160))
                workers.submit(t3.poll, 3).result(timeout=2)
                saved = T3Journal(t3.follow.journal.path)
                self.assertEqual(saved.tasks[running.task_id].status, Status.COMPLETED)
                self.assertEqual(said(saved.pending_lines[0]), [("done", "completed")])
                self.assertFalse(pick.done())
            finally:
                decider.release.set()
            self.assertEqual(said(pick.result(timeout=2)), [("confirm_thread", "Add a clamp helper")])

    def test_no_pick_asks_which_of_the_newest_and_never_guesses(self):
        for decider in (Silent(READINGS), None):
            with self.subTest(decider=type(decider).__name__):
                seam = self.seam()
                t3 = T3Tasks(L.Follow(T3Journal(Path(self.enterContext(tempfile.TemporaryDirectory())) / "j.json"),
                                      F.Connector(seam)), None, decider)
                asked = t3.about("k3", ASK, self.MISS, 0)
                self.assertEqual(said(asked), [("ask_which", [title for _, title in THREADS[:3]])])
                self.assertEqual(t3.question.candidates, ("t5", "t6", "t7"))
                self.assertEqual(seam.ops("read"), [])


class Tell(unittest.TestCase):
    def test_a_follow_up_is_asked_back_and_a_yes_sends_it(self):
        seam = F.FakeSeam(read=F.state(thread="t5", title="Add a clamp helper", as_of=200))
        seam.listing = listing(*THREADS)
        seam.answer("send", F.sent(thread="t5", run="r2", sequence=190))
        t3 = tasks_over(self, seam)
        asked = t3.about("c1", TELL, "Tell the clamp helper thread to also add a test.", 0)
        self.assertEqual(said(asked), [("confirm_tell", "Add a clamp helper", "also add a test")])
        self.assertEqual(seam.ops("send"), [])
        sent = t3.answer("Yes, send it.", 1)
        self.assertEqual((said(sent), sent.sequences, sent.status),
                         ([("sent_followup", "Add a clamp helper")], (190,), "running"))
        self.assertEqual(seam.ops("send")[0][2:], ("t5", "Also add a test"))
        self.assertEqual(seam.ops("watch"), [("watch", "t5", 200, "r2")])

    def test_a_no_drops_the_follow_up(self):
        seam = busy_seam()
        t3 = tasks_over(self, seam)
        t3.about("c1", TELL, "Tell the clamp helper thread to also add a test.", 0)
        self.assertEqual(said(t3.answer("No, don't.", 1)), [("cancelled", "Add a clamp helper", "tell")])
        self.assertEqual(seam.ops("send"), [])

    def test_a_busy_thread_holds_the_follow_up_until_its_run_is_done(self):
        seam = busy_seam()
        t3 = held_follow_up(self, seam)
        task = next(t for t in t3.follow.journal.tasks.values() if t.kind is Kind.TELL)
        refused = seam.ops("send")[0][1]
        self.assertEqual((task.status, len(seam.ops("send"))), (Status.HELD, 1))
        seam.push(F.run_event(151, thread="t5"), F.reply(152, thread="t5"))
        t3.poll(2)
        self.assertEqual((t3.take(), len(seam.ops("send"))), ([], 1))

        seam.answer("send", F.sent(thread="t5", run="r2", sequence=170))
        seam.push(F.done(160, thread="t5"))
        t3.poll(3)
        self.assertEqual([c[1] for c in seam.ops("send")], [refused, task.link.request_id])
        self.assertNotEqual(refused, task.link.request_id)
        self.assertEqual(seam.ops("watch")[-1], ("watch", "t5", 150, "r2"))
        self.assertEqual([(u.task_id, said(u)) for u in t3.take()], [("c1", [("sent_followup", "Add a clamp helper")])])
        seam.push(F.done(180, thread="t5", run="r2", text="Added the test."))
        t3.poll(4)
        self.assertEqual([said(u) for u in t3.take()], [[("done", "Add a clamp helper", "completed")]])

    def test_a_held_follow_up_survives_a_restart(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "journal.json"
        held_follow_up(self, busy_seam(), path)
        saved = next(iter(T3Journal(path).held())).link.request_id
        seam = F.FakeSeam().answer("send", F.sent(thread="t5", run="r2"))
        restarted = tasks_over(self, seam, path=path)
        restarted.resume(0)
        self.assertTrue(restarted.holding())
        seam.push(F.done(160, thread="t5"))
        restarted.poll(1)
        self.assertEqual(seam.ops("send")[0][1:3], (saved, "t5"))
        self.assertFalse(restarted.holding())

    def test_mason_can_take_back_a_held_follow_up(self):
        cases = (("never mind", (), "dropped_followup"),
                 ("Don't pass that on.", ("What's the weather in Lisbon?",), "dropped_followup"),
                 ("never mind", ("What's the weather in Lisbon?",), None))
        for words, before, line in cases:
            with self.subTest(words=words, before=before):
                seam = busy_seam()
                t3 = held_follow_up(self, seam)
                for other in before:
                    self.assertIsNone(t3.answer(other, 2))
                dropped = t3.answer(words, 3)
                self.assertEqual(said(dropped)[0][0] if dropped else None, line)
                self.assertEqual(t3.holding(), line is None)
                seam.push(F.done(160, thread="t5"))
                t3.poll(4)
                self.assertEqual(len(seam.ops("send")), 1 if line else 2)


class Stop(unittest.TestCase):
    def test_a_project_with_a_similar_title_does_not_make_the_thread_title_ambiguous(self):
        title = "Polish the Main Menu"
        line = "Should I stop Polish Main Menu?"
        for project in ("Polish a Main Menu", "Polish Main Menu"):
            with self.subTest(project=project):
                seam = F.FakeSeam(projects=(("p1", project, ()),))
                seam.listing = listing(("t5", title))
                t3 = worded(tasks_over(self, seam), FakeText())
                t3.speech.lane = Lane(Wordings(line))
                update = t3.about("k1", STOP, f"Stop the {title} thread.", 0)
                self.assertEqual(said(update), [("confirm_stop", title)])
                self.assertEqual(t3.say(update).text, line)

    def seam(self):
        seam = F.FakeSeam()
        seam.listing = listing(*THREADS)
        return seam.answer("interrupt", F.requested(run="r1", sequence=95), T.NothingRunning())

    def test_stop_says_stopping_then_that_nothing_is_running(self):
        seam = self.seam()
        t3 = tasks_over(self, seam)
        asked = t3.about("s1", STOP, "Stop the clamp helper thread.", 0)
        self.assertEqual((said(asked), seam.ops("interrupt")), ([("confirm_stop", "Add a clamp helper")], []))
        first = t3.answer("Yes, stop it.", 1)
        self.assertEqual((said(first), first.sequences, first.thread_id),
                         ([("stopping", "Add a clamp helper")], (95,), "t5"))
        t3.about("s2", STOP, "Stop that thread.", 2)
        second = t3.answer("yes", 3)
        self.assertEqual((said(second), second.sequences), ([("nothing_running", "Add a clamp helper")], ()))
        ids = [c[1] for c in seam.ops("interrupt")]
        self.assertEqual((len(ids), len(set(ids)), {c[2] for c in seam.ops("interrupt")}), (2, 2, {"t5"}))

    def test_stopping_a_thread_drops_the_follow_up_held_for_it(self):
        seam = busy_seam().answer("interrupt", F.requested(run="r1", sequence=95))
        t3 = held_follow_up(self, seam)
        t3.about("s1", STOP, "Stop the clamp helper thread.", 2)
        self.assertEqual(said(t3.answer("yes", 3)), [("stopping", "Add a clamp helper"),
                                                     ("dropped_followup", "Add a clamp helper")])
        seam.push(F.done(160, thread="t5", status=T.TerminalStatus.INTERRUPTED))
        t3.poll(4)
        self.assertEqual((len(seam.ops("send")), t3.holding(), t3.take()), (1, False, []))


class CrossTool(unittest.TestCase):
    def test_stop_it_right_after_a_start_means_the_thread_just_started(self):
        seam = F.FakeSeam()
        t3 = tasks_over(self, seam)
        t3.start("a1", "Add a clamp helper in the sandbox project", 0)
        t3.answer("yes", 1)
        seam.listing = listing(("t9", "Fix the flaky ASR test"), ("t1", "Add a clamp helper"))
        self.assertEqual(said(t3.about("s1", STOP, "Stop it.", 2)), [("confirm_stop", "Add a clamp helper")])
        self.assertEqual(t3.question.candidates, ("t1",))
        self.assertEqual(said(t3.about("c1", TELL, "Tell it to also add a test.", 3)),
                         [("confirm_tell", "Add a clamp helper", "also add a test")])

    def test_it_with_no_thread_of_this_voice_asks_which(self):
        seam = F.FakeSeam()
        seam.listing = listing(*THREADS)
        update = tasks_over(self, seam).about("s1", STOP, "Stop it.", 0)
        self.assertEqual(said(update), [("ask_which", [title for _, title in THREADS[:3]])])


class ExplicitYes(unittest.TestCase):
    UNCLEAR = ("What do you mean?", "do you mean the other one", "hmm", "yes?", "sure, how long will it take",
               "could you stop it", "I said yes earlier", "maybe")

    def test_nothing_is_sent_or_stopped_without_an_explicit_yes(self):
        for op, words in ((TELL, "Tell the clamp helper thread to also add a test."),
                          (STOP, "Stop the clamp helper thread.")):
            for reply in self.UNCLEAR:
                with self.subTest(op=op, reply=reply):
                    seam = busy_seam().answer("interrupt", F.requested())
                    t3 = tasks_over(self, seam)
                    t3.about("k1", op, words, 0)
                    statuses = [getattr(t3.answer(reply, n), "status", None) for n in (1, 2)]
                    self.assertIn(statuses, ([None, None], ["cancelled", None]), "a reply that is not a yes drops it")
                    self.assertIsNone(t3.answer("yes", 3))
                    self.assertEqual((seam.ops("send"), seam.ops("interrupt")), ([], []))

    def test_a_tell_title_answer_requires_a_yes_before_sending(self):
        seam = self.tied_threads().answer("send", F.sent(thread="t6", run="r2"))
        t3 = tasks_over(self, seam)
        t3.about("k1", TELL, "Tell the flaky test thread to rerun.", 0)
        self.assertEqual(said(t3.answer("The ASR one.", 1)), [("confirm_tell", "Fix the flaky ASR test", "rerun")])
        self.assertEqual(seam.ops("send"), [])
        self.assertEqual(said(t3.answer("Yes, send it.", 2)), [("sent_followup", "Fix the flaky ASR test")])
        self.assertEqual([call[2:] for call in seam.ops("send")], [("t6", "Rerun")])

    def test_a_stop_title_answer_requires_a_yes_before_interrupting(self):
        seam = self.tied_threads().answer("interrupt", F.requested())
        t3 = tasks_over(self, seam)
        t3.about("k1", STOP, "Stop the flaky test thread.", 0)
        self.assertEqual(said(t3.answer("The ASR one.", 1)), [("confirm_stop", "Fix the flaky ASR test")])
        self.assertEqual(seam.ops("interrupt"), [])
        self.assertEqual(said(t3.answer("Yes, stop it.", 2)), [("stopping", "Fix the flaky ASR test")])
        self.assertEqual([call[2] for call in seam.ops("interrupt")], ["t6"])

    def tied_threads(self):
        seam = F.FakeSeam()
        seam.listing = listing(("t5", "Fix the flaky UI test"), ("t6", "Fix the flaky ASR test"))
        return seam


class Authorization(unittest.TestCase):
    """A yes authorizes the one prompt the person heard, in this call, on the very next turn, before it expires."""

    def turn(self, t3, n, records=()):
        segmenter = SimpleNamespace(records=lambda: list(records),
                                    dispatch_log=[{"task_id": r["task_id"], "instruction": r["instruction"]}
                                                  for r in records])
        return T3TaskService(segmenter, f"conv_turn_{n:03d}", 0.0, None, holds_side_effects=False, t3=t3)

    def ask(self, t3, n, tool, words, deliver=True):
        record = {"task_id": "task_1", "instruction": words, "status": "dispatched", "depends_on": [],
                  "side_effect": True, "sources": ["orchestrator"], "history": [], "tool": {"tool": tool, "confidence": 0.9}}
        service = self.turn(t3, n, [record])
        service.sync(0)
        entry = service.snapshot("utt_1", words)["tasks"][0]
        if deliver:
            service.record_delivery(entry, "sent")
        service.close()
        return service

    def say_yes(self, t3, n, reply="Yes."):
        service = self.turn(t3, n)
        waiting = service.open_question()
        events = service.answer(waiting, reply, 1) if waiting is not None else []
        service.close()
        return events

    def stop_setup(self):
        seam = busy_seam().answer("interrupt", F.requested())
        t3 = tasks_over(self, seam, decider=ReplayReading())
        t3.begin_call()
        return seam, t3

    def test_a_heard_prompt_is_answered_by_the_next_turn(self):
        seam, t3 = self.stop_setup()
        self.ask(t3, 1, STOP, "Stop the clamp helper thread.")
        self.assertEqual(len(self.say_yes(t3, 2, "Yes, stop it.")), 1)
        self.assertEqual(len(seam.ops("interrupt")), 1)

    def test_a_prompt_from_a_call_that_ended_cannot_be_answered_on_the_next_one(self):
        seam, t3 = self.stop_setup()
        self.ask(t3, 1, STOP, "Stop the clamp helper thread.")
        t3.end_call()
        t3.begin_call()
        self.assertEqual(self.say_yes(t3, 2, "Yeah, stop it."), [])
        self.assertEqual(seam.ops("interrupt"), [])

    def test_hanging_up_drops_the_question_even_if_nobody_reconnects(self):
        seam, t3 = self.stop_setup()
        self.ask(t3, 1, STOP, "Stop the clamp helper thread.")
        t3.end_call()
        self.assertIsNone(t3.question)

    def test_an_unrelated_turn_between_drops_the_question(self):
        seam, t3 = self.stop_setup()
        self.ask(t3, 1, STOP, "Stop the clamp helper thread.")
        self.assertEqual(self.say_yes(t3, 2, "What's the weather like?"), [])
        self.assertEqual(self.say_yes(t3, 3, "Yes, stop it."), [])
        self.assertEqual(seam.ops("interrupt"), [])

    def test_a_turn_that_ended_without_answering_expires_it(self):
        seam, t3 = self.stop_setup()
        self.ask(t3, 1, STOP, "Stop the clamp helper thread.")
        self.turn(t3, 2).close()
        self.assertEqual(self.say_yes(t3, 3, "Yes, stop it."), [])
        self.assertEqual(seam.ops("interrupt"), [])

    def wordless(self, t3, n):
        service = self.turn(t3, n)
        service.heard_nothing()
        service.close()

    def test_a_wordless_turn_leaves_a_confirmation_answerable(self):
        seam, t3 = self.stop_setup()
        self.ask(t3, 1, STOP, "Stop the clamp helper thread.")
        self.wordless(t3, 2)
        self.assertEqual(len(self.say_yes(t3, 3, "Yes, stop it.")), 1)
        self.assertEqual(len(seam.ops("interrupt")), 1)

    def test_a_wordless_turn_leaves_a_pick_question_answerable(self):
        seam = F.FakeSeam().answer("interrupt", F.requested())
        seam.listing = listing(("t5", "Fix the flaky UI test"), ("t6", "Fix the flaky ASR test"))
        t3 = tasks_over(self, seam)
        t3.begin_call()
        self.ask(t3, 1, STOP, "Stop the flaky test thread.")
        self.assertEqual(t3.question.kind, "thread")
        self.wordless(t3, 2)
        self.assertEqual(len(self.say_yes(t3, 3, "The ASR one.")), 1)
        self.assertEqual((t3.question.kind, t3.question.candidates), ("thread_confirm", ("t6",)))
        self.turn(t3, 4).close()
        self.assertTrue(t3.question.expired, "a turn with words that does not answer still expires it")

    def test_a_wordless_turn_leaves_a_launch_confirmation_answerable(self):
        seam = F.FakeSeam()
        t3 = tasks_over(self, seam)
        t3.begin_call()
        self.ask(t3, 1, START, "Start a thread to add a clamp helper.")
        self.assertEqual(t3.question.kind, "confirm")
        self.wordless(t3, 2)
        self.say_yes(t3, 3, "Yes, start it.")
        self.assertEqual(len(seam.ops("launch")), 1)

    def test_a_question_expires_after_its_time(self):
        seam, t3 = self.stop_setup()
        self.ask(t3, 1, STOP, "Stop the clamp helper thread.")
        t3.question.heard_at -= 2 * CONFIRM_TTL_S
        self.assertEqual(self.say_yes(t3, 2, "Yes, stop it."), [])
        self.assertEqual(seam.ops("interrupt"), [])

    def test_a_question_replaced_while_the_decider_reads_the_reply_is_not_answered_by_it(self):
        from voice.t3.verify import Reading as Read

        class HangsUpMidRead(F.Agree):
            def reads(self, said, reply, options=()):
                def elsewhere():
                    free.append(t3.lock.acquire(blocking=False))
                    if free[-1]:
                        t3.lock.release()
                    t3.end_call()
                    t3.begin_call()
                    test.ask(t3, 9, STOP, "Stop the flaky ASR test thread.")

                other = threading.Thread(target=elsewhere)
                other.start()
                other.join()
                return Read("yes", {"yes": 0.99})

        free, test = [], self
        seam = busy_seam().answer("interrupt", F.requested())
        t3 = tasks_over(self, seam, decider=HangsUpMidRead())
        t3.begin_call()
        self.ask(t3, 1, STOP, "Stop the clamp helper thread.")
        self.assertEqual(self.say_yes(t3, 2, "Please do?"), [], "the yes was read for a prompt that has gone")
        self.assertEqual(free, [True], "the T3 lock is free while the decider is asked")
        self.assertEqual(seam.ops("interrupt"), [])

    def test_a_prompt_that_was_never_heard_is_asked_again_and_not_acted_on(self):
        seam, t3 = self.stop_setup()
        self.ask(t3, 1, STOP, "Stop the clamp helper thread.", deliver=False)
        events = self.say_yes(t3, 2, "Yes, stop it.")
        self.assertEqual(seam.ops("interrupt"), [])
        self.assertEqual([e["event"] for e in events], ["completed"], "the question comes back to be asked again")

    def test_a_prompt_that_was_never_heard_goes_back_to_be_said_when_the_call_is_quiet(self):
        seam, t3 = self.stop_setup()
        self.ask(t3, 1, STOP, "Stop the clamp helper thread.", deliver=False)
        self.assertTrue(t3.has_news(idle=True))
        update, = t3.reserve_news(idle=True)
        self.assertEqual(update.task_id, t3.question.key)
        t3.spoke(update)
        self.assertEqual(len(self.say_yes(t3, 2, "Yes, stop it.")), 1, "once said, a yes answers it")
        self.assertEqual(len(seam.ops("interrupt")), 1)

    def test_an_unheard_prompt_the_next_turn_dropped_is_never_said_later(self):
        seam, t3 = self.stop_setup()
        self.ask(t3, 1, STOP, "Stop the clamp helper thread.", deliver=False)
        self.say_yes(t3, 2, "What's the weather like?")
        self.assertFalse(t3.has_news(idle=True))
        self.assertEqual(t3.reserve_news(idle=True), [])
        self.assertEqual(t3.follow.journal.pending_lines, [], "and it leaves the journal")

    def test_an_unheard_prompt_asked_again_and_heard_in_a_turn_is_not_said_again(self):
        seam, t3 = self.stop_setup()
        self.ask(t3, 1, STOP, "Stop the clamp helper thread.", deliver=False)
        service = self.turn(t3, 2)
        service.answer(service.open_question(), "Yes, stop it.", 1)
        entry, = service.snapshot("utt_1", "Yes, stop it.")["tasks"]
        service.record_delivery(entry, "sent")
        service.close()
        self.assertFalse(t3.has_news(idle=True))

    def test_a_thanks_is_no_consent_and_the_confirmation_is_asked_once_more(self):
        for op, words, done in ((STOP, "Stop the clamp helper thread.", "interrupt"),
                                (TELL, "Tell the clamp helper thread to also add a test.", "send"),
                                (START, "Start a thread to add a clamp helper.", "launch")):
            with self.subTest(op):
                seam = busy_seam().answer("interrupt", F.requested()).answer("send", F.requested())
                t3 = tasks_over(self, seam)
                t3.begin_call()
                self.ask(t3, 1, op, words)
                turn = self.turn(t3, 2)
                turn.answer(turn.open_question(), "Okay, thanks.", 1)
                lines = [e for e in turn.snapshot("utt_1", "Okay, thanks.")["tasks"] if e.get("acts")]
                self.assertEqual(len(lines), 1)
                self.assertTrue(lines[0]["acts"][0]["kind"].startswith("confirm_"), "the same question, once more")
                self.assertEqual(seam.ops(done), [], "a thanks authorises nothing")
                turn.record_delivery(lines[0], "sent")
                turn.close()
                self.say_yes(t3, 3, "Yes.")
                self.assertEqual(len(seam.ops(done)), 1, "then a yes acts, once")

    def test_a_rising_okay_read_as_unsure_is_asked_once_more_not_dropped(self):
        from voice.t3.verify import Reading as Read

        class Unsure(F.Reader):
            def reads(self, said_, reply, options=()):
                if reply != "Okay?":
                    return super().reads(said_, reply, options)
                shares = {"yes": 0.23, "question": 0.6, "unrelated": 0.13, "no": 0.02, "other": 0.02}
                return Read("question", shares, agrees=0.56, asks=0.4, adds=0.02, closes=0.1, complete=True, kept=True)

        seam = busy_seam().answer("interrupt", F.requested())
        t3 = tasks_over(self, seam, decider=Unsure(READINGS))
        t3.begin_call()
        self.ask(t3, 1, STOP, "Stop the clamp helper thread.")
        turn = self.turn(t3, 2)
        turn.answer(turn.open_question(), "Okay?", 1)
        lines = [e for e in turn.snapshot("utt_1", "Okay?")["tasks"] if e.get("acts")]
        self.assertEqual([[a["kind"] for a in e["acts"]] for e in lines], [["confirm_stop"]])
        self.assertEqual(seam.ops("interrupt"), [], "it may be a yes, so nothing runs until one is heard")
        turn.record_delivery(lines[0], "sent")
        turn.close()
        self.say_yes(t3, 3, "Yes.")
        self.assertEqual(len(seam.ops("interrupt")), 1)

    def test_a_second_thanks_drops_the_confirmation(self):
        seam = busy_seam().answer("interrupt", F.requested())
        t3 = tasks_over(self, seam)
        t3.begin_call()
        self.ask(t3, 1, STOP, "Stop the clamp helper thread.")
        for n in (2, 3):
            turn = self.turn(t3, n)
            turn.answer(turn.open_question(), "Okay, thanks.", n)
            for entry in turn.snapshot("utt_1", "Okay, thanks.")["tasks"]:
                if entry.get("acts"):
                    turn.record_delivery(entry, "sent")
            turn.close()
        self.assertIsNone(t3.live_question())
        self.say_yes(t3, 4, "Yes.")
        self.assertEqual(seam.ops("interrupt"), [])

    def held_turn(self, *requests, t3=None, seam=None):
        """Turn 1 asks to stop the clamp helper thread and to tell other threads things: the stop is asked, and each
        message is held behind it. Returns the seam and T3 after the stop question was heard."""
        if t3 is None:
            seam = busy_seam().answer("interrupt", F.requested())
            t3 = tasks_over(self, seam)
            t3.begin_call()
        records = [{"task_id": f"task_{i}", "instruction": words, "status": "dispatched", "depends_on": [],
                    "side_effect": True, "sources": ["orchestrator"], "history": [],
                    "tool": {"tool": tool, "confidence": 0.9}}
                   for i, (words, tool) in enumerate((("Stop the clamp helper thread.", STOP), *requests), 1)]
        service = self.turn(t3, 1, records)
        service.sync(0)
        for entry in service.snapshot("utt_1", "...")["tasks"]:
            if entry.get("acts"):
                service.record_delivery(entry, "sent")
        service.close()
        return seam, t3

    def not_asked(self, t3):
        return [u for u in t3.follow.outbox if any(a.kind is S.NOT_ASKED for a in u.acts)]

    MESSAGE = ("Tell the toolchain thread to add a test.", TELL)

    def test_a_held_request_is_asked_after_a_no_as_after_a_yes(self):
        seam, t3 = self.held_turn(self.MESSAGE)
        turn = self.turn(t3, 2)
        turn.answer(turn.open_question(), "No.", 1)
        kinds = [[a["kind"] for a in e["acts"]] for e in turn.snapshot("utt_1", "No.")["tasks"] if e.get("acts")]
        self.assertEqual(kinds, [["cancelled"], ["confirm_tell"]])
        self.assertEqual((seam.ops("interrupt"), self.not_asked(t3)), ([], []))

    def test_a_held_request_goes_with_a_question_the_reply_does_not_answer_and_is_said_once(self):
        seam, t3 = self.held_turn(self.MESSAGE)
        turn = self.turn(t3, 2)
        self.assertEqual(turn.answer(turn.open_question(), "What's two plus two?", 1), [])
        turn.close()
        self.assertEqual(t3.queued, [])
        self.assertEqual(len(self.not_asked(t3)), 1, "the caller is told once that the other request was not got to")
        # A later question, answered, never brings it back.
        self.held_turn(t3=t3, seam=seam)
        self.say_yes(t3, 4, "Yes, stop it.")
        self.assertEqual((len(seam.ops("interrupt")), seam.ops("send")), (1, []))

    def test_a_held_request_goes_with_a_question_that_expires_or_a_call_that_ends(self):
        seam, t3 = self.held_turn(self.MESSAGE)
        t3.question.heard_at -= 2 * CONFIRM_TTL_S
        self.assertIsNone(t3.live_question())
        self.assertEqual((t3.queued, len(self.not_asked(t3))), ([], 1))
        seam, t3 = self.held_turn(self.MESSAGE)
        t3.end_call()
        self.assertEqual((t3.queued, self.not_asked(t3)), ([], []), "nothing is said to a call that has gone")
        seam, t3 = self.held_turn(self.MESSAGE)
        t3.begin_call()
        self.assertEqual(t3.queued, [], "a new call holds nothing from the last")

    def test_held_requests_are_bounded_and_the_same_one_is_held_once(self):
        seam, t3 = self.held_turn(self.MESSAGE, self.MESSAGE, ("Tell the clamp helper thread to log it.", TELL),
                                  ("Stop the flaky ASR test thread.", STOP))
        self.assertEqual([q[2] for q in t3.queued], ["Tell the toolchain thread to add a test.",
                                                     "Tell the clamp helper thread to log it."])
        self.assertEqual(len(self.not_asked(t3)), 1, "the one past the bound was not held, and the caller is told")

    def test_a_held_fragment_the_segmenter_rejoins_leaves_only_the_whole_request_held(self):
        seam = busy_seam().answer("interrupt", F.requested())
        t3 = tasks_over(self, seam)
        t3.begin_call()
        records = [{"task_id": tid, "instruction": words, "status": "dispatched", "depends_on": [], "side_effect": True,
                    "sources": ["orchestrator"], "history": [], "tool": {"tool": tool, "confidence": 0.9}}
                   for tid, words, tool in (("task_1", "Stop the clamp helper thread", STOP),
                                            ("task_2", "and tell the toolchain thread", TELL))]
        log = [{"task_id": r["task_id"], "instruction": r["instruction"]} for r in records]
        service = T3TaskService(SimpleNamespace(records=lambda: records, dispatch_log=log), "conv_turn_001", 0.0, None,
                                holds_side_effects=False, t3=t3)
        service.sync(0)
        self.assertEqual([q[0] for q in t3.queued], ["conv_turn_001:task_2"])
        records[1] = {**records[1], "status": "superseded"}
        records.append({**records[1], "task_id": "task_3", "status": "dispatched",
                        "instruction": "and tell the toolchain thread to add a test."})
        log.append({"task_id": "task_3", "instruction": records[2]["instruction"]})
        service.sync(1)
        self.assertEqual([(q[0], q[2]) for q in t3.queued],
                         [("conv_turn_001:task_3", "and tell the toolchain thread to add a test.")])
        self.assertEqual(self.not_asked(t3), [], "a fragment is replaced, not lost: nothing to tell the caller")

    def test_two_actions_in_one_turn_are_asked_one_at_a_time_and_each_yes_acts_once(self):
        seam = busy_seam().answer("interrupt", F.requested())
        t3 = tasks_over(self, seam)
        t3.begin_call()
        records = [{"task_id": "task_1", "instruction": "Stop the clamp helper thread.", "status": "dispatched",
                    "depends_on": [], "side_effect": True, "sources": ["orchestrator"], "history": [],
                    "tool": {"tool": STOP, "confidence": 0.9}},
                   {"task_id": "task_2", "instruction": "Tell the toolchain thread to add a test.",
                    "status": "dispatched", "depends_on": [], "side_effect": True, "sources": ["orchestrator"],
                    "history": [], "tool": {"tool": TELL, "confidence": 0.9}}]
        service = self.turn(t3, 1, records)
        service.sync(0)
        first, second = service.snapshot("utt_1", "...")["tasks"]
        self.assertEqual([a["kind"] for a in first["acts"]], ["confirm_stop"])
        self.assertNotIn("acts", second, "the message waits: a second question would take the first one's place")
        service.record_delivery(first, "sent")
        service.close()
        turn = self.turn(t3, 2)
        turn.answer(turn.open_question(), "Yes, stop it.", 1)
        lines = [e for e in turn.snapshot("utt_1", "Yes, stop it.")["tasks"] if e.get("acts")]
        self.assertEqual([[a["kind"] for a in e["acts"]] for e in lines], [["stopping"], ["confirm_tell"]])
        for entry in lines:
            turn.record_delivery(entry, "sent")
        turn.close()
        self.assertEqual(len(seam.ops("interrupt")), 1)
        self.say_yes(t3, 3, "Yes, send it.")
        self.assertEqual((len(seam.ops("interrupt")), len(seam.ops("send"))), (1, 1), "each yes acted once")


    def two_launches(self, accounts=None):
        """Turn 1 asks to start two threads in one breath: the first is asked and the second held behind it."""
        seam = F.FakeSeam()
        t3 = tasks_over(self, seam)
        t3.begin_call()
        if accounts is not None:
            t3.speech.account = lambda launch: accounts.get(launch.instruction)
        records = [{"task_id": f"task_{i}", "instruction": words, "status": "dispatched", "depends_on": [],
                    "side_effect": True, "sources": ["orchestrator"], "history": [], "tool": {"tool": START,
                                                                                               "confidence": 0.9}}
                   for i, words in enumerate(("Start a thread to fix the flaky test.",
                                              "Start a thread to speed up the loader."), 1)]
        service = self.turn(t3, 1, records)
        service.sync(0)
        first, second = service.snapshot("utt_1", "...")["tasks"]
        service.record_delivery(first, "sent")
        service.close()
        return seam, t3, first, second

    def test_a_second_launch_of_one_breath_is_asked_as_another_and_the_first_is_not(self):
        seam, t3, first, second = self.two_launches()
        self.assertEqual(first["acts"], [{"kind": "confirm_launch", "slots": {"project": "Voice sandbox"}}])
        self.assertNotIn("acts", second, "the second launch waits behind the first question")
        turn = self.turn(t3, 2)
        turn.answer(turn.open_question(), "Yes.", 1)
        lines = [e for e in turn.snapshot("utt_1", "Yes.")["tasks"] if e.get("acts")]
        self.assertEqual([[a["kind"] for a in e["acts"]] for e in lines], [["launched"], ["confirm_launch"]])
        self.assertEqual(lines[1]["acts"][0]["slots"], {"project": "Voice sandbox", "another": True})
        self.assertEqual(t3.pending_act(t3.question).slots.get("another"), True,
                         "asked again after a thanks, it is still the other request")

    def test_the_second_question_carries_what_it_is_about_when_the_gate_passes_an_account_of_it(self):
        _, t3, _, _ = self.two_launches({"Start a thread to speed up the loader.": "speeding up the loader"})
        turn = self.turn(t3, 2)
        turn.answer(turn.open_question(), "Yes.", 1)
        update = t3.unasked
        self.assertEqual(update.acts[0].slots, {"project": "Voice sandbox", "another": True})
        t3.lane = Lane(FakeText())
        t3.speech = Speech(t3.lane, t3._read_quiet, F.Agree(), gate=FakeGate())
        t3.speech.account = lambda launch: "speeding up the loader"
        t3.say(update)
        self.assertEqual(update.acts[0].slots["about"], "speeding up the loader")
        self.assertEqual(update.acts[0].slots["another"], True)

    def test_a_second_question_with_no_account_says_only_that_it_is_another(self):
        _, t3, _, _ = self.two_launches({})
        turn = self.turn(t3, 2)
        turn.answer(turn.open_question(), "Yes.", 1)
        update = t3.unasked
        t3.lane = Lane(FakeText())
        t3.speech = Speech(t3.lane, t3._read_quiet, F.Agree(), gate=FakeGate())
        t3.speech.account = lambda launch: None
        t3.say(update)
        self.assertEqual(update.acts[0].slots, {"project": "Voice sandbox", "another": True})

    def test_a_held_message_and_a_held_stop_are_asked_as_another_too(self):
        seam, t3 = self.held_turn(self.MESSAGE)
        turn = self.turn(t3, 2)
        turn.answer(turn.open_question(), "No.", 1)
        lines = [e for e in turn.snapshot("utt_1", "No.")["tasks"] if e.get("acts")]
        self.assertEqual([[a["kind"] for a in e["acts"]] for e in lines], [["cancelled"], ["confirm_tell"]])
        self.assertTrue(lines[1]["acts"][0]["slots"].get("another"))


class Rejoined(unittest.TestCase):
    """A thread task sent while the caller paused, for words the next words turn out to finish, through the real
    segmenter and task service: the fragment's task is superseded and the whole request is read on its own."""

    FIRST = "check the importer thread and"
    WHOLE = "Check the importer thread and tell me whether it needs approval."

    def turn(self, t3, texts, tool, deliver_first=False):
        decider = FakeDecider(joins=lambda words: "approval" in words or "hour" in words, tools=lambda words: tool)
        segmenter = HybridSegmenter(decider, "rejoin", tools=T3Registry(tool_registry.build(None, None, None)).choices())
        segmenter.conversation_mode = True
        segmenter.orch.gate, segmenter.orch.side_effects_wait_for_final = PLAN_A, True
        service = T3TaskService(segmenter, "conv_turn_001", 0.0, None, holds_side_effects=False, t3=t3)
        early = None
        for i, text in enumerate(texts, 1):
            segmenter.update(TranscriptUpdate(i, text, i == len(texts)))
            service.sync(i)
            if early is None and service.spoken:
                early = dict(service.spoken)
                if deliver_first:
                    entry, = [e for e in service.snapshot("utt_1", text)["tasks"] if e.get("acts")]
                    service.record_delivery(entry, "sent")
        lines = [e for e in service.snapshot("utt_1", texts[-1])["tasks"] if e.get("acts")]
        return segmenter, service, early, lines

    def t3(self, spoken=True):
        seam = F.FakeSeam(read=F.state(thread="t5", title="Speed up the importer", as_of=140))
        seam.listing = listing(("t5", "Speed up the importer"), ("t6", "Fix the flaky ASR test"))
        t3 = tasks_over(self, seam)
        t3.decider.picking.update({"check the importer thread": "t5", self.WHOLE: "t5"})
        if spoken:
            t3.recent = t3.spoken_id = "t5"
        return seam, t3

    def texts(self, whole):
        first = whole.split(" and ")[0].lower() + " and"
        return [first, first, whole.rstrip(".").lower() + ",", whole]

    def test_a_lookup_sent_for_a_fragment_is_superseded_and_the_whole_request_is_answered(self):
        _, t3 = self.t3()
        segmenter, _, early, lines = self.turn(t3, self.texts(self.WHOLE), ASK)
        self.assertIsNotNone(early, "the fragment's task was sent while the caller paused")
        sent = {d["task_id"]: d for d in segmenter.dispatch_log}
        fragment, = [t for t in segmenter.records() if t["status"] == "superseded"]
        self.assertFalse(sent[fragment["task_id"]]["is_final"])
        self.assertEqual([[(a["slots"].get("thread"), a["slots"].get("asked")) for a in e["acts"]] for e in lines],
                         [[("Speed up the importer", self.WHOLE)]], "one line, for the whole request")

    def test_a_question_asked_for_a_fragment_is_closed_and_only_the_whole_request_is_asked(self):
        _, t3 = self.t3(spoken=False)
        _, _, early, lines = self.turn(t3, self.texts(self.WHOLE), ASK)
        fragment_key = f"conv_turn_001:{next(iter(early))}"
        self.assertEqual([a.kind for u in early.values() for a in u.acts], [S.CONFIRM_THREAD],
                         "the fragment asked \"do you mean ...?\" while the caller paused")
        self.assertEqual([[a["kind"] for a in e["acts"]] for e in lines], [["confirm_thread"]])
        self.assertNotEqual(t3.question.key, fragment_key, "the open question is the whole request's own")
        self.assertEqual(t3.question.instruction, self.WHOLE)

    def test_a_launch_asked_for_a_fragment_is_withdrawn_and_one_launch_carries_the_whole_request(self):
        seam = F.FakeSeam()
        seam.listing = listing()
        t3 = tasks_over(self, seam)
        whole = "Start a thread for the importer logging and keep it under an hour."
        _, service, early, lines = self.turn(t3, self.texts(whole), START)
        self.assertEqual([a.kind for u in early.values() for a in u.acts], [S.CONFIRM_LAUNCH])
        self.assertEqual([[a["kind"] for a in e["acts"]] for e in lines], [["confirm_launch"]], "asked once")
        for entry in lines:
            service.record_delivery(entry, "sent")
        service.close()
        t3.answer("yes", 5)
        launch, = seam.ops("launch")
        self.assertEqual(launch[2:], ("p1", LS.framed(whole)), "the launch is the whole request, started once")

    def test_a_fragment_line_already_said_stays_said_and_the_whole_request_is_still_answered(self):
        """Within one turn a line is said only after the final transcript (`run_clip`), so this cannot happen in a
        call; if it did, the caller would have heard the fragment's answer and then hears the whole request's."""
        _, t3 = self.t3()
        _, service, early, lines = self.turn(t3, self.texts(self.WHOLE), ASK, deliver_first=True)
        fragment = next(iter(early))
        self.assertIn(fragment, service.delivered, "the fragment's answer was heard")
        self.assertEqual([[a["slots"].get("asked") for a in e["acts"]] for e in lines], [[self.WHOLE]],
                         "it is not said again, and the whole request gets its own answer")


class Service(unittest.IsolatedAsyncioTestCase):
    def service(self, t3, records):
        segmenter = SimpleNamespace(records=lambda: records,
                                    dispatch_log=[{"task_id": r["task_id"], "instruction": r["instruction"]}
                                                  for r in records])
        return T3TaskService(segmenter, "conv_turn_001", 0.0, None, holds_side_effects=False, t3=t3)

    def record(self, task_id, instruction, tool=None, confidence=0.9):
        return {"task_id": task_id, "instruction": instruction, "status": "dispatched", "depends_on": [],
                "side_effect": tool in (START, TELL, STOP), "sources": ["orchestrator"], "history": [],
                "tool": {"tool": tool, "confidence": confidence} if tool else None}

    async def test_an_approval_sent_to_the_app_whose_line_was_not_heard_is_never_recapped_as_approved(self):
        for pending, why in ((F.need("q1", "Which repository?", source=T.NeedSource.MCP_ELICITATION),
                              "a tool's input request goes to the app"),):
            with self.subTest(why):
                seam = F.FakeSeam(read=F.state(thread="t5", title="Add a clamp helper", as_of=140,
                                               activity=T.ThreadActivity.WAITING_ON_YOU, pending=pending))
                seam.listing = waiting_listing(("t5", "Add a clamp helper"))
                t3 = worded(tasks_over(self, seam), FakeText(), None)
                service = self.service(t3, [self.record("task_1", "Approve it.", APPROVE)])
                service.sync(0)
                entry, = service.snapshot("utt_1", "...")["tasks"]
                self.assertEqual(entry["acts"][0]["kind"], "needs_the_app", "the line that could not be said")
                fallback = service.unanswered(has_audio=False)
                self.assertEqual(fallback[0]["acts"], [{"kind": "unanswered", "slots": {}}],
                                 "the fallback reports no outcome, so it cannot say the request was approved")
                self.assertEqual(seam.ops("respond"), [])

    def asks_in_one_turn(self, *asks):
        seam = F.FakeSeam(read=F.state(thread="t5", title="Add a clamp helper", as_of=140))
        seam.listing = listing(("t5", "Add a clamp helper"), ("t6", "Fix the flaky ASR test"))
        t3 = worded(tasks_over(self, seam), FakeText())
        t3.decider.picking.update({words: thread for words, thread in asks})
        t3.recent = t3.spoken_id = "t5"
        service = self.service(t3, [self.record(f"task_{i}", words, ASK) for i, (words, _) in enumerate(asks, 1)])
        service.sync(0)
        return [[(a["slots"].get("thread"), a["slots"].get("asked")) for a in entry.get("acts", [])]
                for entry in service.snapshot("utt_1", "...")["tasks"]]

    async def test_two_different_questions_about_one_thread_are_answered_each(self):
        first, second = "How is the clamp helper thread going?", "And is the clamp helper thread waiting on me?"
        said = self.asks_in_one_turn((first, "t5"), (second, "t5"))
        self.assertEqual(said, [[("Add a clamp helper", first)], [("Add a clamp helper", second)]])
        self.assertEqual(self.asks_in_one_turn((first, "t5"), (first, "t5")), [[("Add a clamp helper", first)], []],
                         "the same words twice are one question, with no decider needed")

    async def test_checked_fallback_reports_a_real_launch_and_preserves_its_retry(self):
        seam = F.FakeSeam()
        line = "I started the thread."
        t3 = worded(tasks_over(self, seam), FakeText(line))
        first = self.service(t3, [self.record("task_1", "Start a thread to add a clamp helper.", START)])
        first.sync(0)
        first.record_delivery(first.snapshot("utt_1", "...")["tasks"][0], "sent")
        second = self.service(t3, [])
        second.answer(second.open_question(), "yes", 1)
        fallback = second.unanswered(has_audio=True)
        entry, words = fallback[:2]
        self.assertEqual(entry["acts"][0]["slots"], {"outcomes": ["started"]})
        self.assertEqual(len(seam.ops("launch")), 1)
        voice = await Scripted.open("ws://unused", "voice", lambda: 0)
        voice.script = [line]

        async def send(checked, pcm):
            self.assertEqual(checked.text, line)
            return pcm, 0

        reply, _ = await say_acts(voice, 24_000, 0, entry, words, [], lambda *args, **kwargs: None,
                                  send_audio=send, record_delivery=fallback[2])
        self.assertEqual(reply["delivery"], "sent")
        second.close()
        retries = t3.reserve_news(idle=True)
        launched = [a for update in retries for a in update.acts if a.kind is S.LAUNCHED]
        self.assertEqual([a.slots.get("recap") for a in launched], [True])
        self.assertEqual(len(seam.ops("launch")), 1)

    def test_t3_records_go_to_t3_and_others_to_the_mock(self):
        seam = F.FakeSeam()
        seam.listing = listing(*THREADS)
        t3 = tasks_over(self, seam)
        records = [self.record("task_1", "Add a clamp helper in the sandbox project", START),
                   self.record("task_2", "What's the weather in Lisbon?"),
                   self.record("task_3", "Stop the toolchain thread.", STOP)]
        service = self.service(t3, records)
        service.sync(0)
        snapshot = service.snapshot("utt_1", "...")
        by_id = {t["task_id"]: t for t in snapshot["tasks"]}
        self.assertEqual(by_id["task_1"]["acts"], [act(S.CONFIRM_LAUNCH, project="Voice sandbox").to_json()])
        self.assertEqual(by_id["task_1"]["evidence"], {"thread_id": None, "project_id": "p1", "sequences": [1]})
        self.assertEqual(by_id["task_2"]["status"], "running")
        self.assertNotIn("acts", by_id["task_2"])
        self.assertNotIn("acts", by_id["task_3"], "the stop waits for the launch question's answer")
        self.assertEqual(t3.queued, [("conv_turn_001:task_3", STOP, "Stop the toolchain thread.", "conv_turn_001:task_1")])
        self.assertIs(service.open_question(), T3_WAITING)
        self.assertEqual(service.executions["task_1"].state.value, "completed")
        self.assertEqual((seam.ops("launch"), seam.ops("interrupt")), ([], []))
        unsure = self.service(t3, [self.record("task_5", "Tell me, uh, the fix our toolchain thread been going?", TELL,
                                               confidence=0.2)])
        t3.end_call()
        unsure.sync(0)
        entry, = unsure.snapshot("utt_1", "...")["tasks"]
        self.assertIn(entry["acts"][0]["kind"], {"thread_status", "confirm_thread", "ask_which", "no_thread"},
                      "a pick under the registry's bar reaches T3 as a lookup, never as a message to send")

    def test_an_unsure_action_is_confirmed_when_it_reads_as_acting_and_is_a_lookup_otherwise(self):
        """Sent as a lookup, "tell it to ..." was answered with the thread's status; offered as a message, a stray
        "Yes, that one." could be sent by an "Okay, thanks." read as the yes (record_whole_requests.py)."""
        for confidence, side_effect, kinds in ((0.6, True, {"confirm_tell"}), (0.6, False, {"thread_status", "confirm_thread"}),
                                               (0.8, False, {"confirm_tell"}), (0.2, True, {"thread_status", "confirm_thread"})):
            with self.subTest(confidence=confidence, side_effect=side_effect):
                seam = F.FakeSeam(read=F.state(thread="t5", title="Upgrade the toolchain", as_of=140))
                seam.listing = listing(*THREADS)
                t3 = tasks_over(self, seam, decider=F.Reader(READINGS, {"Tell the toolchain thread to retry.": "t5"}))
                record = {**self.record("task_1", "Tell the toolchain thread to retry.", TELL, confidence),
                          "side_effect": side_effect}
                service = self.service(t3, [record])
                service.sync(0)
                entry, = service.snapshot("utt_1", "...")["tasks"]
                self.assertIn(entry["acts"][0]["kind"], kinds)
                self.assertEqual(seam.ops("send"), [], "nothing is sent before a yes")

    def answer_turn(self, t3, n, reply):
        """A turn whose words answer the open question: the lines it says, each delivered."""
        service = T3TaskService(SimpleNamespace(records=lambda: [], dispatch_log=[]), f"conv_turn_{n:03d}", 0.0, None,
                                holds_side_effects=False, t3=t3)
        service.answer(service.open_question(), reply, n)
        entries = [e for e in service.snapshot("utt_1", reply)["tasks"] if e.get("acts")]
        for entry in entries:
            service.record_delivery(entry, "sent")
        service.close()
        return [[a["kind"] for a in e["acts"]] for e in entries]

    def test_a_launch_takes_the_instructions_for_it_and_a_second_launch_is_asked_after_the_first_is_answered(self):
        seam = F.FakeSeam()
        seam.listing = listing()
        t3 = tasks_over(self, seam)
        service = self.service(t3, [self.record("task_1", "Start a thread for the importer logging.", START),
                                    self.record("task_2", "And keep it organized.", TELL),
                                    self.record("task_3", "And tidy.", TELL, confidence=0.49),
                                    self.record("task_4", "And start another one for the retry counts.", START)])
        service.sync(0)
        tasks = {t["task_id"]: t for t in service.snapshot("utt_1", "...")["tasks"]}
        self.assertEqual([a["kind"] for a in tasks["task_1"]["acts"]], ["confirm_launch"])
        self.assertEqual([t for t, entry in tasks.items() if "acts" in entry], ["task_1"], "one question in the turn")
        service.record_delivery(tasks["task_1"], "sent")
        service.close()
        self.assertEqual(self.answer_turn(t3, 2, "yes"), [["launched"], ["confirm_launch"]],
                         "the first starts, then the second is asked")
        self.assertEqual(self.answer_turn(t3, 3, "yes"), [["launched"]])
        first, second = seam.ops("launch")
        self.assertEqual(first[2:], ("p1", LS.framed("Start a thread for the importer logging. And keep it organized. "
                                                     "And tidy.")), "an instruction for the new thread is part of it")
        self.assertEqual(second[2:], ("p1", LS.framed("And start another one for the retry counts.")),
                         "each launch carries its own words, not the other's")

    def test_a_message_beside_a_launch_is_asked_after_the_launch_is_answered(self):
        for rows, then in (((("t5", "Upgrade the toolchain"), ("t6", "Fix the flaky ASR test")), "confirm_tell"),
                           ((("t5", "Fix the flaky UI test"), ("t6", "Fix the flaky ASR test")), "ask_which")):
            with self.subTest(then):
                seam = F.FakeSeam()
                seam.listing = listing(*rows)
                t3 = tasks_over(self, seam)
                words = "Tell the toolchain thread to retry." if then == "confirm_tell" else "Tell the flaky test thread to retry."
                service = self.service(t3, [self.record("task_1", "Start a thread for the importer logging.", START),
                                            self.record("task_2", words, TELL)])
                service.sync(0)
                tasks = {t["task_id"]: t for t in service.snapshot("utt_1", "...")["tasks"]}
                self.assertNotIn("acts", tasks["task_2"], "a second question would take the launch question's place")
                service.record_delivery(tasks["task_1"], "sent")
                service.close()
                self.assertEqual(self.answer_turn(t3, 2, "No."), [["cancelled"], [then]])
                self.assertEqual(seam.ops("launch"), [])

    async def test_a_parked_continuation_leaves_the_launch_question_as_the_turns_only_reply(self):
        request = "Start a thread for the importer logging, and keep it tidy."
        orch = Orchestrator()
        orch.gate = PLAN_A
        step(orch, 1, request, final=True,
             s1={"tool": START, "tool_confidence": 0.91, "side_effect": True},
             s2={"tool": TELL, "tool_confidence": 0.61, "ready": "clarify"})
        seam = F.FakeSeam()
        seam.listing = listing()
        question = "Should I start a thread in Voice sandbox?"
        t3 = worded(tasks_over(self, seam), FakeText(question))
        segmenter = SimpleNamespace(records=orch.task_records, dispatch_log=orch.dispatch_log)
        service = T3TaskService(segmenter, "conv_turn_001", 0.0, None, holds_side_effects=False, t3=t3)
        service.sync(0)
        entry, = [entry for entry in service.snapshot("utt_1", request)["tasks"] if "acts" in entry]
        self.assertEqual([said["kind"] for said in entry["acts"]], ["confirm_launch"])
        self.assertIsNotNone(service.unanswered(has_audio=False))
        voice = await Scripted.open("ws://unused", "voice", lambda: 0)
        voice.script = [question]

        async def send(checked, pcm):
            self.assertEqual(checked.text, question)
            return pcm, 0

        reply, pcm = await say_acts(voice, 24_000, 0, entry, service, [], lambda *args, **kwargs: None,
                                    send_audio=send, record_delivery=lambda state: service.record_delivery(entry, state))
        self.assertEqual(reply["delivery"], "sent")
        self.assertTrue(pcm)
        self.assertIsNone(service.unanswered(has_audio=True))
        service.close()
        next_turn = self.service(t3, [])
        self.assertIs(next_turn.open_question(), T3_WAITING)
        next_turn.answer(next_turn.open_question(), "yes", 1)
        self.assertEqual([launch[2:] for launch in seam.ops("launch")], [("p1", LS.framed(request))])

    def test_a_turn_with_only_a_parked_fragment_still_requires_a_reply(self):
        fragment = "And keep it tidy."
        seam = F.FakeSeam()
        seam.listing = listing()
        t3 = tasks_over(self, seam)
        service = self.service(t3, [self.record("task_2", fragment, TELL, confidence=0.35)])
        t3.start(f"{service.conversation_id}:task_1", "Start a thread for the importer logging.", 0)
        service.sync(0)
        entry, = service.snapshot("utt_1", fragment)["tasks"]
        self.assertNotIn("acts", entry)
        fallback, _, _ = service.unanswered(has_audio=False)
        self.assertEqual([said["kind"] for said in fallback["acts"]], ["unanswered"])
        service.close()
        self.assertIs(self.service(t3, []).open_question(), T3_WAITING)
        self.assertEqual(seam.ops("launch"), [])

    def test_a_launch_question_from_an_earlier_turn_does_not_swallow_a_new_request(self):
        t3 = tasks_over(self, F.FakeSeam())
        t3.start("conv_turn_000:task_1", "Start a thread for the importer logging.", 0)
        service = self.service(t3, [self.record("task_1", "Start a thread for the save slot writer.", START)])
        service.sync(0)
        entry = service.snapshot("utt_1", "...")["tasks"][0]
        self.assertEqual([a["kind"] for a in entry["acts"]], ["confirm_launch"])

    def test_the_next_turn_answers_and_later_news_arrives_as_updates(self):
        seam = F.FakeSeam()
        t3 = tasks_over(self, seam)
        first = self.service(t3, [self.record("task_1", "Add a clamp helper in the sandbox project", START)])
        first.sync(0)
        first.record_delivery(first.snapshot("utt_1", "...")["tasks"][0], "sent")
        turn2 = self.service(t3, [])
        waiting = turn2.open_question()
        events = turn2.answer(waiting, "yes", 1)
        self.assertEqual(events[0]["event"], "completed")
        entry = next(t for t in turn2.snapshot("utt_1", "yes")["tasks"] if "acts" in t)
        self.assertEqual(([a["kind"] for a in entry["acts"]], entry["evidence"]["sequences"]), (["launched"], [93]))
        seam.push(F.done(160))
        t3.poll(2)
        turn3 = self.service(t3, [])
        updates = turn3.take_updates()
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]["acts"], [act(S.DONE, status="completed").to_json()])
        self.assertEqual(updates[0]["evidence"], {"thread_id": "t1", "sequences": [160, 161]})
        self.assertEqual(updates[0]["task_id"], "conv_turn_001:task_1")
        self.assertEqual(turn3.update_entries(updates), updates)
        self.assertIsNone(task_note(updates[0]), "a T3 entry is worded by say_acts, never by a task note")

    async def test_unspoken_stop_confirmation_is_reasked_before_a_yes_can_act(self):
        seam = F.FakeSeam()
        seam.listing = listing(*THREADS)
        t3 = worded(tasks_over(self, seam), FakeText("Should I stop Add a clamp helper?"))
        first = self.service(t3, [self.record("task_1", "Stop the clamp helper thread.", STOP)])
        first.sync(0)
        entry = first.snapshot("utt_1", "...")["tasks"][0]
        voice = await Scripted.open("ws://unused", "voice", lambda: 0)
        voice.asked = 0
        voice.script = ["I stopped Add a clamp helper."]
        spoken = []

        async def send(line, pcm):
            spoken.append(line.text)
            return pcm, 0

        await say_acts(voice, 24_000, 0, entry, first, [], lambda *args, **kwargs: None, send_audio=send,
                       record_delivery=lambda state: first.record_delivery(entry, state))
        self.assertEqual(spoken, [])
        self.assertNotIn("spoken", entry)
        first.close()

        retry = self.service(t3, [])
        retry.answer(retry.open_question(), "yes", 1)
        self.assertEqual(seam.ops("interrupt"), [])
        self.assertIsNotNone(t3.question)
        entry = retry.snapshot("utt_1", "yes")["tasks"][0]
        self.assertEqual(entry["acts"], [act(S.CONFIRM_STOP, thread="Add a clamp helper").to_json()])
        line = "Should I stop Add a clamp helper?"
        voice.script.append(line)
        await say_acts(voice, 24_000, 0, entry, retry, [], lambda *args, **kwargs: None, send_audio=send,
                       record_delivery=lambda state: retry.record_delivery(entry, state))
        self.assertEqual(spoken, [line])
        third = self.service(t3, [])
        third.answer(third.open_question(), "yes", 2)
        self.assertEqual(len(seam.ops("interrupt")), 1)

    def test_a_new_status_request_replaces_an_unspoken_stop_confirmation(self):
        question = "How's the clamp helper thread going?"
        for dispatch_before_final in (False, True):
            with self.subTest(dispatch_before_final=dispatch_before_final):
                seam = busy_seam()
                t3 = tasks_over(self, seam)
                first = self.service(t3, [self.record("task_1", "Stop the toolchain thread.", STOP)])
                first.sync(0)
                first.close()

                records = [self.record("task_2", question, ASK)] if dispatch_before_final else []
                turn = self.service(t3, records)
                waiting = turn.open_question()
                if dispatch_before_final:
                    turn.sync(1)
                self.assertEqual(turn.answer(waiting, question, 1), [])
                if not dispatch_before_final:
                    records.append(self.record("task_2", question, ASK))
                    turn.segmenter.dispatch_log.append({"task_id": "task_2", "instruction": question})
                    turn.sync(1)
                entry, = turn.snapshot("utt_2", question)["tasks"]
                self.assertEqual([a["kind"] for a in entry["acts"]], ["confirm_thread"])
                turn.record_delivery(entry, "sent")
                answer = self.service(t3, [])
                answer.answer(answer.open_question(), "yes", 2)
                status, = answer.snapshot("utt_3", "yes")["tasks"]
                self.assertEqual([a["kind"] for a in status["acts"]], ["thread_status"])
                self.assertEqual(status["evidence"]["thread_id"], "t5")
                self.assertEqual(seam.ops("interrupt"), [])

    def test_news_a_turn_never_spoke_is_taken_again_even_after_a_restart(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "journal.json"
        seam = F.FakeSeam()
        t3 = tasks_over(self, seam, path=path)
        t3.start("a1", "Add a clamp helper in the sandbox project", 0)
        t3.ack_news(t3.answer("yes", 1))
        seam.push(F.done(160))
        t3.poll(2)
        taken = t3.take()
        self.assertTrue(taken and not t3.has_news())
        t3.give_back(taken)
        self.assertTrue(t3.has_news())
        restarted = tasks_over(self, F.FakeSeam(), path=path)
        again = restarted.take()
        self.assertEqual([(u.acts, u.sequences) for u in again], [(u.acts, u.sequences) for u in taken])
        self.assertEqual(len(T3Journal(path).pending_lines), len(again), "given back once, saved once")

    def journaled(self, t3):
        return [[a.kind.value for a in u.acts] for u in T3Journal(t3.follow.journal.path).pending_lines]

    def test_a_reserved_line_survives_a_crash_before_its_audio_is_sent(self):
        seam = F.FakeSeam()
        t3 = tasks_over(self, seam)
        first = self.service(t3, [self.record("task_1", "Add a clamp helper in the sandbox project", START)])
        first.sync(0)
        first.record_delivery(first.snapshot("utt_1", "...")["tasks"][0], "sent")
        answer = self.service(t3, [])
        answer.answer(answer.open_question(), "yes", 1)
        self.assertEqual(self.journaled(t3), [["launched"]], "the write's own answer is reserved, not removed")
        entry = next(t for t in answer.snapshot("utt_1", "yes")["tasks"] if "acts" in t)
        answer.record_delivery(entry, "sent")
        self.assertEqual(self.journaled(t3), [], "marked delivered once its audio was sent")
        seam.push(F.done(160))
        t3.poll(2)
        turn = self.service(t3, [])
        update, = turn.take_updates()
        self.assertEqual(self.journaled(t3), [["done"]], "a crash here finds the line on restart")
        taken = t3.take()
        self.assertEqual((taken, self.journaled(t3)), ([], [["done"]]))
        turn.record_delivery(update, "sent")
        self.assertEqual(self.journaled(t3), [])

    def test_a_line_cut_off_part_way_is_said_again_once_then_waits_for_a_turn(self):
        seam = F.FakeSeam()
        t3 = tasks_over(self, seam)
        t3.start("a1", "Add a clamp helper in the sandbox project", 0)
        t3.ack_news(t3.answer("yes", 1))
        seam.push(F.done(160))
        t3.poll(2)
        turn = self.service(t3, [])
        update, = turn.take_updates()
        turn.record_delivery(update, "partial")
        turn.close()
        self.assertEqual(self.journaled(t3), [["done"]], "part of a line is not the line")
        self.assertTrue(t3.has_news(idle=True), "the next quiet moment says it again")
        again = t3.reserve_news(idle=True)
        self.assertEqual([[a.kind for a in u.acts] for u in again], [[S.DONE]])
        t3.retry_news(again)
        self.assertFalse(t3.has_news(idle=True), "said again once, then it waits for the person's turn")
        later = self.service(t3, [])
        self.assertEqual([u["acts"][0]["kind"] for u in later.take_updates()], ["done"])

    def test_a_held_follow_up_keeps_the_answer_path_open(self):
        t3 = held_follow_up(self, busy_seam())
        turn = self.service(t3, [])
        self.assertIs(turn.open_question(), T3_WAITING)
        self.assertEqual(turn.answer(T3_WAITING, "What's the weather in Lisbon?", 2), [])
        self.assertEqual(self.service(tasks_over(self, F.FakeSeam()), []).open_question(), None)

    def test_a_mid_utterance_t3_ask_starts_the_read_and_the_summary(self):
        seam = F.FakeSeam(read=F.state(thread="t5", title="Add a clamp helper", as_of=140,
                                       activity=T.ThreadActivity.FINISHED,
                                       last_reply=T.LastReply("Done. Tests pass.", "m1", None, "r1", "2026")))
        seam.listing = listing(*THREADS)
        text = FakeText()
        t3 = worded(tasks_over(self, seam), text)
        t3.follow.ensure(0)
        asking = {**self.record("task_1", "How is the clamp helper thread", ASK), "status": "pending"}
        service = T3TaskService(SimpleNamespace(records=lambda: [asking], dispatch_log=[]), "conv_turn_001", 0.0,
                                None, holds_side_effects=False, t3=t3)
        service.sync(0)
        self.assertTrue(text.summarised.wait(2), "the summary starts before the decider dispatches the ask")
        self.assertEqual(seam.ops("read"), [("read", "t5")])
        self.assertEqual(service.executions, {}, "nothing is dispatched or said yet")
        service.sync(1)
        self.assertEqual(text.calls, 1, "one speculative start per marked ask")

    def test_the_registry_offers_the_four_t3_tools_before_none(self):
        base = SimpleNamespace(choices=lambda: {"weather": "w", "agent": "a", "none": "n"}, tool_threshold=0.6)
        registry = T3Registry(base)
        self.assertEqual(list(registry.choices()),
                         ["weather", "agent", "t3_start", "t3_ask", "t3_tell", "t3_stop", "none"])
        self.assertEqual(registry.tool_threshold, 0.6)
        self.assertEqual(set(T3_TOOLS), tool_registry.T3_TOOLS, "the gate and the kind hint name these tools")
        self.assertEqual(PLAN_A.confirmed_tools, tool_registry.T3_TOOLS)

    def test_the_transcript_names_each_spoken_line_its_evidence_and_its_record(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        records = Path(tmp.name)
        start = {"clip": "turn_001", "final_transcript": "Start a thread in the sandbox.",
                 "snapshot_after_tools": {"tasks": [{"task_id": "task_1", "spoken": "Start it in Voice sandbox?",
                                                     "acts": [act(S.CONFIRM_LAUNCH, project="Voice sandbox").to_json()],
                                                     "evidence": {"thread_id": None, "sequences": [681]}}]},
                 "replies": [{"text": "Should I start it in Voice sandbox?"}]}
        news = {"clip": "turn_002", "idle": True, "final_transcript": None,
                "task_updates": [{"spoken": "It finished.", "row": "done-event",
                                  "acts": [act(S.DONE, status="completed").to_json()],
                                  "evidence": {"thread_id": "t1", "sequences": [750, 751]}}],
                "replies": [{"text": "It finished."}]}
        for record in (start, news):
            (records / f"{record['clip']}.json").write_text(json.dumps(record), encoding="utf-8")
        rows = transcript_rows(records)
        self.assertEqual([r["record"] for r in rows], ["turn_001.json", "turn_002.json"])
        self.assertEqual(rows[0]["t3"], [{"line": "Start it in Voice sandbox?", "acts": ["confirm_launch"],
                                          "thread_id": None, "sequences": [681]}])
        self.assertEqual((rows[1]["idle"], rows[1]["t3"][0]["sequences"], rows[1]["said"]),
                         (True, [750, 751], ["It finished."]))


class WholeDialogue(unittest.TestCase):
    def test_every_spoken_line_is_the_text_model_s_wording_of_its_acts(self):
        seam = F.FakeSeam(read=F.state(thread="t1", title="Add a clamp helper", as_of=210,
                                       activity=T.ThreadActivity.FINISHED,
                                       last_reply=T.LastReply("Added clamp. Tests pass.", "m9", None, "r1", "2026")))
        seam.listing = listing(("t1", "Add a clamp helper"), ("t6", "Fix the flaky ASR test"))
        t3 = worded(tasks_over(self, seam), FakeText())
        script = Script(t3)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            script.tool("a1", START, "Add a clamp helper in the sandbox project")
            script.reply("a1", "Yes, start it.")
            seam.push(F.run_event(100), F.reply(101, text="Working on clamp."), F.needs_you(102),
                      F.resolved(103), F.done(200))
            t3.poll(script.clock())
            for update in t3.take():
                script.show("watch", None, update)
            script.tool("b1", ASK, "How is the clamp helper thread going?")
            seam.answer("send", F.sent(thread="t1"))
            script.tool("c1", TELL, "Tell the clamp helper thread to also add a test.")
            script.reply("c1", "Yes, send it.")
            seam.answer("interrupt", F.requested())
            script.tool("s1", STOP, "Stop the clamp helper thread.")
            script.reply("s1", "Yes, stop it.")
        rows = [json.loads(line) for line in out.getvalue().splitlines()]
        spoken = [row for row in rows if row.get("acts")]
        self.assertEqual([row for row in spoken if row["line"] is None], [], "nothing waits")
        self.assertEqual([a["kind"] for row in spoken for a in row["acts"]],
                         ["confirm_launch", "launched", "replied", "needs_you", "need_resolved",
                          "done", "thread_status", "confirm_tell", "sent_followup", "confirm_stop",
                          "stopping"])
        for row in spoken:
            acts = [Act.from_json(a) for a in row["acts"]]
            with self.subTest(acts=[a.kind.value for a in acts]):
                self.assertEqual(row["line"], FakeText.wording(kept_exact(acts),
                                                               any(a.kind in QUESTIONS for a in acts)))
                self.assertEqual(check(row["line"], acts), [])
        done = next(row for row in spoken if row["acts"][0]["kind"] == "done")
        self.assertEqual((done["acts"][0]["slots"]["summary"], done["evidence"]["sequences"]),
                         (FakeText.GIST, [200, 201, 210]), "the done carries its summary and the read it came from")


class ReplyWords(unittest.TestCase):
    def test_tell_parts(self):
        cases = {
            "Tell it to also add a test.": ("it", "also add a test", "to"),
            "tell the clamp helper thread to also add a test": ("the clamp helper thread", "also add a test", "to"),
            "Okay, can you ask the PR thread to rebase on main?": ("the PR thread", "rebase on main", "to"),
            "Let it know that the tests are flaky.": ("it", "the tests are flaky", "that"),
            "Also add a test to the clamp thread.": ("Also add a test to the clamp thread.",
                                                     "Also add a test to the clamp thread.", None),
        }
        for text, parts in cases.items():
            with self.subTest(text=text):
                self.assertEqual(tell_parts(text), parts)


class WithdrawnQuestion(unittest.TestCase):
    """A question the person heard and then did not answer is reported once, so the turn can tell the voice model to
    leave it behind: its session still holds the words, and a free reply says them again."""

    def asked(self, decider=None):
        seam = F.FakeSeam(read=F.state(thread="t6", title="Fix the flaky ASR test", as_of=150))
        seam.listing = listing(("t5", "Fix the flaky UI test"), ("t6", "Fix the flaky ASR test"))
        t3 = tasks_over(self, seam, decider=decider or F.Reader({"never mind": "unrelated"}))
        update = t3.about("k2", ASK, "How is the flaky test thread going?", 0)
        t3.spoke(update)
        return t3

    def test_a_heard_question_dropped_unanswered_is_reported_once(self):
        t3 = self.asked()
        self.assertIsNone(t3.answer("never mind", 1))
        self.assertEqual(t3.take_withdrawn().kind, "thread")
        self.assertIsNone(t3.take_withdrawn(), "it is reported to one turn only")

    def test_an_answered_question_is_not_withdrawn(self):
        t3 = self.asked(F.Reader({"The ASR one.": ("other", "Fix the flaky ASR test")}))
        self.assertIsNotNone(t3.answer("The ASR one.", 1))
        self.assertIsNone(t3.take_withdrawn())

    def test_a_question_nobody_heard_is_not_withdrawn(self):
        seam = F.FakeSeam()
        seam.listing = listing(("t5", "Fix the flaky UI test"), ("t6", "Fix the flaky ASR test"))
        t3 = tasks_over(self, seam, decider=F.Reader({"never mind": "unrelated"}))
        t3.about("k2", ASK, "How is the flaky test thread going?", 0)
        t3.answer("never mind", 1)
        self.assertIsNone(t3.take_withdrawn())

    def test_a_question_that_ran_out_of_time_is_withdrawn(self):
        t3 = self.asked()
        with patch("voice.live.t3_tasks.time.monotonic", return_value=t3.question.heard_at + CONFIRM_TTL_S + 1):
            self.assertIsNone(t3.live_question())
        self.assertEqual(t3.take_withdrawn().kind, "thread")

    def test_a_new_call_forgets_it(self):
        t3 = self.asked()
        t3.answer("never mind", 1)
        t3.begin_call()
        self.assertIsNone(t3.take_withdrawn())

    def confirming(self, readings):
        seam = F.FakeSeam(read=F.state(thread="t3", title="Add Clamp Helper", as_of=150))
        seam.listing = listing(("t3", "Add Clamp Helper"), ("t0", "Add Sum Helper"), ("t1", "Fix the Menu Blur"))
        t3 = tasks_over(self, seam, decider=F.Reader(readings))
        asked = t3.about("k2", ASK, "How is the clamp helper thread going?", 0)
        self.assertEqual(asked.acts, (act(S.CONFIRM_THREAD, thread="Add Clamp Helper"),))
        t3.spoke(asked)
        return t3

    def test_a_no_that_takes_the_whole_request_back_does_not_look_for_another_thread(self):
        """"Never mind" after "do you mean X?" is not a request for another thread: nothing is asked or said about
        a thread, and the voice is told once that the question was withdrawn."""
        t3 = self.confirming({"Never mind.": "withdraw", "Never mind that. What's two plus two?": "withdraw"})
        self.assertIsNone(t3.answer("Never mind.", 1))
        self.assertEqual(t3.take_withdrawn().kind, "thread_confirm")
        self.assertIsNone(t3.question, "the withdrawn question is not left open for a later turn to answer")

    def test_a_no_that_wants_another_thread_looks_for_one(self):
        t3 = self.confirming({"No, not that one.": "no"})
        again = t3.answer("No, not that one.", 1)
        self.assertIsNotNone(again)
        self.assertTrue(all(a.kind in (S.ASK_WHICH, S.NO_THREAD, S.CONFIRM_THREAD) for a in again.acts), again.acts)
        self.assertIsNone(t3.take_withdrawn())

    def test_the_decider_is_shown_the_withdrawn_question_until_a_thread_is_spoken_of_again(self):
        t3 = self.confirming({"Never mind.": "withdraw"})
        self.assertIsNone(t3.declined_state(), "an open question is not a withdrawn one")
        t3.answer("Never mind.", 1)
        self.assertEqual(t3.declined_state(), {"threads": ["Add Clamp Helper"]})
        t3.spoke(L.Update("k3", (act(S.THREAD_STATUS, thread="Add Sum Helper", status="working"),), "completed",
                          "ask", "t0"))
        self.assertIsNone(t3.declined_state())

    def test_a_thread_only_a_withdrawn_question_named_is_not_the_one_the_call_last_spoke_about(self):
        t3 = self.confirming({"Never mind.": "withdraw"})
        self.assertEqual(t3.spoken_id, "t3")
        t3.answer("Never mind.", 1)
        self.assertEqual((t3.spoken_about(), t3.spoken_id), (None, None))

    def test_a_new_call_forgets_the_withdrawn_question_the_decider_was_shown(self):
        t3 = self.confirming({"Never mind.": "withdraw"})
        t3.answer("Never mind.", 1)
        t3.begin_call()
        self.assertIsNone(t3.declined_state())

    def test_a_withdrawn_question_is_not_asked_again_by_a_later_turn(self):
        t3 = self.confirming({"Never mind.": "withdraw"})
        t3.answer("Never mind.", 1)
        self.assertIsNone(t3.live_question())
        self.assertIsNone(t3.answer("Can we start over?", 2))

    def test_the_line_said_in_place_of_a_refused_reply_is_never_given_back_to_a_later_turn(self):
        """It belongs to its turn: a turn cut off before it was said leaves nothing for the quiet moment or the next
        turn, and the question stays withdrawn."""
        t3 = self.confirming({"Never mind.": "withdraw"})
        t3.answer("Never mind.", 1)
        question = t3.take_withdrawn()
        service = T3TaskService(SimpleNamespace(records=lambda: [], dispatch_log=[]), "conv_turn_002", 0.0, None,
                                holds_side_effects=False, t3=t3)
        entry = service.withdrawn_entry(question)
        self.assertEqual(service.update_for(entry).acts, (act(S.CANCELLED, op="ask"),))
        service.close()
        self.assertEqual((t3.has_news(), t3.has_news(idle=True), t3.follow.outbox), (False, False, []))
        self.assertEqual(t3.declined_state(), {"threads": ["Add Clamp Helper"]})
        self.assertIsNone(t3.live_question())

    def test_a_withdrawal_whose_turn_was_cut_off_unheard_is_told_to_the_next_turn_of_the_same_call(self):
        t3 = self.confirming({"Never mind.": "withdraw"})
        t3.answer("Never mind.", 1)
        question = t3.take_withdrawn()
        t3.restore_withdrawn(question)
        self.assertIs(t3.take_withdrawn(), question)
        t3.begin_call()
        t3.restore_withdrawn(question)
        self.assertIsNone(t3.take_withdrawn(), "not across calls")


class WithdrawalScope(unittest.TestCase):
    """A reply read as taking a request back drops the one thread-pick question and nothing else."""

    READINGS = {"Never mind.": "withdraw", "Yes.": "yes"}

    def tasks(self, seam=None):
        seam = seam or F.FakeSeam(read=F.state(thread="t3", title="Add Clamp Helper", as_of=150))
        seam.listing = listing(("t3", "Add Clamp Helper"), ("t0", "Add Sum Helper"), ("t1", "Fix the Menu Blur"))
        return seam, tasks_over(self, seam, decider=F.Reader(self.READINGS))

    def heard(self, t3, question):
        question = t3._ask(question)
        question.heard, question.heard_at = True, time.monotonic()
        return question

    def test_only_a_thread_pick_confirmation_asks_whether_the_reply_withdraws(self):
        said_by_kind = {
            "pick": act(S.CONFIRM_THREAD, thread="X"), "launch": act(S.CONFIRM_LAUNCH, project="P"),
            "tell": act(S.CONFIRM_TELL, thread="X", message="m"), "stop": act(S.CONFIRM_STOP, thread="X"),
            "respond": act(S.CONFIRM_RESPOND, thread="X", decision="approve", need="command_approval"),
            "answer": act(S.CONFIRM_ANSWER, thread="X", questions=["Q"], answers=["A"]),
            "which": act(S.ASK_WHICH, of="thread", candidates=["X", "Y"])}
        asked = {kind: "withdraws" in reading_request(said, "Never mind.")["questions"]
                 for kind, said in said_by_kind.items()}
        self.assertEqual(asked, {"pick": True, "launch": False, "tell": False, "stop": False, "respond": False,
                                 "answer": False, "which": True})
        self.assertNotIn("withdraws", reading_request(act(S.ASK_WHICH, of="project", candidates=["P", "Q"]), "x")["questions"])

    def test_a_no_to_an_action_confirmation_read_as_a_withdrawal_cancels_it_and_leaves_nothing_to_say_yes_to(self):
        for op in (TELL, STOP, APPROVE, DENY):
            with self.subTest(op=op):
                seam, t3 = self.tasks()
                self.heard(t3, Question("k1", "thread_confirm", "do it", ("t3",), op=op, message="also add a test",
                                        need="command_approval", titles={"t3": "Add Clamp Helper"},
                                        projects={"t3": "p1"}))
                update = t3.answer("Never mind.", 1)
                self.assertEqual(update.status, "cancelled")
                self.assertEqual([a.kind for a in update.acts], [S.CANCELLED])
                self.assertEqual((t3.declined_state(), t3.take_withdrawn(), t3.question), (None, None, None))
                self.assertIsNone(t3.answer("Yes.", 2))
                self.assertEqual(list(t3.follow.journal.tasks), [])

    def test_a_no_to_a_launch_confirmation_read_as_a_withdrawal_cancels_it_and_a_later_yes_starts_nothing(self):
        seam, t3 = self.tasks()
        t3.start("k1", TwinA.UNLISTED, 0)
        update = t3.answer("Never mind.", 1)
        self.assertEqual([a.kind for a in update.acts], [S.CANCELLED])
        self.assertEqual((t3.declined_state(), t3.take_withdrawn(), t3.question), (None, None, None))
        self.assertIsNone(t3.answer("Yes.", 2))
        self.assertEqual(seam.ops("launch"), [])

    def test_a_pick_wrongly_read_as_withdrawn_touches_no_follow_no_approval_and_not_the_thread_the_caller_named(self):
        seam, t3 = self.tasks()
        held = t3.follow.journal.begin(Kind.TELL, "also add a test", "p1", "Voice sandbox", thread_id="t0")
        held.status = Status.HELD
        t3.spoke(L.Update("k0", (act(S.THREAD_STATUS, thread="Add Sum Helper", status="working"),), "completed", "ask",
                          "t0"))
        before = (t3.spoken_of, t3.spoken_id, t3.recent, len(t3.follow.journal.held()))
        asked = t3.about("k2", ASK, "How is the clamp helper thread going?", 0)
        self.assertEqual(asked.acts, (act(S.CONFIRM_THREAD, thread="Add Clamp Helper"),))
        t3.spoke(asked)
        self.assertIsNone(t3.answer("Never mind.", 1))
        self.assertEqual((t3.spoken_of, t3.spoken_id, t3.recent, len(t3.follow.journal.held())), before)
        self.assertIs(held.status, Status.HELD)
        self.assertEqual(seam.ops("respond"), [])
        self.assertIsNone(t3.question)

    def test_a_call_opened_on_a_thread_keeps_it_in_view_and_never_counts_it_as_taken_back(self):
        seam, t3 = self.tasks()
        t3.begin_call()
        t3.view("t3", 0)
        t3.spoke(L.Update("k0", (act(S.THREAD_STATUS, thread="Add Sum Helper", status="working"),), "completed", "ask",
                          "t0"))
        t3.spoke(L.Update("k2", (act(S.CONFIRM_THREAD, thread="Add Clamp Helper"),), "needs_clarification", "pick", "t3"))
        self.heard(t3, Question("k2", "thread_confirm", "x", ("t3",), op=ASK, titles={"t3": "Add Clamp Helper"}))
        self.assertIsNone(t3.answer("Never mind.", 1))
        self.assertEqual((t3.spoken_id, t3.recent), ("t3", "t3"), "the call's own thread stays in view")
        self.assertIsNone(t3.declined_state(), "and is not the thread they took back")
        self.assertIsNotNone(t3.take_withdrawn(), "the voice is still told, once")
        t3.spoke(L.Update("k3", (act(S.ASK_WHICH, of="thread", candidates=["Add Clamp Helper", "Add Sum Helper"]),),
                          "needs_clarification", "pick"))
        self.heard(t3, Question("k3", "thread", "x", ("t3", "t0"), op=ASK,
                                titles={"t3": "Add Clamp Helper", "t0": "Add Sum Helper"}))
        self.assertIsNone(t3.answer("Never mind.", 2))
        self.assertEqual(t3.declined_state(), {"threads": ["Add Sum Helper"]}, "only the other thread was taken back")
        t3.end_call()
        self.assertEqual((t3.declined_state(), t3.take_withdrawn(), t3.before_pick), (None, None, None))
        t3.begin_call()
        self.assertEqual((t3.declined_state(), t3.take_withdrawn(), t3.before_pick), (None, None, None))

    def test_the_thread_a_withdrawn_question_named_is_forgotten_only_when_the_question_made_it_the_one_in_view(self):
        for named_before in (False, True):
            with self.subTest(named_before=named_before):
                seam, t3 = self.tasks()
                if named_before:
                    t3.spoke(L.Update("k0", (act(S.THREAD_STATUS, thread="Add Clamp Helper", status="working"),),
                                      "completed", "ask", "t3"))
                before = (t3.spoken_of, t3.spoken_id, t3.recent)
                t3.spoke(L.Update("k2", (act(S.CONFIRM_THREAD, thread="Add Clamp Helper"),), "needs_clarification",
                                  "pick", "t3"))
                self.assertEqual(t3.spoken_id, "t3")
                self.heard(t3, Question("k2", "thread_confirm", "x", ("t3",), op=ASK, titles={"t3": "Add Clamp Helper"}))
                self.assertIsNone(t3.answer("Never mind.", 1))
                self.assertEqual((t3.spoken_of, t3.spoken_id, t3.recent), before)

    def test_the_withdrawn_question_is_cleared_at_the_end_of_a_call_and_by_news_that_brings_the_thread_up(self):
        done = L.Update("n1", (act(S.DONE, thread="Add Clamp Helper", status="finished"),), "completed", "run", "t3")
        needs = L.Update("n2", (act(S.NEEDS_YOU, begun_in="Voice sandbox", need="command_approval"),), "completed", "run")
        for clear in (lambda t3: t3.end_call(), lambda t3: t3.begin_call(), lambda t3: t3.news_spoken(done),
                      lambda t3: t3.news_spoken(needs)):
            seam, t3 = self.tasks()
            self.heard(t3, Question("k2", "thread_confirm", "x", ("t3",), op=ASK, titles={"t3": "Add Clamp Helper"}))
            t3.answer("Never mind.", 1)
            self.assertIsNotNone(t3.declined_state())
            clear(t3)
            self.assertIsNone(t3.declined_state())

    def test_news_that_names_no_thread_leaves_the_withdrawn_question_standing(self):
        seam, t3 = self.tasks()
        self.heard(t3, Question("k2", "thread_confirm", "x", ("t3",), op=ASK, titles={"t3": "Add Clamp Helper"}))
        t3.answer("Never mind.", 1)
        t3.news_spoken(L.Update("n3", (act(S.UNREACHABLE),), "failed", "ask"))
        self.assertIsNotNone(t3.declined_state())

    def test_the_pick_question_is_asked_again_when_the_caller_names_the_thread_or_asks_the_same_thing_again(self):
        seam, t3 = self.tasks()
        first = t3.about("k2", ASK, "How is the clamp helper thread going?", 0)
        t3.spoke(first)
        self.assertIsNone(t3.answer("Never mind.", 1))
        self.assertIsNotNone(t3.declined_state())
        for n, words in enumerate(("How is the clamp helper thread going?", "Check on the clamp helper thread again."), 3):
            with self.subTest(words=words):
                again = t3.about(f"k{n}", ASK, words, n)
                self.assertEqual(again.acts, (act(S.CONFIRM_THREAD, thread="Add Clamp Helper"),))
                self.assertEqual(t3.question.key, f"k{n}")
                t3.question = None


class DroppedConfirmations(unittest.TestCase):
    """Only a pick question that the reply took back is a withdrawal. Any other drop keeps what a drop always did."""

    READINGS = {"Never mind.": "withdraw", "Wait, what's it doing right now?": "question", "Hold on.": "unrelated",
                "Yes.": "yes"}

    def tasks(self):
        seam = F.FakeSeam(read=F.state(thread="t3", title="Add Clamp Helper", as_of=150))
        seam.listing = listing(("t3", "Add Clamp Helper"), ("t0", "Add Sum Helper"), ("t1", "Fix the Menu Blur"))
        return seam, tasks_over(self, seam, decider=F.Reader(self.READINGS))

    def asked(self, op, words):
        seam, t3 = self.tasks()
        update = t3.about("k1", op, words, 0)
        self.assertEqual(update.status, "needs_clarification", update.acts)
        t3.spoke(update)
        return seam, t3

    def test_a_question_back_about_a_thread_being_confirmed_leaves_it_in_view_and_sends_the_old_note(self):
        for op, words in ((TELL, "Tell the clamp helper thread to also add a test."),
                          (STOP, "Stop the clamp helper thread."), (ASK, "How is the clamp helper thread going?")):
            with self.subTest(op=op):
                seam, t3 = self.asked(op, words)
                self.assertEqual((t3.spoken_of, t3.spoken_id), ("Add Clamp Helper", "t3"))
                self.assertIsNone(t3.answer("Wait, what's it doing right now?", 1))
                self.assertIsNone(t3.declined_state(), "a question back is not a withdrawal")
                self.assertEqual((t3.spoken_of, t3.spoken_id), ("Add Clamp Helper", "t3"), "the named thread stays in view")
                dropped = t3.take_withdrawn()
                self.assertIsNotNone(dropped)
                self.assertFalse(dropped.took_back, "so the voice is not told they took anything back")

    def test_a_pick_read_as_unrelated_is_dropped_without_the_withdrawal(self):
        seam, t3 = self.asked(ASK, "How is the clamp helper thread going?")
        self.assertIsNone(t3.answer("Hold on.", 1))
        self.assertIsNone(t3.declined_state())
        self.assertFalse(t3.take_withdrawn().took_back)
        self.assertEqual(t3.spoken_id, "t3")

    def test_an_expired_question_is_not_a_withdrawal(self):
        seam, t3 = self.asked(ASK, "How is the clamp helper thread going?")
        with patch("voice.live.t3_tasks.time.monotonic", return_value=t3.question.heard_at + CONFIRM_TTL_S + 1):
            self.assertIsNone(t3.live_question())
        self.assertIsNone(t3.declined_state())
        self.assertFalse(t3.take_withdrawn().took_back)

    def test_a_dropped_launch_confirmation_sets_no_thread_state(self):
        seam = F.FakeSeam()
        t3 = tasks_over(self, seam, decider=F.Reader(self.READINGS))
        t3.spoke(t3.start("k1", TwinA.UNLISTED, 0))
        self.assertIsNone(t3.answer("Wait, what's it doing right now?", 1))
        self.assertIsNone(t3.declined_state())
        self.assertFalse(t3.take_withdrawn().took_back)

    def test_a_pick_read_as_taking_the_request_back_is_the_one_withdrawal(self):
        seam, t3 = self.asked(ASK, "How is the clamp helper thread going?")
        self.assertIsNone(t3.answer("Never mind.", 1))
        self.assertEqual(t3.declined_state(), {"threads": ["Add Clamp Helper"]})
        self.assertTrue(t3.take_withdrawn().took_back)

    def test_a_which_thread_question_taken_back_is_a_withdrawal_too(self):
        seam = F.FakeSeam()
        seam.listing = listing(("t5", "Fix the flaky UI test"), ("t6", "Fix the flaky ASR test"))
        t3 = tasks_over(self, seam, decider=F.Reader(self.READINGS))
        update = t3.about("k2", ASK, "How is the flaky test thread going?", 0)
        t3.spoke(update)
        self.assertEqual(update.acts[0].kind, S.ASK_WHICH)
        self.assertIsNone(t3.answer("Never mind.", 1))
        self.assertEqual(sorted(t3.declined_state()["threads"]), ["Fix the flaky ASR test", "Fix the flaky UI test"])
        self.assertTrue(t3.take_withdrawn().took_back)

    def test_the_withdrawn_state_ends_after_a_later_turn_the_decider_read_as_a_request(self):
        seam, t3 = self.asked(ASK, "How is the clamp helper thread going?")
        t3.answer("Never mind.", 1)
        t3.turn_closed(object(), True)
        self.assertIsNotNone(t3.declined_state(), "the turn that took it back is not a later one")
        t3.turn_closed(object(), False)
        self.assertIsNotNone(t3.declined_state(), "chat leaves it standing")
        t3.turn_closed(object(), True)
        self.assertIsNone(t3.declined_state(), "a request of any kind ends it")

    def test_a_turn_with_a_dispatched_tool_ends_the_state_through_the_service(self):
        seam, t3 = self.asked(ASK, "How is the clamp helper thread going?")
        t3.answer("Never mind.", 1)
        for tool, ends in (("none", False), ("weather", True)):
            t3.declined_at = t3.turns_closed - 1
            t3.declined = {"threads": ["Add Clamp Helper"]}
            segmenter = SimpleNamespace(records=lambda tool=tool: [{"task_id": "task_1", "tool": {"tool": tool}}],
                                        dispatch_log=[])
            T3TaskService(segmenter, "conv_turn_009", 0.0, None, holds_side_effects=False, t3=t3).close()
            self.assertEqual(t3.declined_state() is None, ends, tool)

    def test_a_late_withdrawal_from_a_call_that_has_ended_does_nothing(self):
        seam, t3 = self.asked(ASK, "How is the clamp helper thread going?")
        question = t3.live_question()
        reading = t3.read_reply("Never mind.", question)
        t3.begin_call()
        self.assertIsNone(t3.answer("Never mind.", 1, reading, question))
        self.assertIsNone(t3.declined_state())
        self.assertIsNone(t3.take_withdrawn())

    def test_a_marked_yes_to_a_launch_confirmation_starts_it(self):
        class Marked(F.Reader):
            def reads(self, said_, reply, options=()):
                whole = {"yes": 0.36, "no": 0.04, "question": 0.5, "other": 0.04, "unrelated": 0.06}
                return judge_reading({"reading": {"choice": "question", "probabilities": whole},
                                      "agrees": {"noul": 0.8}, "asks": {"noul": 0.2}, "adds": {"noul": 0.1},
                                      "closes": {"noul": 0.1}})

        seam = F.FakeSeam()
        t3 = tasks_over(self, seam, decider=Marked({}))
        t3.start("k1", TwinA.UNLISTED, 0)
        self.assertEqual(said(t3.answer("Okay?", 1)), [("launched", "Voice sandbox")])
        self.assertEqual(len(seam.ops("launch")), 1)

    def test_a_question_labelled_reply_with_no_yes_share_starts_nothing(self):
        class Shares(F.Reader):
            def reads(self, said_, reply, options=()):
                whole = {"yes": 0.0, "no": 0.02, "question": 0.9, "other": 0.03, "unrelated": 0.05}
                return judge_reading({"reading": {"choice": "question", "probabilities": whole},
                                      "agrees": {"noul": 0.9}, "asks": {"noul": 0.1}, "adds": {"noul": 0.1}})

        seam = F.FakeSeam()
        t3 = tasks_over(self, seam, decider=Shares({}))
        t3.start("k1", TwinA.UNLISTED, 0)
        self.assertIsNone(t3.answer("Wait.", 1))
        self.assertEqual(seam.ops("launch"), [])


class CorrectionsBelongToTheirCall(unittest.TestCase):
    def tasks(self):
        seam = F.FakeSeam(read=F.state(thread="t6", title="Fix the flaky ASR test", as_of=150))
        seam.listing = listing(("t6", "Fix the flaky ASR test"))
        t3 = tasks_over(self, seam)
        t3.follow.ensure(0)
        return t3

    def held(self, t3):
        update = t3.correction(None, "turn_001")
        t3.hold_news(update)
        self.assertIn(update, t3.follow.outbox)
        return update

    def test_a_held_correction_is_dropped_at_the_end_of_its_call_and_never_carried_into_another(self):
        for end in (lambda t3: t3.end_call(), lambda t3: t3.begin_call()):
            t3 = self.tasks()
            t3.begin_call()
            update = self.held(t3)
            end(t3)
            self.assertNotIn(update, t3.follow.outbox)
            t3.begin_call()
            self.assertEqual([u for u in t3.reserve_news(idle=True) if u.row == "correction"], [])

    def test_other_held_news_survives_the_end_of_a_call(self):
        t3 = self.tasks()
        news = L.Update("n1", (act(S.DONE, thread="Fix the flaky ASR test", status="finished"),), "completed", "run", "t6")
        t3.follow.outbox.append(news)
        t3.end_call()
        self.assertIn(news, t3.follow.outbox)

    def test_a_follow_up_sent_during_the_call_counts_though_it_was_begun_before_it(self):
        t3 = self.tasks()
        held = t3.follow.journal.begin(Kind.TELL, "also add a test", "p1", "Voice sandbox", thread_id="t6")
        held.status = Status.HELD
        t3.begin_call()
        self.assertEqual(t3.done_this_call(), [])
        held.status = Status.COMPLETED
        self.assertEqual(t3.done_this_call(), [held])
        self.assertIsNone(t3.correction(None, "turn_001"), "the reply's 'I sent your follow-up' may be true")
        self.assertEqual([d["did"] for d in t3.claim_facts()[1]["the_assistant_did"]], ["tell"])


class ClaimFacts(unittest.TestCase):
    def tasks(self, **state):
        seam = F.FakeSeam(read=F.state(thread="t6", title="Fix the flaky ASR test", as_of=150, **state))
        seam.listing = listing(("t6", "Fix the flaky ASR test"))
        t3 = tasks_over(self, seam)
        t3.follow.ensure(0)
        return t3

    def test_with_no_thread_in_view_the_facts_say_so_and_a_thread_of_an_earlier_call_is_not_in_view(self):
        """A free reply that claims a start or an approval is judged even when no thread is in view: against facts that
        show nothing was done."""
        t3 = self.tasks()
        self.assertEqual(t3.claim_facts(), (None, {"thread": None, "note": NO_THREAD_NOTE, "the_assistant_did": []}))
        t3.recent = "t6"
        self.assertEqual(t3.claim_facts()[0], None,
                         "`recent` outlives the call; a reply is judged against this call's thread")

    def test_a_correction_with_no_thread_in_view_says_nothing_was_done(self):
        update = self.tasks().correction(None, "turn_001")
        self.assertEqual((update.acts, update.thread_id, update.row), ((act(S.NOTHING_DONE),), None, "correction"))

    def begin(self, t3, kind=Kind.START):
        return t3.follow.journal.begin(kind, "Add a clamp helper", "p1", "Voice sandbox")

    def test_what_the_voice_began_on_this_call_is_in_the_facts_and_stops_the_nothing_done_correction(self):
        for kind in (Kind.START, Kind.TELL, Kind.STOP, Kind.RESPOND, Kind.ANSWER):
            with self.subTest(kind=kind):
                t3 = self.tasks()
                t3.begin_call()
                self.begin(t3, kind)
                facts = t3.claim_facts()[1]
                self.assertEqual([d["did"] for d in facts["the_assistant_did"]], [kind.value])
                self.assertNotIn("note", facts, "the note says nothing was done")
                self.assertIsNone(t3.correction(None, "turn_001"), "an action in flight may be what the reply claimed")

    def test_a_task_of_an_earlier_call_is_not_what_the_reply_could_claim(self):
        t3 = self.tasks()
        self.begin(t3)
        t3.begin_call()
        self.assertEqual(t3.claim_facts()[1]["the_assistant_did"], [])
        self.assertEqual(t3.correction(None, "turn_001").acts, (act(S.NOTHING_DONE),))

    def test_a_nothing_done_correction_built_before_an_action_is_not_worded_after_it(self):
        t3 = self.tasks()
        t3.begin_call()
        update = t3.correction(None, "turn_001")
        self.begin(t3)
        rendered = t3.say(update)
        self.assertIsNone(rendered.line)
        self.assertIn("since the reply was checked", rendered.error)

    def test_the_facts_are_the_thread_the_call_last_spoke_of(self):
        t3 = self.tasks(activity=T.ThreadActivity.WAITING_ON_YOU, pending=F.need(prompt="Run the formatter?"),
                        last_reply=T.LastReply("I added it.", "m1", None, "r1", "2026-11-17T10:00:00Z"))
        t3.spoke(L.Update("k1", (act(S.THREAD_STATUS, thread="Fix the flaky ASR test", status="working"),),
                          "completed", "ask", "t6"))
        thread_id, facts = t3.claim_facts()
        self.assertEqual(thread_id, "t6")
        self.assertEqual(facts, {"thread": "Fix the flaky ASR test", "status": "waiting_on_you", "run": None,
                                 "waiting_on_the_person": {"for": "command_approval", "request": "Run the formatter?"},
                                 "last_reply": "I added it.", "the_assistant_did": []})

    def test_what_the_voice_sent_to_the_thread_is_in_the_facts(self):
        t3 = self.tasks()
        t3.spoken_id = "t6"
        task = t3.follow.journal.begin(Kind.TELL, "Also add a test.", "p1", "Voice sandbox", thread_id="t6")
        task.status = Status.COMPLETED
        _, facts = t3.claim_facts()
        self.assertEqual(facts["the_assistant_did"], [{"did": "tell", "text": "Also add a test.", "outcome": "completed"}])

    def test_a_correction_is_a_typed_act_from_a_fresh_read(self):
        t3 = self.tasks(activity=T.ThreadActivity.WAITING_ON_YOU, pending=F.need(prompt="Run the formatter?"))
        update = t3.correction("t6", "turn_001")
        self.assertEqual(update.acts, (act(S.CORRECTION, thread="Fix the flaky ASR test", status="waiting_on_you",
                                           need="command_approval", pending="Run the formatter?",
                                           waiting_for="approval"),))
        self.assertEqual((update.thread_id, update.sequences, update.row), ("t6", (150,), "correction"))

    def test_a_held_correction_is_news_for_the_quiet_moment_and_is_not_journaled(self):
        t3 = self.tasks()
        update = t3.correction("t6", "turn_001")
        t3.hold_news(update)
        self.assertTrue(t3.has_news(idle=True))
        self.assertEqual(t3.reserve_news(idle=True), [update])
        self.assertEqual(t3.follow.journal.pending_lines, [])


def waiting_listing(*rows):
    """A listing in which each (id, title) waits on the person."""
    threads = tuple(T.ThreadSummary(tid, "p1", title, T.ThreadActivity.WAITING_ON_YOU, "2026-11-17T10:00:00Z", False)
                    for tid, title in rows)
    return T.ThreadList(threads, len(threads), False, 77)


class Respond(unittest.TestCase):
    """Approving or denying what a thread waits on: confirmed back with the thread and what it is for, answered once on a
    yes, and never an answer to a request that was not the one named."""

    def seam(self, *rows, **state):
        state = {"pending": F.need("q1", "Run the formatter?"), **state}
        seam = F.FakeSeam(read=F.state(thread="t5", title="Add a clamp helper", as_of=140,
                                       activity=T.ThreadActivity.WAITING_ON_YOU, **state))
        seam.listing = waiting_listing(*(rows or (("t5", "Add a clamp helper"),)))
        return seam

    def asked(self, op=APPROVE, seam=None, decider=None):
        seam = seam or self.seam()
        t3 = tasks_over(self, seam, decider=decider)
        update = t3.about("k1", op, "I approve." if op == APPROVE else "No, do not allow that.", 0)
        t3.spoke(update)
        return seam, t3, update

    def test_approve_it_and_then_tell_it_are_each_asked_and_each_yes_acts_once(self):
        seam = self.seam()
        seam.answer("respond", F.responded("t5", "q1", "approve", sequence=141))
        t3 = tasks_over(self, seam, decider=F.Reader(READINGS, {"and then tell it to push.": "t5"}))
        records = [{"task_id": tid, "instruction": words, "status": "dispatched", "depends_on": [], "side_effect": True,
                    "sources": ["orchestrator"], "history": [], "tool": {"tool": tool, "confidence": 0.9}}
                   for tid, words, tool in (("task_1", "Approve it", APPROVE), ("task_2", "and then tell it to push.", TELL))]
        turns = []

        def turn(n, reply=None):
            service = T3TaskService(SimpleNamespace(records=lambda: records if n == 1 else [],
                                                    dispatch_log=[{"task_id": r["task_id"], "instruction": r["instruction"]}
                                                                  for r in records] if n == 1 else []),
                                    f"conv_turn_{n:03d}", 0.0, None, holds_side_effects=False, t3=t3)
            if reply is None:
                service.sync(0)
            else:
                service.answer(service.open_question(), reply, n)
            if n == 1:
                self.assertEqual(service.action_results(), [])
            elif n == 2:
                result, = service.action_results()
                self.assertEqual((result["kind"], result["slots"]["decision"]), ("responded", "approve"))
            lines = [e for e in service.snapshot("utt_1", reply or "...")["tasks"] if e.get("acts")]
            for entry in lines:
                service.record_delivery(entry, "sent")
            service.close()
            turns.append([[a["kind"] for a in e["acts"]] for e in lines])

        turn(1)
        turn(2, "Yes.")
        turn(3, "Yes.")
        self.assertEqual(turns[0], [["confirm_respond"]], "the message waits for the approval's answer")
        self.assertEqual(turns[1][-1], ["confirm_tell"], "then it is asked on its own")
        self.assertEqual(len(seam.ops("respond")), 1)
        self.assertIn(turns[2], ([["sent_followup"]], [["held_followup"]], [["tell_pending"]]), "the message went")
        self.assertLessEqual(len(seam.ops("send")), 1, "each yes acted once")

    def test_the_confirmation_names_the_thread_and_what_is_asked_and_answers_nothing_yet(self):
        seam, t3, update = self.asked()
        self.assertEqual(update.acts, (act(S.CONFIRM_RESPOND, thread="Add a clamp helper", decision="approve",
                                           need="command_approval"),), "the request's own prompt is not given on")
        self.assertEqual((update.status, seam.ops("respond")), ("needs_clarification", []))

    def test_the_confirmation_carries_a_description_of_this_request_that_the_gate_passed_whoever_wrote_it(self):
        seam = self.seam()
        text, gate = FakeText(), FakeGate(0.02)
        t3 = worded(tasks_over(self, seam), text, gate)
        update = t3.about("k1", APPROVE, "I approve.", 0)
        t3.say(update)
        self.assertEqual(update.acts[0].kind, S.CONFIRM_RESPOND)
        self.assertEqual(update.acts[0].slots["summary"], FakeText.GIST)
        described = [m["content"] for m in text.seen if "Run the formatter?" in m["content"]]
        self.assertTrue(described, "the model was given this request's own prompt")
        self.assertEqual([(n.request_id, n.prompt, d) for n, d in gate.asked],
                         [("q1", "Run the formatter?", FakeText.GIST)], "the gate saw the request and the description")

    def test_a_description_the_gate_doubts_or_no_gate_at_all_still_offers_the_approval_by_its_kind_and_a_yes_approves(self):
        for gate, why in ((FakeGate(0.4), "the gate doubts it"), (FakeGate(None), "the gate gives no answer"),
                          (None, "there is no gate")):
            with self.subTest(why):
                seam = self.seam()
                t3 = worded(tasks_over(self, seam), FakeText(), gate)
                update = t3.about("k1", APPROVE, "I approve.", 0)
                t3.spoke(update)
                t3.say(update)
                self.assertEqual(update.acts, (act(S.CONFIRM_RESPOND, thread="Add a clamp helper", decision="approve",
                                                   need="command_approval"),), "the kind and the thread, no description")
                self.assertEqual((update.status, seam.ops("respond")), ("needs_clarification", []))
                seam.answer("respond", F.responded("t5", "q1", "approve", sequence=141))
                done = t3.answer("Yes.", 1)
                self.assertEqual([c[2:] for c in seam.ops("respond")], [("t5", "q1", "approve")])
                self.assertEqual(done.acts[0].kind, S.RESPONDED)

    def test_a_second_draft_says_only_the_kind_of_request(self):
        t3 = worded(tasks_over(self, self.seam()), FakeText(), None)
        said = act(S.NEEDS_YOU, thread="Add a clamp helper", need="command_approval", request="It wants to run tests.")
        update = L.Update("k1", (said,), "completed", thread_id="t7")
        t3.say(update)
        self.assertIn("request", update.acts[0].slots)
        update.tries, update.refused = 1, ("It wants to run tests.",)
        t3.say(update)
        self.assertEqual(update.refused, ())
        self.assertEqual(update.acts[0].slots, {"thread": "Add a clamp helper", "need": "command_approval"})

    def test_a_tool_input_request_goes_to_the_app_by_its_source_and_is_told_once_then_only_said_to_still_wait(self):
        seam = self.seam(pending=F.need("q1", "Which repository?", source=T.NeedSource.MCP_ELICITATION))
        t3 = worded(tasks_over(self, seam), FakeText(), FakeGate(0.02))
        t3.begin_call()
        first = t3.about("k1", APPROVE, "I approve.", 0)
        self.assertEqual(first.acts, (act(S.NEEDS_THE_APP, thread="Add a clamp helper", decision="approve",
                                          need="tool_input", prompt="Which repository?"),),
                         "the request's own text goes with it, for a gated description to replace")
        t3.spoke(first)
        again = t3.about("k2", APPROVE, "Permission granted.", 1)
        t3.say(again)
        self.assertEqual(again.acts[0].slots, {"thread": "Add a clamp helper", "decision": "approve",
                                               "need": "tool_input", "again": True})
        self.assertIsNone(t3.answer("Yes.", 2))
        self.assertEqual(seam.ops("respond"), [])
        self.assertEqual(tasks_over(self, seam).about("k1", DENY, "No.", 0).acts[0].kind, S.CONFIRM_RESPOND,
                         "a denial needs no description, whatever the request is")

    def test_a_tool_permission_is_asked_with_its_description_when_one_passed_and_by_its_name_when_none_did(self):
        for gate, slots in ((FakeGate(0.02), {"summary": FakeText.GIST}),
                            (FakeGate(0.4), {"tool": "mcp__notes__list_pages"})):
            seam = self.seam(pending=F.need("q1", "mcp__notes__list_pages", source=T.NeedSource.PERMISSION))
            t3 = worded(tasks_over(self, seam), FakeText(), gate)
            update = t3.about("k1", APPROVE, "I approve.", 0)
            t3.spoke(update)
            self.assertEqual(update.acts[0].slots, {"thread": "Add a clamp helper", "decision": "approve",
                                                    "need": "permission", "tool": "mcp__notes__list_pages"})
            t3.say(update)
            self.assertEqual(update.acts[0].slots, {"thread": "Add a clamp helper", "decision": "approve",
                                                    "need": "permission", **slots})
            seam.answer("respond", F.responded("t5", "q1", "approve", sequence=141))
            t3.answer("Yes.", 1)
            self.assertEqual([c[2:] for c in seam.ops("respond")], [("t5", "q1", "approve")])

    def test_every_approval_the_seam_can_answer_is_offered_and_a_yes_answers_that_request(self):
        for source, prompt, need in ((T.NeedSource.COMMAND, "pnpm test", "command_approval"),
                                     (T.NeedSource.FILE_CHANGE, "Rename a helper in lib/users.ts", "file_change"),
                                     (T.NeedSource.PERMISSION, "WebFetch", "permission"),
                                     (T.NeedSource.FILE_READ, "notes.md", "file_read")):
            with self.subTest(source=source):
                seam = self.seam(pending=F.need("q1", prompt, source=source))
                t3 = tasks_over(self, seam)
                update = t3.about("k1", APPROVE, "I approve.", 0)
                t3.spoke(update)
                self.assertEqual((update.acts[0].kind, update.acts[0].slots["need"], update.status),
                                 (S.CONFIRM_RESPOND, need, "needs_clarification"))
                seam.answer("respond", F.responded("t5", "q1", "approve", sequence=141))
                t3.answer("Yes.", 1)
                self.assertEqual([c[2:] for c in seam.ops("respond")], [("t5", "q1", "approve")])

    def test_a_request_replaced_or_resolved_after_the_kind_only_question_is_not_answered_by_the_yes(self):
        for pending, then in ((F.need("q2", "WebFetch", source=T.NeedSource.PERMISSION), S.CONFIRM_RESPOND),
                              (None, S.NOTHING_PENDING)):
            with self.subTest(replaced=pending is not None):
                seam = self.seam(pending=F.need("q1", "Bash", source=T.NeedSource.PERMISSION))
                t3 = tasks_over(self, seam)
                t3.spoke(t3.about("k1", APPROVE, "I approve.", 0))
                seam.read = F.state(thread="t5", title="Add a clamp helper", as_of=150,
                                    activity=T.ThreadActivity.WAITING_ON_YOU if pending else T.ThreadActivity.WORKING,
                                    pending=pending)
                update = t3.answer("Yes.", 1)
                self.assertEqual((update.acts[0].kind, seam.ops("respond")), (then, []))

    def test_a_free_line_that_a_request_waits_in_the_app_is_supported_by_the_facts(self):
        seam = self.seam(pending=F.need("q1", "Which repository?", source=T.NeedSource.MCP_ELICITATION))
        t3 = tasks_over(self, seam)
        t3.follow.ensure(0)
        t3.spoke(L.Update("k1", (act(S.NEEDS_YOU, thread="Add a clamp helper", need="tool_input"),), "live",
                          "needs_you", "t5"))
        _, facts = t3.claim_facts()
        self.assertEqual({k: facts["waiting_on_the_person"][k] for k in ("approved_by_voice", "approved_in")},
                         {"approved_by_voice": False, "approved_in": "the T3 app"})

    def test_a_denial_names_the_thread_and_neither_describes_the_request_nor_hands_its_prompt_to_the_writer(self):
        seam = self.seam(pending=F.need("q1", "printf 'x' > .probe.txt"))
        text = FakeText()
        t3 = worded(tasks_over(self, seam), text)
        update = t3.about("k1", DENY, "No, do not allow that.", 0)
        t3.say(update)
        self.assertEqual(update.acts, (act(S.CONFIRM_RESPOND, thread="Add a clamp helper", decision="deny",
                                           need="command_approval"),))
        self.assertFalse([m for m in text.seen if ".probe.txt" in m["content"]], "no model was shown the command")

    def test_a_request_with_nothing_stored_is_asked_by_its_kind_with_no_text_and_a_yes_answers_it(self):
        seam = F.FakeSeam(read=F.state(thread="t5", title="Add a clamp helper", as_of=140,
                                       activity=T.ThreadActivity.WAITING_ON_YOU, pending_detailed=False,
                                       pending=F.need("q1", "It wants your approval to run a command.")))
        seam.listing = waiting_listing(("t5", "Add a clamp helper"))
        t3 = worded(tasks_over(self, seam), FakeText(), FakeGate(0.02))
        update = t3.about("k1", APPROVE, "I approve.", 0)
        t3.spoke(update)
        t3.say(update)
        self.assertEqual(update.acts, (act(S.CONFIRM_RESPOND, thread="Add a clamp helper", decision="approve",
                                           need="command_approval"),), "nothing stored to describe")
        self.assertIsNone(t3.live_question().prompt)
        seam.answer("respond", F.responded("t5", "q1", "approve", sequence=141))
        t3.answer("Yes.", 1)
        self.assertEqual([c[2:] for c in seam.ops("respond")], [("t5", "q1", "approve")])

    def test_denying_a_request_with_nothing_stored_is_still_confirmed_because_nothing_runs(self):
        seam = F.FakeSeam(read=F.state(thread="t5", title="Add a clamp helper", as_of=140,
                                       activity=T.ThreadActivity.WAITING_ON_YOU, pending_detailed=False,
                                       pending=F.need("q1", "It wants your approval to run a command.")))
        seam.listing = waiting_listing(("t5", "Add a clamp helper"))
        update = tasks_over(self, seam).about("k1", DENY, "No, do not allow that.", 0)
        self.assertEqual((update.acts[0].kind, update.acts[0].slots["decision"]), (S.CONFIRM_RESPOND, "deny"))

    def test_a_request_that_became_a_question_before_the_yes_is_read_out_and_not_answered(self):
        seam, t3, _ = self.asked()
        seam.read = F.state(thread="t5", title="Add a clamp helper", as_of=150,
                            activity=T.ThreadActivity.WAITING_ON_YOU,
                            pending=F.need("q2", "Which fixture?", kind=T.PendingKind.QUESTION,
                                           source=T.NeedSource.USER_INPUT))
        update = t3.answer("Yes.", 1)
        self.assertEqual((update.acts[0].kind, seam.ops("respond")), (S.THREAD_STATUS, []))

    def test_a_yes_approves_the_request_that_was_named_and_the_line_reports_what_t3_returned(self):
        seam, t3, _ = self.asked()
        seam.answer("respond", F.responded("t5", "q1", "approve", sequence=141))
        update = t3.answer("Yes.", 1)
        self.assertEqual([c[2:] for c in seam.ops("respond")], [("t5", "q1", "approve")])
        self.assertEqual(update.acts, (act(S.RESPONDED, thread="Add a clamp helper", decision="approve",
                                           need="command_approval"),))
        self.assertEqual((update.status, update.sequences), ("completed", (141,)))

    def test_denying_works_as_approving_does(self):
        seam, t3, update = self.asked(DENY)
        self.assertEqual(update.acts[0].slots["decision"], "deny")
        seam.answer("respond", F.responded("t5", "q1", "deny", sequence=141))
        done = t3.answer("Yes.", 1)
        self.assertEqual([c[2:] for c in seam.ops("respond")], [("t5", "q1", "deny")])
        self.assertEqual(done.acts[0].slots["decision"], "deny")

    def test_a_no_or_an_unrelated_reply_answers_nothing(self):
        for reply in ("No.", "What do you mean?", "Hold on."):
            with self.subTest(reply=reply):
                seam, t3, _ = self.asked()
                t3.answer(reply, 1)
                self.assertEqual(seam.ops("respond"), [])

    def test_a_request_that_changed_before_the_yes_is_asked_about_again_and_not_answered(self):
        seam, t3, _ = self.asked()
        seam.read = F.state(thread="t5", title="Add a clamp helper", as_of=150, activity=T.ThreadActivity.WAITING_ON_YOU,
                            pending=F.need("q2", "Change the config file?", source=T.NeedSource.FILE_CHANGE))
        again = t3.answer("Yes.", 1)
        self.assertEqual(seam.ops("respond"), [])
        self.assertEqual(again.acts[0].kind, S.CONFIRM_RESPOND)
        self.assertEqual(again.acts[0].slots["need"], "file_change")

    def test_a_request_whose_content_changed_under_the_same_id_is_asked_about_again_and_not_answered(self):
        seam, t3, _ = self.asked()
        seam.read = F.state(thread="t5", title="Add a clamp helper", as_of=150, activity=T.ThreadActivity.WAITING_ON_YOU,
                            pending=F.need("q1", "Run the formatter and delete dist?"))
        again = t3.answer("Yes.", 1)
        self.assertEqual(seam.ops("respond"), [])
        self.assertEqual(again.acts[0].kind, S.CONFIRM_RESPOND)
        self.assertEqual((t3.live_question().request_id, t3.live_question().prompt),
                         ("q1", "Run the formatter and delete dist?"))

    def test_a_request_that_is_gone_before_the_yes_says_nothing_is_waiting(self):
        seam, t3, _ = self.asked()
        seam.read = F.state(thread="t5", title="Add a clamp helper", as_of=150, activity=T.ThreadActivity.WORKING)
        update = t3.answer("Yes.", 1)
        self.assertEqual((seam.ops("respond"), update.acts), ([], (act(S.NOTHING_PENDING, thread="Add a clamp helper"),)))

    def test_with_no_thread_waiting_nothing_is_confirmed_or_answered(self):
        seam = F.FakeSeam()
        seam.listing = listing(("t5", "Add a clamp helper"))
        update = tasks_over(self, seam).about("k1", APPROVE, "I approve.", 0)
        self.assertEqual((update.acts, seam.ops("respond")), ((act(S.NOTHING_PENDING),), []))

    def test_a_thread_waiting_on_a_question_is_read_out_and_not_approved(self):
        seam = self.seam(pending=F.need("q1", "Which fixture?", kind=T.PendingKind.QUESTION,
                                        source=T.NeedSource.USER_INPUT))
        update = tasks_over(self, seam).about("k1", APPROVE, "I approve.", 0)
        self.assertEqual(update.acts[0].kind, S.THREAD_STATUS)
        self.assertEqual(update.acts[0].slots["need"], "question")
        self.assertEqual(seam.ops("respond"), [])

    def test_several_threads_waiting_ask_which_and_the_answer_is_still_confirmed(self):
        seam = self.seam(("t5", "Add a clamp helper"), ("t6", "Fix the flaky ASR test"))
        decider = F.Reader({"The ASR one.": ("other", "Fix the flaky ASR test")},
                           {"I approve.": {"unclear": 0.4, "t5": 0.3, "t6": 0.3}})
        t3 = tasks_over(self, seam, decider=decider)
        update = t3.about("k1", APPROVE, "I approve.", 0)
        self.assertEqual(update.acts[0].kind, S.ASK_WHICH)
        t3.spoke(update)
        seam.read = F.state(thread="t6", title="Fix the flaky ASR test", as_of=150,
                            activity=T.ThreadActivity.WAITING_ON_YOU, pending=F.need("q9", "Run the tests?"))
        confirm = t3.answer("The ASR one.", 1)
        self.assertEqual((confirm.acts[0].kind, confirm.acts[0].slots["thread"]),
                         (S.CONFIRM_RESPOND, "Fix the flaky ASR test"))
        self.assertEqual(seam.ops("respond"), [], "a choice is not a yes")

    def test_two_threads_with_one_title_are_never_offered_for_an_answer(self):
        seam = self.seam(("t5", "Add a clamp helper"), ("t6", "Add a clamp helper"))
        update = tasks_over(self, seam).about("k1", APPROVE, "I approve.", 0)
        self.assertEqual((update.acts[0].kind, seam.ops("respond")), (S.SAME_TITLE, []))

    def test_a_refusal_is_reported_as_t3s_and_a_dead_seam_as_unreachable(self):
        for failure, kind in ((F.refusal("invalid_request", "That request is not waiting any more."), S.REFUSED),
                              (F.unavailable(), S.UNREACHABLE)):
            with self.subTest(kind=kind):
                seam, t3, _ = self.asked()
                seam.answer("respond", failure)
                update = t3.answer("Yes.", 1)
                self.assertEqual(update.acts[0].kind, kind)
                self.assertEqual(update.status, "failed")

    def test_one_confirmation_answers_one_request_and_a_second_yes_answers_nothing(self):
        seam, t3, _ = self.asked()
        seam.answer("respond", F.responded("t5", "q1", "approve"))
        t3.answer("Yes.", 1)
        self.assertIsNone(t3.answer("Yes.", 2))
        self.assertEqual(len(seam.ops("respond")), 1)

    def test_a_retry_of_the_journaled_answer_sends_the_same_request_id(self):
        seam, t3, _ = self.asked()
        seam.answer("respond", F.unavailable(), F.responded("t5", "q1", "approve"))
        t3.answer("Yes.", 1)
        task = next(t for t in t3.follow.journal.tasks.values() if t.kind is Kind.RESPOND)
        t3.follow.respond(task, 2)
        ids = [c[1] for c in seam.ops("respond")]
        self.assertEqual((len(ids), ids[0] == ids[1] == task.link.respond["request_id"]), (2, True))

    def test_a_restart_never_answers_for_a_confirmation_nobody_is_there_for(self):
        seam, t3, _ = self.asked()
        seam.answer("respond", F.unavailable())
        t3.answer("Yes.", 1)
        task = next(t for t in t3.follow.journal.tasks.values() if t.kind is Kind.RESPOND)
        task.status = Status.UNSTARTED
        t3.follow.resume(3)
        self.assertEqual((task.status, len(seam.ops("respond"))), (Status.FAILED, 1))

    def test_a_second_segment_of_the_utterance_that_asked_is_part_of_it_and_asks_nothing_more(self):
        seam = self.seam()
        t3 = tasks_over(self, seam)
        t3.about("conv_turn_001:task_1", APPROVE, "Go ahead", 0)
        self.assertIsNotNone(t3.asking("conv_turn_001:"), "the next segment of this turn is covered by that question")
        self.assertIsNone(t3.asking("conv_turn_002:"), "a later turn is a new request")

    def test_the_tools_are_offered_only_while_a_thread_waits_and_the_decider_is_shown_what_for(self):
        base = SimpleNamespace(choices=lambda: {"weather": "w", "none": "n"})
        waiting = [{"thread": "Add a clamp helper", "asks_for": "approval to run a command"}]
        registry = T3Registry(base, lambda: [])
        self.assertTrue({APPROVE, DENY}.isdisjoint(registry.choices()))
        registry = T3Registry(base, lambda: waiting)
        offered = registry.choices()
        self.assertTrue({APPROVE, DENY} <= offered.keys())
        self.assertIn("Add a clamp helper asks for approval to run a command.", offered[APPROVE])
        self.assertEqual(registry.approvals, waiting)

    def test_the_pending_requests_the_decider_sees_are_approvals_the_voice_can_answer(self):
        seam = self.seam(("t5", "Add a clamp helper"))
        t3 = tasks_over(self, seam)
        t3.follow.ensure(0)
        self.assertEqual(t3.pending_requests(), [{"kind": "approval", "thread": "Add a clamp helper",
                                                   "asks_for": "approval to run a command"}])
        seam.read = F.state(thread="t5", title="Add a clamp helper", activity=T.ThreadActivity.WAITING_ON_YOU,
                            pending=F.need("q1", "Which?", kind=T.PendingKind.QUESTION, source=T.NeedSource.USER_INPUT))
        self.assertEqual(t3.pending_requests(), [])


if __name__ == "__main__":
    unittest.main()


class Answer(unittest.TestCase):
    """Answering what a thread asks: the options are chosen by the decider, the answers are confirmed back with the
    thread, a request with several questions is asked one at a time and answered together, and nothing is sent for a
    request that was not the one named."""

    ASKS = (F.question("db", "Which database should it use?", ("Postgres", "SQLite")),)
    TWO = (*ASKS, F.question("name", "What should the table be called?", ("users", "accounts"), own_words=True))

    def need(self, questions, request="q1"):
        return F.need(request, "Which database should it use?", kind=T.PendingKind.QUESTION,
                      source=T.NeedSource.USER_INPUT, questions=questions)

    def state(self, questions, request="q1", thread="t5", title="Add a clamp helper", **more):
        return F.state(thread=thread, title=title, as_of=140, activity=T.ThreadActivity.WAITING_ON_YOU,
                       pending=self.need(questions, request), **more)

    def seam(self, questions=None, *rows):
        seam = F.FakeSeam(read=self.state(self.ASKS if questions is None else questions))
        seam.listing = waiting_listing(*(rows or (("t5", "Add a clamp helper"),)))
        return seam

    def asked(self, words="Postgres.", choosing=None, questions=None, seam=None):
        seam = seam or self.seam(questions)
        decider = F.Reader(READINGS, choosing={words: 0, **(choosing or {})})
        t3 = tasks_over(self, seam, decider=decider)
        update = t3.about("k1", ANSWER, words, 0)
        t3.spoke(update)
        return seam, t3, update

    def sent(self, seam):
        return [c[2:] for c in seam.ops("answer_question")]

    def test_the_caller_is_asked_to_confirm_the_option_the_decider_chose_naming_the_thread_and_nothing_is_sent(self):
        seam, t3, update = self.asked()
        self.assertEqual(update.acts, (act(S.CONFIRM_ANSWER, thread="Add a clamp helper",
                                           questions=["Which database should it use?"], answers=["Postgres"]),))
        self.assertEqual((update.status, self.sent(seam)), ("needs_clarification", []))

    def test_asking_how_a_thread_is_going_that_waits_on_a_question_tells_the_question_and_its_options(self):
        seam = self.seam(self.TWO)
        sure = F.Reader(READINGS, {"How is the clamp helper thread going?": {"t5": 0.95}})
        t3 = tasks_over(self, seam, decider=sure)
        update = t3.about("k1", ASK, "How is the clamp helper thread going?", 0)
        self.assertEqual(update.acts, (act(S.ASK_QUESTION, thread="Add a clamp helper",
                                           question="Which database should it use?", options=["Postgres", "SQLite"],
                                           number=1, count=2),))
        self.assertEqual(self.sent(seam), [])

    def test_the_decider_chooses_among_the_options_it_was_given_and_the_callers_own_words(self):
        seam, t3, _ = self.asked()
        question, options, reply, own_words = t3.decider.chosen[0]
        self.assertEqual((question, [label for label, _ in options], reply, own_words),
                         ("Which database should it use?", ["Postgres", "SQLite"], "Postgres.", False))

    def test_a_yes_sends_the_confirmed_option_to_the_request_that_was_named_and_says_what_t3_recorded(self):
        seam, t3, _ = self.asked()
        seam.answer("answer_question", F.answered("t5", "q1", (("db", "Postgres"),), sequence=141))
        update = t3.answer("Yes.", 1)
        self.assertEqual(self.sent(seam), [("t5", "q1", [{"questionId": "db", "kind": "option", "text": "Postgres"}])])
        self.assertEqual(update.acts, (act(S.ANSWERED, thread="Add a clamp helper", answers=["Postgres"]),))
        self.assertEqual((update.status, update.sequences), ("completed", (141,)))

    def test_the_callers_own_words_are_sent_only_where_the_question_takes_them(self):
        takes = (F.question("name", "What should the table be called?", ("users", "accounts"), own_words=True),)
        seam, t3, update = self.asked("Call it orders.", {"Call it orders.": OWN_WORDS}, takes)
        self.assertEqual(update.acts[0].slots["answers"], ["Call it orders."])
        seam.answer("answer_question", F.answered("t5", "q1", (("name", "Call it orders."),)))
        t3.answer("Yes.", 1)
        self.assertEqual(self.sent(seam), [("t5", "q1", [{"questionId": "name", "kind": "own_words",
                                                            "text": "Call it orders."}])])
        seam, t3, update = self.asked("Use Mongo.", {"Use Mongo.": OWN_WORDS})
        self.assertEqual(update.acts[0].kind, S.ASK_QUESTION, "the question takes an option only: it is asked again")
        self.assertEqual(self.sent(seam), [])

    def test_the_callers_own_words_too_long_to_say_back_are_not_sent(self):
        takes = (F.question("name", "What should the table be called?", (), own_words=True),)
        long = "Call it " + "very " * 60 + "long."
        seam, t3, update = self.asked(long, {long: OWN_WORDS}, takes)
        self.assertEqual((update.acts[0].kind, self.sent(seam)), (S.ASK_QUESTION, []))

    def test_words_that_fit_no_option_are_asked_again_once_and_then_left_to_the_app(self):
        seam, t3, first = self.asked("Hmm, maybe.", {"Hmm, maybe.": UNCLEAR, "Not sure.": UNCLEAR, "Dunno.": UNCLEAR})
        self.assertEqual((first.acts[0].kind, "restated" in first.acts[0].slots), (S.ASK_QUESTION, False))
        again = t3.answer("Not sure.", 1)
        self.assertEqual((again.acts[0].kind, again.acts[0].slots["restated"]), (S.ASK_QUESTION, "unheard"))
        t3.spoke(again)
        app = t3.answer("Dunno.", 2)
        self.assertEqual(app.acts, (act(S.ANSWER_IN_APP, thread="Add a clamp helper"),))
        self.assertEqual((t3.live_question(), self.sent(seam)), (None, []))

    def test_a_reply_that_answers_nothing_drops_the_question_and_sends_nothing(self):
        seam, t3, first = self.asked("Hmm.", {"Hmm.": UNCLEAR})
        self.assertIsNone(t3.answer("What time is it?", 1))
        self.assertEqual((t3.live_question(), self.sent(seam)), (None, []))

    def test_an_option_the_decider_is_not_sure_of_is_never_taken_for_an_answer(self):
        seam, t3, update = self.asked("Maybe Postgres.", {"Maybe Postgres.": Chosen("option_01", {"option_01": 0.55})})
        self.assertEqual(update.acts[0].kind, S.ASK_QUESTION)
        self.assertEqual(self.sent(seam), [])

    def test_with_no_decider_the_question_is_asked_and_nothing_is_ever_sent(self):
        seam = self.seam()
        t3 = tasks_over(self, seam, decider=F.Agree())
        update = t3.about("k1", ANSWER, "Postgres.", 0)
        t3.spoke(update)
        self.assertEqual(update.acts[0].kind, S.ASK_QUESTION)
        t3.answer("Postgres.", 1)
        self.assertEqual(self.sent(seam), [])

    def test_a_request_with_two_questions_is_asked_one_at_a_time_and_answered_together(self):
        seam, t3, first = self.asked("Postgres.", {"Call it users.": 0}, self.TWO)
        self.assertEqual(first.acts, (act(S.ASK_QUESTION, thread="Add a clamp helper",
                                          question="What should the table be called?", options=["users", "accounts"],
                                          own_words=True, number=2, count=2),))
        t3.spoke(first)
        confirm = t3.answer("Call it users.", 1)
        self.assertEqual(confirm.acts[0].slots["answers"], ["Postgres", "users"])
        self.assertEqual(self.sent(seam), [], "nothing goes until every answer is confirmed")
        t3.spoke(confirm)
        seam.answer("answer_question", F.answered("t5", "q1", (("db", "Postgres"), ("name", "users"))))
        done = t3.answer("Yes.", 2)
        self.assertEqual(self.sent(seam), [("t5", "q1", [{"questionId": "db", "kind": "option", "text": "Postgres"},
                                                          {"questionId": "name", "kind": "option", "text": "users"}])])
        self.assertEqual(done.acts[0].slots["answers"], ["Postgres", "users"])

    def test_a_no_to_the_confirmation_sends_nothing_and_is_told(self):
        seam, t3, _ = self.asked()
        update = t3.answer("No.", 1)
        self.assertEqual(update.acts, (act(S.CANCELLED, op="answer", thread="Add a clamp helper"),))
        self.assertEqual(self.sent(seam), [])

    def test_a_reply_that_is_not_a_yes_to_the_confirmation_sends_nothing(self):
        for reply in ("What do you mean?", "Hold on."):
            with self.subTest(reply=reply):
                seam, t3, _ = self.asked()
                self.assertIsNone(t3.answer(reply, 1))
                self.assertEqual(self.sent(seam), [])

    def test_a_request_that_changed_before_the_yes_is_asked_about_again_and_nothing_is_sent(self):
        seam, t3, _ = self.asked()
        seam.read = self.state((F.question("cache", "Which cache should it use?", ("Redis", "None")),), request="q2")
        again = t3.answer("Yes.", 1)
        self.assertEqual(self.sent(seam), [])
        self.assertEqual((again.acts[0].kind, again.acts[0].slots["restated"], again.acts[0].slots["options"]),
                         (S.ASK_QUESTION, "changed", ["Redis", "None"]))

    def test_the_same_request_with_other_options_is_not_the_one_that_was_named(self):
        seam, t3, _ = self.asked()
        seam.read = self.state((F.question("db", "Which database should it use?", ("Postgres", "Mongo")),))
        again = t3.answer("Yes.", 1)
        self.assertEqual((again.acts[0].slots["restated"], self.sent(seam)), ("changed", []))

    def test_a_request_gone_before_the_yes_says_nothing_is_waiting_and_sends_nothing(self):
        seam, t3, _ = self.asked()
        seam.read = F.state(thread="t5", title="Add a clamp helper", as_of=150, activity=T.ThreadActivity.WORKING)
        update = t3.answer("Yes.", 1)
        self.assertEqual((update.acts, self.sent(seam)), ((act(S.NOTHING_PENDING, thread="Add a clamp helper"),), []))

    def test_a_question_the_voice_cannot_ask_is_left_to_the_app_and_nothing_is_asked(self):
        seam = self.seam(())
        t3 = tasks_over(self, seam, decider=F.Reader(READINGS, choosing={"Postgres.": 0}))
        update = t3.about("k1", ANSWER, "Postgres.", 0)
        self.assertEqual(update.acts, (act(S.ANSWER_IN_APP, thread="Add a clamp helper"),))
        self.assertEqual((update.status, t3.live_question(), t3.decider.chosen), ("completed", None, []))

    def test_a_thread_waiting_on_an_approval_is_read_out_and_not_answered(self):
        seam = F.FakeSeam(read=F.state(thread="t5", title="Add a clamp helper", as_of=140,
                                       activity=T.ThreadActivity.WAITING_ON_YOU, pending=F.need("q1", "Run it?")))
        seam.listing = waiting_listing(("t5", "Add a clamp helper"))
        update = tasks_over(self, seam, decider=F.Reader(READINGS, choosing={"Postgres.": 0})).about(
            "k1", ANSWER, "Postgres.", 0)
        self.assertEqual((update.acts[0].kind, self.sent(seam)), (S.THREAD_STATUS, []))

    def test_a_request_only_the_app_can_take_is_read_out_as_that_and_never_answered(self):
        for source in (T.NeedSource.SECRET_REQUEST, T.NeedSource.LINK_REQUEST, T.NeedSource.CARD):
            with self.subTest(source=source.value):
                seam = F.FakeSeam(read=F.state(thread="t5", title="Add a clamp helper", as_of=140,
                                               activity=T.ThreadActivity.WAITING_ON_YOU,
                                               pending=F.need("c1", "It needs something from you in the app.",
                                                              kind=T.PendingKind.IN_APP, source=source)))
                seam.listing = waiting_listing(("t5", "Add a clamp helper"))
                update = tasks_over(self, seam, decider=F.Reader(READINGS, choosing={"Postgres.": 0})).about(
                    "k1", ANSWER, "Postgres.", 0)
                self.assertEqual((update.acts[0].kind, update.acts[0].slots["need"], self.sent(seam)),
                                 (S.THREAD_STATUS, L.need_of(T.PendingKind.IN_APP, source), []))

    def test_with_no_thread_waiting_nothing_is_asked_or_answered(self):
        seam = F.FakeSeam()
        seam.listing = listing(("t5", "Add a clamp helper"))
        update = tasks_over(self, seam).about("k1", ANSWER, "Postgres.", 0)
        self.assertEqual((update.acts, self.sent(seam)), ((act(S.NOTHING_PENDING),), []))

    def test_only_the_thread_waiting_on_a_question_is_considered_when_several_wait(self):
        approval = F.state(thread="t5", title="Add a clamp helper", as_of=140, activity=T.ThreadActivity.WAITING_ON_YOU,
                           pending=F.need("q1", "Run it?"))
        asking = self.state(self.ASKS, thread="t6", title="Fix the flaky ASR test")
        seam = self.seam(None, ("t5", "Add a clamp helper"), ("t6", "Fix the flaky ASR test"))
        seam.read = asking
        seam.answer("read", approval, asking)
        t3 = tasks_over(self, seam, decider=F.Reader(READINGS, choosing={"Postgres.": 0}))
        update = t3.about("k1", ANSWER, "Postgres.", 0)
        self.assertEqual((update.acts[0].kind, update.acts[0].slots["thread"]),
                         (S.CONFIRM_ANSWER, "Fix the flaky ASR test"))

    def waiting_two(self, picking, choosing):
        seam = self.seam(None, ("t5", "Add a clamp helper"), ("t6", "Fix the flaky ASR test"))
        asking_t5 = self.state(self.ASKS, thread="t5", title="Add a clamp helper")
        asking_t6 = self.state(self.ASKS, thread="t6", title="Fix the flaky ASR test")
        seam.read = asking_t6
        seam.answer("read", asking_t5, asking_t6)
        decider = F.Reader(READINGS, picking, choosing)
        return seam, decider, tasks_over(self, seam, decider=decider)

    def test_a_thread_the_caller_names_wins_over_the_one_the_call_last_spoke_about(self):
        words = "Answer the ASR one with SQLite."
        seam, decider, t3 = self.waiting_two({words: {"t6": 0.95}}, {words: 1})
        t3.spoken_id = "t5"
        update = t3.about("k1", ANSWER, words, 0)
        self.assertEqual((update.acts[0].kind, update.acts[0].slots["thread"], update.acts[0].slots["answers"]),
                         (S.CONFIRM_ANSWER, "Fix the flaky ASR test", ["SQLite"]))
        self.assertEqual(decider.answering, [words], "the decider chose the thread, told the words are an answer")
        self.assertEqual(self.sent(seam), [])

    def test_with_several_questions_waiting_and_no_thread_named_it_asks_which_even_after_one_was_spoken_about(self):
        """"The second one" picked the second thread of the listing once, and a yes sent the answer to the wrong one."""
        words = "The second one."
        seam, decider, t3 = self.waiting_two({words: {"unclear": 0.9}}, {words: 1})
        t3.spoken_id = "t5"
        update = t3.about("k1", ANSWER, words, 0)
        self.assertEqual(update.acts[0].kind, S.ASK_WHICH)
        self.assertEqual(self.sent(seam), [])

    def test_two_threads_waiting_on_questions_ask_which_and_the_words_are_kept_for_the_one_chosen(self):
        seam = self.seam(None, ("t5", "Add a clamp helper"), ("t6", "Fix the flaky ASR test"))
        decider = F.Reader({"The ASR one.": ("other", "Fix the flaky ASR test")},
                           {"Postgres.": {"unclear": 0.4, "t5": 0.3, "t6": 0.3}}, {"Postgres.": 0})
        t3 = tasks_over(self, seam, decider=decider)
        update = t3.about("k1", ANSWER, "Postgres.", 0)
        self.assertEqual(update.acts[0].kind, S.ASK_WHICH)
        t3.spoke(update)
        seam.read = self.state(self.ASKS, thread="t6", title="Fix the flaky ASR test")
        confirm = t3.answer("The ASR one.", 1)
        self.assertEqual((confirm.acts[0].kind, confirm.acts[0].slots["thread"], confirm.acts[0].slots["answers"]),
                         (S.CONFIRM_ANSWER, "Fix the flaky ASR test", ["Postgres"]))
        self.assertEqual(self.sent(seam), [], "a choice of thread is not a yes")

    def test_two_threads_with_one_title_are_never_offered_for_an_answer(self):
        seam = self.seam(None, ("t5", "Add a clamp helper"), ("t6", "Add a clamp helper"))
        update = tasks_over(self, seam, decider=F.Reader(READINGS, choosing={"Postgres.": 0})).about(
            "k1", ANSWER, "Postgres.", 0)
        self.assertEqual((update.acts[0].kind, self.sent(seam)), (S.SAME_TITLE, []))

    def test_a_refusal_is_reported_as_t3s_and_a_dead_seam_as_unreachable(self):
        for failure, kind in ((F.refusal("invalid_request", "That request is not waiting any more."), S.REFUSED),
                              (F.unavailable(), S.UNREACHABLE)):
            with self.subTest(kind=kind):
                seam, t3, _ = self.asked()
                seam.answer("answer_question", failure)
                update = t3.answer("Yes.", 1)
                self.assertEqual((update.acts[0].kind, update.status), (kind, "failed"))

    def test_one_confirmation_answers_one_request_and_a_second_yes_answers_nothing(self):
        seam, t3, _ = self.asked()
        seam.answer("answer_question", F.answered("t5", "q1", (("db", "Postgres"),)))
        t3.answer("Yes.", 1)
        self.assertIsNone(t3.answer("Yes.", 2))
        self.assertEqual(len(seam.ops("answer_question")), 1)

    def test_a_retry_of_the_journaled_answer_sends_the_same_request_id_and_the_same_answers(self):
        seam, t3, _ = self.asked()
        seam.answer("answer_question", F.unavailable(), F.answered("t5", "q1", (("db", "Postgres"),)))
        t3.answer("Yes.", 1)
        task = next(t for t in t3.follow.journal.tasks.values() if t.kind is Kind.ANSWER)
        t3.follow.answer(task, 2)
        calls = seam.ops("answer_question")
        self.assertEqual((len(calls), calls[0][1] == calls[1][1] == task.link.answer["request_id"],
                          calls[0][2:] == calls[1][2:]), (2, True, True))

    def test_the_options_are_chosen_off_the_t3_lock(self):
        class Probe(F.Reader):
            held = None

            def chooses(self, question, options, reply, own_words=False):
                got = []
                worker = threading.Thread(target=lambda: got.append(t3.lock.acquire(timeout=1)) or t3.lock.release())
                worker.start()
                worker.join()
                Probe.held = not got[0]
                return super().chooses(question, options, reply, own_words)

        seam = self.seam()
        t3 = tasks_over(self, seam, decider=Probe(READINGS, choosing={"Postgres.": 0}))
        t3.about("k1", ANSWER, "Postgres.", 0)
        self.assertIs(Probe.held, False, "another thread could take the lock while the decider chose")

    def test_a_second_segment_of_the_utterance_that_answered_is_part_of_it(self):
        seam = self.seam()
        t3 = tasks_over(self, seam, decider=F.Reader(READINGS, choosing={"Postgres": 0}))
        t3.about("conv_turn_001:task_1", ANSWER, "Postgres", 0)
        self.assertIsNotNone(t3.asking("conv_turn_001:"))
        self.assertIsNone(t3.asking("conv_turn_002:"))

    def test_the_tool_is_offered_only_while_a_thread_waits_on_a_question_and_the_decider_is_shown_it(self):
        base = SimpleNamespace(choices=lambda: {"weather": "w", "none": "n"})
        waiting = [{"kind": "question", "thread": "Add a clamp helper", "question": "Which database should it use?",
                    "options": ["Postgres", "SQLite"]}]
        self.assertNotIn(ANSWER, T3Registry(base, lambda: []).choices())
        registry = T3Registry(base, lambda: waiting)
        offered = registry.choices()
        self.assertIn(ANSWER, offered)
        self.assertTrue({APPROVE, DENY}.isdisjoint(offered), "no approval waits")
        self.assertIn("Add a clamp helper asks: Which database should it use? The options are Postgres, SQLite.",
                      offered[ANSWER])
        self.assertEqual((registry.questions, registry.approvals), (waiting, []))

    def test_the_pending_requests_the_decider_sees_include_questions_the_voice_can_ask(self):
        seam = self.seam()
        t3 = tasks_over(self, seam)
        t3.follow.ensure(0)
        self.assertEqual(t3.pending_requests(), [{"kind": "question", "thread": "Add a clamp helper",
                                                   "question": "Which database should it use?",
                                                   "options": ["Postgres", "SQLite"]}])
        seam.read = self.state(())
        self.assertEqual(t3.pending_requests(), [])


class NewsBeforeTheCall(unittest.TestCase):
    """News queued before a call is held, not read out when it opens; what a thread waits on the caller for now is read
    from T3 and raised; the held news answers a question about its thread."""

    def queue(self, t3, thread, said, sequence=100):
        update = L.Update("k", (said,), "live", "x", thread, (sequence,))
        t3.follow.journal.stamp(update)
        t3.follow.outbox.append(update)
        t3.follow.journal.pending_lines.append(update)
        return update

    def test_a_need_queued_before_a_later_line_is_still_raised_from_the_thread_as_it_is_now(self):
        seam = F.FakeSeam(read=F.state(thread="t1", title="Tidy the Save Slots", as_of=140,
                                       activity=T.ThreadActivity.WAITING_ON_YOU, pending=F.need("q1", "Run the tests?")))
        t3 = tasks_over(self, seam)
        self.queue(t3, "t1", act(S.NEEDS_YOU, thread="Tidy the Save Slots", need="command_approval"))
        self.queue(t3, "t1", act(S.REPLIED, thread="Tidy the Save Slots", status="running", reply="Paused for you."))
        t3.begin_call()
        raised, = t3.reserve_news()
        self.assertEqual((raised.acts[0].kind, raised.acts[0].slots["thread"], raised.sequences),
                         (S.NEEDS_YOU, "Tidy the Save Slots", (140,)), "read from T3 at call start, not queue order")
        self.assertEqual([u.acts[0].kind for u in t3.follow.journal.earlier_lines], [S.NEEDS_YOU, S.REPLIED],
                         "the queued lines are held, not deleted")

    def test_a_finished_threads_result_from_before_the_call_is_not_said_at_the_start_and_is_given_when_asked(self):
        seam = F.FakeSeam(read=F.state(thread="t5", title="Add a clamp helper", as_of=210,
                                       activity=T.ThreadActivity.FINISHED))
        seam.listing = listing(("t5", "Add a clamp helper"), ("t6", "Fix the flaky ASR test"))
        t3 = tasks_over(self, seam)
        self.queue(t3, "t5", act(S.RUN_UPDATE, thread="Add a clamp helper", status="running"), 150)
        self.queue(t3, "t5", act(S.DONE, thread="Add a clamp helper", status="completed"), 200)
        t3.begin_call()
        self.assertEqual(t3.reserve_news(), [], "nothing from before the call is read out when it opens")
        answer = t3.about("k2", ASK, "How is the clamp helper thread?", 1)
        if answer.acts[0].kind is S.CONFIRM_THREAD:
            t3.spoke(answer)
            answer = t3.answer("Yes.", 2)
        self.assertEqual((said(answer), answer.sequences), ([("done", "Add a clamp helper", "completed")], (200, 210)))
        service = T3TaskService(SimpleNamespace(), "conv_turn_001", 0.0, None, holds_side_effects=False, t3=t3)
        service._answered(answer, "How is the clamp helper thread?", 2, ASK)
        self.assertEqual(service.action_results(), [], "a historical status is not a new completion")
        t3.spoke(answer)
        self.assertEqual(t3.follow.journal.earlier_lines, [], "said once, then spent")

    def test_what_is_new_is_answered_from_the_held_news(self):
        seam = F.FakeSeam(read=F.state(thread="t5", title="Add a clamp helper", as_of=210,
                                       activity=T.ThreadActivity.FINISHED))
        seam.listing = listing(("t5", "Add a clamp helper"), ("t6", "Fix the flaky ASR test"))
        t3 = tasks_over(self, seam, decider=F.Reader(READINGS, {"Anything new?": "unclear"}))
        self.queue(t3, "t5", act(S.DONE, thread="Add a clamp helper", status="completed"), 200)
        t3.begin_call()
        self.assertEqual(said(t3.about("k1", ASK, "Anything new?", 1)), [("done", "Add a clamp helper", "completed")])

    def test_held_news_is_bounded_by_age_and_count_and_survives_a_restart(self):
        t3 = tasks_over(self, F.FakeSeam())
        for n in range(5):
            self.queue(t3, "t1", act(S.RUN_UPDATE, thread="Tidy the Save Slots", status="running"), 100 + n)
        t3.begin_call()
        kept = t3.follow.journal.earlier_lines
        self.assertEqual([u.sequences for u in kept], [(102,), (103,), (104,)], "the newest few of a thread")
        self.assertEqual([u.sequences for u in T3Journal(t3.follow.journal.path).earlier_lines],
                         [(102,), (103,), (104,)], "kept in the journal")
        for update in kept:
            update.held_at -= EARLIER_MAX_S + 1
        t3.begin_call()
        self.assertEqual(t3.follow.journal.earlier_lines, [], "past the age bar it is gone, never said as fresh")


class SpokenAbout(unittest.TestCase):
    """The thread a line was about is what "it" means on the next turn, whoever's line it was: an answer, a launch,
    a message or news."""

    def test_the_last_line_about_a_thread_names_it_and_a_new_call_forgets_it(self):
        t3 = tasks_over(self, F.FakeSeam())
        t3.begin_call()
        self.assertIsNone(t3.spoken_about())
        t3.spoke(L.Update("conv_turn_001:task_1", (act(S.LAUNCHED, project="Voice sandbox"),), "completed", "launch"))
        self.assertEqual(t3.spoken_about(), "the new thread in Voice sandbox")
        t3.spoke(L.Update("conv_turn_003:task_1", (act(S.THREAD_STATUS, thread="Add a Retry Button", status="working"),),
                          "completed", "ask", "thread-7"))
        self.assertEqual((t3.spoken_about(), t3.recent), ("Add a Retry Button", "thread-7"))
        t3.spoke(L.Update("conv_turn_004:task_1", (act(S.NO_THREAD, recent=3),), "completed", "ask"))
        self.assertEqual(t3.spoken_about(), "Add a Retry Button", "a line about no thread changes nothing")
        t3.begin_call()
        self.assertIsNone(t3.spoken_about())

    def test_a_free_turn_is_told_what_the_last_thread_line_came_from_when_the_decider_reads_it_as_about_it(self):
        decider = F.Reader(READINGS)
        decider.about = {"That can't be right.": 0.93, "Okay, thanks, bye.": 0.04}
        t3 = tasks_over(self, F.FakeSeam(), decider=decider)
        t3.begin_call()
        self.assertIsNone(t3.said_source("That can't be right."))
        t3.spoke(L.Update("k1", (act(S.THREAD_STATUS, thread="Add a Retry Button", status="finished",
                                     summary="It says the button is in."),), "completed", "ask", "thread-7"))
        self.assertEqual(t3.said_source("That can't be right."),
                         {"thread": "Add a Retry Button", "from": "reply", "about": True})
        self.assertEqual(decider.lines[-1], ("That can't be right.", {"thread": "Add a Retry Button",
                                                                       "status": "finished",
                                                                       "summary": "It says the button is in."}))
        for words in ("Okay, thanks, bye.", "Unscripted, so no answer.", ""):
            self.assertFalse(t3.said_source(words)["about"], words)
        self.assertEqual(len(decider.lines), 3, "no words are not asked about")
        t3.spoke(L.Update("k2", (act(S.RUN_UPDATE, thread="Add a Retry Button", status="running"),), "live", "run",
                          "thread-7"))
        self.assertEqual(t3.said_source("That can't be right.")["from"], "status")
        t3.begin_call()
        self.assertIsNone(t3.said_source("That can't be right."))

    def test_the_source_of_the_last_line_is_told_by_its_kind(self):
        decider = F.Reader(READINGS)
        decider.about = {"Why did you say that?": 0.95}
        t3 = tasks_over(self, F.FakeSeam(), decider=decider)
        t3.begin_call()
        lines = [
            ("reply", L.Update("k1", (act(S.THREAD_STATUS, thread="Add a Retry Button", status="finished",
                                          summary="It says the button is in."),), "completed", "ask", "t7"), False),
            ("status", L.Update("k2", (act(S.THREAD_STATUS, thread="Add a Retry Button", status="working"),),
                                "completed", "ask", "t7"), False),
            ("news", L.Update("k3", (act(S.NEEDS_YOU, thread="Add a Retry Button", need="command_approval"),),
                              "live", "needs_you", "t7"), True),
            ("question", L.Update("k4", (act(S.CONFIRM_STOP, thread="Add a Retry Button"),), "needs_clarification",
                                  "pick", "t7"), False),
            ("question", L.Update("k5", (act(S.ASK_WHICH, of="thread", candidates=["Add a Retry Button",
                                                                                "Add a Retry Badge"]),),
                                  "needs_clarification", "pick"), False),
            ("question", L.Update("k6", (act(S.CONFIRM_LAUNCH, project="Pebble Garden"),), "needs_clarification",
                                  "launch"), False),
            ("thread_question", L.Update("k7", (act(S.ASK_QUESTION, thread="Add a Retry Button",
                                                    question="Which colour?", options=["Red", "Blue"]),),
                                         "live", "question", "t7"), True),
        ]
        for source, update, news in lines:
            with self.subTest(source=source, kind=update.acts[0].kind.value):
                t3.spoke(update, news=news)
                self.assertEqual(t3.said_source("Why did you say that?")["from"], source)
        t3.news_spoken(L.Update("k8", (act(S.DONE, thread="Add a Retry Button", status="completed"),), "completed",
                                "done-event", "t7"))
        self.assertEqual(t3.said_source("Why did you say that?")["from"], "news", "news said on a turn")

    def test_a_call_opened_on_a_thread_starts_with_it_in_view(self):
        seam = F.FakeSeam(read=F.state(thread="t5", title="Add a clamp helper"))
        seam.listing = listing(("t5", "Add a clamp helper"), ("t6", "Fix the flaky ASR test"))
        t3 = tasks_over(self, seam)
        t3.begin_call()
        self.assertEqual(t3.view("t5", 1).title, "Add a clamp helper")
        self.assertEqual((t3.spoken_about(), t3.recent), ("Add a clamp helper", "t5"))
        update = t3.about("k1", ASK, "How is it doing?", 2)
        self.assertEqual(said(update), [("thread_status", "Add a clamp helper", "working")],
                         "a question that names no thread is about the one the call opened on, without asking back")
        seam.answer("read", F.refusal("not_found"))
        t3.begin_call()
        self.assertIsNone(t3.view("t9", 3), "a thread the seam cannot read opens nothing")
        self.assertIsNone(t3.spoken_about())

    def test_an_archived_thread_is_not_opened_or_followed(self):
        seam = F.FakeSeam(read=replace(F.state(thread="t5", title="Add a clamp helper"), archived=True))
        t3 = tasks_over(self, seam)
        t3.begin_call()
        self.assertTrue(t3.view("t5", 1).archived)
        self.assertEqual((t3.spoken_about(), t3.following), (None, None))
        self.assertFalse([call for call in seam.calls if call[0] == "watch"])

    def test_the_seam_says_which_t3_environment_it_serves(self):
        seam = F.FakeSeam()
        seam.hello = replace(seam.hello, environment_id="env-a")
        t3 = tasks_over(self, seam)
        self.assertIs(t3.serves("env-a", 1), True)
        self.assertIs(t3.serves("env-b", 1), False)
        quiet = F.FakeSeam()
        self.assertIs(tasks_over(self, quiet).serves("env-a", 1), False, "a seam that does not say serves no one")

    def test_a_status_asked_again_with_nothing_new_says_so(self):
        seam = F.FakeSeam(read=F.state(thread="t5", title="Add a clamp helper", as_of=140))
        seam.listing = listing(("t5", "Add a clamp helper"), ("t6", "Fix the flaky ASR test"))
        t3 = tasks_over(self, seam)
        t3.begin_call()

        def ask(n):
            update = t3.about(f"k{n}", ASK, "How is the clamp helper thread going?", n)
            if update.acts[0].kind is S.CONFIRM_THREAD:
                t3.spoke(update)
                update = t3.answer("yes", n)
            t3.spoke(update)
            return update.acts[0].slots.get("since_last_asked")

        self.assertIsNone(ask(1))
        self.assertIsNotNone(ask(2), "the same read as the status just said")
        again = t3.about("k9", ASK, "How is it doing?", 9)
        self.assertEqual(said(again), [("thread_status", "Add a clamp helper", "working")],
                         "a leaning pick of the thread just spoken about is not asked back")
        seam.read = F.state(thread="t5", title="Add a clamp helper", as_of=141)
        self.assertIsNone(ask(3), "the thread reported something since")
        t3.begin_call()
        self.assertIsNone(ask(4), "a new call has heard nothing yet")


class CallThreadPicks(unittest.TestCase):
    """On a call opened from a thread, the decider is shown that thread, and a question it chooses that thread for is
    answered at once. The shares are d1.2's for "What is this thread working on right now?" before the thread was
    shown to it, on a call opened on a cancelled thread beside one with a similar title."""

    THIS = "What is this thread working on right now?"
    LEANS = {"t5": 0.38, "unclear": 0.33, "t9": 0.08, "none": 0.06}

    def over(self, picking):
        seam = F.FakeSeam(read=F.state(thread="t5", title="Build a Recipe App", as_of=140))
        seam.listing = listing(("t9", "Recipe App Photo Upload"), ("t5", "Build a Recipe App"),
                               ("t2", "Add Clamp Helper"))
        return seam, tasks_over(self, seam, decider=F.Reader(READINGS, picking=picking))

    def test_a_question_the_decider_chose_the_calls_thread_for_is_answered_with_no_question_first(self):
        seam, t3 = self.over({self.THIS: self.LEANS})
        t3.begin_call()
        t3.view("t5", 1)
        asked = t3.about("k1", ASK, self.THIS, 2)
        self.assertEqual((said(asked), asked.status), ([("thread_status", "Build a Recipe App", "working")],
                                                       "completed"))
        self.assertEqual(t3.decider.call_threads, ["t5"], "the decider was shown the call's thread")

    def test_the_same_choice_off_a_call_or_for_a_message_or_for_another_thread_is_still_asked_about(self):
        seam, t3 = self.over({self.THIS: self.LEANS, "Tell it to add tests.": self.LEANS})
        t3.begin_call()
        self.assertEqual(said(t3.about("k1", ASK, self.THIS, 2))[0][0], "confirm_thread", "no call thread")
        self.assertEqual(t3.decider.call_threads, [None])
        t3.view("t5", 3)
        self.assertEqual(said(t3.about("k2", TELL, "Tell it to add tests.", 4))[0][0], "confirm_tell")
        seam, t3 = self.over({self.THIS: {"t9": 0.45, "t5": 0.22, "unclear": 0.18}})
        t3.begin_call()
        t3.view("t5", 1)
        self.assertEqual(said(t3.about("k3", ASK, self.THIS, 2))[0][0], "ask_which", "another thread was chosen")


class CallThreadFollow(unittest.TestCase):
    """A call opened on a thread follows it for the call, as a thread the voice started or sent to is followed."""

    def setUp(self):
        self.seam = F.FakeSeam(read=F.state(thread="t5", title="Add a clamp helper", as_of=140))
        self.t3 = tasks_over(self, self.seam)
        self.t3.begin_call()

    def news(self, *items, now=2):
        self.seam.push(*items)
        self.t3.poll(now)
        return [(a.kind, a.slots.get("thread")) for update in self.t3.take() for a in update.acts]

    def test_news_after_the_call_begins_is_spoken_and_earlier_news_is_not(self):
        self.t3.view("t5", 1)
        self.assertIn(("watch", "t5", 140, None), self.seam.calls, "watched from the read at call start")
        self.assertEqual(self.news(F.reply(130, message="old", thread="t5")), [], "said before the call began")
        self.assertEqual(self.news(F.reply(141, thread="t5"), F.done(142, thread="t5")),
                         [(S.REPLIED, "Add a clamp helper"), (S.DONE, "Add a clamp helper")])
        self.assertEqual(self.news(F.run_event(150, thread="t5", run="r2"), F.reply(151, message="m2", thread="t5")),
                         [(S.RUN_UPDATE, "Add a clamp helper"), (S.REPLIED, "Add a clamp helper")],
                         "the follow outlives a run, since the thread can run again during the call")

    def test_a_message_sent_to_it_takes_the_watch_and_nothing_is_said_twice(self):
        self.t3.view("t5", 1)
        follow = self.t3.follow
        tell = follow.journal.begin(Kind.TELL, "Add tests too.", "p1", "Voice sandbox", thread_id="t5",
                                    title="Add a clamp helper")
        self.seam.answer("send", F.sent(thread="t5", run="r2", sequence=145))
        follow.send(tell, 2)
        self.assertEqual(follow.watching["t5"], tell.task_id)
        self.t3.take()
        self.seam.read = F.state(thread="t5", title="Add a clamp helper", as_of=147)
        said = self.news(F.reply(146, message="m2", thread="t5"), F.done(147, thread="t5", run="r2"))
        self.assertEqual(said, [(S.REPLIED, "Add a clamp helper"), (S.DONE, "Add a clamp helper")], "once each")
        self.assertEqual(follow.watching["t5"], self.t3.following.task_id, "the follow takes the watch back")
        self.assertEqual(self.seam.calls[-1], ("watch", "t5", 147, None), "from where the tell's watch stopped")

    def test_the_follow_ends_with_the_call_and_drops_what_it_had_not_said(self):
        self.t3.view("t5", 1)
        self.seam.push(F.reply(141, thread="t5"))
        self.t3.poll(2)
        self.t3.end_call()
        self.assertIn(("unwatch", "t5"), self.seam.calls)
        self.assertEqual(self.t3.take(), [], "a line the call never heard is not said on the next call")
        self.assertEqual(self.news(F.reply(160, message="m3", thread="t5")), [])
        self.assertEqual(self.t3.following, None)

    def test_a_call_with_no_thread_follows_nothing(self):
        self.t3.poll(2)
        self.assertFalse([c for c in self.seam.calls if c[0] == "watch"])
        self.assertFalse([t for t in self.t3.follow.journal.tasks.values() if t.kind is Kind.FOLLOW])

    def test_a_follow_left_by_a_stopped_server_is_not_resumed(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "journal.json"
        first = tasks_over(self, self.seam, path=path)
        first.begin_call()
        first.view("t5", 1)
        seam = F.FakeSeam(read=F.state(thread="t5", title="Add a clamp helper", as_of=140))
        restarted = tasks_over(self, seam, path=path)
        restarted.resume(5)
        self.assertFalse([c for c in seam.calls if c[0] == "watch"], "no call is open to hear its news")
        self.assertFalse([t for t in restarted.follow.journal.live() if t.kind is Kind.FOLLOW])

    def test_news_after_the_handed_off_task_finishes_is_not_lost_in_the_hand_back(self):
        self.t3.view("t5", 1)
        follow = self.t3.follow
        tell = follow.journal.begin(Kind.TELL, "Add tests too.", "p1", "Voice sandbox", thread_id="t5",
                                    title="Add a clamp helper")
        self.seam.answer("send", F.sent(thread="t5", run="r2", sequence=145))
        follow.send(tell, 2)
        self.t3.take()
        # The read when the follow takes the watch back already covers the reply after the finish.
        self.seam.read = F.state(thread="t5", title="Add a clamp helper", as_of=149)
        said = self.news(F.done(147, thread="t5", run="r2"), F.reply(148, message="m3", thread="t5"))
        self.assertEqual(said, [(S.DONE, "Add a clamp helper"), (S.REPLIED, "Add a clamp helper")])
        self.assertEqual(self.seam.calls[-1], ("watch", "t5", 147, None), "resumed where the handed-off watch stopped")

    def test_a_finish_is_said_once_even_when_the_seam_reconnects_right_after_it(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        t3 = T3Tasks(L.Follow(T3Journal(Path(tmp.name) / "journal.json"), F.Connector(self.seam, self.seam)), None,
                     F.Reader(READINGS))
        t3.begin_call()
        t3.view("t5", 1)
        self.seam.push(F.done(142, thread="t5"), T.CLOSE_1013)
        t3.poll(2)
        self.assertEqual([a.kind for u in t3.take() for a in u.acts], [S.DONE])
        self.assertEqual(self.seam.calls[-1], ("watch", "t5", 142, None), "the reconnect watches past the finish")
        self.seam.push(F.done(142, thread="t5"))
        t3.poll(3)
        self.assertEqual(t3.take(), [], "a replayed finish is not said again")

    def test_the_calls_own_thread_is_always_among_the_waiting_requests_the_decider_sees(self):
        waiting = T.ThreadActivity.WAITING_ON_YOU
        rows = [("t1", "Fix the login page"), ("t2", "Bump the parser"), ("t3", "Tidy the docs"),
                ("t5", "Add a clamp helper")]
        self.seam.listing = T.ThreadList(tuple(T.ThreadSummary(tid, "p1", title, waiting, "2026-11-17T10:00:00Z", False)
                                               for tid, title in rows), 4, False, 77)
        reads = {tid: F.state(thread=tid, title=title, activity=waiting, pending=F.need(f"q-{tid}"))
                 for tid, title in rows}
        self.seam.read = None
        self.seam.read_thread = lambda tid: reads[tid]
        self.t3.view("t5", 1)
        offered = [request["thread"] for request in self.t3.pending_requests()]
        self.assertIn("Add a clamp helper", offered)
        self.assertEqual(len(offered), 3, "still at most three")
        reads["t5"] = F.state(thread="t5", title="Add a clamp helper", activity=waiting)
        self.assertEqual([request["thread"] for request in self.t3.pending_requests()],
                         ["Fix the login page", "Bump the parser", "Tidy the docs"],
                         "a call's thread that waits on nothing leaves the three places to the others")


class CallThreadConfirmations(unittest.TestCase):
    """Every confirmation about the thread a call was opened on is authorised by `reads_yes` and by nothing else."""

    SHARES = {"yes": 0.9, "no": 0.04, "question": 0.03, "other": 0.03}

    class Reads(F.Reader):
        def __init__(self, reading):
            super().__init__({})
            self.reading = reading

        def reads(self, said, reply, options=()):
            self.asked.append((said, reply, tuple(options)))
            return self.reading

    def test_stop_tell_approve_and_deny_on_the_calls_thread_act_only_on_a_reply_reads_yes_passes(self):
        from voice.t3.verify import Reading as Read
        full = Read("yes", self.SHARES, agrees=0.9, asks=0.05, adds=0.05, closes=0.05, complete=True, kept=True)
        cases = ((STOP, "Stop it.", "interrupt"), (TELL, "Tell it to add tests too.", "send"),
                 (APPROVE, "Approve it.", "respond"), (DENY, "Deny it.", "respond"))
        for op, said, wire in cases:
            for reading, acts in ((full, True), (replace(full, adds=None), False), (replace(full, kept=False), False)):
                with self.subTest(op=op, reading=reading):
                    seam = F.FakeSeam(read=F.state(thread="t5", title="Add a clamp helper", as_of=140,
                                                   activity=T.ThreadActivity.WAITING_ON_YOU,
                                                   pending=F.need("q1", "Run the formatter?")))
                    seam.listing = waiting_listing(("t5", "Add a clamp helper"))
                    seam.answer("send", F.sent(thread="t5", run="r2", sequence=145))
                    t3 = worded(tasks_over(self, seam, decider=self.Reads(reading)), FakeText())
                    t3.begin_call()
                    t3.view("t5", 1)
                    asked = t3.about("k1", op, said, 2)
                    self.assertEqual(asked.status, "needs_clarification", "a confirmation is asked first")
                    self.assertEqual(asked.thread_id, "t5", "about the call's own thread")
                    t3.spoke(asked)
                    t3.answer("Yes.", 3)
                    self.assertEqual(bool(seam.ops(wire)), acts, "acted on only when reads_yes says yes")


class LaunchedThreads(unittest.TestCase):
    """How a line names a thread the voice started: by its id, by what T3 titles it now, and never by guessing."""

    PANTRY = "Um, start a thread to sort the pantry list, a long hesitant request that runs well past the limit."
    LANTERN = "Uh, I want a thread to tidy the lantern config files, and keep the formatting the same as before ok."

    def over(self, launches, rows, gate=None):
        seam = F.FakeSeam(read=F.state(thread="t7", title="x", as_of=1))
        seam.listing = listing(*rows)
        t3 = worded(tasks_over(self, seam), AccountText(), gate)
        t3.follow.ensure(0.0)
        for thread, request, project in launches:
            t3.follow.journal.begin(Kind.START, request, "p1", project, thread_id=thread)
        return t3

    def slots(self, t3, thread, title, kind=S.NEEDS_YOU):
        update = L.Update("k", (act(kind, thread=title, need="command_approval"),), "completed", thread_id=thread)
        t3.say(update)
        return {name: value for name, value in update.acts[0].slots.items() if name != "summary"}

    def test_a_launched_thread_the_project_alone_names_is_named_by_it_even_beside_an_ordinary_thread(self):
        pantry = launch_title(self.PANTRY)
        t3 = self.over([("t7", self.PANTRY, "Voice sandbox")], [("t7", pantry), ("t9", "Tidy the harbour map")])
        self.assertEqual(self.slots(t3, "t7", pantry), {"begun_in": "Voice sandbox", "need": "command_approval"})
        self.assertEqual(self.slots(t3, "t9", "Tidy the harbour map"),
                         {"thread": "Tidy the harbour map", "need": "command_approval"})

    def test_two_launched_threads_in_one_project_are_told_apart_by_a_gated_account(self):
        pantry, lantern = launch_title(self.PANTRY), launch_title(self.LANTERN)
        gate = FakeGate()
        t3 = self.over([("t7", self.PANTRY, "Voice sandbox"), ("t8", self.LANTERN, "Voice sandbox")],
                       [("t7", pantry), ("t8", lantern)], gate)
        self.assertEqual(self.slots(t3, "t7", pantry), {"begun_in": "Voice sandbox",
                                                       "begun_for": "sorting the pantry list",
                                                       "need": "command_approval"})
        self.assertEqual(self.slots(t3, "t8", lantern)["begun_for"], "tidying the lantern config files")
        self.assertEqual([request for request, _ in gate.accounts], [self.PANTRY, self.LANTERN],
                         "each account was passed by the gate against its own request")

    def test_without_a_gated_account_an_ambiguous_thread_is_not_guessed_at(self):
        pantry, lantern = launch_title(self.PANTRY), launch_title(self.LANTERN)
        for gate in (None, FakeGate(0.4), FakeGate(None)):
            with self.subTest(gate=gate and gate.doubt_of):
                t3 = self.over([("t7", self.PANTRY, "Voice sandbox"), ("t8", self.LANTERN, "Voice sandbox")],
                               [("t7", pantry), ("t8", lantern)], gate)
                self.assertEqual(self.slots(t3, "t7", pantry), {"thread": pantry, "need": "command_approval"},
                                 "the title is unsayable but it does not name the other thread")

    def test_a_thread_another_client_made_is_never_called_the_one_the_voice_started(self):
        pantry = launch_title(self.PANTRY)
        t3 = self.over([("t7", self.PANTRY, "Voice sandbox")], [("t7", pantry), ("t9", pantry)])
        self.assertEqual(self.slots(t3, "t9", pantry), {"thread": pantry, "need": "command_approval"})
        self.assertEqual(self.slots(t3, "t7", pantry)["begun_in"], "Voice sandbox")

    def test_duplicate_launch_titles_keep_each_threads_own_project(self):
        pantry = launch_title(self.PANTRY)
        t3 = self.over([("t7", self.PANTRY, "Voice sandbox"), ("t8", self.PANTRY, "Pebble Garden")],
                       [("t7", pantry), ("t8", pantry)])
        self.assertEqual(self.slots(t3, "t7", pantry)["begun_in"], "Voice sandbox")
        self.assertEqual(self.slots(t3, "t8", pantry)["begun_in"], "Pebble Garden")

    def test_an_act_built_before_a_retitle_is_worded_with_the_title_the_thread_has_now(self):
        pantry = launch_title(self.PANTRY)
        t3 = self.over([("t7", self.PANTRY, "Voice sandbox")], [("t7", "Sort the pantry list")])
        self.assertEqual(self.slots(t3, "t7", pantry), {"thread": "Sort the pantry list", "need": "command_approval"})

    def test_the_thread_a_call_was_opened_on_is_this_thread_and_its_news_is_named_and_described_by_the_same_rules(self):
        pantry, lantern = launch_title(self.PANTRY), launch_title(self.LANTERN)
        gate = FakeGate()
        t3 = self.over([("t7", self.PANTRY, "Voice sandbox"), ("t8", self.LANTERN, "Voice sandbox")],
                       [("t7", pantry), ("t8", lantern)], gate)
        seam = t3.follow.seam
        seam.read = F.state(thread="t7", title=pantry, as_of=1)
        t3.begin_call()
        t3.view("t7", 1)
        self.assertEqual(self.slots(t3, "t7", pantry), {"on_call": True, "need": "command_approval"},
                         "this thread names it alone, though another launch in the project is as unnamed")
        self.assertEqual(self.slots(t3, "t8", lantern)["begun_for"], "tidying the lantern config files")
        seam.read = F.state(thread="t7", title=pantry, as_of=3, pending=F.need("q1", "rm -rf build && pnpm test"))
        seam.push(F.needs_you(3, thread="t7", prompt="rm -rf build && pnpm test"))
        t3.poll(4)
        news = t3.take()
        for update in news:
            t3.say(update)
        needs = [a for update in news for a in update.acts if a.kind is S.NEEDS_YOU]
        self.assertTrue(needs, "the follow spoke the need")
        for need in needs:
            self.assertTrue(need.slots.get("on_call"), need.slots)
            self.assertFalse({"thread", "begun_in", "begun_for"} & set(need.slots), need.slots)
            self.assertNotIn("rm -rf", json.dumps(need.slots), "the stored command is never said")
            if "request" in need.slots:
                self.assertIn(need.slots["request"], [d for _, d in gate.asked], "only a description the gate passed")
        t3.spoke(L.Update("k2", (act(S.NEEDS_YOU, thread=lantern, need="command_approval"),), "completed",
                          thread_id="t8"))
        self.assertEqual(t3.spoken_id, "t8")
        t3.spoke(news[-1])
        self.assertEqual((t3.spoken_id, t3.recent), ("t7", "t7"), "said as this thread, it is \"it\" again")
        t3.end_call()
        self.assertEqual(self.slots(t3, "t7", pantry)["begun_for"], "sorting the pantry list",
                         "after the call the launch is named by what it was started for again")

    def test_a_call_transcript_holds_each_line_as_said_with_its_evidence_and_never_a_stored_command(self):
        pantry, lantern = launch_title(self.PANTRY), launch_title(self.LANTERN)
        t3 = self.over([("t7", self.PANTRY, "Voice sandbox"), ("t8", self.LANTERN, "Voice sandbox")],
                       [("t7", pantry), ("t8", lantern)], FakeGate())
        seam = t3.follow.seam
        seam.read = F.state(thread="t7", title=pantry, as_of=1)
        t3.begin_call()
        t3.view("t7", 1)
        transcript = CallTranscript()
        t3.on_spoken = lambda update: transcript.spoken(tuple(a.kind.value for a in update.acts),
                                                        tuple(update.sequences))
        command = "rm -rf build && pnpm test"
        seam.read = F.state(thread="t7", title=pantry, as_of=3, pending=F.need("q1", command))
        seam.push(F.needs_you(3, thread="t7", prompt=command))
        t3.poll(4)
        other = L.Update("k2", (act(S.NEEDS_YOU, thread=lantern, need="command_approval"),), "completed",
                         thread_id="t8", sequences=(9,))
        said = []
        for turn, update in enumerate([*t3.take(), other], 1):
            text = t3.say(update).text
            said.append((update, text))
            transcript.said(update, turn, text, relay=True, acts=tuple(a.kind.value for a in update.acts))
            t3.spoke(update)
        lines = transcript.wire()
        self.assertEqual([line["text"] for line in lines], [text.strip() for _, text in said],
                         "each line as it was said, the call's thread and the other launch alike")
        news = next(line for line in lines if line.get("act") == "needs_you")
        self.assertIn(3, news["sequences"], "the need's event is its evidence")
        self.assertIn("begun_for", said[-1][0].acts[0].slots, "the other launch, named by what it was started for")
        self.assertEqual(lines[-1]["sequences"][:1], [9])
        self.assertNotIn("rm -rf", json.dumps(lines))

    def test_a_which_thread_question_offers_launched_threads_by_what_they_were_started_for(self):
        pantry, lantern = launch_title(self.PANTRY), launch_title(self.LANTERN)
        rows = [("t7", pantry), ("t8", lantern)]
        launches = [("t7", self.PANTRY, "Voice sandbox"), ("t8", self.LANTERN, "Voice sandbox")]
        for gate, expected in ((FakeGate(), ["sorting the pantry list", "tidying the lantern config files"]),
                               (None, [pantry, lantern])):
            t3 = self.over(launches, rows, gate)
            t3.question = Question("k", "thread", "which", ("t7", "t8"), ASK, titles=dict(rows))
            update = L.Update("k", (act(S.ASK_WHICH, of="thread", candidates=[pantry, lantern]),), "needs_clarification",
                              "pick")
            t3.say(update)
            self.assertEqual(update.acts[0].slots["candidates"], expected)
