/// <reference lib="dom" />
// @effect-diagnostics-next-line nodeBuiltinImport:off - a scripted voice server for the browser's call
import * as NodeCrypto from "node:crypto";
// @effect-diagnostics-next-line nodeBuiltinImport:off - a scripted voice server for the browser's call
import * as NodeFSP from "node:fs/promises";
// @effect-diagnostics-next-line nodeBuiltinImport:off - a scripted voice server for the browser's call
import * as NodeHttp from "node:http";
// @effect-diagnostics-next-line nodeBuiltinImport:off - a scripted voice server for the browser's call
import type * as NodeNet from "node:net";
// @effect-diagnostics-next-line nodeBuiltinImport:off - a scripted voice server for the browser's call
import * as NodePath from "node:path";

import { expect } from "e2e";

import { T3_HOME } from "../e2e.config.ts";
import { makeState, runPromise, test, WEB } from "./t3.ts";

// The app's whole call path against a scripted voice server: Settings, the call button, the real
// capture and playback worklets and socket, captions, a barge-in, a call kept across navigation,
// hang-up, and the transcript the voice server records through T3's real voice seam. Only the
// microphone (a tone, since CI has no device) and the voice server's speech are scripted.

const SECRET = "scenario-voice-secret";
const RATE = 16_000;

/** Seconds of quiet PCM16 at the reply rate: enough to carry a caption's playback mark. */
const quiet = (seconds: number) => Buffer.alloc(Math.round(RATE * seconds) * 2);

type Peer = {
  readonly text: (frame: string | object) => void;
  readonly binary: (bytes: Buffer) => void;
  readonly close: (code: number) => void;
  readonly drop: () => void;
};

type Behaviour = "answer" | "refuse" | "drop";

