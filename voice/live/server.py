"""Live mode: microphone audio streams in over the tailnet, the prototype's pipeline runs each turn, and the reply
audio streams back.

    python -m voice.live.server [--host IP] [--port 8770] [--prompt FILE] [--silence-ms 700] [--max-minutes 55]

One client at a time connects over WebSocket with the shared secret in the X-Voice-Secret header. The secret is made
once in $VOICE_HOME/live/secret, read in-process, and never printed. The server binds to this machine's Tailscale
IPv4 address (`tailscale ip -4`) and refuses any address outside 100.64.0.0/10 other than loopback.

The browser client at voice/live/web/ is served from the same port: GET / (and its scripts) answers the page, and a
browser proves itself with `auth {secret}` as its first text frame, within AUTH_TIMEOUT_S of the handshake, since it
cannot set the header. The secret never goes in a URL, a log or the page.

Wire format. Binary frames are PCM16 mono: 16 kHz up from the client, LFM3's output rate down, 40 ms per frame
down. Text frames are JSON control messages:
  client -> server  hello {mode: vad|ptt, record, thread?}, ping {t}, ptt {down}, played {t, pcm}, position {turn,
                    reply, samples}, bye
  server -> client  ready, pong {t}, turn_start, turn_end, heard {text}, reply_start {turn, reply, rate},
                    say {text, relay?}, reply_end, duck, unduck, barge_in {turn}, turn_done

`position` is a client's answer to `barge_in`: how many samples of reply `reply` (its index in the turn, from
`reply_start`) it had handed to its output when it dropped the rest. It is the one report of where playback stopped,
sent on a barge-in only. `played` is the recording's copy of the audio itself, sent only on a recorded call.

`heard` is the caller's final transcript for the turn and `say` each piece of reply text as its audio goes out, with
`relay` set on a line that relays a T3 thread; they are the captions a client shows. A hello with `thread` opens the
call on that T3 thread (`T3Tasks.view`); one the seam cannot read closes the call with CLOSE_NO_THREAD, a hello
whose `environment` is not the seam's with CLOSE_OTHER_ENVIRONMENT, and one to a server without --t3 with CLOSE_NO_T3. With --allow-origin, a browser page from any origin but the server's
own and those is refused before the handshake.

Each turn runs `voice.prototype.run.run_clip` with the task gate and LFM3's end-of-utterance authority (injection (c),
the hybrid segmenter, the `gated` default from `voice/main`): live ASR, the segmenter and decider, the task service
with real weather and time lookups, the snapshot, and the reply. The endpointer in endpoint.py ends a turn after
--silence-ms of silence, or, with `--eou audio`, as soon as the local d1-Omni-2B says the person has finished
(voice/live/eou_audio.py), and never later than --silence-ms. With `--eou smart` the CPU model Smart Turn
(voice/live/eou_smart_turn.py) can instead hold a turn open past --silence-ms, to 2 s, when it hears a mid-thought pause.

One client connection is one call, and one call is one LFM3 voice session. The first turn opens it and every later
turn adds its audio and its reply to the same conversation. That session is the call's memory: the model hears what
the person and the assistant said on earlier turns, and no text copy of the call is ever put in front of it. The ASR,
segmenter, task service and tools session still start fresh per turn. A turn's audio goes to the ASR as it arrives
and to the voice session once, when the turn ends, so a turn that is cancelled leaves nothing behind in the call.

Speech that starts while a reply is still playing on the client is an overlap (voice/live/overlap.py). The client
ducks the reply, and the overlap keeps its audio until a verdict. Enough voiced speech makes it a barge-in: the
server mutes the turn, tells the client to drop what it buffered, and lets the turn finish, so the call's one
response is never cut off mid-stream and the history stays whole. The overlap's audio opens the next turn, which
starts once the previous one finishes, on the same session. A shorter overlap is transcribed once: a backchannel,
noise or the reply's own echo is dismissed and the reply plays on at full volume, and anything else barges in. Speech
after the reply has played starts a turn at once and drops only a still-running turn's later audio. Speech that starts
after a turn ended but before any reply audio continues that turn: the new turn gets the old one's audio first.

Every barge-in, by voice or push-to-talk, records what the person heard, since the muted reply still finishes inside
the session: the server reads back the part of the turn's replies the client had played (`played_part`), and keeps the
words the read-back matched (`heard_end`), or all of them when the reply had finished playing. `--barge-in-note on`
also puts one short note before the new turn's audio saying the person interrupted and heard only the reply's start.
It ships off: a 9-case A/B found no gain (docs/voice/barge-in.md). The note does not quote the words, because quoting
them made the model go on with the old reply (measured). `--trim-unheard on`, with a `--llama-server` that carries the
truncate patch, instead takes the unheard rest of the reply out of the session, keeps the heard words as its text, and
notes that the person cut it off there (`Conversation.trim`).

--snapshot picks what machine text enters the voice session. "note", the default, sends one short private note
after the turn's audio, and only on a turn that has a lookup to speak about: that it is running, its result, or
that it could not be done (`voice/prototype/run.py`, `task_note`). A turn with no lookup sends nothing, so the model
answers the audio it just heard. The measured reason is the call recorded in 20261116-152653: every reply was
preceded by a JSON list of the person's earlier turns, and the model answered the last line of that list, which is
the previous turn, in place of the audio. llama.cpp cannot delete an item from a session (measured:
`conversation.item.delete` is an unknown event type), so what goes in stays for the call. The older modes remain
for rerunning earlier experiments: "reply-no-utterance" and "reply" send the task snapshot as JSON before the reply,
"before-audio" sends the call's task state before the turn's audio, and "off" sends nothing. They also take
--recall, the numbered `call_turns` list and the recall sentence, which note mode never sends.

The call's one voice session is never restarted and never rebuilt from text. The recorded call restarted it every
eight turns and seeded the new session with the call's own text, and the first answered turn after each of its three
restarts was wrong: turn 10 answered the first line of the seed, and turns 17 and 28 repeated the person's words
(measured: 20261116-152653). A session's instructions are fixed once it holds a message, so the persona is read
when the call's first turn starts and a changed prompt file applies from the next call. How many turns fit in the
slot is in docs/voice/live-call3-fix.md.

A reply is heard while it is generated: each piece of audio goes to the client the moment the model makes it. After
the reply, `voice/live/facts.py` reads the days, dates, times, numbers and places in it and asks whether the person
said them in this call or a lookup gave them, and the turn's record keeps what that check would have refused. It is
a log and nothing else: it never holds, cuts, mutes or regenerates a reply (docs/voice/live-fact-check.md).

With --t3 on and the local d1-2B running, a free reply that says something about a thread is also checked against T3,
beside the reply and never in front of it (`voice/live/replycheck.py`). One that T3 does not support is corrected:
the rest of its audio is stopped through the barge-in path and a typed correction is spoken in its place, or, once it
has finished playing, spoken as a follow-up, or, while the caller is talking, held for a quiet moment
(docs/voice/live-reply-check.md).

With --t3 on, news from a T3 thread the voice started or sent to (it is working, its reply, it finished) is spoken
while the call is quiet, as its own short turn (`IdleTurn`). Quiet means no turn running, no reply playing, nobody
speaking, and IDLE_GRACE_S since the last of them. Every update carries typed acts. The writer drafts a line, then
the call's voice session says it. The draft passes the form and decider checks, and the call's reply must be the
draft's words and no others before the client gets any audio. A person turn with a T3 line says nothing free about
the person's words: its lookups follow the T3 line as updates. The client can duck or interrupt it, and the record
keeps the act's evidence. A line that does not play goes back to wait, a question nobody heard included.

The persona comes from --prompt (default $VOICE_HOME/live/prompt.txt), read when a call's first turn starts. When
the file is missing, note mode uses `NOTE_PERSONA` and the older modes the prototype's built-in persona.

Needs the GPU (run it inside the lease) and, for the decider, LIQUID_API_KEY (liquid, the default) or
OPENROUTER_API_KEY (cloud) from VOICE_ENV_FILE. Writes one JSON record and the turn's input and reply audio per turn
under --out, all under $VOICE_HOME, never in the repo. Stops on Ctrl+C, when $VOICE_HOME/live/STOP appears, or after
--max-minutes.
"""

import argparse
import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import subprocess
import threading
import time
from contextlib import AsyncExitStack, nullcontext
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from voice.live import eou_audio, eou_smart_turn
from voice.live.browser_recording import BrowserRecording, call_dir
from voice.live.endpoint import RATE, Audio, Check, End, Endpointer, Settings, Start, State, voiced_ms
from voice.live.overlap import (Overlap, OverlapSettings, Playback, Verdict, classify, played_part, transcribe,
                                 words)
from voice.local_decider.client import D1Client, decider as make_decider, default_decider
from voice.prototype.realtime import SERVER as LLAMA_SERVER, VOICE_HOME, Server, Session, write_pcm16
from voice.prototype.run import (FORMAT_LINES, NOTE_PERSONA, PERSONA, RESPONSE_CHECKPOINTS, WORD, by_ear, create_item,
                                 cut_note, floor_free, heard_end, interrupted_note, plain_text, run_clip, say_acts,
                                 truncate_item, update_session)
from voice.live.ledger import ConversationLedger
from voice.t3.speech import speakable
from voice.live.replycheck import ReplyCheck
from voice.live.transcript import CallTranscript
from voice.live.t3_tasks import ASKED_KINDS, local_summariser, summariser_choices
from voice.live.t3_tasks import Poller, T3Registry, T3TaskService, T3Tasks, Words, default_journal, \
    default_model, default_origin, default_token_file, live_writer
from voice.t3.verify import CLAIM_TIMEOUT_S, VERIFY_TIMEOUT_S
from voice.t3.verify import Decider as SpeechDecider
from voice.t3.verify import default_decider as default_speech_decider
from voice.prototype.segmenter import SEGMENTERS, use_decider_cache
from voice.tools.registry import open_registry

LIVE_HOME = VOICE_HOME / "live"
SECRET_FILE = LIVE_HOME / "secret"
PROMPT_FILE = LIVE_HOME / "prompt.txt"
STOP_FILE = LIVE_HOME / "STOP"
EVIDENCE = VOICE_HOME / "evidence" / "live"
HEADER = "X-Voice-Secret"
WEB_DIR = Path(__file__).resolve().parent / "web"
WEB_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/resample.js": ("resample.js", "text/javascript; charset=utf-8"),
    "/capture-worklet.js": ("capture-worklet.js", "text/javascript; charset=utf-8"),
    "/playback-worklet.js": ("playback-worklet.js", "text/javascript; charset=utf-8"),
}
# A browser cannot set X-Voice-Secret on its WebSocket handshake, so the page sends `auth {secret}` as its first
# text frame instead. The frame must arrive within this long after the socket opens, before any audio.
AUTH_TIMEOUT_S = 5.0
CLOSE_NO_THREAD, CLOSE_OTHER_ENVIRONMENT, CLOSE_ARCHIVED, CLOSE_NO_T3 = 4404, 4409, 4410, 4501
# How long a call's transcript may take to reach T3 after the call ended. A guess: a seam write is a local round trip,
# so this only bounds a stalled seam, which must not hold a stopping server.
RECORD_TIMEOUT_S = 15.0
TAILNET = ipaddress.ip_network("100.64.0.0/10")
UP_CHUNK_BYTES = RATE * 40 // 1000 * 2
DOWN_CHUNK_MS = 40
# One slot is held for the whole call by the call's one voice session. A turn also needs a slot for its ASR and one
# for the reply it generates, and the previous turn's reply can still be generating while the next turn's ASR runs.
# With two slots all 39 llama-server tasks of the 2026-11-16 17:38 replay ran on the one free slot, one at a time, and
# five turns' final transcripts arrived 27 to 30 s after their audio, against 0.03 to 0.28 s in the recorded call's
# three-slot server (measured).
SLOTS = 3
PLAYED_ESTIMATE = ("the server's estimate from the audio it sent and its playback clock, not the client's report; how "
                   "far it can run past what the client played is not measured")
