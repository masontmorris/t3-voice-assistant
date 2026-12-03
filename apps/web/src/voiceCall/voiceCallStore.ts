import type { EnvironmentId, ThreadId } from "@t3tools/contracts";
import { msg } from "gt-react";
import { create } from "zustand";
import { toastManager } from "../components/ui/toast";
import { m } from "../i18n/messages";
import { claimMicrophone } from "../speech/microphoneOwner";
import { readVoiceServerReach } from "./useVoiceServerReach";
import { openVoiceCall, type VoiceCallSession } from "./voiceCallSession";
import { applyVoiceCallEvent, failVoiceCall, newVoiceCall, type VoiceCall } from "./voiceCallState";

/** The app's one live call. It outlives navigation, so a call stays open on its thread until ended. */
export const useVoiceCallStore = create<{ readonly call: VoiceCall | null }>(() => ({
  call: null,
}));

let session: VoiceCallSession | null = null;

export const voiceCallKey = (environmentId: EnvironmentId, threadId: ThreadId) =>
  `${environmentId}:${threadId}`;

/** The thread a live call is on, as `voiceCallKey`, so a subscriber skips caption updates. */
export const selectLiveVoiceCallKey = ({ call }: { readonly call: VoiceCall | null }) =>
  call !== null && call.error === null ? voiceCallKey(call.environmentId, call.threadId) : null;

function startVoiceCall(input: {
  readonly environmentId: EnvironmentId;
  readonly threadId: ThreadId;
  readonly url: string;
  readonly secret: string;
}): boolean {
  if (session) return false;
  const releaseMicrophone = claimMicrophone("call");
  if (!releaseMicrophone) return false;
  let savingToast: ReturnType<typeof toastManager.add> | undefined;
  useVoiceCallStore.setState({ call: newVoiceCall(input.environmentId, input.threadId) });
  const opened: VoiceCallSession = openVoiceCall({
    url: input.url,
    secret: input.secret,
    environmentId: input.environmentId,
    threadId: input.threadId,
    onEvent: (event) => {
      if (session !== opened) return;
      useVoiceCallStore.setState(({ call }) => ({
        call: call && applyVoiceCallEvent(call, event),
      }));
    },
    onEnded: (error) => {
      if (session !== opened) return;
      session = null;
      releaseMicrophone();
      useVoiceCallStore.setState(({ call }) => ({
        call: error === null || call === null ? null : failVoiceCall(call, error),
      }));
    },
    onTranscriptSave: (status) => {
      if (status === "saving") {
        savingToast = toastManager.add({
          type: "loading",
          title: m(msg("Saving call transcript…")),
          timeout: 0,
        });
        return;
      }
      if (savingToast !== undefined) toastManager.close(savingToast);
      if (status === "saved") {
        toastManager.add({ type: "success", title: m(msg("Call transcript saved.")) });
      } else if (status === "failed") {
        toastManager.add({
          type: "error",
          title: m(msg("Could not confirm the call transcript was saved.")),
          description: m(msg("Check the call's thread and make sure T3 is connected.")),
        });
      }
    },
  });
  session = opened;
  return true;
}

export function endVoiceCall(): void {
  session?.hangUp();
}

export function dismissVoiceCall(): void {
  if (useVoiceCallStore.getState().call?.error) useVoiceCallStore.setState({ call: null });
}

/**
 * Ends the call open on this thread, or starts one when none is open, the microphone is free and
 * the voice server can be reached directly. Every entry point goes through here. False when none
 * of that applies, so a shortcut falls through.
 */
export function toggleVoiceCall(environmentId: EnvironmentId, threadId: ThreadId): boolean {
  const call = useVoiceCallStore.getState().call;
  if (call !== null && call.error === null) {
    if (call.environmentId !== environmentId || call.threadId !== threadId) return false;
    endVoiceCall();
    return true;
  }
  const { reach, secret } = readVoiceServerReach();
  if (reach.kind !== "ready") return false;
  return startVoiceCall({ environmentId, threadId, url: reach.url, secret });
}
