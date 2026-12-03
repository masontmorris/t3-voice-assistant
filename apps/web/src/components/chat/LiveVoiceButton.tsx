import type { EnvironmentId, ThreadId } from "@t3tools/contracts";
import { useNavigate } from "@tanstack/react-router";
import { useGT } from "gt-react";
import { AudioLinesIcon, PhoneOffIcon } from "lucide-react";

import { useMicrophoneUser } from "../../speech/microphoneOwner";
import { useVoiceServerReach } from "../../voiceCall/useVoiceServerReach";
import {
  selectLiveVoiceCallKey,
  toggleVoiceCall,
  useVoiceCallStore,
  voiceCallKey,
} from "../../voiceCall/voiceCallStore";
import { Button } from "../ui/button";
import { ShortcutTooltip } from "./ComposerSpeechButton";

/** Starts a live voice call about this thread, or ends the call already open on it. */
export function LiveVoiceButton(props: {
  readonly environmentId: EnvironmentId;
  readonly threadId: ThreadId;
  readonly shortcutLabel?: string | null;
}) {
  const gt = useGT();
  const navigate = useNavigate();
  const reach = useVoiceServerReach();
  const liveThreadKey = useVoiceCallStore(selectLiveVoiceCallKey);
  const dictating = useMicrophoneUser(({ user }) => user === "dictation");
  const live = liveThreadKey !== null;
  const here = liveThreadKey === voiceCallKey(props.environmentId, props.threadId);
  const blocked = {
    invalid: gt("The voice server address in Settings is not valid."),
    "not-direct": gt("Live voice needs a voice server on this device or your tailnet."),
    "needs-tls": gt("A tailnet name needs a wss:// address, such as one from Tailscale Serve."),
    insecure: gt(
      "This page needs a wss:// voice server address, such as one from Tailscale Serve.",
    ),
    "no-microphone": gt("This browser cannot use a microphone here."),
    unset: null,
    ready: null,
  }[reach.kind];
  const setup = reach.kind === "unset" && !live;
  const reason = here
    ? null
    : live
      ? gt("A voice call is open on another thread.")
      : dictating && !setup
        ? gt("Dictation is using the microphone.")
        : blocked;
  const label =
    reason ??
    (setup ? gt("Set up live voice") : here ? gt("End voice call") : gt("Start voice call"));

  return (
    <ShortcutTooltip label={label} shortcut={reason || setup ? null : props.shortcutLabel}>
      <Button
        type="button"
        size="icon-sm"
        variant="ghost"
        aria-label={label}
        disabled={reason !== null}
        onPointerDown={(event) => event.preventDefault()}
        onClick={() => {
          if (setup) {
            void navigate({ to: "/settings/voice", hash: "live-voice" });
          } else {
            toggleVoiceCall(props.environmentId, props.threadId);
          }
        }}
        className="shrink-0"
      >
        {here ? <PhoneOffIcon /> : <AudioLinesIcon />}
      </Button>
    </ShortcutTooltip>
  );
}