/** A WebSocket voice server on loopback that speaks voice/live/server.py's browser protocol. */
function scriptedVoiceServer(onRecord: (lines: ReadonlyArray<Line>) => Promise<void>) {
  let behaviour: Behaviour = "answer";
  let micBytes = 0;
  const waiters: Array<() => void> = [];
  let peer: Peer | null = null;
  let hello: { thread: string; environment: string } | null = null;
  const lines: Line[] = [];
  const heardText: string[] = [];
  let startedAt = new Date();
  const notify = () => waiters.splice(0).forEach((wake) => wake());

  const server = NodeHttp.createServer((_, response) => response.writeHead(426).end());
  server.on("upgrade", (request, socket: NodeNet.Socket) => {
    const key = request.headers["sec-websocket-key"];
    const accept = NodeCrypto.createHash("sha1")
      .update(`${key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`)
      .digest("base64");
    socket.write(
      `HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`,
    );
    const frame = (opcode: number, payload: Buffer) => {
      const length = payload.length;
      const head =
        length < 126
          ? Buffer.from([0x80 | opcode, length])
          : length < 65_536
            ? Buffer.from([0x80 | opcode, 126, length >> 8, length & 0xff])
            : Buffer.concat([Buffer.from([0x80 | opcode, 127, 0, 0, 0, 0]), uint32(length)]);
      if (!socket.destroyed && !socket.writableEnded) socket.write(Buffer.concat([head, payload]));
    };
    const current: Peer = {
      text: (message) =>
        frame(0x1, Buffer.from(typeof message === "string" ? message : JSON.stringify(message))),
      binary: (bytes) => frame(0x2, bytes),
      close: (code) => {
        frame(0x8, Buffer.from([code >> 8, code & 0xff]));
        socket.end();
      },
      drop: () => socket.destroy(),
    };
    // A dropped or refused call ends its socket from either side; neither is this test's failure.
    socket.on("error", () => undefined);
    let buffered = Buffer.alloc(0);
    let authed = false;
    socket.on("data", (chunk: Buffer) => {
      buffered = Buffer.concat([buffered, chunk]);
      for (;;) {
        const parsed = readFrame(buffered);
        if (parsed === null) return;
        buffered = buffered.subarray(parsed.size);
        if (parsed.opcode === 0x8) {
          current.close(1000);
          if (peer === current) {
            peer = null;
            if (hello !== null) void onRecord(lines.splice(0));
          }
          return;
        }
        if (parsed.opcode === 0x2) {
          micBytes += parsed.payload.length;
          notify();
          continue;
        }
        if (parsed.opcode !== 0x1) continue;
        const text = parsed.payload.toString("utf8");
        if (!authed) {
          authed = true;
          if (behaviour === "refuse" || text !== `auth ${SECRET}`) return current.close(1008);
          continue;
        }
        const message = JSON.parse(text) as { type: string; thread: string; environment: string };
        if (message.type !== "hello") continue;
        hello = { thread: message.thread, environment: message.environment };
        startedAt = new Date();
        peer = current;
        current.text({ type: "ready" });
        if (behaviour === "drop") setTimeout(() => current.drop(), 300);
        notify();
      }
    });
  });

  const until = async (ready: () => boolean) => {
    while (!ready()) await new Promise<void>((wake) => waiters.push(wake));
  };
  const live = () => {
    if (peer === null) throw new Error("No call is open.");
    return peer;
  };

  return {
    server,
    set: (next: Behaviour) => {
      behaviour = next;
      hello = null;
    },
    hello: () => hello,
    startedAt: () => startedAt,
    heard: heardText,
    /** Waits for the browser to send `bytes` of microphone PCM since the last call. */
    micAudio: async (bytes: number) => {
      const target = micBytes + bytes;
      await until(() => micBytes >= target);
    },
    callerSays: (turn: number, text: string) => {
      live().text({ type: "turn_start" });
      live().text({ type: "turn_end" });
      live().text({ type: "heard", turn, text });
      lines.push({ speaker: "caller", text, relay: false });
    },
    /** One reply: its caption shows once the browser plays the audio before it. */
    voiceSays: (turn: number, text: string, seconds = 0.2) => {
      const call = live();
      call.text({ type: "reply_start", rate: RATE });
      call.binary(quiet(0.1));
      call.text({ type: "say", turn, text });
      call.binary(quiet(seconds));
      call.text({ type: "reply_end" });
      lines.push({ speaker: "voice", text, relay: false });
    },
    /** A reply the caller talks over: its audio is still queued when the barge-in flushes it. */
    voiceIsCutOff: (turn: number, text: string) => {
      const call = live();
      call.text({ type: "reply_start", rate: RATE });
      call.binary(quiet(4));
      call.text({ type: "say", turn, text });
      call.binary(quiet(0.2));
      call.text({ type: "barge_in" });
      lines.push({ speaker: "voice", text, relay: false, interrupted: true });
    },
    turnDone: () => live().text({ type: "turn_done" }),
  };
}

type Line = {
  readonly speaker: "caller" | "voice";
  readonly text: string;
  readonly relay: boolean;
  readonly interrupted?: boolean;
};

const uint32 = (value: number) => {
  const bytes = Buffer.alloc(4);
  bytes.writeUInt32BE(value);
  return bytes;
};

/** One client frame (always masked), or null until all of it has arrived. */
function readFrame(bytes: Buffer) {
  if (bytes.length < 2) return null;
  const opcode = bytes[0]! & 0x0f;
  let length = bytes[1]! & 0x7f;
  let offset = 2;
  if (length === 126) {
    if (bytes.length < 4) return null;
    length = bytes.readUInt16BE(2);
    offset = 4;
  } else if (length === 127) {
    if (bytes.length < 10) return null;
    length = Number(bytes.readBigUInt64BE(2));
    offset = 10;
  }
  if (bytes.length < offset + 4 + length) return null;
  const mask = bytes.subarray(offset, offset + 4);
  const payload = Buffer.from(bytes.subarray(offset + 4, offset + 4 + length));
  for (let index = 0; index < payload.length; index += 1) payload[index]! ^= mask[index % 4]!;
  return { opcode, payload, size: offset + 4 + length };
}

/** A Crockford ULID for the seam's request id. */
function requestId() {
  const alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";
  let time = Date.now();
  let head = "";
  for (let index = 0; index < 10; index += 1) {
    head = alphabet[time % 32] + head;
    time = Math.floor(time / 32);
  }
  const tail = Array.from(NodeCrypto.randomBytes(16), (byte) => alphabet[byte % 32]).join("");
  return head + tail;
}

