import { afterEach, expect, it, vi } from "vite-plus/test";
import type { VoiceCallError } from "./voiceCallProtocol";
import { openVoiceCall } from "./voiceCallSession";

vi.mock("../speech/browserMicrophones", () => ({ chooseRecordingMicrophone: async () => "" }));
vi.mock("../speech/pcmWorklet.ts?worker&url", () => ({ default: "capture.js" }));
vi.mock("./voiceCallPlaybackWorklet.ts?worker&url", () => ({ default: "playback.js" }));

type FailAt = "worklet" | "node" | "socket" | null;

afterEach(() => {
  vi.unstubAllGlobals();
});

function setup(failAt: FailAt = null) {
  let trackStopped!: () => void;
  const stopped = new Promise<void>((resolve) => (trackStopped = resolve));
  const track = {
    stopped: false,
    stop: () => {
      track.stopped = true;
      trackStopped();
    },
    addEventListener: () => {},
  };
  const media = { getTracks: () => [track] };
  let grant!: (stream: typeof media) => void;
  let requested!: () => void;
  const microphoneRequested = new Promise<void>((resolve) => (requested = resolve));
  const getUserMedia = vi.fn(() => {
    requested();
    return new Promise<typeof media>((resolve) => (grant = resolve));
  });
  const nodes: FakeNode[] = [];
  const sockets: FakeSocket[] = [];
  const context = { closed: false };

  class FakeContext {
    readonly sampleRate = 48_000;
    readonly destination = {};
    readonly audioWorklet = {
      addModule: async () => {
        if (failAt === "worklet") throw new Error("worklet");
      },
    };
    resume = async () => {};
    close = async () => {
      context.closed = true;
    };
    createMediaStreamSource = () => ({ connect: () => {} });
  }
  class FakeNode {
    disconnected = false;
    readonly port = {
      onmessage: null as ((event: { data: unknown }) => void) | null,
      postMessage: vi.fn(),
      close: () => {},
    };
    constructor() {
      if (failAt === "node" && nodes.length === 1) throw new Error("node");
      nodes.push(this);
    }
    connect() {}
    disconnect() {
      this.disconnected = true;
    }
  }
  class FakeSocket {
    static readonly OPEN = 1;
    readyState = 0;
    closed = false;
    sent: unknown[] = [];
    binaryType = "";
    onopen: (() => void) | null = null;
    onmessage: ((event: { data: unknown }) => void) | null = null;
    onclose: ((event: { code: number }) => void) | null = null;
    constructor(readonly url: string) {
      if (failAt === "socket") throw new SyntaxError("socket");
      sockets.push(this);
    }
    send(data: unknown) {
      this.sent.push(data);
    }
    close() {
      this.closed = true;
    }
  }
  vi.stubGlobal("AudioContext", FakeContext);
  vi.stubGlobal("AudioWorkletNode", FakeNode);
  vi.stubGlobal("WebSocket", FakeSocket);
  vi.stubGlobal("navigator", { mediaDevices: { getUserMedia } });
  vi.stubGlobal("window", {});

  let endedWith!: (error: VoiceCallError | null) => void;
  const ended = new Promise<VoiceCallError | null>((resolve) => (endedWith = resolve));
  const onEnded = vi.fn((error: VoiceCallError | null) => endedWith(error));
  let listening!: () => void;
  const ready = new Promise<void>((resolve) => (listening = resolve));
  const onEvent = vi.fn<Parameters<typeof openVoiceCall>[0]["onEvent"]>((event) => {
    if (event.type === "ready") listening();
  });
  const session = openVoiceCall({
    url: "ws://127.0.0.1:8770/",
    secret: "s",
    environmentId: "env",
    threadId: "t1",
    onEvent,
    onEnded,
  });
  const released = () =>
    track.stopped &&
    context.closed &&
    nodes.every((node) => node.disconnected) &&
    sockets.every((socket) => socket.closed);
  const open = () => {
    expect(sockets).toHaveLength(1);
    const socket = sockets[0]!;
    socket.readyState = FakeSocket.OPEN;
    socket.onopen?.();
    return socket;
  };
  const acceptHello = (socket: FakeSocket) => socket.onmessage?.({ data: '{"type":"ready"}' });
  return {
    grant: () => grant(media),
    session,
    ended,
    onEnded,
    onEvent,
    open,
    acceptHello,
    stopped,
    released,
    getUserMedia,
    microphoneRequested,
    ready,
    nodes,
    context,
  };
}

