import { useGT } from "gt-react";
import { useShallow } from "zustand/react/shallow";

import { cn } from "~/lib/utils";
import { useVoiceCallStore } from "../../voiceCall/voiceCallStore";
import { ComposerBanner } from "./ComposerBanner";
import { useVoiceCallLabels, VoiceCallActions } from "./VoiceCallControls";
import { VoiceCallShape } from "./VoiceCallShape";

export function GlobalVoiceCallIndicator({ inModal = false }: { inModal?: boolean }) {
  const gt = useGT();
  const { phases, errors } = useVoiceCallLabels();
  const call = useVoiceCallStore(
    useShallow(
      ({ call }) =>
        call && {
          environmentId: call.environmentId,
          threadId: call.threadId,
          phase: call.phase,
          error: call.error,
        },
    ),
  );
  if (!call) return null;

  return (
    <div
      className={cn(
        "flex justify-center px-3 [-webkit-app-region:no-drag]",
        inModal
          ? "shrink-0 border-t py-2"
          : "pointer-events-none fixed inset-x-0 bottom-[max(0.75rem,env(safe-area-inset-bottom))] z-40",
      )}
    >
      <ComposerBanner.Root
        detached
        width="content"
        variant={call.error ? "error" : "default"}
        className="pointer-events-auto max-w-md"
      >
        <ComposerBanner.Row layout="wrap-actions">
          {call.error ? null : (
            <ComposerBanner.Icon>
              <VoiceCallShape form={call.phase} relay={false} phrases={0} />
            </ComposerBanner.Icon>
          )}
          <ComposerBanner.Content
            role="status"
            aria-label={gt("Voice call status")}
            className="px-1"
          >
            {call.error ? errors[call.error] : phases[call.phase]}
          </ComposerBanner.Content>
          <VoiceCallActions call={call} />
        </ComposerBanner.Row>
      </ComposerBanner.Root>
    </div>
  );
}
