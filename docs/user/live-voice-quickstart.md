# Set up your first live voice call

The voice server runs separately from the app. The first supported voice host is
**Ubuntu 22.04, Linux x86-64, with an NVIDIA GPU** (Tesla T4 tested). The fork's web
and desktop clients can connect directly from the same machine or over your
tailnet. Live calls are not available on mobile. No hosted model key is required.

## 1. Install the voice runtime

Use a working NVIDIA driver, CUDA Toolkit 12.8, at least 15,000 MiB of GPU memory
and compute capability 7.5 or newer, and at least 15 GB of free disk space. Install
Python 3.12 with `venv`, Git, curl, CMake, GCC/G++, Make, and util-linux. Install
`libportaudio2` if you plan to use the WAV client below. Follow
[NVIDIA's CUDA installation guide](https://docs.nvidia.com/cuda/archive/12.8.0/cuda-installation-guide-linux/index.html);
you need the toolkit, not a replacement driver if your driver already works.
Make sure `nvidia-smi` works and review the [model terms](../voice/licenses.md#lfm-open-license-v10-the-terms-that-matter)
before downloading.

From a checkout of this fork's `voice/app-call` branch:

```sh
export VOICE_HOME="$HOME/voice-first-call"
bash voice/live/first-call.sh install
```

No model weights ship with the app or installer. During setup, the installer
downloads the pinned GGUFs from Liquid AI's Hugging Face repositories and
verifies their SHA-256 hashes. It also verifies the pinned llama.cpp source
before building the CUDA server in `$VOICE_HOME`. The build can take 30 minutes
or more. Rerun the installer to resume an interrupted setup; verified downloads
are reused.

## 2. Enroll with a T3 environment

For a clean first call, use the fork's isolated sandbox. Install the checkout's
Node version from `package.json` and [Vite+](https://viteplus.dev/), then run:

```sh
vp i
python3 -m voice.t3.fork_env up
python3 -m voice.t3.fork_env down
python3 -m voice.t3.fork_env token
python3 -m voice.t3.fork_env up
python3 -m voice.t3.fork_env status
python3 -m voice.t3.fork_env pair
```

Open the URL in `$VOICE_HOME/t3-fork-home/pairing-url.txt` in your browser to pair
with the sandbox. The sandbox's **Replay (dev)** provider lets you create a thread
without an API key. You can also link this fork environment from the fork's
desktop app. This sandbox does not modify your daily T3 data.

If you use a different T3 environment, enable its
[voice seam](../voice/fork-env.md#ceiling), issue a session with subject `voice`
and scope `orchestration:read` for that environment, and set `VOICE_T3_ORIGIN`
and `VOICE_T3_TOKEN_FILE` to its API origin and token file before starting voice.
Use a private token file. The token and the browser-facing voice secret are
different credentials.

## 3. Start voice and test the connection

In a second terminal, set the same `VOICE_HOME` and run the command below,
substituting the **web** origin printed by `fork_env status` (scheme, hostname and
port, no path). If your client sends a different browser origin, use that one.

```sh
export VOICE_HOME="$HOME/voice-first-call"
bash voice/live/first-call.sh start http://localhost:5733
```

For a client on the same machine, the printed endpoint is ready to paste. For
another device on your tailnet, keep voice bound to loopback and run
`bash voice/live/serve-tailscale.sh`. Use its HTTPS address with `wss://`, and
start voice with the origin of the T3 page on that device. Do not use Tailscale
Funnel. To remove the listener, run `tailscale serve --https=8446 off`.

In **Settings → Voice → Live voice**, enter the address and paste the contents
of the printed secret file. Select the intended environment if there is more than
one, then click **Test connection**. The test checks the address, connection,
authentication, T3 environment, and model availability without using the
microphone. A browser cannot distinguish every TLS failure from an unreachable
server, so for a secure address also check the certificate and that the browser
origin matches the start command.

## 4. Make and stop a call

Open a thread in the sandbox, select **Start voice call** beside the microphone,
and grant microphone access. Say a sentence, wait for the transcript and spoken
reply, then select **End call**. Repeat this smoke test on a fresh installation
before advertising another host platform.

To smoke-test without a microphone, the same server accepts a WAV file and the
same thread and environment IDs the app uses:

```sh
"$VOICE_HOME/venv-first-call/bin/python" -m voice.live.client \
  --server ws://127.0.0.1:8770 --secret-file "$VOICE_HOME/live/secret" \
  --thread THREAD_ID --environment ENVIRONMENT_ID --wav /path/to/speech.wav
```

End any active call, then press **Ctrl+C** in the voice server terminal to stop
it and its model processes. The foreground server also stops after 55 minutes
by default. Stop the sandbox with `python3 -m voice.t3.fork_env down`.

To rotate the T3 enrollment, revoke the old **Voice server** session in
**Settings → Connections**, stop voice and the sandbox, run the `token` command
again, and restart both. To rotate the app's voice secret, stop voice, delete
`$VOICE_HOME/live/secret`, and restart voice. Paste the replacement secret into
Settings and test the connection again.
