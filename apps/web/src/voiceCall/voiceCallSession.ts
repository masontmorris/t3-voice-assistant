import * as Option from "effect/Option";
import { chooseRecordingMicrophone } from "../speech/browserMicrophones";
import captureWorkletUrl from "../speech/pcmWorklet.ts?worker&url";
import { requestMicrophone } from "../speech/requestMicrophone";
import { floatToPcm16, pcm16ToDeviceFloat } from "./voiceCallAudio";
import playbackWorkletUrl from "./voiceCallPlaybackWorklet.ts?worker&url";
import type { PlaybackMessage, PlaybackReport } from "./voiceCallPlaybackWorklet";
import {
  closeError,
  decodeVoiceServerMessage,
  type VoiceCallError,
  type VoiceServerMessage,
} from "./voiceCallProtocol";
import type { VoiceCallEvent } from "./voiceCallState";

export type VoiceCallSession = { readonly hangUp: () => void };

type Say = Extract<VoiceServerMessage, { type: "say" }>;

/**
 * One call to the voice server: the microphone goes up as 16 kHz PCM16, the reply comes down
 * and plays. The secret is the socket's first frame, never part of the URL. `onEnded` runs once,
 * never before this returns, with no error when the caller hung up. Every way a call ends releases
 * the microphone, the audio graph and the socket.
 */
