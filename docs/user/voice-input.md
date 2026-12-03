# Voice input

Dictate into the composer instead of typing. The transcript lands in your draft
for review, and only sending the message sends anything to an agent. Dictation
also works in citation comments, diff and file annotations, pull request
comments, replies, and review summaries, and in the desktop app's browser
annotation editor.

On iPhone and Android, voice input transcribes on the device by default. To opt in
to a named environment on that phone, open **Settings → Voice → Transcribe on**. See
[Voice input on mobile](./composer.md#voice-input-on-mobile).

## Choose where audio goes

On web and desktop, you choose where transcription runs.
Nothing is sent until you choose one: open **Settings → Voice** and set
**Transcribe with** to the environment that should transcribe for you.
On a new device, the microphone or dictation shortcut opens that setting from the composer.
Microphone audio recorded on this device is sent to that environment over your
authenticated connection, transcribed there, and discarded. The choice is saved
on this device only, so every computer and browser you use asks for it once.
Set it back to **Off** at any time; a recording in progress is discarded.

If the chosen environment goes offline, voice input waits for it. T3 Code never
substitutes another environment.

In the desktop app on macOS 26 or later, you can instead choose **Apple Speech**
under **On this Mac**. Audio stays on the Mac and macOS transcribes it. The first
recording in a language can take longer while macOS downloads its speech model.
**Language** set to automatic uses your Mac's language. Silence filtering and
filler-word removal are not available; the dictionary applies only when transcript
cleanup is on.

For cloud dictation, choose **OpenAI** or **Grok Voice Transcribe** via the environment
you want to use. If it needs a key, enter one and choose **Save and enable**.
You can also choose a [secret provider](secrets.md) instead of **Value** and enter a
reference. Unlock the vault on that environment before dictating. Anyone with
dictation access to the environment can use the key, but only this device opts in.
If a key is already saved, just confirm the provider. After
you stop, the environment forwards your recording and any vocabulary hints to
the selected provider, which bills its API account. No local model download or chat
subscription is needed. Switch back to **This device** on mobile or **Off** on
web and desktop to stop sharing. Removing the key stops that provider for everyone
on the environment.

**OpenRouter** works the same way but has no default model: pick one from its live
speech-to-text catalog when you enable it, or later under **Manage OpenRouter**.
The model choice is yours alone and needs no settings access, so anyone with
dictation access can pick a different model without touching the saved key.
OpenRouter chooses who runs the model. T3 requests zero data retention; your
OpenRouter account can also allow safety retention. If no endpoint qualifies,
dictation fails instead of switching models.
Vocabulary hints are not sent to OpenRouter; dictionary spellings are applied
after transcription. If OpenRouter stops listing your model, dictation stops
until you choose another.

## Set up a model

In **Settings → Voice → Transcription**, download a model and choose **Use model** if it
isn’t already selected. **Test model** lets you try it without sending a message.
If you use the composer microphone before a model is installed, it offers to download one.
The recommendation uses your Voice language, or your system’s preferred languages with **Auto-detect**.

If another app already downloaded one of these models, you don’t need a second copy.
**Download** first looks in Handy’s model folder and the Hugging Face cache on that
environment and uses a copy it finds there instead of downloading. For a copy anywhere
else, on web or desktop, paste the path of the model file or its folder under the model
list and choose **Use existing**. The path is on the environment
that transcribes, not on the device you are using. T3 Code checks that the file is exactly a
model from its list and then uses it in place. Removing the model in T3 Code leaves your file
alone; if the other app deletes it, download or link the model again. Files in another
format, such as Core ML, ONNX, or MLX builds of the same model, can’t be used.

Select the languages you dictate in to compare models that support all of them.
Accuracy shows how often the model got words or characters wrong in each
language; speed is the time to transcribe 30 seconds on a reference CPU or GPU,
matching the selected environment's transcription backend. Recommendations use
the same reference tier for every selected language. Choose **All languages** to
browse without a language preference. Filtering does not switch your model.

**Advanced** controls GPU or CPU use and when an idle model is unloaded. With hardware set to
**Auto**, a recording that fails on the GPU is retried once on that same
environment's CPU; a GPU you picked yourself reports the error instead. Nothing
is ever retried on another environment. Models marked **Live preview** show
text while you speak. On web and desktop, turn off **Advanced → Streaming transcription**
to transcribe with the same model after stopping instead. This may help when live
transcription falls behind. The preference is saved on this device and only applies
to models that support native streaming. Other models can process long recordings in chunks at pauses
while you record; models with built-in long-form support transcribe when you stop.

## Dictate

Press the microphone in the composer, or `mod+shift+d` (`mod` is Command on
macOS and Ctrl elsewhere). Press again, or the check mark, to finish; `Esc`
discards the recording and leaves your draft unchanged. Recordings last up to
five minutes. Text is inserted at the cursor or replaces the selection you had
when recording started, and the editor is read-only while dictation runs.
Changes that reach the draft meanwhile, such as a cited message, are kept;
the text then goes after your selection instead of replacing it.
A file or thread you paste or drop in meanwhile can be removed by focusing its
chip and pressing Backspace or Delete.

Pressing Send while dictating finishes the recording and sends the draft once
the transcript has been inserted. Cancelling also cancels that queued send. In
the other editors, Save, Comment, Reply, Submit review, or Attach works the
same way, and the shortcut targets the editor that has focus, or the composer
when none does. In the desktop browser's annotation editor, the microphone and
the shortcut work while the page has focus; the page you are annotating never
sees the recording, which runs in T3 Code itself.

**Dictation shortcut** in Voice settings picks how the keybinding behaves:
**Auto** tap-toggles or records while held, **Hold** records only while the keys
are down, and **Toggle** always needs a second press. Change the chord itself in
[Keybindings settings](./keybindings.md).

## Talk with a thread

The live-voice button beside the microphone in a thread's composer opens a spoken
call about that thread. Ask how it is going, tell it something, or stop it without
naming it: on the call, "it" means this thread. During the call the voice also tells
you, when you are both quiet, that the thread replied, finished or needs you. The web
and desktop apps have the button; the mobile app does not yet.

Calls run on a voice server you start yourself, on this device or a machine on your
tailnet. Follow the [live voice quickstart](./live-voice-quickstart.md) to install
and connect one. In **Settings → Voice → Live voice**, enter its address, such as
`127.0.0.1:8770`, and paste its secret once. Both stay on this device. Call audio
goes straight from this device to that server and never through T3 Connect or a
relay, so the button is disabled for an address anywhere else. Use an IP address
on this device or your tailnet, `localhost`, or a `wss://` address on your tailnet's
`ts.net` name, such as one from Tailscale Serve; a `ts.net` name over plain `ws://`
is refused, since only its certificate proves the machine is yours. An HTTPS page,
including the desktop app, needs that `wss://` address for a voice server on another
machine. A voice server started with
`--allow-origin` accepts calls only from the origins it lists, so include the one
T3 Code runs on. Select **Test connection** before granting microphone access.

While a call is open, a strip above the composer shows the latest words from both
sides and whether the voice is listening, thinking, or speaking. The call stays open
when you switch threads or go to Settings or another app page. Outside a thread, the
call status lets you **Open call thread** or **End call** without going back first.
One call is open at a time. The command palette has **Start
voice call**, and **Composer: Start or End Voice Call** can be bound in
[Keybindings settings](./keybindings.md); it has no default shortcut.

If a turn fails, you can try speaking again without ending the call. When you end the
call, you can start another while the transcript saves. A notice tells you whether the
save succeeded. If it couldn't be confirmed, check the call's thread and make sure T3
is connected.

### What goes where

- **T3 transcript.** A saved transcript appears as a text-only **Voice call**
  card in the thread you opened it from. Open it to read who said what, and
  select **Evidence** on a line about a thread to see what it was based on.
  Shared guests cannot see the card, and T3
  does not include it in agent context or thread summaries. If you ask the voice
  to send a message to an agent, that message goes to the agent as usual.
- **Raw audio.** Your microphone audio goes to your voice server, which
  transcribes it and sends synthesized reply audio back. Raw audio is not sent
  to the hosted decider or attached to the T3 card.
- **Model requests.** By default, Liquid AI's hosted d1.2 decider receives
  derived text, which can include partial and final transcripts, reply text,
  and relevant thread context, to decide what you mean and check replies.
  `--decider d1` uses a local decider and does not send these decisions to
  Liquid. This does not switch the separate cloud thread summarizer to a local
  model or change where T3 agent requests go.
- **Voice host records.** By default the voice server does not save audio
  recordings or full turn records. For debugging, start it with `--evidence`
  to save microphone, reply and overlap audio and detailed turn records. On
  Unix these files are owner-only. The startup log prints the records folder;
  stop the server and delete that folder to remove the debug files. Runs in the
  default location are pruned after seven days of inactivity the next time
  you start with `--evidence`. If you set `--out`, use a separate private
  directory and delete it yourself. The server does not remove recordings
  made by older versions; check `$VOICE_HOME/evidence/live` and any previous
  `--out` location for those.
- **Voice host model caches.** Debug evidence is separate from the hosted
  decider's local cache: Liquid request and response text can be cached under
  `$VOICE_HOME/evidence/liquid/cache` even when `--evidence` is off. The
  adjacent spend ledger tracks request usage. Local `d1` mode does not add
  Liquid cache entries or remove existing ones. To clear old Liquid model
  text, stop the server and delete the `cache` directory. If configured with
  `--decider cloud`, OpenRouter's decider instead caches requests and
  responses under `$VOICE_HOME/evidence/live/decider-cache` by default. The cloud thread
  summarizer can retain its text results separately under
  `$VOICE_HOME/state/t3-pick-cache`.

## Improve recognition

- **Language** picks what you speak. **Auto** lets a multilingual model detect
  it. Models that translate offer **Translate to English**.
- **Dictionary** holds names and terms the model should get right. Add an alias
  under a term when transcription keeps producing a particular misspelling.
  Your dictionary is saved on this device. The name of the project you dictate
  in is sent along as a hint.
- **Project dictionary** is vocabulary saved with a project on its environment,
  so everyone who dictates in that project gets the same spellings. Pick the
  project at the top of Settings to edit it; with an environment selected, the
  entries apply to every project there. Project spellings win when they overlap
  your personal dictionary. Each recording carries up to 100 entries from the
  two combined.
- **Silence filtering** is on by default. Your chosen environment skips non-speech
  audio before transcription. Turn it off to keep those sections. Filtering happens
  after upload: it does not grant permission to send audio or reduce how much is sent.
- **Remove filler words** drops hesitation sounds from finished transcripts.

Language and these preferences travel with each recording to the chosen
environment; nothing else about the project is sent.

## Clean up transcripts

**Transcript cleanup** is a separate choice and is off by default. When on, the
finished transcript and up to 1,024 characters each from before, inside, and
after your selection are sent to the cleanup model on the draft's environment,
which fixes punctuation, numbers, and spoken corrections such as "make it 42,
sorry, 24". Depending on the model, that can involve an external service. Audio is never
sent to it. Use the built-in instructions or write your own, press **Skip**
while cleanup runs to insert the raw transcript, and if cleanup fails the raw
transcript is inserted.

Cleanup uses the environment's text generation model unless you pick a
**Cleanup model** for that environment, for example a cheaper or faster one.
It can be a text generator instead of a coding agent; see
[text generation models](./text-generation.md).

If cleanup misses the way you correct yourself, set a **Correction cue**: the
word or phrase you say to flag a correction, such as "scratch that". Cleanup
applies the correction only where the context shows one and drops the cue, and
the model hears the cue as a dictionary hint.

## Test and troubleshoot

In **Settings → Voice**, voice input uses the first connected microphone in the
**Microphone** list. A microphone joins the list below System default the first
time it is seen, so nothing changes until you move it up. If a preferred
microphone is unplugged, the next connected one is used.

**Test microphone** records from that microphone for up to ten seconds and
plays it back in your browser; the audio stays on this device and is never transcribed, so silent playback
points at the microphone. **Test model** on the selected model shows a transcript using the
same environment, language, and dictionary as the composer, but skips transcript
cleanup even when it is on, so you see what the model heard. Browser recording
needs HTTPS or localhost and microphone permission; for a remote server over
plain HTTP, use the desktop app.