/** Records the call the way the voice server does: one record_call over T3's voice seam. */
async function recordThroughSeam(input: {
  readonly threadId: string;
  readonly startedAt: Date;
  readonly lines: ReadonlyArray<Line>;
}) {
  const { origin } = JSON.parse(
    await NodeFSP.readFile(NodePath.join(T3_HOME, "userdata", "server-runtime.json"), "utf8"),
  ) as { origin: string };
  const issued = await runPromise(
    makeState(T3_HOME).cli([
      "auth",
      "session",
      "issue",
      "--subject",
      "voice",
      "--scope",
      "orchestration:read",
      "--label",
      "scenario voice server",
      "--token-only",
    ]),
  );
  const ticketResponse = await fetch(`${origin}/api/auth/websocket-ticket`, {
    method: "POST",
    headers: { authorization: `Bearer ${issued.stdout.trim()}` },
  });
  if (!ticketResponse.ok) throw new Error(`websocket ticket: ${ticketResponse.status}`);
  const { ticket } = (await ticketResponse.json()) as { ticket: string };
  const seam = new WebSocket(
    `${origin.replace(/^http/, "ws")}/voice-seam?wsTicket=${encodeURIComponent(ticket)}`,
  );
  const result = await new Promise<{ ok: boolean; error?: unknown }>((resolve, reject) => {
    seam.onerror = () => reject(new Error("The voice seam did not open."));
    seam.onclose = (event) => reject(new Error(`The voice seam closed with ${event.code}.`));
    seam.onmessage = ({ data }) => {
      const frame = JSON.parse(String(data)) as { type: string; ok?: boolean; error?: unknown };
      if (frame.type === "hello") {
        seam.send(
          JSON.stringify({
            id: 1,
            op: "record_call",
            input: {
              requestId: requestId(),
              threadId: input.threadId,
              callId: `scenario-${Date.now()}`,
              startedAt: input.startedAt.toISOString(),
              endedAt: new Date().toISOString(),
              lines: input.lines,
            },
          }),
        );
      } else if (frame.type === "result") {
        resolve({ ok: frame.ok === true, error: frame.error });
      }
    };
  });
  seam.onclose = null;
  seam.close();
  if (!result.ok) throw new Error(`record_call refused: ${JSON.stringify(result.error)}`);
}

