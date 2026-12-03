export const VOICE_QUICKSTART_URL =
  "https://github.com/masontmorris/t3-voice-assistant/blob/voice/app-call/docs/user/live-voice-quickstart.md";

const PROTOCOL = "voice-probe.v1";
const SERVER_STATUSES = ["ready", "no-t3", "backend-down", "other-environment", "t3-down"] as const;
type ServerStatus = (typeof SERVER_STATUSES)[number];
export type VoiceProbeResult =
  | ServerStatus
  | "auth"
  | "unreachable"
  | "tls-or-unreachable"
  | "timeout"
  | "unsupported";

export function probeVoiceServer(input: {
  readonly url: string;
  readonly secret: string;
  readonly environmentId: string;
}): Promise<VoiceProbeResult> {
  const unreachable = input.url.startsWith("wss:") ? "tls-or-unreachable" : "unreachable";
  return new Promise((resolve) => {
    let socket: WebSocket;
    try {
      socket = new WebSocket(input.url, PROTOCOL);
    } catch {
      resolve(unreachable);
      return;
    }
    let opened = false;
    const finish = (result: VoiceProbeResult) => {
      clearTimeout(timeout);
      socket.onopen = socket.onclose = socket.onmessage = null;
      socket.close();
      resolve(result);
    };
    const timeout = setTimeout(() => finish("timeout"), 10_000);
    socket.onopen = () => {
      opened = true;
      if (socket.protocol !== PROTOCOL) {
        finish("unsupported");
        return;
      }
      socket.send(`auth ${input.secret}`);
      socket.send(JSON.stringify({ environment: input.environmentId }));
    };
    socket.onclose = ({ code }) => finish(code === 1008 && opened ? "auth" : unreachable);
    socket.onmessage = ({ data }: MessageEvent<unknown>) => {
      try {
        const message: unknown = typeof data === "string" ? JSON.parse(data) : null;
        if (
          message &&
          typeof message === "object" &&
          "type" in message &&
          message.type === "voice-probe" &&
          "status" in message
        ) {
          const status = SERVER_STATUSES.find((candidate) => candidate === message.status);
          if (status) {
            finish(status);
            return;
          }
        }
      } catch {
        // A non-probe response is handled below.
      }
      finish("unsupported");
    };
  });
}