export function openVoiceCall(input: {
  readonly url: string;
  readonly secret: string;
  readonly environmentId: string;
  readonly threadId: string;
  readonly onEvent: (event: VoiceCallEvent) => void;
  readonly onEnded: (error: VoiceCallError | null) => void;
}): VoiceCallSession {
  let context: AudioContext | undefined;
  let socket: WebSocket | undefined;
  let stream: MediaStream | undefined;
  const nodes: AudioWorkletNode[] = [];
  const pendingMessages: unknown[] = [];
  const microphone = new AbortController();
  let ended = false;

  const end = (error: VoiceCallError | null) => {
    if (ended) return;
    ended = true;
    pendingMessages.length = 0;
    microphone.abort();
    if (socket) {
      socket.onclose = socket.onmessage = socket.onopen = null;
      socket.close(1000);
    }
    for (const node of nodes) {
      node.disconnect();
      node.port.close();
    }
    stream?.getTracks().forEach((track) => track.stop());
    void context?.close().catch(() => undefined);
    input.onEnded(error);
  };

  // A caption waits for its audio: the playback worklet reports its mark when that audio plays,
  // and a barge-in drops the marks with the audio they belonged to.
  const sayings = new Map<number, Say>();
  let nextMark = 0;

  const wire = (audio: AudioContext, media: MediaStream) => {
    const mic = new AudioWorkletNode(audio, "t3-pcm-capture", {
      channelCount: 1,
      processorOptions: { call: true },
    });
    nodes.push(mic);
    const speaker = new AudioWorkletNode(audio, "t3-voice-call-playback");
    nodes.push(speaker);
    // oxlint-disable-next-line unicorn/require-post-message-target-origin -- AudioWorklet MessagePorts do not accept a target origin
    const play = (message: PlaybackMessage) => speaker.port.postMessage(message);
    play({ type: "config", deviceRate: audio.sampleRate });
    speaker.port.onmessage = ({ data }: MessageEvent<PlaybackReport>) => {
      if (data === "drained") {
        input.onEvent({ type: "drained" });
        return;
      }
      const said = sayings.get(data.id);
      sayings.delete(data.id);
      if (said) input.onEvent(said);
    };
    for (const track of media.getTracks()) {
      track.addEventListener("ended", () => end("microphone-failed"), { once: true });
    }
    audio.createMediaStreamSource(media).connect(mic);
    // The capture processor emits silence; the connection keeps it running.
    mic.connect(audio.destination);
    speaker.connect(audio.destination);
    return { mic, play, rate: audio.sampleRate };
  };

  const startAudio = async (audio: AudioContext, resumed: Promise<boolean>) => {
    let media: MediaStream;
    try {
      const device = await chooseRecordingMicrophone();
      if (ended) return;
      media = await requestMicrophone(device, microphone.signal);
    } catch (error) {
      end(
        error instanceof DOMException && error.name === "NotAllowedError"
          ? "microphone-denied"
          : "microphone-failed",
      );
      return;
    }
    if (ended) {
      media.getTracks().forEach((track) => track.stop());
      return;
    }
    stream = media;
    try {
      if (!(await resumed)) throw new Error("audio did not start");
      if (ended) return;
      await audio.audioWorklet.addModule(captureWorkletUrl);
      await audio.audioWorklet.addModule(playbackWorkletUrl);
      if (ended) return;
      return wire(audio, media);
    } catch {
      end("microphone-failed");
    }
  };

  const connect = (audio: AudioContext, resumed: Promise<boolean>) => {
    const ws = new WebSocket(input.url);
    socket = ws;
    ws.binaryType = "arraybuffer";
    let opened = false;
    let ready = false;
    let graph: ReturnType<typeof wire> | undefined;
    let replyRate = 0;
    ws.onopen = () => {
      opened = true;
      ws.send(`auth ${input.secret}`);
      ws.send(
        JSON.stringify({
          type: "hello",
          mode: "vad",
          thread: input.threadId,
          environment: input.environmentId,
        }),
      );
    };
    const handleMessage = (data: unknown) => {
      if (ready && !graph) {
        pendingMessages.push(data);
        return;
      }
      if (data instanceof ArrayBuffer) {
        if (graph && replyRate > 0) {
          graph.play({ type: "feed", pcm: pcm16ToDeviceFloat(data, replyRate, graph.rate) });
        }
        return;
      }
      const message = Option.getOrNull(decodeVoiceServerMessage(data));
      if (message === null) return;
      if (message.type === "ready") {
        if (ready) return;
        ready = true;
        void startAudio(audio, resumed).then((started) => {
          if (ended || !started) return;
          graph = started;
          const { mic } = started;
          mic.port.onmessage = ({ data }: MessageEvent<unknown>) => {
            if (data instanceof Float32Array && ws.readyState === WebSocket.OPEN) {
              ws.send(floatToPcm16(data));
            }
          };
          // oxlint-disable-next-line unicorn/require-post-message-target-origin -- AudioWorklet MessagePorts do not accept a target origin
          mic.port.postMessage("start");
          input.onEvent(message);
          for (const pending of pendingMessages) handleMessage(pending);
          pendingMessages.length = 0;
        });
        return;
      }
      if (!graph) return;
      const { play } = graph;
      if (message.type === "say") {
        sayings.set(nextMark, message);
        play({ type: "mark", id: nextMark });
        nextMark += 1;
        return;
      }
      if (message.type === "reply_start" && message.rate !== replyRate) {
        play({ type: "flush" });
        sayings.clear();
        replyRate = message.rate;
      } else if (message.type === "reply_end") {
        play({ type: "feed", pcm: new Float32Array(0), end: true });
      } else if (message.type === "duck" || message.type === "unduck") {
        play({ type: message.type });
      } else if (message.type === "barge_in") {
        play({ type: "flush" });
        sayings.clear();
      }
      input.onEvent(message);
    };
    ws.onmessage = ({ data }: MessageEvent<unknown>) => handleMessage(data);
    ws.onclose = (event) => end(closeError(event.code, opened));
  };

  try {
    // Made and resumed inside the click, since browsers start audio only from a user gesture.
    context = new AudioContext();
    const resumed = context.resume().then(
      () => true,
      () => false,
    );
    try {
      connect(context, resumed);
    } catch {
      queueMicrotask(() => end("unreachable"));
    }
  } catch {
    queueMicrotask(() => end("microphone-failed"));
  }
  return { hangUp: () => end(null) };
}