# The barge-in read-back runs beside the turns, never in front of them; past this bound the record says `heard: null`.
# A guess sized for a few seconds of reply audio through the ASR session, not a measured read-back time.
READBACK_TIMEOUT_S = 5.0
# How long a barge-in waits for the client's report of where it stopped the reply before it falls back on the server's
# playback clock. The report is sent the moment the client gets `barge_in`, so this is one round trip with room to
# spare; the wait runs beside the turns, never in front of one.
POSITION_WAIT_S = 1.0
# Words between the position's reading and the read-back's past which the barge-in is logged.
HEARD_APART_WORDS = 2
# How long a barge-in turn waits for the trim's answer before its audio goes in without the note: about 25 times the
# slowest answer measured, 19 ms beside a session generating a long reply (median 10 ms, idle 1.1 ms;
# docs/voice/barge-in.md).
TRUNCATE_WAIT_S = 0.5
# Thread news is spoken only after the person and the assistant have both been quiet this long. A guess: longer than a
# breath between sentences, and short enough that news does not sit unsaid.
IDLE_GRACE_S = 1.5
# After the first piece of news, the rest of a burst gets this long to arrive, so a run's start, its reply and its end
# can be said in one short turn. A guess, not measured.
COALESCE_S = 1.0
QUIET_CHECK_S = 0.2
# Held sound is transcribed this often while it lasts (`judge_held`). On the noise rehearsal every burst transcribed
# empty, so the reply goes about this long after the sound starts instead of after it ends.
HELD_CHECK_S = 1.0


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def slots(asr_stagger=1):
    """llama-server slots for one call: the voice session, one per ASR lane, and one for the reply being generated."""
    return SLOTS + asr_stagger - 1
CALL_RULES = (
    "\n\nThis is one ongoing call, so what you and the person said earlier in it is still here. Only the newest "
    "task snapshot is current: earlier snapshots belong to earlier turns and may be out of date, so never speak a "
    "task or a result from one unless the newest snapshot has it. A question about what was said earlier is answered "
    "from the snapshot's call_turns, which lists the person's own turns oldest first and numbered; the task list says "
    "only where tasks stand, not what the person asked."
)


def shared_secret(path=SECRET_FILE):
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "x", encoding="utf-8") as handle:
            handle.write(secrets.token_hex(32))
    except FileExistsError:
        pass
    return path.read_text(encoding="utf-8").strip()


def tailscale_ipv4():
    result = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, check=True, timeout=10)
    return result.stdout.split()[0]


def check_bind(host):
    address = ipaddress.ip_address(host)
    if not (address in TAILNET or address.is_loopback):
        raise SystemExit(f"refusing to bind {host}: only a Tailscale address (100.64.0.0/10) or loopback")
    return host


def serve_page(connection, asset, hosts, web_dir):
    name, content_type = asset
    response = connection.respond(HTTPStatus.OK, (web_dir / name).read_text(encoding="utf-8"))
    del response.headers["Content-Type"]
    response.headers["Content-Type"] = content_type
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    connect_src = "'self'"
    # Some browsers need explicit WebSocket sources even when the socket shares the page's host and port.
    if len(hosts) == 1 and re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]{1,5})?", hosts[0]):
        connect_src += f" ws://{hosts[0]} wss://{hosts[0]}"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        f"connect-src {connect_src}; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    return response


PROXY_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "Forwarded")
SERVE_IDENTITY = "Tailscale-User-Login"


def direct_peer(peer, headers):
    """Whether a request comes from this machine or the caller's tailnet, so call audio and the secret never come
    from or go to anyone else. A loopback request that shows a proxy in front of it is Tailscale Serve's, and Serve
    sets SERVE_IDENTITY (stripping any copy the client sent) only for tailnet users, never for Funnel traffic from the
    public internet or for tagged devices."""
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    if address in TAILNET:
        return True
    if not address.is_loopback:
        return False
    proxied = any(headers.get(name) is not None for name in PROXY_HEADERS) or not all(
        loopback_host(host) for host in headers.get_all("Host"))
    return not proxied or bool(headers.get(SERVE_IDENTITY))


def loopback_host(host):
    name = urlsplit(f"//{host}").hostname or ""
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def authorize(secret, web_dir=WEB_DIR, origins=()):
    def check(connection, request):
        if not direct_peer(connection.remote_address[0], request.headers):
            print("refused a request that is not from this machine or the tailnet", flush=True)
            return connection.respond(HTTPStatus.FORBIDDEN, "only this machine and the tailnet may connect\n")
        if request.headers.get("Upgrade") is None and request.method == "GET":
            asset = WEB_FILES.get(request.path.partition("?")[0])
            if asset is not None:
                return serve_page(connection, asset, request.headers.get_all("Host"), web_dir)
            return connection.respond(HTTPStatus.NOT_FOUND, "not found\n")
        header = request.headers.get(HEADER, "")
        origin = request.headers.get("Origin")
        if origin is not None:
            if header and hmac.compare_digest(header.encode(), secret.encode()):
                return connection.respond(HTTPStatus.FORBIDDEN, "header auth is not for browsers\n")
            if origins and origin not in origins and urlsplit(origin).netloc not in request.headers.get_all("Host"):
                print(f"refused a browser connection from {connection.remote_address[0]}: origin not allowed",
                      flush=True)
                return connection.respond(HTTPStatus.FORBIDDEN, "origin not allowed\n")
            return None
        if not hmac.compare_digest(header.encode(), secret.encode()):
            print(f"refused a connection from {connection.remote_address[0]}: bad or missing secret", flush=True)
            return connection.respond(HTTPStatus.UNAUTHORIZED, "bad or missing secret\n")
        return None
    return check


def load_persona(path, default=PERSONA):
    """The persona text and a label for the record: the file's name and hash, or the built-in default."""
    if path is not None and path.is_file():
        text = path.read_text(encoding="utf-8").strip()
        if text:
            return text, f"{path.name} sha256:{hashlib.sha256(text.encode()).hexdigest()[:12]}"
    return default, "built-in default"


class TurnCancelled(RuntimeError):
    pass


class TurnDecider:
    """The shared decider, one call at a time across turns. A cancelled turn's segmenter thread stops at its next
    call."""

    def __init__(self, inner, lock):
        self.inner, self.lock, self.closed = inner, lock, False

    def call(self, route, body, label=""):
        with self.lock:
            if self.closed:
                raise TurnCancelled("turn cancelled")
            return self.inner.call(route, body, label=label)

    def __getattr__(self, name):
        return getattr(self.inner, name)


@dataclass
class Reply:
    """One reply a turn spoke: the text its audio was released on, and that audio. A turn can speak twice, an answer
    and then a task update, so a read-back of what played is matched against each reply's own text."""

    text: str = ""
    pcm: bytearray = field(default_factory=bytearray)
    sent_bytes: int = 0
    first_sent: float | None = None
    # The voice session's item for this reply, or None for audio the session did not make (`reply_item`).
    item: str | None = None
    # A line the barge-in trim never cuts: a relayed T3 line, a question the call waits on, or a correction.
    kept: bool = False
    # The act kinds of a relayed T3 line.
    acts: tuple[str, ...] = ()
    # Everything the model made for this reply, sent or not (a muted reply runs to its end): its text, its audio's
    # length, and for each piece of audio the length of the audio and of the text so far when it arrived.
    generated_text: str = ""
    generated_bytes: int = 0
    timeline: list = field(default_factory=list)

    def made(self, text, pcm):
        """A piece of this reply's audio arrived with the reply's text so far, whether or not it was sent."""
        self.generated_text = text
        self.generated_bytes += len(pcm)
        self.timeline.append((self.generated_bytes, len(text)))


def reply_item(voice, pcm):
    """The item of the voice session's latest response with audio, when `pcm` is that response's own audio from its
    start: a streamed reply's first piece, or a relay's whole line. None for any other audio, such as a line rendered
    ahead of time, which the session never held."""
    audio = getattr(voice, "audio", None)
    if not audio or not pcm:
        return None
    item, first = None, None
    for index, chunk in reversed(audio):
        found = voice.events[index].get("item_id")
        if item is not None and found != item:
            break
        item, first = found, chunk
    return item if item is not None and bytes(pcm).startswith(first) else None


ASKED_ACTS = frozenset(kind.value for kind in ASKED_KINDS)


@dataclass(frozen=True)
class Cut:
    """Where a barge-in stopped the caller hearing a turn's replies: the reply that was playing (`index` in the turn,
    `item` in the voice session) and the words of it they heard, "" for none."""

    index: int
    item: str
    heard: str


def spoken_end(reply, played):
    """Where the words that the first `played` bytes of `reply`'s audio said end in its generated text.

    LFM3 speaks a reply's words at an even pace across all the audio it makes for it, and writes each block's text
    before that block's audio, so audio never says a word the model had not yet written (docs/voice/stream-release.md).
    The words said are the reply's share of its whole text that the share of its whole audio carries, and never more
    than the words written when the audio at that point arrived (`timeline`). Checked against the read-back on 89
    barge-ins of the trim eval: a median of 0 words apart, within one word in 61."""
    text = reply.generated_text or reply.text
    total = reply.generated_bytes or len(reply.pcm)
    ends = [match.end() for match in WORD.finditer(text)]
    if played <= 0 or total <= 0 or not ends:
        return 0
    by_pace = round(len(ends) * min(1.0, played / total))
    written = next((length for audio, length in reply.timeline if audio >= played), len(text))
    said = min(by_pace, sum(end <= written for end in ends))
    return ends[said - 1] if said else 0


