import { afterEach, describe, expect, it, vi } from "vite-plus/test";

import { probeVoiceServer } from "./voiceServerProbe";

class ProbeSocket {
  static current: ProbeSocket;
  protocol = "voice-probe.v1";
  onopen: (() => void) | null = null;
  onclose: ((event: { code: number }) => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  send = vi.fn();
  close = vi.fn();

  constructor(
    readonly url: string,
    readonly requestedProtocol?: string,
  ) {
    ProbeSocket.current = this;
  }
}

afterEach(() => vi.unstubAllGlobals());

function connect(url = "ws://127.0.0.1:8770/") {
  vi.stubGlobal("WebSocket", ProbeSocket);
  const result = probeVoiceServer({ url, secret: "test-secret", environmentId: "env-a" });
  return { result, socket: ProbeSocket.current };
}

describe("voice server connection test", () => {
  it("sends the secret only after the upgrade and checks the selected environment", async () => {
    const { result, socket } = connect();
    expect(socket.url).toBe("ws://127.0.0.1:8770/");
    expect(socket.requestedProtocol).toBe("voice-probe.v1");
    expect(socket.send).not.toHaveBeenCalled();
    socket.onopen?.();
    expect(socket.send.mock.calls).toEqual([["auth test-secret"], ['{"environment":"env-a"}']]);
    socket.onmessage?.({ data: '{"type":"voice-probe","status":"other-environment"}' });
    await expect(result).resolves.toBe("other-environment");
    expect(socket.close).toHaveBeenCalledOnce();
  });

  it("reports an update is needed if only a connection without the protocol opens", async () => {
    const { result, socket } = connect();
    socket.onclose?.({ code: 1006 });
    const fallback = ProbeSocket.current;
    expect(fallback).not.toBe(socket);
    expect(fallback.url).toBe(socket.url);
    expect(fallback.requestedProtocol).toBeUndefined();
    fallback.onopen?.();
    await expect(result).resolves.toBe("needs-update");
    expect(socket.send).not.toHaveBeenCalled();
    expect(fallback.send).not.toHaveBeenCalled();
    expect(fallback.close).toHaveBeenCalledOnce();
  });

  it("reports authentication refusal separately from a failed TLS upgrade", async () => {
    const auth = connect();
    auth.socket.onopen?.();
    auth.socket.onclose?.({ code: 1008 });
    await expect(auth.result).resolves.toBe("auth");
    expect(ProbeSocket.current).toBe(auth.socket);

    const tls = connect("wss://voice.tailnet.ts.net/");
    tls.socket.onclose?.({ code: 1006 });
    const fallback = ProbeSocket.current;
    expect(fallback).not.toBe(tls.socket);
    expect(fallback.url).toBe("wss://voice.tailnet.ts.net/");
    fallback.onclose?.({ code: 1006 });
    await expect(tls.result).resolves.toBe("tls-or-unreachable");
    expect(tls.socket.send).not.toHaveBeenCalled();
  });
});
