"""CPU replays from the November calls, with synthetic thread state and scripted model outputs."""

from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import patch

from voice.live.t3_tasks import ANSWER, APPROVE, ASK, STOP, TELL, T3Registry, T3TaskService
from voice.live.tests import test_t3_tasks as thread
from voice.prototype import run as prototype
from voice.prototype.tests import test_note_mode as note
from voice.prototype.tests.test_run_shared_session import CLOCK, FakeSession, Source, heard_by
from voice.t3 import fakes as F
from voice.t3 import types as T
from voice.t3.verify import ELSEWHERE, UNCLEAR
from voice.tools.tests.replay import replay_registry


class ApprovalReplay(note.NoteTurn):
    WRONG = "The thread is now set to proceed."
    QUESTION = "May I approve the request to run the formatter in Add a clamp helper?"

    async def test_a_missed_approval_intent_does_not_announce_success(self):
        seam = thread.Respond.seam(self)
        t3 = thread.tasks_over(self, seam)
        record = await self.replay(t3, "I approve.")
        self.assertEqual(seam.ops("respond"), [])
        self.assertEqual(self.spoken, [])
        self.assert_confirmation(record)

    async def test_a_checked_confirmation_reaches_the_caller_without_approving(self):
        seam = thread.Respond.seam(self)
        t3 = thread.worded(thread.tasks_over(self, seam), thread.FakeText(self.QUESTION))
        record = await self.replay(t3, "I approve.", script=[self.QUESTION])
        self.assertEqual(self.spoken, [self.QUESTION])
        self.assert_confirmation(record)
        self.assertEqual(seam.ops("respond"), [])

    async def test_approval_does_not_affirm_a_different_open_action(self):
        seam = thread.Respond.seam(self)
        t3 = thread.tasks_over(self, seam, decider=F.Reader({"I approve.": "yes"}))
        update = t3.about("previous", STOP, "Stop the clamp helper thread.", 0)
        t3.spoke(update)
        record = await self.replay(t3, "I approve.")
        self.assertEqual(seam.ops("interrupt") + seam.ops("respond"), [])
        self.assertFalse(record["snapshot_after_tools"]["tasks"])
        self.assertNotIn(self.WRONG, self.spoken)

    async def test_a_matching_heard_approval_can_act(self):
        seam = thread.Respond.seam(self).answer("respond", F.responded("t5", "q1", "approve", sequence=141))
        t3 = thread.tasks_over(self, seam, decider=F.Reader({"I approve.": "yes"}))
        t3.spoke(t3.about("previous", APPROVE, "Approve it.", 0))
        record = await self.replay(t3, "I approve.")
        self.assertEqual([c[2:] for c in seam.ops("respond")], [("t5", "q1", "approve")])
        self.assertEqual([a["kind"] for e in record["snapshot_after_tools"]["tasks"] for a in e.get("acts", ())],
                         ["responded"])

    async def test_approval_without_a_pending_permission_never_confirms_a_stop_or_claims_success(self):
        words = "I approve."
        for readings in ({words: "yes"}, {}):
            with self.subTest(readings=readings):
                self.spoken.clear()
                seam = thread.Respond.seam(self, pending=None)
                seam.read = replace(seam.read, activity=T.ThreadActivity.WORKING)
                row, = seam.listing.threads
                seam.listing = replace(seam.listing, threads=(replace(row, activity=T.ThreadActivity.WORKING),))
                t3 = thread.tasks_over(self, seam, decider=F.Reader(readings))
                t3.spoke(t3.about("previous", STOP, "Stop the clamp helper thread.", 0))
                record = await self.replay(t3, words)
                self.assertEqual(seam.ops("interrupt") + seam.ops("respond"), [])
                self.assertNotIn(self.WRONG, self.spoken)
                self.assertFalse(record["snapshot_after_tools"]["tasks"])

    async def test_an_unanswered_confirmation_releases_its_queued_follow_ups_without_asking_for_approval(self):
        seam = thread.Respond.seam(self)
        t3 = thread.tasks_over(self, seam)
        t3.spoke(t3.about("previous", STOP, "Stop the clamp helper thread.", 0))
        t3.queue("previous:follow-up", TELL, "Tell the clamp helper to add tests.", "previous")
        record = await self.replay(t3, "I approve.")
        self.assertFalse(record["snapshot_after_tools"]["tasks"])
        self.assertEqual(t3.queued, [])
        self.assertEqual(seam.ops("interrupt") + seam.ops("send") + seam.ops("respond"), [])

    async def test_permission_granted_can_be_an_option_in_an_open_thread_question(self):
        words = "Permission granted."
        fixture = thread.Answer()
        seam = fixture.seam((F.question("outcome", "What label should I use?", ("Permission granted", "No access")),))
        t3 = thread.tasks_over(self, seam, decider=F.Reader({}, choosing={"Which label?": "unclear", words: 0}))
        t3.spoke(t3.about("previous", ANSWER, "Which label?", 0))
        record = await self.replay(t3, words)
        acts = [a for e in record["snapshot_after_tools"]["tasks"] for a in e.get("acts", ())]
        self.assertEqual([a["kind"] for a in acts], ["confirm_answer"])
        self.assertEqual(acts[0]["slots"]["answers"], ["Permission granted"])
        self.assertEqual(seam.ops("answer_question") + seam.ops("respond"), [])

    async def test_permission_is_not_a_follow_up_message(self):
        words = "I give it my permission."
        seam = thread.Respond.seam(self)
        t3 = thread.tasks_over(self, seam, decider=F.Reader({}, picking={words: "t5"}))
        record = await self.replay(t3, words, note.SegmentDecider(tool="t3_tell"))
        self.assert_confirmation(record)
        self.assertEqual(seam.ops("send") + seam.ops("respond"), [])

    async def test_standalone_approval_with_nothing_pending_does_not_fall_through_to_tell(self):
        words = "I approve."
        seam = thread.Respond.seam(self, pending=None)
        row, = seam.listing.threads
        seam.listing = replace(seam.listing, threads=(replace(row, activity=T.ThreadActivity.WORKING),))
        t3 = thread.tasks_over(self, seam)
        record = await self.replay(t3, words, note.SegmentDecider(tool="t3_tell"))
        self.assertEqual([a["kind"] for e in record["snapshot_after_tools"]["tasks"] for a in e.get("acts", ())],
                         ["nothing_pending"])
        self.assertEqual(seam.ops("send") + seam.ops("respond"), [])
        self.assertNotIn(self.WRONG, self.spoken)

    async def test_standalone_approval_finds_a_permission_beyond_the_pending_request_preview(self):
        words = "I approve."
        seam = thread.Respond.seam(self, ("t1", "First question"), ("t2", "Second question"), ("t3", "Third question"),
                                   ("t5", "Add a clamp helper"))
        question = thread.Answer().need(thread.Answer.ASKS)
        read = seam.read_thread
        seam.read_thread = lambda tid: read(tid) if tid == "t5" else F.state(
            tid, pending=question, activity=T.ThreadActivity.WAITING_ON_YOU)
        t3 = thread.tasks_over(self, seam)
        t3.follow.ensure(0)
        self.assertEqual([request["kind"] for request in t3.pending_requests()], ["question"] * 3)
        record = await self.replay(t3, words, note.SegmentDecider(tool="t3_tell"))
        self.assert_confirmation(record)
        self.assertEqual(seam.ops("send") + seam.ops("respond"), [])

    async def test_approval_of_it_does_not_switch_from_the_referenced_thread_to_another(self):
        words = "It's approved."
        seam = thread.Respond.seam(self, ("t5", "Add a clamp helper"), ("t6", "Name the database"))
        other = thread.Answer().state(thread.Answer.ASKS, thread="t6", title="Name the database")
        read = seam.read_thread
        seam.read_thread = lambda tid: other if tid == "t6" else read(tid)
        t3 = thread.tasks_over(self, seam, decider=F.Reader({}, picking={"Name the database.": {"t6": 0.99}}))
        t3.spoke(t3.about("previous", ASK, "Name the database.", 0))
        self.assertIsNone(t3.live_question())
        self.assertEqual(t3.spoken_id, "t6")
        record = await self.replay(t3, words)
        acts = [a for e in record["snapshot_after_tools"]["tasks"] for a in e.get("acts", ())]
        self.assertEqual([(a["kind"], a["slots"].get("thread")) for a in acts],
                         [("nothing_pending", "Name the database")])
        self.assertEqual(seam.ops("respond"), [])

    async def test_first_approval_of_a_new_call_ignores_the_previous_calls_thread(self):
        seam = thread.Respond.seam(self, ("t5", "Add a clamp helper"), ("t6", "Name the database"))
        other = thread.Answer().state(thread.Answer.ASKS, thread="t6", title="Name the database")
        read = seam.read_thread
        seam.read_thread = lambda tid: other if tid == "t6" else read(tid)
        t3 = thread.tasks_over(self, seam, decider=F.Reader({}, picking={"Name the database.": {"t6": 0.99}}))
        t3.begin_call()
        t3.spoke(t3.about("previous", ASK, "Name the database.", 0))
        t3.begin_call()
        self.assertEqual(t3.recent, "t6")
        self.assertIsNone(t3.spoken_id)
        record = await self.replay(t3, "It's approved.")
        self.assert_confirmation(record)
        self.assertEqual(seam.ops("respond"), [])

    async def test_approval_thread_selection_retry_does_not_offer_a_nonapproval_question(self):
        words = "I approve."
        retry = "Name the database."
        seam = thread.Respond.seam(self, ("t5", "Add a clamp helper"), ("t6", "Format code"),
                                   ("t7", "Name the database"))
        other = thread.Answer().state(thread.Answer.ASKS, thread="t7", title="Name the database")
        read = seam.read_thread
        seam.read_thread = lambda tid: other if tid == "t7" else replace(read(tid), thread_id=tid)
        t3 = thread.tasks_over(self, seam, decider=F.Reader(
            {retry: ("other", ELSEWHERE)}, picking={words: UNCLEAR}))
        update = t3.about("previous", APPROVE, words, 0, approval_only=True)
        self.assertEqual([a.kind.value for a in update.acts], ["ask_which"])
        t3.spoke(update)
        record = await self.replay(t3, retry)
        self.assertEqual([a["kind"] for e in record["snapshot_after_tools"]["tasks"] for a in e.get("acts", ())],
                         ["no_thread"])
        self.assertEqual(seam.ops("answer_question") + seam.ops("respond"), [])

    async def test_open_answer_readback_takes_precedence_with_or_without_a_pending_permission(self):
        words = "I approve."
        for permission in (False, True):
            with self.subTest(permission=permission):
                fixture = thread.Answer()
                seam = fixture.seam()
                if permission:
                    rows = (*seam.listing.threads, *thread.waiting_listing(("t6", "Format the code")).threads)
                    seam.listing = replace(seam.listing, threads=rows, total=len(rows))
                    read = seam.read_thread
                    seam.read_thread = lambda tid: read(tid) if tid == "t5" else F.state(
                        tid, title="Format the code", pending=F.need(), activity=T.ThreadActivity.WAITING_ON_YOU)
                seam.answer("answer_question", F.answered("t5", "q1", (("db", "Postgres"),), sequence=141))
                t3 = thread.tasks_over(self, seam, decider=F.Reader({words: "yes"}, choosing={"Postgres.": 0}))
                t3.spoke(t3.about("previous", ANSWER, "Postgres.", 0))
                self.assertEqual(any(need["kind"] == "approval" for need in t3.pending_requests()), permission)
                record = await self.replay(t3, words)
                self.assertEqual(fixture.sent(seam),
                                 [("t5", "q1", [{"questionId": "db", "kind": "option", "text": "Postgres"}])])
                self.assertEqual(seam.ops("respond"), [])
                self.assertEqual([a["kind"] for e in record["snapshot_after_tools"]["tasks"] for a in e.get("acts", ())],
                                 ["answered"])

    async def test_a_clean_approval_transcript_cannot_pick_an_unrelated_nonwaiting_thread(self):
        words = "Uh, it's approved."
        seam = thread.Respond.seam(self, ("t5", "Add a clamp helper"), ("t6", "Voice fork proof"))
        pending, unrelated = seam.listing.threads
        seam.listing = replace(seam.listing, threads=(pending, replace(unrelated, activity=T.ThreadActivity.WORKING)))
        t3 = thread.tasks_over(self, seam, decider=F.Reader({}, picking={words: "t6"}))
        t3.spoken_id = "t5"
        record = await self.replay(t3, words, note.SegmentDecider(tool="t3_ask"))
        self.assert_confirmation(record)
        self.assertEqual(seam.ops("respond"), [])

    async def send_checked(self, line, pcm):
        self.spoken.append(line.text)
        return pcm, CLOCK

    async def replay(self, t3, words, decider=None, script=None):
        registry, _, _ = replay_registry()
        tools = T3Registry(registry, t3.pending_requests)
        self.voice.script, self.voice.asked = (script if script is not None else [self.WRONG] * 5), 0
        with patch.object(FakeSession, "transcript", words):
            return await prototype.run_clip(
                Source(), "c", False, "ws://unused", decider, 0.0, Path(self.tmp.name), {}, "hybrid", tools, "gated",
                voice=self.voice, snapshot_mode="note", final_decider=True, speak=heard_by(self.spoken),
                send_checked=self.send_checked, task_service=partial(T3TaskService, t3=t3))

    def assert_confirmation(self, record):
        acts = [a for e in record["snapshot_after_tools"]["tasks"] for a in e.get("acts", ())]
        self.assertEqual(len(acts), 1, acts)
        approval = acts[0]
        self.assertEqual(approval["kind"], "confirm_respond")
        self.assertEqual(approval["slots"]["decision"], "approve")
        self.assertEqual(approval["slots"]["thread"], "Add a clamp helper")
