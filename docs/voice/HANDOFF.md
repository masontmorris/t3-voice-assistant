# T3 app-call: coding-agent handoff

For Claude Code, Cursor, Codex, or any agent taking over release work on
[`voice/app-call`](https://github.com/masontmorris/t3-voice-assistant/tree/voice/app-call).
Start with [the voice index](README.md), [repo agent rules](../../AGENTS.md), and the
[open PRs targeting this branch](https://github.com/masontmorris/t3-voice-assistant/pulls?q=is%3Apr+is%3Aopen+base%3Avoice%2Fapp-call).

## Product and boundary

The product is a live voice interface for T3 threads: start or steer agent work, ask for status, handle approvals, and
return to the owner's call transcript. The T3 web client's [call transport](../../apps/web/src/voiceCall/) handles mic,
playback and the call WebSocket. [The Python live server](../../voice/live/server.py) runs the audio/turn pipeline;
LFM3 Audio serves ASR and speech locally through llama.cpp, and the decider handles routing. T3's typed task and grounding
rules live in [the T3 adapter](../../voice/live/t3_tasks.py) and [`voice/t3`](../../voice/t3/). The
[T3 server seam](../../apps/server/src/voiceSeam/) exposes authorized thread state and actions and records the owner's
call transcript. Keep T3 action policy and language at that boundary, not in the reusable segmentation, audio, or
transport core. See [seam design](seam-design.md) and [spoken acts](spoken-acts.md).

Weather, time, and other built-in lookups are developer tools, not product features. The live server defaults to
`--tools off`; the scenario harness defaults to fixture-backed `--tools replay`. A saved T3 transcript is distinct from
raw audio and diagnostic turn records, which are opt-in. Do not bundle LFM weights: the first-call installer pulls
pinned GGUFs from Hugging Face and verifies their hashes. Fork rebranding and the public name are deferred to launch,
not cleared by that decision; see [third-party terms](licenses.md).

## Branch and eval snapshot — 2026-12-03

Merged into `voice/app-call`:

- [#112](https://github.com/masontmorris/t3-voice-assistant/pull/112) recovers a silent call after realtime socket closure;
  [#113](https://github.com/masontmorris/t3-voice-assistant/pull/113) routes standalone approvals through the typed
  permission flow; [#115](https://github.com/masontmorris/t3-voice-assistant/pull/115) requires action-result grounding
  for free-form success claims.
- [#114](https://github.com/masontmorris/t3-voice-assistant/pull/114) adds archived startup-news, request-join and
  forecast-date replays; [#116](https://github.com/masontmorris/t3-voice-assistant/pull/116) keeps retry metadata out
  of no-pending replies; [#117](https://github.com/masontmorris/t3-voice-assistant/pull/117) routes speak-over to the
  caller's new request rather than the withdrawn thread.
- [#118](https://github.com/masontmorris/t3-voice-assistant/pull/118) redrafts and rechecks a status line before retrying
  spoken audio (Case 01; deterministic replay, not GPU verification); [#119](https://github.com/masontmorris/t3-voice-assistant/pull/119)
  splits local d1-2B claim detection from grounding; [#120](https://github.com/masontmorris/t3-voice-assistant/pull/120)
  launches native `llama-server` on Linux; [#121](https://github.com/masontmorris/t3-voice-assistant/pull/121)
  allows article variation in spoken thread titles; [#122](https://github.com/masontmorris/t3-voice-assistant/pull/122)
  adds a checked acknowledgment when a reply to thanks is refused.
- [#123](https://github.com/masontmorris/t3-voice-assistant/pull/123) protects the on-disk bearer secret;
  [#124](https://github.com/masontmorris/t3-voice-assistant/pull/124) makes raw call evidence opt-in;
  [#125](https://github.com/masontmorris/t3-voice-assistant/pull/125) surfaces turn and transcript save failures;
  [#126](https://github.com/masontmorris/t3-voice-assistant/pull/126) replays dev lookups and makes the forecast
  follow-up assert a supported one-day advance without an XFAIL;
  [#127](https://github.com/masontmorris/t3-voice-assistant/pull/127) keeps calls visible and endable across app routes;
  [#128](https://github.com/masontmorris/t3-voice-assistant/pull/128) adds GitHub-hosted Voice CI and the real-app call scenario.

Open at this snapshot: [#130](https://github.com/masontmorris/t3-voice-assistant/pull/130) restores Voice CI after the
global indicator merge (six missing seam entries and a denied-mic scenario that expected the old handshake order);
[#129](https://github.com/masontmorris/t3-voice-assistant/pull/129) adds the supported Linux/NVIDIA first-call installer,
setup entry point and authenticated readiness probe; [#106](https://github.com/masontmorris/t3-voice-assistant/pull/106)
trims unheard audio context after barge-in; [#105](https://github.com/masontmorris/t3-voice-assistant/pull/105) covers
relative dates in the dev forecast. Don't duplicate in-flight work.

The release audit reported **12/13 on T4** (forecast TLS timeout) and **30/30 archive replay**. Those were historical
results, not a run on the current head. #126 verified its deterministic lookup path across eight cities with zero
socket connects or subprocess launches, but not the full post-fix GPU gate. #129 reported one scripted first call and
saved transcript on a T4, not a packaged or physical-mic run. The [whole-call gate](README.md#before-merging-a-change-to-the-call)
still documents intermittent short confirmations and withdrawn questions, plus the sandbox approval XFAIL. A green
fixture replay, a scripted Chromium scenario, and a live model/audio pass are three different kinds of evidence.

White Circle was benchmarked and rejected for production claims checking: **32.7% false positives** and weak grounding
against opposite states. Don't substitute it for the local claims-checker work. Liquid's hosted `d1.2` decider is
available with `LIQUID_API_KEY` (or via `VOICE_ENV_FILE`); Modal and Hugging Face compute are also available through Mason
when needed. Verify the actual runner, model access and credentials before scheduling a run.

## Commands

From the checkout root on Linux, use Vite+ (`vp`; this branch pins Node 26.13.1 in
[`package.json`](../../package.json)). Run `vp i` once to refresh stale dependencies (a missing `@napi-rs/keyring` can
look like an evals typecheck failure). Avoid simultaneous high-memory typechecks. Use a disposable T3 home and open the
printed pairing URL; never use `~/.t3/userdata` or set `VITE_HTTP_URL` / `VITE_WS_URL`. Use Replay (dev) unless testing
a real provider, which needs its external CLI. For desktop build prerequisites (including `libsecret-1-dev` on Ubuntu),
see [the development runbook](../operations/00_development.md#first-checkout). A build is not a packaged smoke:

```bash
vp i
vp run build:desktop
vp run dev --home-dir /tmp/t3-voice-dev
```

CPU smoke and deterministic archive replays (Python 3.12 as in CI; install OS package `libportaudio2` on Ubuntu to run
live-audio tests). Compare the seam to the upstream mirror, and limit changed-file checks to your app-call diff:

```bash
git fetch --no-tags origin main:refs/remotes/origin/main
python3 voice/ci/check_seam.py --base origin/main
vp run check:changed origin/voice/app-call --concurrency 1

export VOICE_HOME="${VOICE_HOME:-$HOME/voice}"
python3 -m venv "$VOICE_HOME/venv-ci"
"$VOICE_HOME/venv-ci/bin/pip" install -r voice/live/requirements-client.txt
python3 -m venv "$VOICE_HOME/venv-mcp-time"
"$VOICE_HOME/venv-mcp-time/bin/pip" install mcp-server-time==2026.11.27
VOICE_PYTHON="$VOICE_HOME/venv-ci/bin/python" voice/ci/test.sh
"$VOICE_HOME/venv-ci/bin/python" -m unittest \
  voice.live.tests.test_archive_replay voice.live.tests.test_archive_harness_replays
```

The reference MCP executable is under `$VOICE_HOME/venv-mcp-time/bin/` on POSIX. Check
[`known_skips.txt`](../../voice/ci/known_skips.txt) and [`known_failures.txt`](../../voice/ci/known_failures.txt);
do not hide new regressions by expanding baselines. For seam replays that borrow a Codex recording, follow the
`thread/name/set` rename in [the existing fixture test](../../apps/server/src/orchestration-v2/testkit/CodexReplayFixtures.integration.test.ts)
or the replay can time out.

App-path checks, using the same commands as [Voice CI](../../.github/workflows/voice.yml):

```bash
(cd apps/server && vp test run src/voiceSeam/)
(cd apps/web && vp test run --project unit src/voiceCall/ src/components/chat/VoiceCallCard.logic.test.ts)
(cd scripts && node node_modules/@e2e-dev/web/dist/bin.js install --with-deps chromium)
(cd scripts && E2E_TELEMETRY_DISABLED=1 node_modules/.bin/e2e run --target web scenarios/voice-call.e2e.ts)
```

**GPU whole-call gate.** On the Ubuntu 22.04 T4 setup, use CUDA toolkit 12.8 and build llama.cpp `b12428` with
`-DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES=75`. Expect a slow build; don't run apt concurrently with driver setup.
Check `nvidia-smi`, the executable at `$VOICE_HOME/llamacpp/bin/llama-server`, and the pinned models at
`$VOICE_HOME/gguf` first. A fresh agent VM may not have a working driver, binary, or models. Use the Python venv above,
inject the Liquid key without printing it, and run under the GPU lease (host tooling at `~/.gpu/gpu_lease.py`, not
checked into this repo). For `--tools live` on Linux, point `VOICE_MCP_TIME` at the native executable if the reference
venv isn't installed under `VOICE_HOME`.

```bash
VOICE_PY="$VOICE_HOME/venv-ci/bin/python"
"$VOICE_PY" -m voice.live.scenarios list
"$VOICE_PY" "$HOME/.gpu/gpu_lease.py" run --holder app-call --purpose "whole-call gate" --max-minutes 30 -- \
  "$VOICE_PY" -m voice.live.scenarios gate
"$VOICE_PY" "$HOME/.gpu/gpu_lease.py" run --holder app-call --purpose "long whole-call gate" --max-minutes 60 -- \
  "$VOICE_PY" -m voice.live.scenarios gate --long --max-minutes 50
```

Append `--only follow-up` for the focused regression or `--spread N` to measure variation (budget for repeated
calls). Use `--tools live` only to diagnose real lookup endpoints. The gate starts its own isolated T3 sandbox; set
`VOICE_T3_CHECKOUT` to a dependency-installed checkout if needed. Evidence goes under `$VOICE_HOME/evidence/scenarios/`
by default; don't commit or publish private audio, transcripts, or credentials.

## Release order and working conventions

1. Get #130 onto the base and verify both GitHub-hosted Voice jobs on the resulting head. Recheck #129 there; prove the
   supported first-call flow, including readiness/identity before mic access, and keep unsupported platforms explicit.
2. Establish a clean GPU baseline after #126 and run the long gate. Tackle the highest reproducible misses first:
   short-yes segmentation/ASR, withdrawal and barge-in routing, checked reply/recital audio delivery (including Case
   01), and opposite-state claim grounding. Fix the reusable harness, prompt, routing or audio primitive, not a
   one-off scenario phrase. Use a failing-before replay plus live gate evidence for model/audio behavior. Fine-tune
   only if controlled evals still show persistent model error after those fixes.
3. Run the [packaged real-device smoke](README.md#release-checks) per supported desktop platform: loopback and tailnet,
   mic denial with dictation still usable, barge-in, navigation/hang-up and transcript outcome. Verify the privacy
   promise, secret permissions, and no bundled weights on the actual install. Clear third-party notices and the
   deferred release identity before public distribution.

Use pstack-style rigor: establish what ran and what failed, reproduce it, fix the common cause, prove the regression
and the neighboring cases, and review the diff before merge. Keep upstream changes small. Every changed file outside
`voice/` and `docs/voice/` needs a [seam allowlist](seam.md) entry; remove entries when the fork changes go away. Run
the GPU gate before merging changes to `voice/live`, `voice/prototype`, or `voice/t3`.

Merge into `voice/app-call` after Devin Review passes with no unresolved findings and no CI failures. Require Capy to
pass if it reviews; don't wait if it's out of credits. Some upstream Blacksmith jobs (e.g. Native fingerprint diff)
stay queued on the fork; distinguish a never-run job from a failed job. The GitHub-hosted Voice jobs are the relevant
executable release CI; don't waive a red result because a base fix is open. Coordinate overlapping work before starting
and escalate only genuine blockers, access/hardware needs, or product decisions to Mason.