it.each([
  ["worklet", "microphone-failed"],
  ["node", "microphone-failed"],
] as const)("releases the microphone when %s setup fails", async (failAt, error) => {
  const call = setup(failAt);
  const socket = call.open();
  call.acceptHello(socket);
  await call.microphoneRequested;
  socket.onmessage?.({ data: '{"type":"reply_start","rate":48000}' });
  call.grant();
  expect(await call.ended).toBe(error);
  expect(call.released()).toBe(true);
  expect(call.onEvent).not.toHaveBeenCalled();
  expect(call.onEnded).toHaveBeenCalledTimes(1);
});

it.each([
  ["a socket that drops before ready", 1006, "ended-by-server"],
  ["the server refusing the thread", 4404, "thread-unavailable"],
  ["the server refusing the environment", 4409, "other-environment"],
  ["the server refusing the secret", 1008, "wrong-secret"],
  ["the server already on a call", 1013, "busy"],
  ["the server running without T3", 4501, "no-t3"],
] as const)("does not request the microphone on %s", async (_case, code, error) => {
  const call = setup();
  const socket = call.open();
  expect(socket.sent[1]).toBe(
    JSON.stringify({ type: "hello", mode: "vad", thread: "t1", environment: "env" }),
  );
  socket.onclose?.({ code });
  expect(await call.ended).toBe(error);
  expect(call.getUserMedia).not.toHaveBeenCalled();
  expect(call.context.closed).toBe(true);
  expect(socket.closed).toBe(true);
});

it("does not request the microphone if the socket cannot be created", async () => {
  const call = setup("socket");
  expect(await call.ended).toBe("unreachable");
  expect(call.context.closed).toBe(true);
  expect(call.getUserMedia).not.toHaveBeenCalled();
  expect(call.onEnded).toHaveBeenCalledTimes(1);
});

it("waits for the hello to be accepted before opening the mic and sending audio", async () => {
  const call = setup();
  const socket = call.open();
  expect(socket.sent[0]).toBe("auth s");
  expect(call.getUserMedia).not.toHaveBeenCalled();
  call.acceptHello(socket);
  await call.microphoneRequested;
  expect(socket.sent).toHaveLength(2);
  call.grant();
  await call.ready;
  const mic = call.nodes[0]!;
  expect(mic.port.postMessage).toHaveBeenCalledWith("start");
  mic.port.onmessage?.({ data: Float32Array.of(0.5) });
  expect(socket.sent).toHaveLength(3);
  expect(socket.sent[2]).toBeInstanceOf(ArrayBuffer);
  call.session.hangUp();
  expect(await call.ended).toBe(null);
  expect(call.released()).toBe(true);
});

it("plays a thread update received while waiting for microphone permission", async () => {
  const call = setup();
  const socket = call.open();
  call.acceptHello(socket);
  await call.microphoneRequested;
  const say = { type: "say", turn: 1, text: "The build passed.", relay: true } as const;
  socket.onmessage?.({ data: '{"type":"reply_start","rate":48000}' });
  socket.onmessage?.({ data: JSON.stringify(say) });
  socket.onmessage?.({ data: Int16Array.of(16_384).buffer });
  socket.onmessage?.({ data: '{"type":"reply_end"}' });

  expect(call.onEvent).not.toHaveBeenCalled();
  call.grant();
  await call.ready;

  const speaker = call.nodes[1]!;
  expect(speaker.port.postMessage.mock.calls).toEqual([
    [{ type: "config", deviceRate: 48_000 }],
    [{ type: "flush" }],
    [{ type: "mark", id: 0 }],
    [{ type: "feed", pcm: Float32Array.of(0.5) }],
    [{ type: "feed", pcm: new Float32Array(0), end: true }],
  ]);
  expect(call.onEvent.mock.calls.map(([event]) => event.type)).toEqual([
    "ready",
    "reply_start",
    "reply_end",
  ]);
  speaker.port.onmessage?.({ data: { type: "mark", id: 0 } });
  expect(call.onEvent).toHaveBeenLastCalledWith(say);
  call.session.hangUp();
});

it("a hang-up before the microphone opens stops it as soon as it arrives", async () => {
  const call = setup();
  const socket = call.open();
  call.acceptHello(socket);
  await call.microphoneRequested;
  socket.onmessage?.({ data: '{"type":"reply_start","rate":48000}' });
  call.session.hangUp();
  expect(await call.ended).toBe(null);
  call.grant();
  await call.stopped;
  expect(call.released()).toBe(true);
  expect(socket.closed).toBe(true);
  expect(call.nodes).toHaveLength(0);
  expect(call.onEvent).not.toHaveBeenCalled();
  expect(call.onEnded).toHaveBeenCalledTimes(1);
});
