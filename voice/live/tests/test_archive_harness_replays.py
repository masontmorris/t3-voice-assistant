"""November call replays at the deterministic parts of the task pipeline."""

import unittest

from voice.live.tests import test_t3_tasks as threads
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
