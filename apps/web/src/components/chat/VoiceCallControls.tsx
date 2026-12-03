import { useNavigate } from "@tanstack/react-router";
import { useGT } from "gt-react";

import { buildThreadRouteParams } from "../../threadRoutes";
import type { VoiceCallError } from "../../voiceCall/voiceCallProtocol";
import type { VoiceCall } from "../../voiceCall/voiceCallState";
import { dismissVoiceCall, endVoiceCall } from "../../voiceCall/voiceCallStore";
import { Button } from "../ui/button";
import { ComposerBanner } from "./ComposerBanner";
import type { VoiceCallForm } from "./VoiceCallShape";

export function useVoiceCallLabels() {
  const gt = useGT();
  const phases: Record<VoiceCallForm, string> = {
    connecting: gt("Connecting"),
    listening: gt("Listening"),
    thinking: gt("Thinking"),
    speaking: gt("Speaking"),
    waiting: gt("This thread is waiting on you"),
  };
  const errors: Record<VoiceCallError, string> = {
    "microphone-denied": gt(
      "Microphone access is blocked. Allow it for this app, then call again.",
    ),
    "microphone-failed": gt("The microphone could not start."),
    unreachable: gt(
      "Can't reach the voice server. Check that it is running and its address in Settings.",
    ),
    "wrong-secret": gt("The voice server refused the secret. Paste it again in Settings."),
    busy: gt("The voice server is already on another call."),
    "thread-unavailable": gt("The voice server can't see this thread."),
    archived: gt("This thread is archived. Unarchive it to call about it."),
    "other-environment": gt(
      "The voice server works with a different T3 environment than this thread's.",
    ),
    "no-t3": gt("The voice server is running without T3."),
    "ended-by-server": gt("The voice server ended the call."),
  };
  return { phases, errors };
}

export function VoiceCallActions({
  call,
  here = false,
}: {
  call: Pick<VoiceCall, "environmentId" | "threadId" | "error">;
  here?: boolean;
}) {
  const gt = useGT();
  const navigate = useNavigate();
  return (
    <ComposerBanner.Actions>
      {here ? null : (
        <Button
          size="xs"
          variant="ghost"
          onClick={() =>
            void navigate({
              to: "/$environmentId/$threadId",
              params: buildThreadRouteParams(call),
            })
          }
        >
          {gt("Open call thread")}
        </Button>
      )}
      {call.error ? (
        <Button size="xs" variant="ghost" onClick={dismissVoiceCall}>
          {gt("Dismiss")}
        </Button>
      ) : (
        <Button size="xs" variant="outline" onClick={endVoiceCall}>
          {gt("End call")}
        </Button>
      )}
    </ComposerBanner.Actions>
  );
}
