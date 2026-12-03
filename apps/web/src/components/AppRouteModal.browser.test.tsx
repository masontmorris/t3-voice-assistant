import { EnvironmentId, ThreadId } from "@t3tools/contracts";
import { describe, expect, it, vi } from "vite-plus/test";
import { page, userEvent } from "vite-plus/test/browser";

import "~/index.css";
import { act, render } from "../../test/render";
import { useCommitOnBlur } from "../hooks/useCommitOnBlur";
import type { VoiceCallError } from "../voiceCall/voiceCallProtocol";
import { failVoiceCall, newVoiceCall } from "../voiceCall/voiceCallState";
import { endVoiceCall, toggleVoiceCall, useVoiceCallStore } from "../voiceCall/voiceCallStore";
import { AppRouteModal } from "./AppRouteModal";

vi.mock("./chat/GlobalVoiceInputIndicator", () => ({ GlobalVoiceInputIndicator: () => null }));
vi.mock("../voiceCall/voiceCallSession", () => ({
  openVoiceCall: ({ onEnded }: { onEnded: (error: VoiceCallError | null) => void }) => ({
    hangUp: () => onEnded(null),
  }),
}));
vi.mock("../voiceCall/useVoiceServerReach", () => ({
  readVoiceServerReach: () => ({
    reach: { kind: "ready", url: "ws://localhost:8770/" },
    secret: "test",
  }),
}));

const environmentId = EnvironmentId.make("environment");
const threadId = ThreadId.make("thread");

function CommitOnBlurField({ onCommit }: { onCommit: (next: string) => void }) {
  return <input aria-label="Instructions" {...useCommitOnBlur("", onCommit)} />;
}

describe("AppRouteModal", () => {
  it("keeps the active call status and End call within the Settings keyboard focus trap", async () => {
    await using _screen = await render(
      <AppRouteModal label="Settings">Settings content</AppRouteModal>,
      { router: "/settings/general" },
    );
    const settings = page.getByRole("dialog", { name: "Settings" });
    const status = settings.getByRole("status", { name: "Voice call status" });
    await expect.element(status).not.toBeInTheDocument();
    await act(() => {
      expect(toggleVoiceCall(environmentId, threadId)).toBe(true);
    });
    using _call = { [Symbol.dispose]: endVoiceCall };

    await expect.element(status).toHaveTextContent("Connecting");
    await expect.element(settings).toHaveFocus();
    await userEvent.keyboard("{Tab}");
    await expect.element(settings.getByRole("button", { name: "Open call thread" })).toHaveFocus();
    await userEvent.keyboard("{Tab}");
    await expect.element(settings.getByRole("button", { name: "End call" })).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    await expect.element(status).not.toBeInTheDocument();
    expect(useVoiceCallStore.getState().call).toBeNull();
  });

  it("shows a failed call's error with Dismiss instead of End call", async () => {
    await using _screen = await render(<AppRouteModal label="Usage">Usage content</AppRouteModal>, {
      router: "/usage",
    });
    await act(() => {
      useVoiceCallStore.setState({
        call: failVoiceCall(newVoiceCall(environmentId, threadId), "other-environment"),
      });
    });
    using _call = {
      [Symbol.dispose]: () => useVoiceCallStore.setState({ call: null }),
    };
    const usage = page.getByRole("dialog", { name: "Usage" });
    const status = usage.getByRole("status", { name: "Voice call status" });
    await expect
      .element(status)
      .toHaveTextContent(
        "The voice server works with a different T3 environment than this thread's.",
      );
    await expect.element(usage.getByRole("button", { name: "End call" })).not.toBeInTheDocument();
    await usage.getByRole("button", { name: "Dismiss" }).click();
    await expect.element(status).not.toBeInTheDocument();
  });

  it("commits a focused field when Esc closes it", async () => {
    const onCommit = vi.fn();
    await using _screen = await render(
      <AppRouteModal label="Settings">
        <CommitOnBlurField onCommit={onCommit} />
      </AppRouteModal>,
      { router: "/settings/general" },
    );

    await page.getByRole("textbox", { name: "Instructions" }).fill("Keep titles short");
    await userEvent.keyboard("{Escape}");

    expect(onCommit).toHaveBeenCalledWith("Keep titles short");
  });

  it("returns focus to the opener when Esc closes it", async () => {
    const opener = <button type="button">Open usage</button>;
    await using screen = await render(opener, { router: "/" });
    const openerButton = screen.getByRole("button", { name: "Open usage" });
    (openerButton.element() as HTMLElement).focus();

    await screen.rerender(
      <>
        {opener}
        <AppRouteModal label="Usage">
          <p>Usage</p>
        </AppRouteModal>
      </>,
    );
    await expect.element(page.getByRole("dialog", { name: "Usage" })).toHaveFocus();
    await userEvent.keyboard("{Escape}");

    await expect.element(page.getByRole("dialog", { name: "Usage" })).not.toBeInTheDocument();
    await expect.element(openerButton).toHaveFocus();
  });

  it("stays open when Esc belongs to a modal outside Base UI", async () => {
    await using _screen = await render(
      <AppRouteModal label="Settings">
        <CommitOnBlurField onCommit={() => undefined} />
      </AppRouteModal>,
      { router: "/settings/general" },
    );
    const settings = page.getByRole("dialog", { name: "Settings" });
    // Base UI takes initial focus a frame after opening; let it land before Clerk's modal takes focus.
    await expect.element(settings).toHaveFocus();
    // Clerk renders its account modal in its own root and dismisses on a document Esc listener.
    const foreignModal = document.body.appendChild(document.createElement("input"));
    using _foreignModal = { [Symbol.dispose]: () => foreignModal.remove() };

    foreignModal.focus();
    await userEvent.keyboard("{Escape}");

    await expect.element(settings).toHaveAttribute("data-open");
  });
});
