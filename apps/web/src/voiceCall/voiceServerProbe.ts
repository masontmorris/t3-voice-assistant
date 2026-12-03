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
  | "needs-update"
  | "unsupported";

export function probeVoiceServer(input: {
  readonly url: string;
  readonly secret: string;
  readonly environmentId: string;
}): Promise<VoiceProbeResult> {
  const unreachable = input.url.startsWith("wss:") ? "tls-or-unreachable" : "unreachable";
  return new Promise((resolve) => {
    let socket: WebSocket | null = null;
    const finish = (result: VoiceProbeResult) => {
      clearTimeout(timeout);
      if (socket) {
        socket.onopen = socket.onclose = socket.onmessage = null;
        socket.close();
      }
      resolve(result);
    };
    const timeout = setTimeout(() => finish("timeout"), 10_000);
    const retryWithoutProtocol = () => {
      try {
        socket = new WebSocket(input.url);
      } catch {
        finish(unreachable);
        return;
      }
      socket.onopen = () => finish("needs-update");
      socket.onclose = () => finish(unreachable);
    };
    let probe: WebSocket;
    try {
      probe = new WebSocket(input.url, PROTOCOL);
    } catch {
      retryWithoutProtocol();
      return;
    }
    socket = probe;
    let opened = false;
    probe.onopen = () => {
      opened = true;
      if (probe.protocol !== PROTOCOL) {
        finish("needs-update");
        return;
      }
      probe.send(`auth ${input.secret}`);
      probe.send(JSON.stringify({ environment: input.environmentId }));
    };
    probe.onclose = ({ code }) => {
      if (opened) {
        finish(code === 1008 ? "auth" : unreachable);
      } else {
        probe.onopen = probe.onclose = probe.onmessage = null;
        retryWithoutProtocol();
      }
    };
    probe.onmessage = ({ data }: MessageEvent<unknown>) => {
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