test(
  "A voice call runs from Settings through talk, barge-in and navigation to its transcript card",
  WEB,
  async ({ t3, app, browser, screen }) => {
    const recorded: Array<Promise<void>> = [];
    const voice = scriptedVoiceServer(async (lines) => {
      const hello = voice.hello();
      if (hello === null || lines.length === 0) return;
      const done = recordThroughSeam({
        threadId: hello.thread,
        startedAt: voice.startedAt(),
        lines,
      });
      recorded.push(done);
      await done;
    });
    await new Promise<void>((resolve) => voice.server.listen(0, "127.0.0.1", resolve));
    try {
      const address = voice.server.address();
      if (address === null || typeof address === "string") throw new Error("No voice port.");

      // A tone stands in for the microphone; `__voiceMicDenied` makes the browser refuse it.
      await browser.addInitScript(() => {
        const devices = navigator.mediaDevices;
        devices.enumerateDevices = async () => [];
        devices.getUserMedia = async () => {
          if ((window as unknown as { __voiceMicDenied?: boolean }).__voiceMicDenied) {
            throw new DOMException("Permission denied", "NotAllowedError");
          }
          const audio = new AudioContext();
          const tone = audio.createOscillator();
          const sink = audio.createMediaStreamDestination();
          tone.connect(sink);
          tone.start();
          return sink.stream;
        };
      });

      const project = await t3.project("voice");
      // Started through the CLI for its project id, which the seam's allowlist names; only the
      // launch result without --wait carries it.
      const started = await runPromise(
        makeState(T3_HOME).cli(
          ["thread", "start", project, "first", "--title", "Voice call thread"].concat([
            "--provider",
            "devReplay",
            "--model",
            "multi-turn",
            "--json",
          ]),
        ),
      );
      const { threadId, projectId } = JSON.parse(started.stdout) as {
        threadId: string;
        projectId: string;
      };
      const callThread = { threadId };
      await NodeFSP.writeFile(
        NodePath.join(T3_HOME, "voice-seam.json"),
        JSON.stringify({
          maxRuntimeMode: "full-access",
          operations: ["record"],
          projects: [{ projectId, spokenNames: ["voice"] }],
        }),
      );
      await t3.thread({ project, title: "Other voice thread", messages: ["second"] });

      // Configure.
      await t3.open("/settings/voice");
      await screen.getByRole("textbox", "Voice server").fill(`ws://127.0.0.1:${address.port}`);
      await browser.keyboard.press("Tab");
      await browser.locator('input[aria-label="Voice server secret"]').fill(SECRET);
      await browser.keyboard.press("Tab");

      // Connect: the call button shows only once both are saved. The browser authenticates in its
      // first frame and streams microphone PCM.
      await t3.open(callThread);
      await screen.getByRole("button", "Start voice call").click();
      await expect(screen.getByRole("button", "End voice call")).toBeVisible();
      await voice.micAudio(RATE * 2 * 0.5);
      expect(voice.hello()?.thread).toBe(callThread.threadId);

      // Talk: the caller's words and the reply caption show as the reply plays.
      voice.callerSays(1, "What is the voice thread doing?");
      voice.voiceSays(1, "It finished its first reply.");
      await expect(screen.getByText("It finished its first reply.")).toBeVisible();
      voice.turnDone();
      await app.screenshot("talking");

      // Barge in: the interrupted line's audio is flushed, so its caption never shows.
      voice.callerSays(2, "Wait, one more thing.");
      voice.voiceIsCutOff(2, "This reply was talked over.");
      voice.voiceSays(3, "Go ahead.");
      await expect(screen.getByText("Go ahead.")).toBeVisible();
      await expect(screen.getByText("This reply was talked over.")).toHaveCount(0);
      voice.turnDone();

      // Navigate: the call outlives the route and can be reopened from another thread.
      await screen.getByRole("button", "Other voice thread", { exact: false }).first().click();
      await expect(screen.getByRole("button", "Open call thread")).toBeVisible();
      await app.screenshot("call-kept-on-another-thread");
      await screen.getByRole("button", "Open call thread").click();
      await expect(screen.getByRole("button", "End voice call")).toBeVisible();

      // Hang up: the voice server records the call through the seam, and the card shows its lines.
      await screen.getByRole("button", "End call").click();
      await expect(screen.getByRole("button", "Start voice call")).toBeVisible();
      await expect.poll(() => recorded.length).toBe(1);
      await recorded[0];
      await screen.getByRole("button", "Voice call").click();
      await expect(screen.getByText("What is the voice thread doing?")).toBeVisible();
      await expect(screen.getByText("cut off")).toBeVisible();
      await app.screenshot("transcript-card");

      // Refused: the voice server rejects the secret.
      voice.set("refuse");
      await screen.getByRole("button", "Start voice call").click();
      await expect(
        screen.getByText("The voice server refused the secret. Paste it again in Settings."),
      ).toBeVisible();
      await screen.getByRole("button", "Dismiss").click();

      // Disconnected: the voice server drops the socket mid-call.
      voice.set("drop");
      await screen.getByRole("button", "Start voice call").click();
      await expect(screen.getByText("The voice server ended the call.")).toBeVisible();
      await screen.getByRole("button", "Dismiss").click();

      // Microphone refused: the browser never reaches the voice server.
      voice.set("answer");
      await browser.evaluate(() => {
        (window as unknown as { __voiceMicDenied?: boolean }).__voiceMicDenied = true;
        return null;
      });
      await screen.getByRole("button", "Start voice call").click();
      await expect(
        screen.getByText("Microphone access is blocked", { exact: false }),
      ).toBeVisible();
      expect(voice.hello()).toBeNull();
      await app.screenshot("refusals");
    } finally {
      voice.server.closeAllConnections();
      await new Promise<void>((resolve) => voice.server.close(() => resolve()));
      await NodeFSP.rm(NodePath.join(T3_HOME, "voice-seam.json"), { force: true });
    }
  },
);