def hearing(replies, playing_index, played, transcript):
    """What the caller heard of a turn's `replies`, spoken in order, when reply `playing_index` had played `played`
    bytes of its audio, and a read-back of all the audio played said `transcript` (None when there is none): `heard`,
    the replies' text up to there; `cut`, the Cut for the playing reply, or None with `why`; `asked_unheard`, whether a
    question the call relayed was cut off before it had all played; and what each reading gave (`by`).

    Every reply before the playing one played whole. In the playing one the heard words end where its audio's position
    falls in its own text (`spoken_end`); the read-back's continuous match (`heard_end`) is the cross-check, recorded
    beside it. A turn whose playing reply, or a later one, is a kept line is never cut, nor one whose playing reply the
    session never made."""
    i = playing_index
    playing = replies[i]
    said = playing.generated_text or playing.text
    before = " ".join(reply.text for reply in replies[:i])
    offset = len(before) + 1 if i else 0
    end = spoken_end(playing, played)
    read_end = heard_end(before + (" " if i else "") + said, transcript) if transcript is not None else 0
    by_ear = min(len(said), max(0, read_end - offset)) if transcript is not None else None
    heard = ((before + " " if i else "") + said[:end]).strip()
    words = len(WORD.findall(said[:end]))
    by = {"position": said[:end].strip(), "read_back": None if by_ear is None else said[:by_ear].strip(),
          "words_past_read_back": None if by_ear is None else words - len(WORD.findall(said[:by_ear]))}
    last = max((match.end() for match in WORD.finditer(said)), default=0)
    unheard = replies[i:] if end < last else replies[i + 1:]
    asked = any(reply.kept and ASKED_ACTS & set(reply.acts) for reply in unheard)
    if any(reply.kept for reply in replies[i:]):
        cut, why = None, "a kept line"
    elif playing.item is None:
        cut, why = None, "not the session's reply"
    elif end >= last and i == len(replies) - 1:
        cut, why = None, "heard to the last word"
    else:
        cut, why = Cut(i, playing.item, said[:end].strip()), None
    return {"heard": heard, "cut": cut, "why": why, "asked_unheard": asked, "by": by}


def playing_at(replies, played):
    """The reply that was playing when `played` bytes of the turn's joined audio had played, and how far into it."""
    i, start = 0, 0
    while i < len(replies) - 1 and start + len(replies[i].pcm) <= played:
        start += len(replies[i].pcm)
        i += 1
    return i, played - start


@dataclass
class BargeIn:
    """What a barge-in turn knows of the reply it stopped: the read-back of what had played (`heard_before`) and the
    note it put in the session, if any. A continued turn takes it over with the audio it carries."""

    heard: asyncio.Task
    note: str | None = None
    note_item: dict | None = None
    # The turn whose replies were stopped.
    stopped: "MicTurn | None" = None
    # With --trim-unheard on: the trim, run once whichever turn holds the barge-in, and its record.
    trimming: asyncio.Task | None = None
    trim: dict | None = None

    def result(self):
        return self.heard.result() if self.heard.done() and not self.heard.cancelled() else None

    def record(self):
        if not self.heard.done():
            heard = {"heard": None, "pending": True}
        elif self.heard.cancelled():
            heard = {"heard": None, "error": "read-back cancelled: the call ended"}
        else:
            heard = self.heard.result()
            heard = {**heard, "cut": heard["cut"] and asdict(heard["cut"])} if "cut" in heard else heard
        trim = self.trim
        if trim is not None and trim.get("pending") and self.trimming is not None and self.trimming.done() \
                and not self.trimming.cancelled() and self.trimming.exception() is None:
            trim = {**self.trimming.result()[0], "late": True}
        return {**heard, "note": self.note, "note_item": self.note_item, "trim": trim}


def note_for(heard):
    """The note for the session after a barge-in, or None: only when part of the reply was heard and part was not."""
    return interrupted_note() if heard and heard["heard"] and not heard["whole"] else None


@dataclass(frozen=True)
class AudioFrame:
    pcm: bytes
    reply: Reply
    # The `say` caption for the text this audio carries, sent just before it and dropped with it when the turn is muted.
    caption: str | None = None


@dataclass(frozen=True)
class AudioDelivery:
    done: asyncio.Future[None]


class MicTurn:
    """One turn's microphone audio, the source `run_clip` streams from, plus the turn's live timings."""

    rate = RATE
    idle = False
    # The voice session gets the turn's audio once, when the turn ends. Streamed as it arrived, a turn that was
    # cancelled because the person kept talking left its audio in the session's buffer, and the turn that carried
    # that audio forward sent it again (measured: 20261116-152653 turns 8 to 10, 12 s of speech heard twice).
    voice_at_end = True

    def __init__(self, n, pcm):
        self.n, self.name = n, f"turn_{n:03d}"
        self.stem = self.name
        self.queue, self.pcm, self.audio_s = asyncio.Queue(), bytearray(), None
        self.started = time.perf_counter()
        self.speech_end = self.turn_end = self.first_audio = None
        self.out_rate, self.reply_started, self.speaking, self.replies = None, False, False, []
        self.muted, self.cancelled, self.carried_s = False, None, 0.0
        self.task = self.decider = self.overlap = self.barge_in = None
        self.parked = []
        self.checks, self.check = [], None
        # How much of the turn the endpointer would call voiced, set when it ends; None when nothing judged it (push to
        # talk). A turn with no words is said nothing only when this is small (`run.WORDLESS_MAX_VOICED_MS`).
        self.voiced_ms = None
        self.feed(pcm)

    def feed(self, pcm):
        self.pcm += pcm
        self.queue.put_nowait(pcm)

    def end(self, trailing_ms, threshold_dbfs=None):
        self.turn_end = time.perf_counter()
        self.speech_end = self.turn_end - trailing_ms / 1000
        if threshold_dbfs is not None:
            self.voiced_ms = voiced_ms(bytes(self.pcm), threshold_dbfs)
        self.queue.put_nowait(None)

    def cancel(self, reason):
        self.muted, self.cancelled = True, reason
        if self.decider is not None:
            self.decider.closed = True
        self.task.cancel()

    def mute(self, reason):
        """Speech arrived over this turn's reply. The call's voice session is shared, so the turn is not torn down:
        its remaining audio is dropped and it runs to its end, which leaves its reply in the conversation."""
        self.muted, self.cancelled = True, reason

    async def stream(self, voice, asr):
        while (chunk := await self.queue.get()) is not None:
            for offset in range(0, len(chunk), UP_CHUNK_BYTES):
                audio = base64.b64encode(chunk[offset:offset + UP_CHUNK_BYTES]).decode()
                await asr.send(type="input_audio_buffer.append", audio=audio)
        self.audio_s = len(self.pcm) / 2 / self.rate
        return voice.clock()

    async def send_voice(self, voice):
        pcm, step = bytes(self.pcm), RATE * 2
        for offset in range(0, len(pcm), step):
            await voice.send(type="input_audio_buffer.append",
                             audio=base64.b64encode(pcm[offset:offset + step]).decode())

    def metrics(self):
        def since(t, origin):
            return None if t is None or origin is None else round(t - origin, 4)
        return {
            "carried_audio_s": round(self.carried_s, 3),
            "detector_s": since(self.turn_end, self.speech_end),
            "speech_end_to_first_audio_sent_s": since(self.first_audio, self.speech_end),
            "turn_end_to_first_audio_sent_s": since(self.first_audio, self.turn_end),
            "cancelled": self.cancelled,
            "overlap": self.overlap,
            "eou_checks": list(self.checks),
            "voiced_ms": self.voiced_ms,
        }


class IdleTurn(MicTurn):
    """A turn the server starts while the call is quiet, to speak T3 news on the usual reply path."""

    idle = True

    def __init__(self, n):
        super().__init__(n, b"")
        self.turn_end = self.speech_end = self.started


