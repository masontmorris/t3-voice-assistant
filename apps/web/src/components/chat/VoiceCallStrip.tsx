import type { EnvironmentId, ThreadId } from "@t3tools/contracts";
import { useGT } from "gt-react";
import { cn } from "~/lib/utils";
import { useVoiceCallStore } from "../../voiceCall/voiceCallStore";
import { ComposerBanner } from "./ComposerBanner";
import { useVoiceCallLabels, VoiceCallActions } from "./VoiceCallControls";
import { VoiceCallShape, type VoiceCallForm } from "./VoiceCallShape";

const SHOWN_CAPTIONS = 2;

/**
 * The live call's state and captions above the composer. It shows on every thread while the call
 * is open, so a call kept across navigation can always be seen and ended.
 */
export function VoiceCallStrip(props: {
  readonly environmentId: EnvironmentId;
  readonly threadId: ThreadId | null;
  /** Whether this thread is waiting on the caller, which only this thread's view knows. */
  readonly waitingOnYou: boolean;
}) {
  const gt = useGT();
  const { phases, errors } = useVoiceCallLabels();
  const call = useVoiceCallStore((state) => state.call);
  if (call === null) return null;
  const here = call.threadId === props.threadId && call.environmentId === props.environmentId;
  const form: VoiceCallForm =
    here && props.waitingOnYou && call.error === null ? "waiting" : call.phase;
  const captions = call.captions.slice(-SHOWN_CAPTIONS);
  const relay = captions.at(-1)?.relay === true && call.phase === "speaking";
  const phaseLabel = phases[form];

  return (
    <ComposerBanner.Attachment>
      <ComposerBanner.Root
        variant={
          call.error || call.turnFailure ? "error" : form === "waiting" ? "warning" : "default"
        }
      >
        <ComposerBanner.Row>
          <ComposerBanner.Icon>
            <VoiceCallShape form={form} relay={relay} phrases={call.phrases} />
          </ComposerBanner.Icon>
          <ComposerBanner.Content>
            <span className="sr-only">{phaseLabel}</span>
            {call.error ? (
              <span className="min-w-0 truncate">{errors[call.error]}</span>
            ) : (
              <span className="flex min-w-0 flex-col">
                {call.turnFailure ? (
                  <span role="status">
                    {call.turnFailure === "turn_timeout"
                      ? gt("The voice reply timed out. Try speaking again.")
                      : gt("The voice turn failed. Try speaking again.")}
                  </span>
                ) : null}
                {captions.length === 0 ? (
                  <span className="text-muted-foreground">{phaseLabel}</span>
                ) : (
                  captions.map((caption) => (
                    <span
                      key={caption.key}
                      className={cn(
                        "min-w-0 truncate",
                        caption.speaker === "caller" && "text-muted-foreground",
                        caption.relay && "text-info",
                      )}
                    >
                      {caption.text}
                    </span>
                  ))
                )}
              </span>
            )}
          </ComposerBanner.Content>
          <VoiceCallActions call={call} here={here} />
        </ComposerBanner.Row>
      </ComposerBanner.Root>
    </ComposerBanner.Attachment>
  );
}
