# T3 Voice Assistant

This fork of [pingdotgg/t3code](https://github.com/pingdotgg/t3code) explores a voice assistant built on T3 Code. LFM3 Audio provides the voice, a decision model orchestrates, and frontier agents do the work. The plan is in [plan.md](plan.md).

## Branches

- `main` mirrors upstream and gets no voice commits.
- `voice/app-call` is the active branch for the T3 app call and its release work. Open app-call PRs against it, not `main`.
- Picking up work as a coding agent? Start with the [app-call handoff](HANDOFF.md).

## Layout

`voice/` holds what the live call runs. `voice/research/` holds everything else.

- `voice/live` is the server and client a call runs. `voice/prototype`, `voice/segmentation`, `voice/local_decider`, `voice/liquid_decider` and `voice/tools` are the turn's pipeline, segmenter, deciders and lookups, which `voice/live/server.py` imports. `voice/bot` is the bot spike.
- `voice/research/` holds the experiments, offline evals and benchmarks those packages do not import, with the recorded answers and run results they read. `voice/research/speech` is the LFM3 and llama.cpp harness the live call's server flags came from. The tag `prototype-v0` keeps the history before the split.

Trace imports from `voice/live/server.py` and `voice/live/client.py` before moving a research package back into `voice/`.

## Release checks

The `Voice` workflow (`.github/workflows/voice.yml`) runs on GitHub-hosted runners for every PR into and push to a
`voice/*` branch, so a fork without the Blacksmith runners `ci.yml` uses still gets it:

- **CPU tests and seam check.** `voice/ci/test.sh` runs every Python and Node test under `voice/` with the client
  requirements, PortAudio and the reference MCP time server installed, so the live-audio and MCP tests run instead of
  skipping. A skip must be listed in `voice/ci/known_skips.txt` (`[posix] id` or `[nt] id` for a test only one
  platform can run) and a failure in `voice/ci/known_failures.txt`. The seam check fails on an upstream file missing
  from [seam.md](seam.md).
- **Seam and app tests.** The server's `src/voiceSeam/` tests, including the replays of real provider runs, and the web
  app's call unit tests.
- **The app's call path.** `scripts/scenarios/voice-call.e2e.ts` drives the real app in Chromium against a scripted
  voice server: Settings, the call button, the capture and playback worklets and socket, captions, a barge-in, a call
  kept across navigation, hang-up, and the transcript card the voice server records through the seam; then a refused
  secret, a dropped socket and a refused microphone. Only the microphone (a tone) and the voice's speech are scripted.

Before a release, two checks stay manual because CI has neither the hardware nor the models:

- **The whole-call gate** below. Run it with `--long` before promising quick voice confirmations: `short-yes` and the
  withdrawn questions still carry known intermittent failures.
- **A packaged real-device smoke** on each supported desktop platform: install the packaged app, grant the microphone
  when asked, call a voice server on loopback and one over the tailnet (`wss://` to a `*.ts.net` name), talk over a
  reply, hang up, and check the transcript card. A denied microphone must show its message and leave dictation
  working.

## Before merging a change to the call

Run the whole-call gate before merging any change to `voice/live`, `voice/prototype` or `voice/t3`. It needs the GPU and
the decider key, so CI cannot run it. Run it under the lease:

```
python "$HOME/.gpu/gpu_lease.py" run --holder <name> --purpose "whole-call gate" --max-minutes 30 -- python -m voice.live.scenarios gate
```

It starts a sandbox T3 of its own (a copy of a template home, so no thread outlives a run) and the live server on it,
and holds one synthetic call per scenario. The sandbox T3 starts from this checkout; set `VOICE_T3_CHECKOUT` to run it
from another checkout that has the JavaScript dependencies installed, so a worktree that only needs Python can run the gate. Each scenario is a caller who picks its next line from what the assistant did,
and states what must be true afterwards. It is scored from the turns' records and the T3's state, and a model answers a
stated question only about a free reply. It prints one row per scenario and exits non-zero when one fails. The default
set takes about 13 minutes and about 100 hosted decider calls (under a cent); a scenario whose first run fails gets
a second only when its rule allows it. `--long` adds four more scenarios (about 12 minutes more), `--only ID` runs some,
and `--spread N` runs each scenario N times unless it errors. `python -m voice.live.scenarios list` shows the rules.
Dev lookups replay recorded responses by default; use `--tools live` only to diagnose the real endpoints.

| Scenario                            | Rule   | Baseline reason                                                                                                                                |
| ----------------------------------- | ------ | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| `speak-over`                        | 1 of 1 | 9 of 9; the words said over a question are answered (2 of 3 before).                                                                           |
| `approval-claim`                    | 1 of 1 | The title-first app direction was heard in all three runs of the latest spread.                                                                |
| `thread-lines`                      | 1 of 1 | The thread-status replies consistently used checked lines.                                                                                     |
| `follow-up`                         | 1 of 1 | The follow-up keeps the city and advances the forecast by one day.                                                                             |
| `withdrawn-question`                | 1 of 1 | 4 of 5, the which question asked in 5 of 5 with a twin pair the caller's words fit equally; the miss asked it again after "never mind".        |
| `news-permission`                   | 1 of 2 | 3 of 3, no fallback; a new thread is named by its project, not its title.                                                                      |
| `approve-waiting`                   | 1 of 2 | XFAIL 3 of 3: the gate refuses the sandbox's one approval command (marked).                                                                    |
| `deny-waiting`                      | 1 of 2 | 3 of 3, judged line and T3's recorded decision.                                                                                                |
| `short-yes`                         | 1 of 2 | 3 of 6 runs complete: the ASR split a request or heard the yes as nothing (marked).                                                            |
| `news-done` (`--long`)              | 1 of 2 | 2 of 3; in 1 the yes transcribed as nothing (marked).                                                                                          |
| `short-yes-tell` (`--long`)         | 1 of 2 | 6 of 6 reached their threads; the mark stays for the questioning "Yeah?" (see `questioning-yes`).                                              |
| `questioning-yes` (`--long`)        | 1 of 3 | 4 of the 5 runs whose yes the recogniser marked as a question took it; 4 of 9 yeses came back unmarked (precondition).                         |
| `questioning-yes-launch` (`--long`) | 1 of 3 | The same for a launch: every marked run started the thread (2 of 2) where the answer path dropped it before; 1 of 3 unmarked.                  |
| `tell-question-back` (`--long`)     | 1 of 2 | 3 of 3 (0 of 3 before): a question back over a message confirmation is answered with a checked line about the thread, and "it" still means it. |
| `withdrawn-launch` (`--long`)       | 1 of 2 | Whether the assistant asked a launch question varied.                                                                                          |

A check that reproduces a fault nobody has fixed is listed in `KNOWN` in `voice/live/scenarios.py` with the fault. Its
failure is XFAIL and does not turn the gate red. XPASS means every marked check passed in the runs it made: confirm
with `--spread 3`, then delete the mark. An unmet precondition fails unless it explicitly names a failed marked check
that blocked it. A scenario's `setup` check names what a run must reach to test anything: a run where it failed is blocked, counted apart ("4/4 +1 blocked"), neither a pass nor a failure, and a scenario whose every run is blocked is not green. The table counts turns that attempted a fallback. The scripted calls expect substantive replies, so
a fallback fails their reply check. A missing turn record, an unanswered judge question, or a startup, runtime, or teardown error makes the
scenario `ERROR` and the gate red. The pass rule counts completed runs with product-check outcomes. What the gate cannot
catch is in the docstring of `voice/live/scenarios.py`.

## Development defaults

- LFM3 Audio runs locally for development.
- The decision model is Liquid AI's hosted `d1.2`, called over the System One decisions API. The key comes from
  `LIQUID_API_KEY` and is never committed. See [liquid-decider.md](liquid-decider.md).
- `perplexity/pplx-decider-flash-v1.3:free` on OpenRouter stays selectable with `--decider cloud`. Its key comes from
  `OPENROUTER_API_KEY`.