class Conversation:
    """One connected client: its endpointer, its turns, and an outbox that keeps control and audio frames in order.

    The client connection is the call, so the conversation owns its voice session and transcript.
    `voice_turn` is the turn that currently has that session: the turn before it has finished, so its events and the
    new turn's cannot interleave."""

    def __init__(self, live, ws, secret):
        self.live, self.ws = live, ws
        self.sender: asyncio.Task | None = None
        self.secret = secret
        self.endpointer = Endpointer(live.settings)
        self.mode, self.ptt_down, self.turn = "vad", False, None
        self.outbox = asyncio.Queue()
        self.voice, self.voice_turn, self.session_turns, self.out_rate = None, None, 0, None
        self.persona = self.prompt_source = None
        self.ledger = ConversationLedger()
        self.pending, self.started = set(), time.perf_counter()
        self.playback, self.overlap = Playback(), None
        self.checks, self.read_backs = set(), set()
        self.trim_refused = False
        # Per stopped turn, the client's report of where it stopped that turn's reply on a barge-in.
        self.reports = {}
        self.heard_at, self.news = time.perf_counter(), None
        self.call_recording = None
        # A call opened on a T3 thread: the thread, when it started, and its transcript for the thread at the end.
        self.thread, self.call_started, self.transcript = None, None, CallTranscript()

    def voice_clock(self):
        """The voice session's clock is the turn's clock: the session outlives the turn, but its events arrive while a
        turn is running, and run_clip stamps its own events from the same start."""
        return time.perf_counter() - self.started

    def post(self, message, turn=None):
        self.outbox.put_nowait((turn, json.dumps(message)))

    def post_audio(self, turn, pcm, reply, caption=None):
        step = turn.out_rate * DOWN_CHUNK_MS // 1000 * 2
        for offset in range(0, len(pcm), step):
            self.outbox.put_nowait((turn, AudioFrame(pcm[offset:offset + step], reply, caption)))
            caption = None

    async def _send_loop(self):
        try:
            while True:
                turn, payload = await self.outbox.get()
                if isinstance(payload, AudioFrame):
                    if not turn.muted:
                        if payload.caption is not None:
                            await self.ws.send(payload.caption)
                        await self.ws.send(payload.pcm)
                        sent = time.perf_counter()
                        turn.first_audio = turn.first_audio or sent
                        payload.reply.first_sent = payload.reply.first_sent or sent
                        payload.reply.sent_bytes += len(payload.pcm)
                elif isinstance(payload, AudioDelivery):
                    payload.done.set_result(None)
                else:
                    await self.ws.send(payload)
        finally:
            while not self.outbox.empty():
                _, payload = self.outbox.get_nowait()
                if isinstance(payload, AudioDelivery):
                    payload.done.set_result(None)

    async def run(self):
        self.sender = sender = asyncio.create_task(self._send_loop())
        if self.live.t3 is not None:
            self.news = asyncio.create_task(self.speak_news())
        try:
            async for message in self.ws:
                if isinstance(message, bytes):
                    self.on_audio(message)
                else:
                    await self.on_control(json.loads(message))
        finally:
            try:
                await self.close()
            finally:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
                await self.finish_recording()

    async def browser_auth(self):
        """The page's first text frame carries the secret, since a browser cannot set the header. It must arrive
        before any audio and within AUTH_TIMEOUT_S, and the secret is never logged."""
        try:
            first = await asyncio.wait_for(self.ws.recv(), AUTH_TIMEOUT_S)
        except TimeoutError:
            await self.ws.close(1008, "auth did not arrive in time")
            return False
        except ConnectionClosed:
            return False
        if not (isinstance(first, str) and first.startswith("auth ")
                and hmac.compare_digest(first[5:].encode(), self.secret.encode())):
            print(f"refused a browser connection from {self.ws.remote_address[0]}: bad or missing auth",
                  flush=True)
            await self.ws.close(1008, "bad or missing auth")
            return False
        return True

    def start_recording(self, hello):
        """The page asks for a recording of the call in its hello; a native client does not, and records itself."""
        if self.call_recording is None and hello.get("record") and self.live.record_calls:
            try:
                self.call_recording = BrowserRecording(call_dir(self.live.out), mode=self.mode,
                                                       first_turn=self.live.turns + 1)
            except OSError as exc:
                print(f"call recording did not start: {exc!r}", flush=True)

    async def finish_recording(self):
        if self.call_recording is None:
            return
        try:
            await asyncio.shield(asyncio.to_thread(self.call_recording.finish, self.live.turns))
        except Exception as exc:
            print(f"call recording was not finalized: {exc!r}", flush=True)

    def on_audio(self, pcm):
        if self.call_recording is not None:
            self.call_recording.mic(pcm)
        if self.mode == "ptt":
            if self.ptt_down and self.turn is not None and self.turn.turn_end is None:
                self.turn.feed(pcm)
            return
        for event in self.endpointer.push(pcm):
            if isinstance(event, Start):
                self.on_start(event.pcm)
            elif isinstance(event, Check):
                if self.overlap is None:
                    self.check_end(event)
            elif isinstance(event, Audio) and self.overlap is None:
                self.turn.feed(event.pcm)
            elif isinstance(event, Audio):
                self.on_overlap_frame(event)
            elif self.overlap is None:
                self.end_turn(event.trailing_ms, event.forced)
            else:
                self.on_overlap_end(event.trailing_ms)

    def reply_audible(self):
        return self.playback.playing(time.perf_counter(), self.live.overlap_settings.grace_ms / 1000)

    def quiet(self, now):
        """Nobody is talking or about to: no turn running, no reply playing, no speech the endpointer is tracking, and
        IDLE_GRACE_S since the person last spoke and since the last reply audio."""
        turn = self.turn
        return (self.overlap is None and not self.ptt_down and self.endpointer.state is State.IDLE
                and (turn is None or turn.task.done()) and not self.playback.playing(now, IDLE_GRACE_S)
                and now - self.heard_at >= IDLE_GRACE_S)

    async def speak_news(self):
        """Speaks T3 news while the call is quiet, as its own short turn. A burst within COALESCE_S is one turn, with
        one line per update. News waits while anyone talks, and lines a turn took but never spoke go back."""
        t3 = self.live.t3
        while True:
            if not t3.has_news(idle=True):
                await self.live.news.wait()
                self.live.news.clear()
                await asyncio.sleep(COALESCE_S)
            while not self.quiet(time.perf_counter()):
                await asyncio.sleep(QUIET_CHECK_S)
            if t3.has_news(idle=True):
                # The turn owns its reservation, even when the idle loop is cancelled.
                await asyncio.wait({self.start_idle().task})

    def start_idle(self):
        self.live.turns += 1
        turn = IdleTurn(self.live.turns)
        turn.task = asyncio.create_task(self.run_idle(turn))
        self.pending.add(turn)
        turn.task.add_done_callback(lambda _: self.pending.discard(turn))
        self.turn = turn
        return turn

    def on_start(self, pcm):
        """Speech while a reply is audible waits for a verdict, holding its audio. So does sound after a turn ended
        whose reply is still coming: it may be noise, and only words continue that turn. Other speech starts a turn
        now. An overlap still being transcribed when speech resumes hands its audio to what comes next."""
        held = b""
        self.heard_at = time.perf_counter()
        if self.overlap is not None:
            held = bytes(self.overlap.pcm)
            for task in (self.overlap.task, self.overlap.early):
                if task is not None:
                    task.cancel()
            self.overlap = None
        if self.turn is not None and self.reply_audible():
            self.overlap = Overlap(self.live.overlap_settings, bytearray(held + pcm), self.playback.turn)
            self.post({"type": "duck", "turn": self.playback.turn})
            self.hold_floor(False)
        elif self.reply_coming():
            self.overlap = Overlap(self.live.overlap_settings, bytearray(held + pcm), self.turn.n, before_reply=True)
            self.hold_floor(True)
            self.overlap.early = asyncio.create_task(self.judge_held(self.overlap))
        else:
            self.start_turn(held + pcm)
            self.hold_floor(False)

    def reply_coming(self):
        """A person turn has ended and is still working on what to say."""
        turn = self.turn
        return turn is not None and not turn.idle and turn.turn_end is not None and not turn.task.done()

    def hold_floor(self, held):
        """While the call holds sound it has not judged, its voice session makes no response (`floor_free`) and no
        reply is released (`speak`, `speak_t3`): one could answer a request that is still growing. The turn's tools
        and drafts keep running. Letting go releases what the current turn parked; a turn the sound continued was
        cancelled first, and its parked reply with it."""
        floor = getattr(self.voice, "floor", None)
        if floor is None:
            return
        if held:
            floor.clear()
            return
        floor.set()
        turn = self.turn
        if turn is not None and turn.parked:
            parked, turn.parked = turn.parked, []
            for args in parked:
                self.speak(turn, *args)

    def floor_held(self):
        floor = getattr(self.voice, "floor", None)
        return floor is not None and not floor.is_set()

    def on_overlap_frame(self, event):
        overlap = self.overlap
        voiced = overlap.feed(event.pcm, event.level_dbfs, self.endpointer.noise_dbfs)
        if overlap.before_reply:
            self.note_reply(overlap)
        elif voiced:
            self.settle(Verdict.BARGE_IN, "voiced")
        elif not self.reply_audible():
            self.settle(None, "reply ended")

    def note_reply(self, overlap):
        """A reply became audible while the sound was held: it is ducked, as under any overlap, and the sound is
        judged against it from now on."""
        if not overlap.reply_heard and self.reply_audible():
            overlap.reply_heard = True
            self.post({"type": "duck", "turn": self.playback.turn})

    async def judge_held(self, overlap):
        """Held sound is judged on its transcript so far every HELD_CHECK_S, not only when it ends. Words before any
        reply continue the turn at once; over a reply, the overlap rules decide, so an interruption stops it; with
        nothing to act on yet, the reply goes and the sound is still held. Noise does not count as voiced here, so a
        reply is never stopped for sound alone."""
        while True:
            await asyncio.sleep(HELD_CHECK_S)
            try:
                text = await self.live.transcribe(bytes(overlap.pcm))
            except Exception:
                continue
            if self.overlap is not overlap or overlap.task is not None:
                return
            self.note_reply(overlap)
            if overlap.reply_heard:
                if classify(text, self.playback.text) is Verdict.BARGE_IN:
                    return self.settle(Verdict.BARGE_IN, "transcript so far", text)
            elif words(text):
                return self.settle(None, "words so far", text)
            self.hold_floor(False)

    def on_overlap_end(self, trailing_ms):
        overlap = self.overlap
        if overlap.early is not None:
            overlap.early.cancel()
        if not overlap.before_reply and overlap.voiced_ms < self.live.overlap_settings.min_voiced_ms:
            self.settle(Verdict.NOISE, "too short")
        else:
            overlap.task = asyncio.create_task(self.classify_overlap(overlap, trailing_ms))

    async def classify_overlap(self, overlap, trailing_ms):
        try:
            text = await self.live.transcribe(bytes(overlap.pcm))
            if overlap.before_reply:
                # A reply may have become audible while this transcript was coming, with no frame left to notice it.
                self.note_reply(overlap)
            if overlap.before_reply and not overlap.reply_heard:
                # Before any reply, sound is either words that go on with the request, or nothing to act on.
                verdict, how = (None if words(text) else Verdict.NOISE), "words"
            else:
                verdict, how = classify(text, self.playback.text), "transcript"
        except Exception as exc:
            text, how = None, f"transcript failed: {exc!r}"
            verdict = None if overlap.before_reply and not overlap.reply_heard else Verdict.BARGE_IN
        if self.overlap is overlap:
            self.settle(verdict, how, text, trailing_ms)

    def settle(self, verdict, how, transcript=None, trailing_ms=None):
        """The overlap's verdict. A barge-in, or speech the reply finished under, becomes a turn that opens with all
        of the overlap's audio; a dismissed overlap is logged with its audio and the reply plays on."""
        overlap, self.overlap = self.overlap, None
        if overlap.early is not None and overlap.early is not asyncio.current_task():
            overlap.early.cancel()
        entry = overlap.record(verdict or "turn", how, time.perf_counter(), transcript)
        self.live.log_overlap(entry, None if verdict in (None, Verdict.BARGE_IN) else overlap.pcm)
        if verdict is not Verdict.BARGE_IN and (not overlap.before_reply or overlap.reply_heard):
            self.post({"type": "unduck", "turn": overlap.turn, "verdict": str(verdict or "turn")})
        if verdict in (None, Verdict.BARGE_IN):
            self.start_turn(bytes(overlap.pcm), barge_in=verdict is Verdict.BARGE_IN)
            self.turn.overlap = entry
            if trailing_ms is not None:
                self.end_turn(trailing_ms, False)
        self.hold_floor(False)

    async def heard_before(self, turn, remaining_s, speaking, reported=None):
        """What the person heard of `turn`'s replies before talking over them, or None if it never spoke.

        Where playback stopped is the client's own report (`position`, the samples of the playing reply it handed to its
        output), awaited for at most POSITION_WAIT_S from `reported`, else the server's playback clock. `heard` is the
        replies' text up to the words that audio said (`hearing`), the replies joined in the order they were spoken; all
        of it when nothing was left to play and the reply had ended (`whole`); None when the read-back of the played
        audio failed or took longer than READBACK_TIMEOUT_S, though the cut still follows the position. A reply still
        `speaking` was not heard whole even when its audio ran out. The words are worked out once the turn has ended, so
        a muted reply's whole text and audio are known."""
        if turn is None or not turn.replies:
            return None
        report = None
        if reported is not None:
            try:
                report = await asyncio.wait_for(asyncio.shield(reported), POSITION_WAIT_S)
            except TimeoutError:
                report = None
        replies, rate = turn.replies, turn.out_rate
        sent = b"".join(reply.pcm for reply in replies)
        sent_s = len(sent) / 2 / rate
        index = report.get("reply") if report else None
        if isinstance(index, int) and 0 <= index < len(replies) and isinstance(report.get("samples"), int):
            into = min(len(replies[index].pcm), max(0, report["samples"]) * 2)
            played = sum(len(reply.pcm) for reply in replies[:index]) + into
            whole = index == len(replies) - 1 and into >= len(replies[index].pcm) and not speaking
            source = "the client's report"
        else:
            played = len(played_part(sent, rate, remaining_s))
            index, into = playing_at(replies, played)
            whole = remaining_s <= 0 and not speaking
            source = PLAYED_ESTIMATE
        heard = {"whole": whole, "played_s": round(played / 2 / rate, 3), "played_s_is": source}
        if whole:
            return {"heard": " ".join(reply.text for reply in replies), "cut": None, "why": "heard whole", **heard}
        transcript, error = "", None
        if played:
            try:
                transcript = await asyncio.wait_for(self.live.hear_reply(sent[:played], rate), READBACK_TIMEOUT_S)
            except TimeoutError:
                transcript, error = None, f"read-back timed out after {READBACK_TIMEOUT_S} s"
            except Exception as exc:
                transcript, error = None, repr(exc)
        if turn.task is not None and not turn.task.done():
            await asyncio.wait({turn.task})
        found = hearing(replies, index, into, transcript)
        apart = found["by"]["words_past_read_back"]
        if apart is not None and abs(apart) > HEARD_APART_WORDS:
            print(f"{turn.name}: the position says {apart:+d} words against the read-back", flush=True)
        if error is not None:
            return {**found, "heard": None, "error": error, **heard}
        return {**found, **heard}

    async def trim(self, barge):
        """Takes what the caller did not hear of the stopped replies out of the voice session (`truncate_item`), brings
        the call's other records of those replies to what was heard (`cut_records`), and returns the trim's record with
        the note for the session: they were cut off there, and whether they heard any of the reply. No cut takes
        nothing out and sends no note; neither does a session that refuses the truncate, which is logged once a call."""
        heard = barge.result()
        cut = heard.get("cut") if heard else None
        if cut is None:
            record = {"cut": None, "why": heard.get("why") if heard else "nothing known"}
            if heard and heard.get("asked_unheard") and self.live.t3 is not None:
                # A relayed question the caller did not hear to its end: open again, and asked again when the
                # caller's turn is done, through the news path.
                record["question"] = ("asked again" if await asyncio.to_thread(self.live.t3.unheard_question)
                                      else "not the open question")
            return record, None
        started = time.perf_counter()
        answer = await truncate_item(self.voice, cut.item, cut.heard)
        record = {"cut": asdict(cut), **answer, "ms": round((time.perf_counter() - started) * 1000, 1)}
        if not answer["accepted"]:
            if not self.trim_refused:
                self.trim_refused = True
                print(f"trim refused by the voice session, the call goes on untrimmed: {answer.get('answer')}",
                      flush=True)
            return record, None
        self.cut_records(barge.stopped, cut)
        return record, cut_note(bool(cut.heard))

    def cut_records(self, turn, cut):
        """The ledger's replies for `turn` and the call transcript's lines for them become what the caller heard: the
        replies before the cut whole, the cut one to its heard words, and none after it, each marked cut off."""
        replies = turn.replies
        said = [reply.text for reply in replies[:cut.index]] + ([cut.heard] if cut.heard else [])
        self.ledger.cut(turn.name, said)
        for n, reply in enumerate(replies[cut.index:]):
            self.transcript.cut(reply, cut.heard if n == 0 else "")

    async def on_control(self, message):
        kind = message.get("type")
        if kind == "hello":
            self.mode = "ptt" if message.get("mode") == "ptt" else "vad"
            if not await self.view_thread(message.get("thread"), message.get("environment")):
                return
            self.start_recording(message)
            await self.ws.send(json.dumps({"type": "ready", "mode": self.mode, **vars(self.live.settings),
                                           **self.live.summarisers(), "record": self.call_recording is not None}))
        elif kind == "summariser":
            t3 = self.live.t3
            ok = t3 is not None and await asyncio.to_thread(t3.use_summariser, str(message.get("id")))
            print(f"summariser {message.get('id')!r}: {'chosen' if ok else 'not offered'}", flush=True)
            await self.ws.send(json.dumps({"type": "summariser", "ok": bool(ok), **self.live.summarisers()}))
        elif kind == "ping":
            await self.ws.send(json.dumps({"type": "pong", "t": message.get("t")}))
        elif kind == "position":
            # Where the client stopped a reply on a barge-in: tiny, and sent only then.
            reported = self.reports.pop(message.get("turn"), None)
            if reported is not None and not reported.done():
                reported.set_result({"reply": message.get("reply"), "samples": message.get("samples")})
        elif kind == "played" and self.call_recording is not None:
            self.call_recording.played(message)
        elif kind == "bye" and self.call_recording is not None:
            self.call_recording.hangup = True
        elif kind == "ptt" and self.mode == "ptt":
            down = bool(message.get("down"))
            if down and not self.ptt_down:
                self.start_turn(b"", barge_in=self.reply_audible())
            elif self.ptt_down and not down and self.turn is not None:
                self.end_turn(0, False)
            self.ptt_down = down

    def heard(self, turn, text):
        self.transcript.heard(turn.n, text)
        self.post({"type": "heard", "turn": turn.n, "text": text})

    async def view_thread(self, thread_id, environment_id=None):
        """A call opened from a T3 thread starts with that thread in view. One the seam cannot read, or one from another
        T3 environment than the seam's, ends the call, so the caller never talks about a thread the voice cannot see or
        acts on a different thread that shares its id."""
        if thread_id is None:
            return True
        t3 = self.live.t3
        if t3 is None:
            await self.ws.close(CLOSE_NO_T3, "this voice server runs without T3")
            return False
        if environment_id is not None and await asyncio.to_thread(
                t3.serves, str(environment_id), time.monotonic()) is False:
            await self.ws.close(CLOSE_OTHER_ENVIRONMENT, "the voice server works with another T3 environment")
            return False
        state = await asyncio.to_thread(t3.view, str(thread_id), time.monotonic())
        if state is None:
            await self.ws.close(CLOSE_NO_THREAD, "the voice server cannot see this thread")
            return False
        if state.archived:
            await self.ws.close(CLOSE_ARCHIVED, "the thread is archived")
            return False
        self.thread, self.call_started = str(thread_id), utc_now()
        t3.on_spoken = lambda update: self.transcript.spoken(tuple(a.kind.value for a in update.acts),
                                                             tuple(update.sequences))
        return True

    def finish_call(self):
        """The call has ended: stop collecting its transcript and hand back the save to run once the call has let go
        of the T3 state the next call needs, or None when there is nothing to record."""
        t3, lines = self.live.t3, self.transcript.wire()
        if t3 is None or self.thread is None:
            return None
        t3.on_spoken = None
        if not lines:
            return None
        return self.save_transcript(t3, self.thread, f"call-{self.call_started}", self.call_started, utc_now(), lines)

    @staticmethod
    async def save_transcript(t3, thread, call_id, started, ended, lines):
        """Record a finished call's transcript on its thread, within RECORD_TIMEOUT_S. A failure is logged without the
        transcript and never spoken; the call has already ended."""
        try:
            done = await asyncio.wait_for(
                asyncio.to_thread(t3.record_call, thread, call_id, started, ended, lines), RECORD_TIMEOUT_S)
        except TimeoutError:
            print("call transcript was not recorded: T3 did not answer in time", flush=True)
            return
        except Exception as exc:
            print(f"call transcript was not recorded: {type(exc).__name__}", flush=True)
            return
        print(f"call transcript {'recorded' if done else 'was not recorded: T3 did not take it'} "
              f"({len(lines)} lines)", flush=True)

    def start_turn(self, pcm, barge_in=False):
        """A new turn starts. A barge-in stops the reply the client is playing. A turn that has spoken and is still
        running drops its later audio, such as a task update, rather than talk over the person; it keeps running,
        because closing it mid-response would cut the call's one session off.

        A barge-in turn records what the person heard of the reply it stopped; a turn that continues another takes
        that record, and any note already sent, along with the audio."""
        prior, carry, barge = self.turn, b"", None
        if barge_in:
            now = time.perf_counter()
            if prior is not None and prior.replies:
                reported = asyncio.get_running_loop().create_future()
                self.reports[prior.n] = reported
                barge = BargeIn(asyncio.create_task(self.heard_before(prior, self.playback.until - now,
                                                                      prior.speaking, reported)), stopped=prior)
                self.read_backs.add(barge.heard)
                barge.heard.add_done_callback(self.read_backs.discard)
            self.stop_playback(now)
        if prior is not None:
            if prior.reply_started:
                if barge_in or not prior.task.done():
                    if prior.speaking:
                        self.transcript.interrupted(prior.n)
                    prior.mute("barge_in" if barge_in else "superseded")
            elif prior.idle:
                if not prior.task.done():
                    prior.cancel("superseded")
            elif not prior.task.done():
                prior.cancel("continued")
                carry = bytes(prior.pcm)
                barge, prior.barge_in = barge or prior.barge_in, None
        self.live.turns += 1
        turn = MicTurn(self.live.turns, carry + pcm)
        turn.carried_s, turn.barge_in = len(carry) / 2 / RATE, barge
        turn.task = asyncio.create_task(self.run_turn(turn, prior.task if prior is not None else None))
        self.pending.add(turn)
        turn.task.add_done_callback(lambda _: self.pending.discard(turn))
        self.turn = turn
        self.post({"type": "turn_start", "turn": turn.n, "carried_audio_s": round(turn.carried_s, 3)})

    def stop_playback(self, now):
        """Drop what the client has buffered of the reply and stop counting it as playing: a barge-in, or a reply
        replaced by its correction."""
        if self.playback.turn is not None and self.playback.until > now:
            self.transcript.interrupted(self.playback.turn)
        self.post({"type": "barge_in", "turn": self.playback.turn})
        self.playback.stop(now)

    def reply_check(self, turn):
        """The check of this turn's free replies against T3, or None without a thread service or a decider for it."""
        live = self.live
        if live.t3 is None or live.claims is None:
            return None

        def playing():
            if not turn.replies or turn.out_rate is None:
                return None
            sent_s = len(turn.replies[-1].pcm) / 2 / turn.out_rate
            remaining = max(0.0, self.playback.until - time.perf_counter()) if self.playback.turn == turn.n else 0.0
            return max(0.0, sent_s - remaining), sent_s

        return ReplyCheck(
            facts=live.t3.claim_facts, judge=live.claims.claims, reoffers=live.claims.reoffers,
            correction=lambda thread_id, replying_to: live.t3.correction(thread_id, replying_to),
            playing=playing, muted=lambda: turn.muted,
            owns=lambda: self.playback.turn in (None, turn.n),
            speaking=lambda: self.overlap is not None or self.endpointer.state is not State.IDLE,
            stop_playback=lambda: self.stop_playback(time.perf_counter()))

    def check_end(self, check):
        """One ask of the audio model at a check point, unless the turn already ended or an answer is still coming."""
        turn = self.turn
        if self.live.eou is None or turn is None or turn.turn_end is not None:
            return
        if turn.check is not None and not turn.check.done():
            return
        turn.check = asyncio.create_task(self.ask_end(turn, check))
        self.checks.add(turn.check)
        turn.check.add_done_callback(self.checks.discard)

    async def ask_end(self, turn, check):
        """Ends the turn here when the model says the person has finished, holds it open when the model says they are
        pausing mid-thought, and otherwise leaves the silence rule alone.

        The answer is bounded by the check's deadline: past it the turn ends at the silence rule as it always did, so a
        slow or broken model costs no turn and never holds one. `Policy.judge` drops an answer about a pause that is
        over, even when the silence now running has lasted as long: the answer is about the audio at the check point.
        """
        policy, silent_ms = self.live.eou.policy, check.silent_ms
        deadline = policy.deadline_s(silent_ms, policy.fallback_ms(silent_ms, self.live.settings.silence_ms))
        tail = bytes(turn.pcm)[-int(policy.window_s * RATE) * 2:]
        started = time.perf_counter()
        try:
            answer = await bounded(asyncio.to_thread(self.live.eou.p_done, tail, deadline), deadline)
        except Exception as exc:
            turn.checks.append({"silent_ms": silent_ms, "p": None, "error": type(exc).__name__,
                                "ms": round((time.perf_counter() - started) * 1000, 1), "ended": False})
            return
        current = turn is self.turn and turn.turn_end is None
        verdict = policy.judge(self.endpointer, check, answer, self.live.settings.silence_ms) if current else None
        turn.checks.append({"silent_ms": silent_ms, "p": round(answer.p_done, 4), "ms": answer.ms,
                            "ended": verdict == "end", "held": verdict == "hold"})
        if verdict == "end":
            self.end_turn(silent_ms, False)
        elif verdict == "hold":
            self.endpointer.hold()

    def end_turn(self, trailing_ms, forced):
        self.heard_at = time.perf_counter()
        threshold = (self.endpointer.threshold() if self.mode != "ptt" and self.endpointer.noise_dbfs is not None
                     else None)
        self.endpointer.finish(trailing_ms)
        self.turn.end(trailing_ms, threshold)
        self.post({"type": "turn_end", "turn": self.turn.n, "trailing_ms": trailing_ms, "forced": forced})

    def on_voice_event(self, event):
        """Every event on the call's voice session belongs to the turn that has the session right now.

        Reply audio is not forwarded here. The turn screens the reply's text as it arrives and hands `speak` only the
        audio whose text passed, so a reply that names a day, date, time, number or place the call never gave is never
        heard."""
        turn = self.voice_turn
        if turn is None:
            return
        if event.get("type") == "session.created":
            self.out_rate = turn.out_rate = event["session"]["audio"]["output"]["format"]["rate"]

    def speak(self, turn, text, pcm, done, relay=False, acts=(), kept=False):
        """Send a reply to the client as its audio is released: `reply_start` before the first piece, each piece in
        40 ms frames, and `reply_end` once the reply is `done`. A muted turn sends no more audio but still ends the
        reply it started, so the client is not left waiting for the rest."""
        if self.floor_held() and not turn.reply_started:
            turn.parked.append((text, pcm, done))
            return
        now = time.perf_counter()
        if pcm and turn.muted and turn.speaking and turn.replies:
            turn.replies[-1].made(text, pcm)
        if pcm and not turn.muted:
            if not turn.speaking:
                turn.speaking, turn.reply_started = True, True
                turn.replies.append(Reply(item=reply_item(self.voice, pcm), kept=relay or kept, acts=tuple(acts)))
                self.post({"type": "reply_start", "turn": turn.n, "rate": turn.out_rate,
                           "reply": len(turn.replies) - 1}, turn)
            reply = turn.replies[-1]
            reply.made(text, pcm)
            new_text = text[len(reply.text):] if text.startswith(reply.text) else text
            reply.text = text
            reply.pcm += pcm
            self.playback.add(len(pcm) / 2 / turn.out_rate, new_text.strip(), now, turn.n)
            caption = None
            if new_text.strip():
                self.transcript.said(reply, turn.n, new_text, relay=relay, acts=acts)
                caption = json.dumps({"type": "say", "turn": turn.n, "text": new_text, **({"relay": True} if relay else {})})
            self.post_audio(turn, pcm, reply, caption)
        if done and turn.speaking:
            turn.speaking = False
            self.post({"type": "reply_end", "turn": turn.n}, turn)

    async def speak_t3(self, turn, line, pcm):
        """Release a checked call reply and settle delivery from the frames the sender wrote."""
        checked = speakable(line, "speak_t3")
        await floor_free(self.voice)
        if turn.muted or (self.sender is not None and self.sender.done()):
            return b"", None
        self.speak(turn, checked.text, pcm, True, relay=True, acts=tuple(a.kind.value for a in checked.acts))
        reply = turn.replies[-1]
        done = asyncio.get_running_loop().create_future()
        self.outbox.put_nowait((turn, AudioDelivery(done)))
        try:
            await asyncio.shield(done)
        except asyncio.CancelledError:
            # The sender may already have written frames. Settle using the actual byte count.
            await asyncio.shield(done)
        del reply.pcm[reply.sent_bytes:]
        return bytes(reply.pcm), None if reply.first_sent is None else reply.first_sent - self.started

    async def open_voice(self):
        """Open a voice session with the persona chosen at the start of the call."""
        live = self.live
        if self.persona is None:
            noted = live.args.snapshot == "note"
            self.persona, self.prompt_source = load_persona(live.prompt_file, NOTE_PERSONA if noted else PERSONA)
            if not noted:
                self.persona += CALL_RULES
        voice = await Session.open(live.url, "voice", self.voice_clock, on_event=self.on_voice_event)
        try:
            created = await voice.wait_for("session.created")
            self.out_rate = created["session"]["audio"]["output"]["format"]["rate"]
            # Only a session that may take a reply back asks llama-server to keep the state from before each one.
            checkpoints = {"response_checkpoints": RESPONSE_CHECKPOINTS} if live.trim_unheard else {}
            if live.t3 is not None:
                config = {"type": "realtime", "instructions": self.persona + FORMAT_LINES["c"],
                          "output_modalities": ["text", "audio"], **checkpoints}
                await update_session(voice, config)
                voice.config = config
            elif checkpoints:
                await update_session(voice, {"type": "realtime", **checkpoints})
            voice.floor = asyncio.Event()
            voice.floor.set()
        except BaseException:
            await voice.close()
            raise
        self.voice = voice
        self.session_turns = 0

    async def ensure_voice(self):
        if self.voice is not None and self.voice.closed:
            voice, self.voice = self.voice, None
            await voice.close()
        if self.voice is None:
            await self.open_voice()

    async def run_turn(self, turn, prior):
        live = self.live
        turn.decider = TurnDecider(live.decider, live.decider_lock)
        partial = {}
        try:
            if prior is not None:
                await asyncio.gather(prior, return_exceptions=True)
            await self.ensure_voice()
            self.voice_turn, self.session_turns = turn, self.session_turns + 1
            turn.out_rate, self.started = self.out_rate, time.perf_counter()
            barge = turn.barge_in
            waits = live.barge_in_note or live.trim_unheard
            if barge is not None and waits and barge.note is None and barge.trim is None:
                # Only with the note or the trim on does a turn wait for its read-back, at most READBACK_TIMEOUT_S.
                # asyncio.wait, not await: cancelling a turn that is continued must not cancel the read-back it hands on.
                waited = time.perf_counter()
                await asyncio.wait({barge.heard})
                waited = round(time.perf_counter() - waited, 3)
                if live.trim_unheard:
                    # One trim per barge-in: a turn that continues this one waits on the same task, never a second.
                    if barge.trimming is None:
                        barge.trimming = asyncio.create_task(self.trim(barge))
                    done, _ = await asyncio.wait({barge.trimming}, timeout=TRUNCATE_WAIT_S)
                    if done:
                        barge.trim, barge.note = barge.trimming.result()
                    else:
                        # The answer still comes before anything this turn sends: the server runs events in order.
                        barge.trim = {"pending": True, "waited_s": TRUNCATE_WAIT_S}
                    barge.trim["read_back_wait_s"] = waited
                else:
                    barge.note = note_for(barge.result())
                if barge.note is not None:
                    barge.note_item = await create_item(self.voice, plain_text(barge.note))
            record = await run_clip(turn, "c", False, live.url, turn.decider, live.args.delay, live.out, partial,
                                    live.args.segmenter, live.tools, "gated", persona=self.persona,
                                    voice=self.voice, snapshot_mode=live.args.snapshot,
                                    prior_snapshot=self.ledger.snapshot,
                                    speak=lambda text, pcm, done, kept=False: self.speak(turn, text, pcm, done,
                                                                                         kept=kept),
                                    prior_utterances=tuple(turn_text["user"] for turn_text in self.ledger.conversation()
                                                           if "user" in turn_text),
                                    prior_tasks=tuple(self.ledger.tasks), asr_stagger=getattr(live.args, "asr_stagger", 1),
                                    simulate_tasks=getattr(live.args, "mock_tools", False), final_decider=True,
                                    recall=live.args.recall, context=self.ledger.context(),
                                    prior_results=tuple(self.ledger.results()),
                                    prior_replies=tuple(self.ledger.replies()),
                                    task_service=live.task_service,
                                    send_checked=lambda line, pcm: self.speak_t3(turn, line, pcm),
                                    is_muted=lambda: turn.muted, reply_check=self.reply_check(turn),
                                    on_heard=lambda text: self.heard(turn, text))
            # Sound still being judged may continue this turn: until it is known, the turn has not finished.
            await floor_free(self.voice)
        except asyncio.CancelledError:
            record = {"clip": turn.name, "cancelled": turn.cancelled, **partial}
        except Exception as exc:
            record = {"clip": turn.name, "error": repr(exc), **partial}
        finally:
            self.voice_turn = None
        turn.decider.closed = True
        if live.t3 is not None and live.t3.has_news(idle=True):
            live.news.set()
        self.ledger.record(record, muted=turn.muted)
        record["ledger"] = self.ledger.record_dict()
        record["live"] = {**turn.metrics(), "prompt": self.prompt_source, "endpointer": vars(live.settings),
                          "mode": self.mode, "snapshot": live.args.snapshot, "recall": live.args.recall,
                          "eou": getattr(live.args, "eou", "silence"),
                          "barge_in": None,
                          "call": {"turn": len(self.ledger.turns), "session_turn": self.session_turns}}
        write_pcm16(live.out / f"{turn.name}_input.wav", bytes(turn.pcm), RATE)
        self.write_record(turn, record)
        if turn.barge_in is not None and not turn.barge_in.heard.done():
            turn.barge_in.heard.add_done_callback(lambda _: self.write_record(turn, record))
        if turn.barge_in is not None and turn.barge_in.trimming is not None and not turn.barge_in.trimming.done():
            turn.barge_in.trimming.add_done_callback(lambda _: self.write_record(turn, record))
        replies = [r for r in record.get("replies", []) if r.get("text") and r.get("delivery", "sent") == "sent"]
        done = {"type": "turn_done", "turn": turn.n, "transcript": record.get("final_transcript"),
                "replies": [r.get("text") for r in replies], "error": record.get("error"),
                "cancelled": turn.cancelled,
                "rows": [r["row"] for r in replies if r.get("row")],
                "metrics": {**record.get("metrics", {}), **turn.metrics()}}
        self.post(done)
        print(f"{turn.name} {json.dumps(done['metrics'])}", flush=True)

    async def run_idle(self, turn):
        live, timeline = self.live, []
        updates = live.t3.reserve_news(idle=True)
        entries = [live.t3.news_entry(update, f"conv_{turn.stem}") for update in updates]
        unsent = {id(update): update for update in updates}
        record = {"clip": turn.name, "idle": True, "final_transcript": None,
                  "t3_updates": [asdict(update) for update in updates], "task_updates": entries, "timeline": timeline,
                  "replies": []}

        def log(kind, **detail):
            timeline.append({"t": round(self.voice_clock(), 4), "kind": kind, **detail})

        try:
            if not turn.muted:
                await self.ensure_voice()
                self.voice_turn, self.session_turns = turn, self.session_turns + 1
                turn.out_rate, self.started = self.out_rate, time.perf_counter()
                log("task_updates", updates=entries)
                for update, entry in zip(updates, entries):
                    draft_update = replace(update)
                    words = Words(live.t3, lambda _: draft_update)

                    def delivered(state):
                        if state == "sent":
                            live.t3.ack_news(unsent.pop(id(update)))
                            # The worded acts name the thread as T3 titles it now: news made before it had a title
                            # names it only here, and "it" on the next turn means this thread.
                            update.acts = draft_update.acts
                            live.t3.spoke(update, news=True)

                    reply, sent = await say_acts(
                        self.voice, turn.out_rate, self.voice_clock(), entry, words, self.ledger.context(), log,
                        send_audio=lambda line, pcm: self.speak_t3(turn, line, pcm), record_delivery=delivered,
                        is_muted=lambda: turn.muted)
                    update.acts, update.sequences = draft_update.acts, draft_update.sequences
                    update.problems, update.refused, update.tries = draft_update.problems, draft_update.refused, draft_update.tries
                    record["replies"].append({"kind": "t3_update", "row": update.row, **reply})
                    if sent:
                        suffix = f"_{len(record['replies'])}" if len(record["replies"]) > 1 else ""
                        write_pcm16(live.out / f"{turn.stem}_t3_update{suffix}.wav", sent, turn.out_rate)
                    log("reply", reply="t3_update", text=reply["text"])
                    if turn.muted:
                        break
        except asyncio.CancelledError:
            turn.cancelled = turn.cancelled or "cancelled"
            record["cancelled"] = turn.cancelled
        except Exception as exc:
            record["error"] = repr(exc)
        finally:
            self.voice_turn = None
            if unsent:
                live.t3.retry_news(list(unsent.values()))
                record["given_back"] = True
        self.ledger.record(record, muted=turn.muted)
        record["live"] = {**turn.metrics(), "idle": True, "barge_in": None,
                          "call": {"turn": len(self.ledger.turns), "session_turn": self.session_turns}}
        self.write_record(turn, record)
        replies = [r for r in record["replies"] if r["delivery"] == "sent"]
        rows = [r["row"] for r in replies if r["row"]]
        self.post({"type": "turn_done", "turn": turn.n, "idle": True, "transcript": None,
                   "replies": [r["text"] for r in replies], "rows": rows, "error": record.get("error"),
                   "cancelled": turn.cancelled, "given_back": bool(record.get("given_back")),
                   "metrics": turn.metrics()})
        print(f"{turn.name} idle {json.dumps({'rows': rows, 'muted': turn.muted})}", flush=True)

    def write_record(self, turn, record):
        """The turn's record, written when the turn ends and again when a read-back still pending then lands."""
        if turn.barge_in is not None:
            record["live"]["barge_in"] = turn.barge_in.record()
        (self.live.out / f"{turn.name}.json").write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")

    async def close(self):
        if self.news is not None:
            self.news.cancel()
        if self.overlap is not None:
            for task in (self.overlap.task, self.overlap.early):
                if task is not None:
                    task.cancel()
        for task in (*self.checks, *self.read_backs):
            task.cancel()
        turns = list(self.pending)
        for turn in turns:
            turn.cancel("disconnected")
        if self.sender is not None:
            self.sender.cancel()
        await asyncio.gather(*(turn.task for turn in turns), return_exceptions=True)
        self.voice_turn = None
        if self.voice is not None:
            await self.voice.close()


