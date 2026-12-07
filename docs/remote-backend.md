# Remote bridge backend

See [Bundled bridge deployment and secure storage](integrated-bridge.md) for the
integrated lifecycle, settings/tray controls, migration and acceptance checklist.

## Install this fork on Windows

The upstream release executable and PyPI package do not contain this backend.
With Git and uv installed, use this fork's source:

```powershell
git clone --branch feat/openai-remote-bridge https://github.com/Maynardnaze/whisper-local.git
cd whisper-local
uv venv --python 3.12 .venv
uv pip install --python .venv/Scripts/python.exe -e .
```

Back up `%APPDATA%\whisperkey\user_settings.yaml`, then merge the example below
into it. Preserve any existing microphone/hotkey settings. Keep
`streaming.streaming_enabled: false` and `streaming.deliver_to_cursor: false`
for remote-only transcription. This fork now bundles a separately managed bridge
child (opt in with `bridge.enabled: true`); it does not provision the GPU server.
Use Windows Credential Manager for CF Access credentials; never put them in YAML.
The private legacy AppData JSON is a read-only compatibility fallback.

Launch with `Start Whisper Local Bridge.cmd` or:

```powershell
.\.venv\Scripts\pythonw.exe -m whisper_key.main
```

Do not launch the old upstream executable after selecting `openai_remote`;
it does not recognize this backend. Existing upstream documentation below
still describes local-mode installation and defaults.

This fork adds `whisper.backend: openai_remote`. Example **user settings** (the
application's normal settings file; do not put credentials here):

```yaml
whisper:
    backend: openai_remote
    base_url: http://127.0.0.1:8178
    model: large-v3
    timeout: 120
    language: en
    task: transcribe
```

`base_url` accepts either an origin or a `/v1` API base. `model` is the normal
Whisper model key used by the app's menus/profiles; it is sent literally to the
bridge, not resolved through the local model registry. The bridge decides which
models it supports (some bridges use a fixed upstream model). Selecting a model
updates the next request; it does not download or validate a model locally.

The backend posts a mono PCM16 16 kHz WAV as multipart `file`, plus `model` and
optional `language`/`prompt`, to `/v1/audio/transcriptions`. It expects JSON with
a string `text`; optional language/segments are not needed by the pipeline.
No API key or Authorization header is sent. GPU credentials belong to the
bridge. Audio and prompt context leave this app: trust the bridge and its
upstream server. Plain HTTP is suitable only for a trusted loopback connection;
use a protected connection for a non-local endpoint.

The existing recording, VAD precheck, postprocessing, clipboard, history and UI
pipeline remains in place. Per-recording app rules, selection prompts and profile
language/task/prompt changes use the engine's existing mutable attributes.
The startup GPU-onboarding prompt is skipped for this backend. No local Whisper
model is instantiated, warmed up, downloaded or used as an error fallback.
The normal app still imports its existing registry/platform/local engine type
modules; this is not a lean-dependency build. VAD remains a separate local feature.
Streaming is forcibly disabled before initialization in remote mode, preventing
`streaming.deliver_to_cursor` from bypassing the remote backend.

## Limits

- The bridge supports **transcription only**. The Translate profile, a translate
  app rule or `task: translate` produces an explicit pipeline error, without
  issuing a request or silently transcribing instead.
- An explicit language wins. Auto omits the language field. A single
  `whisper.languages` entry is enforced, but multi-language constrained detection
  cannot be reproduced from the bridge's language/segments response: auto remains
  unconstrained and outsider-language notifications are not generated. Use an
  explicit language or one allowed language if this matters.
- Hotwords are appended to the prompt as vocabulary context, not passed as a
  native decoder hotword option. Local device, precision and beam size settings
  do not control the remote decoder.
- Timeout is a positive finite HTTP socket timeout (seconds), not a job deadline.
  HTTP, connection, timeout, invalid JSON and malformed response failures return
  `None` with `last_error`, as expected by the app's failure pipeline. There are
  no automatic retries or local fallbacks.
- Backend/base URL/timeout changes require restart, consistent with the settings
  window's normal configuration behavior. Processing / Bridge settings are now
  available in the GUI, including secure credential saving and connection testing.

## Verification

From this checkout with the installed Python environment:

```bash
.venv/Scripts/python.exe -m unittest tests.test_remote -v
.venv/Scripts/python.exe -m pytest tests -q
```

The remote tests use a real loopback HTTP server for multipart/WAV, JSON, HTTP
failures and timeouts. Startup selection is tested via extracted main functions
so the tests do not launch the app or touch user AppData. Deployment, real speech
accuracy, hotkeys and clipboard UI require a separate live app check.
