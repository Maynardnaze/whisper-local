# Bundled remote bridge — deployment and acceptance

The fork now bundles Andrew Maynard's WhisperLocalBridge protocol adapter in
`whisper_key.remote_bridge`, managed as a separate child. The GPU server is not
bundled. Use this checkout, not an upstream/PyPI binary. No installer changes.

## Operator deployment steps (not executed by tests)

1. If needed, from this checkout run
   `uv pip install --python .venv/Scripts/python.exe -e .`.
   Python 3.12, Tkinter and pywin32 are required for this Windows deployment.
2. Privately back up `%APPDATA%\whisperkey\user_settings.yaml`. Open Settings:
   `.venv\Scripts\pythonw.exe -m whisper_key.main --settings`.
3. In **Processing / Bridge**, select `openai_remote`, enable automatic management,
   set base URL/model/timeouts, localhost port, and the upstream HTTPS server base
   **without `/asr` or `/openapi.json`**. General still contains language/local
   controls. Save YAML separately from **Save secure credentials**.
4. Enter ID/secret in the masked fields and Save secure credentials, or explicitly
   migrate the private legacy file as described below. Blank means unchanged;
   existing credentials are never retrieved/displayed by the UI. Restart your
   owned bridge to apply credential changes.
5. Start `.venv\Scripts\pythonw.exe -m whisper_key.main` or the existing
   `Start Whisper Local Bridge.cmd`. An existing independent bridge is reused
   even when health returns 502. Its restart is refused; it is never killed.
6. When ready, manually stop that independent bridge, then use tray **Start bridge**.
   Verify **GPU server connected**, ownership, and dictation. The manager exposes
   `owned` and `verified_child` for programmatic acceptance checks. Only after the
   app starts its own verified child should the operator remove the old independent
   bridge Run entry, retaining the app's startup entry. No registry/startup entry
   changes are implemented here; the parent/operator performs that migration.
7. Verify tray Stop/Start/Restart, full app restart/exit, hotkeys and clipboard.
   Settings runs separately, so lifecycle controls belong to the main app tray.

## Nonsecret configuration keys

Merge into existing settings, preserving microphone/hotkeys/local configuration:

```yaml
whisper:
    backend: openai_remote       # local: faster_whisper or whisper_cpp
    base_url: http://127.0.0.1:8178
    model: large-v3              # literal remote model key, never downloaded
    timeout: 120                # finite positive socket timeout, seconds
    language: en                # auto supported
    task: transcribe
bridge:
    enabled: true               # shipped default false; local mode never starts it
    port: 8178                  # 1–65535, ALWAYS bound to 127.0.0.1
    upstream_url: https://your-whisper.example.com
    timeout: 30                 # finite positive, maximum 300 seconds
streaming:
    streaming_enabled: false
    deliver_to_cursor: false
```

The shipped upstream `https://whisper.example.com` is deliberately a placeholder.
Managed base URL must match `http://127.0.0.1:<bridge.port>` (optional `/v1`).
Upstream must use HTTPS, without userinfo, query or fragment; a path prefix is
allowed. `/asr` and `/openapi.json` are appended. Defaults declare all new keys so
ConfigManager override stripping preserves them. Backend/base/port/timeout/server
changes require app restart. Local backends and their model/device controls remain.

## Credential storage and explicit migration

Windows Credential Manager generic target:
`WhisperLocal/RemoteBridge/CloudflareAccess`, persisted for the current user on
this machine. ID and secret are stored together. Never put credentials in YAML,
repository files, arguments, environment variables, screenshots or exported settings.
Non-Windows secure writes fail closed with `secure storage unavailable`; no
plaintext write fallback exists.

When the vault target does not exist, the child may read only
`%APPDATA%\whisper-local-bridge\config.json` fields `cf_access_client_id` and
`cf_access_client_secret`. It never searches synced/source directories. Vault
failures other than missing-target fail closed. Reading does not auto-migrate.
Explicit migration without exposing values in arguments/output:

```powershell
.\.venv\Scripts\python.exe -c "from whisper_key.bridge_credentials import CredentialStore; CredentialStore().migrate_legacy()"
```

This writes the vault but leaves the private recovery file untouched. Independently
verify secure readback (never print `load()`), restart the owned child and test.
Then privately remove obsolete plaintext copies and rotate any token previously
stored in a synced location. Credential Manager protects at rest, not against
other programs running as the same Windows user. No migration was run by tests.

## Controls, failure states and ownership

- Settings Test connection runs network work in a daemon thread. Main-thread
  queue/`after` polling updates Tk; workers never call Tk, even `after()`.
- Tray: remote status, Test connection, Start bridge, Stop owned bridge, Restart
  bridge, Bridge diagnostics (managed mode). Status is the last checked snapshot;
  Test connection refreshes it after outages. External-mode controls only test.
- Explicit connection refusal alone permits spawn. Any HTTP status proves a
  listener exists; 502 means upstream unreachable, not missing bridge. Timeouts
  and invalid replies remain unknown and never spawn a duplicate listener.
- Startup/health checks run off the UI thread. Outages do not block initialization,
  cause fallback or download local models. Exited children report unavailable;
  check secure credentials/configuration. There is no automatic respawn loop.
- Remote streaming is forcibly disabled before initialization, with an explicit
  warning if enabled, preventing endpoint delivery from bypassing remote STT.
- Only the original owned Popen object can be stopped. Graceful pipe EOF requests
  child shutdown, then wait/terminate/kill are bounded. Exited child/PID reuse is
  not treated as ownership; unowned listeners are never killed. The child watches
  stdin EOF on parent death. Pythonw parents launch adjacent python.exe with
  CREATE_NO_WINDOW so the liveness pipe works without a console.
- App restart stops its owned child before spawning the replacement app. Failed
  relaunch attempts to restore the old bridge. Cleanup runs even if state shutdown
  fails. Manager close prevents pending startup workers from spawning afterward.

## Protocol, privacy and limits

The client posts mono PCM16 16 kHz WAV `file`, literal `model`, and optional
`language`/`prompt` to `/v1/audio/transcriptions`. The adapter sends `audio_file`
with query options `output=json`, `task=transcribe`, optional `language` and
`initial_prompt`, using CF Access headers and a Mozilla-compatible User-Agent.
This adapter's upstream uses the server's configured GPU model; `/asr` exposes no
per-request model option even though the app sends a model literal.

Safeguards retained: IPv4 loopback only, 50 MiB request/response cap, 30s client
socket timeout, one concurrent client, verified TLS, sanitized errors and no
header/audio/prompt/transcript logging in the bridge. Redirects never forward
credentials. Remote client raw exception text is sanitized too. Normal app history
and opt-in transcript logs still follow existing app privacy settings; disable
those separately if no transcript retention is wanted. Loopback is not local-user
authentication; other local programs can use this port. Do not port-forward it.
Remote mode sends audio/prompts outside this PC and is not offline.

Translation explicitly rejects. Hotwords become prompt context. Single allowed
language selection works; multi-language constrained detection and outsider-language
notifications are not reproducible from the response. Local device/precision/beam
controls do not affect the remote GPU. No automatic retry or local fallback.

## Test and live acceptance boundaries

```bash
.venv/Scripts/python.exe -m pytest tests -q
```

Integration tests use fake vaults, temporary fake legacy JSON, in-process loopback
HTTP, mocked Popen, Tcl/mocked widgets and actual pystray menu construction without
starting the app/tray. Existing remote tests exercise loopback WAV/JSON failures.
Live GUI appearance, actual vault migration, real owned child startup/EOF/shutdown,
real upstream speech, clipboard/hotkeys and Run-entry migration remain operator
acceptance checks; none is claimed exercised by this implementation run.