class Live:
    def __init__(self, args, url, decider, tools, out, decider_lock=None, eou=None, *, secret, claims=None):
        self.args, self.url, self.decider, self.tools, self.out = args, url, decider, tools, out
        self.task_service = self.t3 = None
        self.claims = claims
        self.news = asyncio.Event()
        self.secret = secret
        self.eou = eou
        # With an audio decider the endpointer also names the points of silence at which the turn may end.
        check_ms = eou.policy.check_ms if eou is not None else ()
        self.settings = Settings(silence_ms=args.silence_ms, start_ms=args.start_ms, preroll_ms=args.preroll_ms,
                                 floor_dbfs=args.floor_dbfs, margin_db=args.margin_db, max_turn_s=args.max_turn_s,
                                 check_ms=check_ms, hold_ms=eou.policy.hold_ms if eou is not None else 0)
        self.prompt_file, self.decider_lock = args.prompt, decider_lock or threading.Lock()
        self.active, self.turns, self.overlaps = None, 0, 0
        self.saves: set[asyncio.Task] = set()
        self.overlap_settings = OverlapSettings(confirm_ms=getattr(args, "confirm_ms", OverlapSettings.confirm_ms))
        self.barge_in_note = getattr(args, "barge_in_note", "off") == "on"
        self.trim_unheard = getattr(args, "trim_unheard", "off") == "on"
        self.record_calls = getattr(args, "call_recording", "off") == "on"

    async def transcribe(self, pcm):
        return await transcribe(self.url, pcm, Session)

    async def hear_reply(self, pcm, rate):
        """What a reply's played audio says, at the session's own rate: the read-back `heard_before` matches against the
        reply's text."""
        return await by_ear(self.url, rate)(pcm)

    def summarisers(self):
        """The summary models this server offers and the one in use, for the page's picker."""
        t3 = self.t3
        if t3 is None:
            return {"summarisers": [], "summariser": None}
        return {"summarisers": [{"id": key, "label": label} for key, (label, _) in t3.summarisers.items()],
                "summariser": t3.summariser()}

    def log_overlap(self, entry, pcm):
        """One line per overlap in overlaps.jsonl; a dismissed overlap's audio is kept beside it, since no turn holds
        it."""
        self.overlaps += 1
        entry["n"] = self.overlaps
        if pcm is not None:
            entry["audio"] = f"overlap_{self.overlaps:03d}.wav"
            write_pcm16(self.out / entry["audio"], bytes(pcm), RATE)
        with open(self.out / "overlaps.jsonl", "a", encoding="utf-8") as log:
            log.write(json.dumps(entry) + "\n")
        print(f"overlap {json.dumps(entry)}", flush=True)

    def header_authed(self, ws):
        """A Python client proves itself with the header before the handshake; the page proves itself later, with
        the auth frame `browser_auth` waits for."""
        header = ws.request.headers.get(HEADER, "") if ws.request is not None else ""
        return bool(header) and hmac.compare_digest(header.encode(), self.secret.encode())

    async def handler(self, ws):
        conversation = Conversation(self, ws, self.secret)
        if not self.header_authed(ws) and not await conversation.browser_auth():
            return
        if self.active is not None:
            await ws.close(1013, "another client is connected")
            return
        self.active = conversation
        if self.t3 is not None:
            await asyncio.to_thread(self.t3.begin_call)
        print(f"client connected from {ws.remote_address[0]}", flush=True)
        try:
            await conversation.run()
        finally:
            # This call's own state goes before the next call may begin; its transcript saves after, never in the way.
            save = conversation.finish_call()
            if self.t3 is not None:
                self.t3.end_call()
            self.active = None
            print("client disconnected", flush=True)
            if save is not None:
                task = asyncio.create_task(save)
                self.saves.add(task)
                task.add_done_callback(self.saves.discard)


