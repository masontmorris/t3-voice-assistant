# Upstream files the fork changes

Every file this fork changes outside `voice/` and `docs/voice/` belongs in the table below with the reason it exists, because upstream also edits those files and each one adds merge work to the daily sync. Add a row before you push a change to an upstream file, and delete the row when the change goes away.

| Path                                                                 | Reason                                                                                           |
| -------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------ |
| README.md                                                            | first call: links to the supported live voice quickstart                                         |
| apps/server/src/voiceSeam/                                           | voice-owned seam: new files only, mounted from apps/server/src/server.ts                         |
| apps/server/src/server.ts                                            | mounts `GET /voice-seam`: one import and one entry in `layerMakeRoutes`, beside the speech route |
| apps/server/scripts/migrate-dev-db.ts                                | app call card: a copied dev database drops the owner's voice calls                               |
| apps/server/scripts/migrate-dev-db.test.ts                           | app call card: test for the dropped voice calls                                                  |
| apps/server/src/auth/RpcAuthorization.ts                             | app call card: `getVoiceCallLines` needs orchestration read                                      |
| apps/server/src/auth/RpcAuthorization.test.ts                        | app call card: test for the `getVoiceCallLines` scope                                            |
| apps/server/src/guest/GuestShareService.ts                           | app call card: a guest's stream leaves out recorded calls                                        |
| apps/server/src/guest/GuestShareService.test.ts                      | app call card: test that guests never see a call                                                 |
| apps/server/src/mcp/OrchestratorMcpService.test.ts                   | app call card: test that agents never read a call                                                |
| apps/server/src/observability/RpcInstrumentation.ts                  | app call card: span name for `getVoiceCallLines`                                                 |
| apps/server/src/orchestration-v2/Orchestrator.ts                     | app call card: the owner's reads of a thread's calls and a call's lines                          |
| apps/server/src/orchestration-v2/ProjectionStore.ts                  | app call card: projects `thread.voice-call.recorded` into the voice calls table                  |
| apps/server/src/orchestration-v2/ProviderTurnControlService.test.ts  | app call card: test double gains the voice call reads                                            |
| apps/server/src/orchestration-v2/ThreadManagementService.ts          | app call card: exposes the owner's voice call reads                                              |
| apps/server/src/orchestration-v2/ThreadStream.ts                     | app call card: the owner's snapshot carries the calls in its span                                |
| apps/server/src/orchestration-v2/VoiceCallRecord.test.ts             | app call card: new test for recording a call                                                     |
| apps/server/src/orchestration-v2/WireProjection.ts                   | app call card: a recorded call goes out without its lines                                        |
| apps/server/src/orchestration-v2/boundedSnapshotTransport.test.ts    | app call card: test for calls in a bounded snapshot                                              |
| apps/server/src/orchestration-v2/callerPrivateItems.test.ts          | app call card: new test that only the owner sees a call                                          |
| apps/server/src/orchestration-v2/http.ts                             | app call card: the history page carries the owner's older calls                                  |
| apps/server/src/orchestration-v2/http.test.ts                        | app call card: test for calls on the history page                                                |
| apps/server/src/peer/linkThreadHttp.ts                               | app call card: a linked environment's read is not the owner's                                    |
| apps/server/src/persistence/Migrations.ts                            | app call card: registers migration 112                                                           |
| apps/server/src/persistence/Migrations/112_VoiceCalls.ts             | app call card: new migration for the voice calls table                                           |
| apps/server/src/persistence/Migrations/112_VoiceCalls.test.ts        | app call card: new test for migration 112                                                        |
| apps/server/src/persistence/OrchestrationEventStore.ts               | app call card: a reader can leave out one event type                                             |
| apps/server/src/persistence/reconcileV2PreviewMigration.test.ts      | app call card: test lists migration 112                                                          |
| apps/server/src/relay/AgentAwarenessRelay.ts                         | app call card: no relay hears that a call happened                                               |
| apps/server/src/relay/AgentAwarenessRelay.test.ts                    | app call card: test for the silent relay                                                         |
| apps/server/src/ws.ts                                                | app call card: only the owner's subscription receives call events                                |
| apps/server/src/ws.test.ts                                           | app call card: test for the owner-only call events                                               |
| apps/web/src/voiceCall/                                              | app call: new files only, the browser's call to the voice server                                 |
| apps/web/src/components/AppRouteModal.tsx                            | app call: the call indicator inside route modals                                                 |
| apps/web/src/components/AppRouteModal.browser.test.tsx               | app call: browser tests for the call indicator in Settings                                       |
| apps/web/src/components/chat/GlobalVoiceCallIndicator.tsx            | app call: new file, the call indicator on every screen                                           |
| apps/web/src/components/chat/VoiceCallControls.tsx                   | app call: new file, the call's labels and actions                                                |
| apps/web/src/routes/__root.tsx                                       | app call: the call indicator on the welcome screen                                               |
| apps/web/src/routes/_chat.tsx                                        | app call: the call indicator on chat routes without a composer                                   |
| apps/web/src/components/ChatView.tsx                                 | app call: mounts the call strip and the call shortcut                                            |
| apps/web/src/components/CommandPalette.tsx                           | app call: start or end a call from the palette                                                   |
| apps/web/src/components/chat/ChatComposer.tsx                        | app call: the call button beside the microphone                                                  |
| apps/web/src/components/chat/ComposerSpeechButton.tsx                | app call: exports `ShortcutTooltip` for the call button                                          |
| apps/web/src/components/chat/LiveVoiceButton.tsx                     | app call: new file, the call button                                                              |
| apps/web/src/components/chat/MessagesTimeline.browser.test.tsx       | app call card: browser test that a saved call card opens to its transcript                       |
| apps/web/src/components/chat/MessagesTimeline.logic.ts               | app call card: timeline rows take the owner's items                                              |
| apps/web/src/components/chat/TimelineV2EventRow.tsx                  | app call card: renders a `voice_call` row as the card                                            |
| apps/web/src/components/chat/VoiceCallCard.tsx                       | app call card: new file, the transcript card                                                     |
| apps/web/src/components/chat/VoiceCallCard.logic.ts                  | app call card: new file, the card's logic                                                        |
| apps/web/src/components/chat/VoiceCallCard.logic.test.ts             | app call card: new test for the card's logic                                                     |
| apps/web/src/components/chat/VoiceCallShape.tsx                      | app call: new file, the call's animated shape                                                    |
| apps/web/src/components/chat/VoiceCallStrip.tsx                      | app call: new file, the live call strip                                                          |
| apps/web/src/components/settings/KeybindingsSettings.logic.ts        | app call: label for `composer.voiceCall`                                                         |
| apps/web/src/components/settings/VoiceSettingsPanel.browser.test.tsx | first call: checks that changing connection settings clears a stale test result                  |
| apps/web/src/components/settings/VoiceSettingsPanel.tsx              | app call: voice server address and secret settings                                               |
| apps/web/src/components/settings/settingsSearch.ts                   | app call: search entries for the live voice settings                                             |
| apps/web/src/i18n/translations/de.json                               | app call: the call's strings (`vp run i18n:generate`)                                            |
| apps/web/src/i18n/translations/en.json                               | app call: the call's strings (`vp run i18n:generate`)                                            |
| apps/web/src/i18n/translations/es.json                               | app call: the call's strings (`vp run i18n:generate`)                                            |
| apps/web/src/i18n/translations/fr.json                               | app call: the call's strings (`vp run i18n:generate`)                                            |
| apps/web/src/i18n/translations/ja.json                               | app call: the call's strings (`vp run i18n:generate`)                                            |
| apps/web/src/i18n/translations/ko.json                               | app call: the call's strings (`vp run i18n:generate`)                                            |
| apps/web/src/i18n/translations/pt-BR.json                            | app call: the call's strings (`vp run i18n:generate`)                                            |
| apps/web/src/i18n/translations/ru.json                               | app call: the call's strings (`vp run i18n:generate`)                                            |
| apps/web/src/i18n/translations/sv.json                               | app call: the call's strings (`vp run i18n:generate`)                                            |
| apps/web/src/i18n/translations/zh.json                               | app call: the call's strings (`vp run i18n:generate`)                                            |
| apps/web/src/index.css                                               | app call: the call shape's pulse and ripple animations                                           |
| apps/web/src/session-logic.ts                                        | app call card: keeps call rows among the owner's items                                           |
| apps/web/src/speech/browserPcmCapture.ts                             | app call: dictation claims the shared microphone                                                 |
| apps/web/src/speech/microphoneOwner.ts                               | app call: new file, dictation or a call holds the microphone                                     |
| apps/web/src/speech/pcmWorklet.ts                                    | app call: 40 ms call blocks with no dictation limit                                              |
| apps/web/src/state/entities.ts                                       | app call card: owner item types                                                                  |
| apps/web/src/state/queries.ts                                        | app call card: `useVoiceCallLines` for an opened card                                            |
| docs/user/live-voice-quickstart.md                                   | first call: setup and verification instructions for the voice server and app                     |
| docs/user/voice-input.md                                             | app call: user guide for talking with a thread                                                   |
| packages/client-runtime/src/state/orchestration.ts                   | app call card: the lines query                                                                   |
| packages/client-runtime/src/state/orchestrationV2Projection.ts       | app call card: applies `thread.voice-call.recorded`                                              |
| packages/client-runtime/src/state/threadDetail.ts                    | app call card: merges call rows into the timeline                                                |
| packages/client-runtime/src/state/threadHistoryMerge.ts              | app call card: older pages bring their calls                                                     |
| packages/client-runtime/src/state/threads.ts                         | app call card: merges older calls                                                                |
| packages/client-runtime/src/state/voiceCallRows.ts                   | app call card: new file, call rows in the timeline                                               |
| packages/client-runtime/src/state/voiceCallRows.test.ts              | app call card: new test for call rows                                                            |
| packages/contracts/src/keybindings.ts                                | app call: the `composer.voiceCall` command                                                       |
| packages/contracts/src/orchestrationV2.ts                            | app call card: the voice call item, event and reads                                              |
| packages/contracts/src/rpc.ts                                        | app call card: the `getVoiceCallLines` RPC                                                       |
| packages/contracts/src/settings.ts                                   | app call: device-local voice server address and secret                                           |
| scripts/scenarios/voice-call.e2e.ts                                  | release checks: new file, the app's call path end to end                                         |
| .github/workflows/voice.yml                                          | release checks: new file, voice tests, seam check and the call scenario on GitHub-hosted runners |

`python voice/ci/check_seam.py` fails, naming the file, when a changed upstream file has no row here with a reason.
