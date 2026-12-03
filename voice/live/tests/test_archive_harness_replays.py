"""November call replays at the deterministic parts of the task pipeline."""

import json
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

from voice.live.rehearse import entries
from voice.live.t3_tasks import T3Registry, T3TaskService
from voice.live.tests import test_t3_tasks as threads
from voice.prototype import run
from voice.prototype.tests import test_note_mode as note
from voice.prototype.tests.test_run_shared_session import CLOCK, FakeSession, Scripted, Source, heard_by
from voice.segmentation.tests.test_hybrid import FakeDecider, stream
from voice.t3 import fakes as F
from voice.t3 import types as T
from voice.t3.acts import act
from voice.t3.acts import Kind as S
from voice.tools.tests.replay import replay_registry


class ArchivedTaskCases(unittest.TestCase):
    def test_startup_does_not_read_back_historical_updates_for_a_finished_thread(self):
        title = "Example weather thread"
        state = F.state(thread="t1", title=title, activity=T.ThreadActivity.FINISHED)
        t3 = threads.tasks_over(self, F.FakeSeam(read=state))
        for sequence, kind, status in ((100, S.DONE, "cancelled"), (110, S.RUN_UPDATE, "running"),
                                       (120, S.DONE, "cancelled")):
            threads.NewsBeforeTheCall.queue(self, t3, "t1", act(kind, status=status, thread=title), sequence)
        t3.begin_call()
        self.assertEqual(t3.reserve_news(idle=True), [])
        self.assertEqual([u.sequences for u in t3.follow.journal.earlier_lines], [(100,), (110,), (120,)])

    def test_a_join_verdict_preserves_one_status_request_with_a_conjunction(self):
        question = "Uh, hey, could you check the, uh, weather app location access thread and tell me how that's going?"
        decider = FakeDecider(joins=lambda text: text.startswith("and tell me"))
        segmenter = stream([question], decider, conversation=True)
        self.assertEqual([dispatch["instruction"] for dispatch in segmenter.dispatch_log], [question])

    def test_the_weather_registry_uses_the_date_in_the_dispatched_piece(self):
        registry, _, _ = replay_registry()
        reading = {"place": "Raleigh", "when": "tomorrow"}
        fragment = "and I was wondering if you could tell me what the weather will be in Raleigh."
        complete = f"Well, I am going to lunch with a friend tomorrow {fragment} Uh, around 1pm."
        for instruction, when in ((fragment, "today"), (complete, "tomorrow")):
            with self.subTest(when=when):
                call = registry.named("weather", instruction, earlier=None, reading=reading)
                self.assertEqual(call.arguments, {"place": "Raleigh", "when": when})


class ArchivedStatusRelay(note.NoteTurn):
    async def test_case_01_status_retries_with_different_checked_words_before_falling_back(self):
        title = "Improve welcome messages"
        question = "How is the welcome messages thread going?"
        first = f"The {title} thread is currently still working."
        retry = f"{title} is still working."
        fallback = "I couldn't give you an answer just now."

        class Writer(threads.FakeText):
            def complete(self, messages):
                body = json.loads(messages[-1]["content"])
                status, = body["acts"]
                text = (fallback if status["act"] == "unanswered" else
                        retry if body.get("refused wordings") == [first] else first)
                return {"text": text, "ms": 1, "tokens": {}}

        checked = []

        class Verify(F.Agree):
            def verify(self, acts, line, *, fresh=False):
                checked.append(line)
                return super().verify(acts, line, fresh=fresh)

        class Voice(Scripted):
            async def push(self, event):
                if self.asked == 1 and event["type"] == "response.done":
                    event["response"]["status"] = "cancelled"
                await super().push(event)

        for second, expected in ((retry, retry), (f"{title} is done.", fallback)):
            with self.subTest(second=second):
                self.spoken.clear()
                checked.clear()
                state = F.state(thread="t1", title=title, as_of=151)
                seam = F.FakeSeam(read=state)
                seam.listing = threads.listing(("t1", title))
                reader = F.Reader({}, picking={question: {"t1": 0.99}})
                t3 = threads.worded(threads.tasks_over(self, seam, decider=reader), Writer())
                t3.speech.decider = Verify()
                self.voice = await Voice.open("ws://unused", "voice", lambda: CLOCK)
                self.voice.script = ["It's still in progress.", second, fallback]

                async def send(line, pcm):
                    self.spoken.append(line.text)
                    return pcm, CLOCK

                registry, _, _ = replay_registry()
                with patch.object(FakeSession, "transcript", question):
                    record = await run.run_clip(
                        Source(), "c", False, "ws://unused", note.SegmentDecider(tool="t3_ask"), 0.0,
                        Path(self.tmp.name), {}, "hybrid", T3Registry(registry, t3.pending_requests), "gated",
                        voice=self.voice, snapshot_mode="note", final_decider=True, speak=heard_by(self.spoken),
                        send_checked=send, task_service=partial(T3TaskService, t3=t3))

                acts = [a["kind"] for e in record["snapshot_after_tools"]["tasks"] for a in e.get("acts", ())]
                self.assertEqual(acts, ["thread_status"])
                self.assertEqual(self.spoken, [expected])
                self.assertEqual(checked, [first, retry] + ([fallback] if expected == fallback else []))
                attempts = [e for e in record["timeline"] if e["kind"] == "t3_call_reply"]
                self.assertEqual(attempts[0]["error"], "call reply missing audio or incomplete")
                self.assertEqual(attempts[0]["status"], "cancelled")
                self.assertEqual(record["replies"][0]["delivery"], "sent" if expected == retry else "unsent")
                self.assertEqual(entries(record)[0]["draft"], retry)