async def wait_for_stop(max_minutes, stop_file=STOP_FILE):
    deadline = time.monotonic() + max_minutes * 60
    while time.monotonic() < deadline:
        if stop_file.exists():
            print("STOP file found", flush=True)
            return
        await asyncio.sleep(1)
    print(f"stopping after --max-minutes {max_minutes}", flush=True)


async def watch_lag(limit_s=1.0):
    """Prints each stall of the event loop.

    The client's socket, the ASR's events and every reply share this loop, so a stall is the first thing to read for a
    turn that arrived late, a final transcript that timed out, or a client whose keepalive expired. The 2026-11-16
    17:38 replay's turn 38 held 11.9 s of the person's audio and never reached a transcript: the client closed the
    call on a keepalive ping timeout, and its records cannot say whether this loop was stalled."""
    woke = time.perf_counter()
    while True:
        await asyncio.sleep(0.2)
        now = time.perf_counter()
        if now - woke - 0.2 >= limit_s:
            print(f"event loop stalled for {now - woke - 0.2:.2f} s", flush=True)
        woke = now


async def main_async(args):
    host = check_bind(args.host or tailscale_ipv4())
    secret = shared_secret()
    args.stop_file.unlink(missing_ok=True)
    use_decider_cache(args.decider_cache, args.decider_budget)
    out = args.out or EVIDENCE / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    url = f"ws://127.0.0.1:{args.lfm_port}/v1/realtime"
    # One KV pool for both sessions. Split evenly, the voice session got a third of -c while the ASR session used a
    # few hundred tokens of its share (measured: n_ctx_slot = 11008 in the recorded call's llama-server log).
    lfm_args = ("-c", str(args.lfm_ctx), "-kvu")
    cloud_lock = threading.Lock()
    tools_context = nullcontext() if args.mock_tools else open_registry(lock=cloud_lock)
    eou_mode, eou_port = getattr(args, "eou", "silence"), getattr(args, "eou_port", eou_audio.PORT)
    eou_context = eou_audio.server(eou_port, out / "eou-server.log") if eou_mode == "audio" else nullcontext()
    async with AsyncExitStack() as stack:
        tools = stack.enter_context(tools_context)
        binary = llama_binary(args)
        server = stack.enter_context(Server(args.lfm_port, out / "llama-server.log", lfm_args,
                                            slots(getattr(args, "asr_stagger", 1)),
                                            **({"binary": binary} if binary else {})))
        decider = stack.enter_context(make_decider(args.decider, out))
        eou_server = stack.enter_context(eou_context)
        eou = open_eou(args, eou_mode, eou_server, eou_port)
        t3 = None
        loop, news = asyncio.get_running_loop(), asyncio.Event()
        # The gate takes a second connection to the local decider's d1-2B when it runs one, as the speech decider does.
        shared_gate = f"http://{decider.host}:{decider.port}" if args.decider == "d1" else None
        local_text, gate = stack.enter_context(local_summariser(
            getattr(args, "local_text", "auto") if getattr(args, "t3", "off") == "on" else "off", out, shared_gate))
        if getattr(args, "t3", "off") == "on":
            writer = live_writer(url)
            if writer is not None:
                await stack.enter_async_context(writer)
            # With the local decider, T3's own decisions (line checks, reply reads, thread picks) are made locally too,
            # on a second connection: the client keeps one request in flight and the segmenter holds the first.
            speech_decider = (SpeechDecider(D1Client(f"http://{decider.host}:{decider.port}"))
                              if args.decider == "d1" else default_speech_decider())
            # Whether an earlier summary answers the final question is asked on a connection of its own, bounded like
            # the hosted decider's, so it always fits inside the status line's wait.
            reuse = (SpeechDecider(D1Client(f"http://{decider.host}:{decider.port}", timeout_s=VERIFY_TIMEOUT_S))
                     if args.decider == "d1" else None)
            t3 = T3Tasks.open(default_origin(), default_token_file(), default_journal(), default_model(),
                              speech_decider, writer=writer, reuse=reuse)
            t3.summarisers = summariser_choices(local_text, gate)
            t3.use_approval_gate(gate)
            t3.resume(time.monotonic())
            poller = Poller(t3, notify=lambda: loop.call_soon_threadsafe(news.set)).start()
            stack.callback(poller.stop)
            tools = T3Registry(tools, t3.pending_requests)
            print(f"t3 tasks on: {len(t3.follow.journal.live())} live threads and "
                  f"{len(t3.follow.journal.held())} held follow-ups resumed, text model "
                  f"{'on' if t3.model else 'off'}", flush=True)
        # A free reply is checked against T3 by the summary gate's d1-2B, on a connection of its own.
        claims = SpeechDecider(D1Client(gate, timeout_s=CLAIM_TIMEOUT_S)) if gate and t3 is not None else None
        print(f"reply check {'on' if claims else 'off (no local d1-2B: --local-text off)'}", flush=True)
        live = Live(args, url, decider, tools, out, cloud_lock,
                    eou=eou, secret=secret, claims=claims)
        live.news = news
        if t3 is not None:
            live.t3, live.task_service = t3, partial(T3TaskService, t3=t3)
        watcher = asyncio.create_task(watch_lag())
        stack.callback(watcher.cancel)
        async with serve(live.handler, host, args.port,
                         process_request=authorize(secret, origins=tuple(getattr(args, "allow_origin", ()))), max_size=2 ** 20):
            _, prompt_source = load_persona(args.prompt)
            print(f"llama-server pid {server.proc.pid} healthy after {server.startup_s:.1f} s", flush=True)
            print(f"live server on ws://{host}:{args.port}, prompt: {prompt_source}, records: {out}", flush=True)
            await wait_for_stop(args.max_minutes, args.stop_file)
            if live.active is not None:
                await live.active.ws.close(1001, "server stopping")
        if live.saves:
            await asyncio.wait(live.saves, timeout=RECORD_TIMEOUT_S)


def llama_binary(args):
    """The --llama-server to run, or None for the installed build. One that is not there runs the installed build with
    the trim off, and says so once: the call goes on as it would without the flag."""
    binary = getattr(args, "llama_server", None)
    if binary is None or Path(binary).is_file():
        return binary
    print(f"llama-server {binary} not found: running {LLAMA_SERVER}, trim off", flush=True)
    args.trim_unheard = "off"
    return None


EOU_MODES = ("silence", "audio", "smart")


def eou_default(environ=os.environ):
    """`$VOICE_EOU`, or silence when it is unset or empty. A value that is not a mode stops the server: a typo must not
    quietly pick one."""
    mode = environ.get("VOICE_EOU") or "silence"
    if mode not in EOU_MODES:
        raise SystemExit(f"VOICE_EOU={mode!r} is not one of {', '.join(EOU_MODES)}")
    return mode


async def bounded(awaitable, seconds):
    """`awaitable`, or TimeoutError once `seconds` have passed. The one place an end-of-turn answer is timed."""
    return await asyncio.wait_for(awaitable, seconds)


def eou_policy(args, base):
    """`base` with the command line's overrides: theta, the hold's theta and cap, and the check points. A hold cap above
    `eou_audio.MAX_HOLD_MS` is cut to it, and said."""
    over = {"theta": getattr(args, "eou_theta", None), "hold_theta": getattr(args, "eou_hold_theta", None),
            "hold_ms": getattr(args, "eou_hold_ms", None),
            "check_ms": tuple(int(ms) for ms in args.eou_checks.split(",")) if getattr(args, "eou_checks", None) else None}
    if (over["hold_ms"] or 0) > eou_audio.MAX_HOLD_MS:
        print(f"--eou-hold-ms {over['hold_ms']} is over the {eou_audio.MAX_HOLD_MS} ms maximum, using the maximum",
              flush=True)
    return replace(base, **{key: value for key, value in over.items() if value is not None})


def open_eou(args, mode, eou_server, eou_port):
    """What ends a turn besides the silence rule, or None. A model that is not there is said once and left out."""
    if mode == "audio" and eou_server is not None:
        eou = eou_audio.Decider(f"http://127.0.0.1:{eou_port}", eou_policy(args, eou_audio.Policy()))
        print(f"d1-Omni pid {eou_server.proc.pid} on port {eou_port} after {eou_server.startup_s:.1f} s: "
              f"checks {eou.policy.check_ms}, theta {eou.policy.theta}", flush=True)
        return eou
    if mode == "smart":
        eou, reason = eou_smart_turn.load(eou_policy(args, eou_smart_turn.POLICY))
        if eou is None:
            print(f"end of turn: Smart Turn is not available ({reason}), so the silence rule ends every turn", flush=True)
            return None
        p = eou.policy
        print(f"end of turn: Smart Turn on the CPU: checks {p.check_ms}, ends at {p.theta} or more, holds at {p.hold_theta} "
              f"to {p.hold_ms} ms", flush=True)
        return eou
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", help="bind address; this machine's Tailscale IPv4 when left out")
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--prompt", type=Path, default=PROMPT_FILE, help="persona file, read at each call start")
    parser.add_argument("--silence-ms", type=int, default=700, help="trailing silence that ends a turn")
    parser.add_argument("--local-text", choices=["auto", "on", "off"], default="auto",
                        help="keep LFM3-1.7B loaded so the page can choose it for thread summaries "
                             "(auto: when its model file is present and --t3 is on)")
    parser.add_argument("--eou", choices=list(EOU_MODES), default=eou_default(),
                        help="what ends a turn: the trailing silence alone (silence), the local d1-Omni-2B asked "
                             "whether the person finished at 150, 300 and 500 ms (audio), or Smart Turn on the CPU "
                             "asked at its own points, which can also hold a turn open past --silence-ms (smart). "
                             "Every model's answer is bounded and the silence rule is the fallback. Default silence, "
                             "or $VOICE_EOU, which must be one of these when it is set")
    parser.add_argument("--eou-theta", type=float, default=None,
                        help="the P(done) that ends a turn early (the mode's own default)")
    parser.add_argument("--eou-hold-theta", type=float, default=None,
                        help="the P(done) at or below which a turn is held open (the mode's own default)")
    parser.add_argument("--eou-hold-ms", type=int, default=None,
                        help=f"the silence a held turn waits for, 0 for never, at most {eou_audio.MAX_HOLD_MS}: a larger "
                             "value is cut to that (the mode's own default)")
    parser.add_argument("--eou-checks", default=None, help="comma-separated ms of silence at which the model is asked")
    parser.add_argument("--eou-port", type=int, default=eou_audio.PORT,
                        help=f"the audio model's llama-server port (default {eou_audio.PORT})")
    parser.add_argument("--start-ms", type=int, default=100, help="voiced audio that starts a turn")
    parser.add_argument("--preroll-ms", type=int, default=300, help="audio kept from before the turn started")
    parser.add_argument("--floor-dbfs", type=float, default=-50.0, help="a frame below this level is never speech")
    parser.add_argument("--margin-db", type=float, default=10.0, help="how far above the noise floor speech must be")
    parser.add_argument("--max-turn-s", type=float, default=30.0, help="end a turn that runs this long")
    parser.add_argument("--confirm-ms", type=int, default=OverlapSettings.confirm_ms,
                        help="voiced speech over a playing reply that stops it (default 600); shorter speech is "
                             "transcribed and a backchannel, noise or echo leaves the reply playing")
    parser.add_argument("--barge-in-note", choices=["on", "off"], default="off",
                        help="tell the voice session what the person heard of the reply a barge-in stops, before the "
                             "new turn's audio (default off: the A/B found no gain; the turn record keeps what was "
                             "heard either way)")
    parser.add_argument("--trim-unheard", choices=["on", "off"], default="off",
                        help="after a barge-in, take the part of the reply the person did not hear out of the voice "
                             "session, keep the heard part as text, and tell the session it was cut off there; needs "
                             "--llama-server with the truncate patch (default off)")
    parser.add_argument("--llama-server", type=Path, default=None,
                        help=f"the llama-server binary for LFM3 (default {LLAMA_SERVER})")
    parser.add_argument("--call-recording", choices=["on", "off"], default="off",
                        help="record each browser call as call-NNN/conversation.wav in --out: the microphone as "
                             "received and the audio the page reported playing, on one timeline (default off)")
    parser.add_argument("--allow-origin", action="append", default=[], metavar="ORIGIN",
                        help="a page origin, such as the T3 app's, that may open a browser call; once any is given, "
                             "pages from other origins than this server's own are refused (repeatable)")
    parser.add_argument("--max-minutes", type=float, default=55.0, help="stop the server after this long")
    parser.add_argument("--stop-file", type=Path, default=STOP_FILE,
                        help="stop when this file appears (default $VOICE_HOME/live/STOP)")
    parser.add_argument("--segmenter", choices=sorted(SEGMENTERS), default="hybrid")
    parser.add_argument("--snapshot", choices=["note", "reply-no-utterance", "reply", "before-audio", "off"],
                        default="note",
                        help="what machine text enters the voice session: one short note after the audio on a turn "
                             "with a lookup (default), the task snapshot before the reply with the person's own "
                             "words dropped, the snapshot with everything, the snapshot before the turn's audio, or "
                             "nothing")
    parser.add_argument("--recall", choices=["off", "note"], default="note",
                        help="how a question about the call reaches the model: the numbered turns inside the "
                             "snapshot item (off), or those turns plus one plain sentence naming the turn the "
                             "question asks about, as the newest item before the reply (note, default)")
    parser.add_argument("--decider", choices=["liquid", "cloud", "d1"], default=default_decider())
    parser.add_argument("--delay", type=float, default=4.0, help="seconds a mock task takes (default 4)")
    parser.add_argument("--mock-tools", action="store_true", help="no real lookups: every task runs on the mock")
    parser.add_argument("--t3", choices=["off", "on"], default="off",
                        help="on: the decider may pick t3_start, t3_ask, t3_tell and t3_stop, which run on the fork's "
                             "T3 server through the voice seam (VOICE_T3_ORIGIN, VOICE_T3_TOKEN_FILE, "
                             "VOICE_T3_JOURNAL); off by default")
    parser.add_argument("--asr-stagger", type=int, default=1, choices=[1, 2, 3, 4, 6, 12],
                        help="transcription sessions fed the same audio, shifted by 0.96 s / N so the live "
                             "transcript updates N times per block (default 1: one update per 0.96 s)")
    parser.add_argument("--lfm-port", type=int, default=8095)
    parser.add_argument("--lfm-ctx", type=int, default=32768, help="LFM3's total context (default 32768)")
    parser.add_argument("--out", type=Path, help="records directory; a new one under $VOICE_HOME/evidence/live")
    parser.add_argument("--decider-cache", type=Path, default=EVIDENCE / "decider-cache")
    parser.add_argument("--decider-budget", type=int, default=200, help="stop when the ledger holds this many attempts")
    args = parser.parse_args()
    if args.segmenter != "hybrid":
        parser.error("the gated turn needs the hybrid segmenter")
    if args.t3 == "on" and args.mock_tools:
        parser.error("--t3 on needs the real registry: the decider's tool question offers the T3 tools")
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
