# Mini keyboard: live mapping reference and explicit upload

This fork includes a CH57x mini-keyboard window for Windows x86-64. It does not change dictation hotkeys, the remote bridge, your hardware mapping YAML, or any AutoHotkey helper.

## Open and configure

- Tray → **Mini keyboard...**
- Settings → **Mini Keyboard** → Browse for your existing CH57x mapping YAML → **Save paths & open live sheet**. This explicitly saves only the two mini-keyboard paths; other Settings edits still need **Save**.
- CLI: `whisper-local --mini-keyboard`, or `python -m whisper_key.main --mini-keyboard` in the source environment.

The sheet runs in its own Tk process, before the dictation application's instance guard. Its separate single-window lock never takes over or restarts the dictation process. If a sheet is already open, close/reopen it after changing paths; the duplicate launch is ignored. Mapping *content* changes are picked up live without reopening.

Portable defaults deliberately contain no machine-specific paths:

```yaml
mini_keyboard:
  mapping_path: ''
  tool_path: ''
  labels: {}
```

`mapping_path` points to your existing YAML; the application only reads it. Blank `tool_path` selects the bundled `src/whisper_key/assets/tools/windows/ch57x-keyboard-tool.exe` (installed relative to the Python package, not the current working directory). A nonblank override must be an absolute local `.exe` path. It is labeled **External tool**, executes the program you selected, and is not forced to match the bundled hash. Only select executables you trust.

The bundled tool is upstream [kriomant/ch57x-keyboard-tool](https://github.com/kriomant/ch57x-keyboard-tool), MIT licensed, version 1.7.0. Its license and provenance are in `assets/tools/ch57x-LICENSE.txt` and `assets/tools/ch57x-provenance.json`. Before **each** bundled command, the executable SHA256 must match the provenance. Missing/corrupt bundles fail closed. There are no runtime downloads.

## Live reference

The window shows one tab per configured layer, the emitted raw mapping and friendly shortcut labels, and every knob's CCW / press / CW bindings. The button matrix is displayed in the orientation already encoded by CH57x YAML; it is not rotated a second time. Knobs appear right (`normal`), left (`upsidedown`), below (`clockwise`) or above (`counterclockwise`) the buttons. Dimensions in the heading are the device's normal-orientation dimensions.

Layer tabs are a reference, **not a detector of the active hardware layer**. A common shortcut name describes the usual interpretation, not guaranteed behavior in the focused application. Optional labels annotate raw chord strings separately from hardware YAML:

```yaml
mini_keyboard:
  labels:
    f13: 'Pause Brave then hold to dictate'
```

F13 otherwise says **User-configurable helper (F13)**. This label does not install, launch, inspect, or prove that an AutoHotkey/media helper is running. Existing hold-to-talk behavior remains the helper's responsibility. No arbitrary AHK source is inferred or parsed.

The watcher polls bytes, not just timestamps, so equal-size edits and atomic editor saves are detected. Changes settle for 350 ms before parsing. Files are limited to 128 KiB; duplicate keys, custom tags, YAML anchors/aliases, excessive nesting and malformed dimensions/layers/knobs/chord values are rejected. Supported schema bounds: rows/columns 1–12, knobs 0–8, layers 1–3, chord strings 1–256 printable ASCII characters with at most five comma-separated chords. The upstream CLI performs final key/chord semantic validation before upload.

An invalid or unreadable edit displays a warning and retains the last valid layout, clearly labeled **LAST VALID**. It disables Validate/Upload for the invalid current content rather than claiming that content is uploaded.

## Validate versus Upload

**Validate** runs only the CLI `validate` command with the immutable loaded snapshot on stdin. It does not access/program hardware. Work runs outside the Tk thread; the window remains responsive.

**Upload…** first validates that snapshot, then asks for explicit confirmation showing:

- source file and full SHA256 fingerprint;
- normal dimensions, knob count, layer count and orientation;
- bundled or external tool identity;
- a warning that **all configured layers are uploaded; omitted layers may remain unchanged**. The bundled v1.7.0 tool does not explicitly clear omitted layers; this is not a full reset. No readback exists.

Cancel is the default and launches no upload command. On confirmation the exact same immutable bytes are validated again and passed to `upload` on stdin. A file edit during confirmation cannot silently substitute another mapping. The current file can therefore differ from the confirmed snapshot after completion; the status will say **Edited—not uploaded**.

No shell is used. Windows CLI processes are hidden, with a finite 20-second command timeout, bounded 8-KiB output capture and control/ANSI filtering. UI actions cannot overlap. No upload occurs on save, startup, file change, reconnect or timer. Closing the window does not abort an already confirmed operation: the worker is allowed to finish and persist a successful receipt without calling Tk from a worker thread. A timeout/failure does not claim a successful upload; a timeout may leave hardware partially programmed, so hardware state is unknown.

## What status does—and does not—mean

Private, machine-local receipts live at `%LOCALAPPDATA%/whisperkey/mini-keyboard/upload-receipts.json`, not in ordinary settings or the mapping file. The latest app-managed upload attempt tracks its canonical source path, fingerprint, timestamp and explicit unknown/success state. After validation and **before** launching upload, unknown state is flushed, fsynced and atomically replaced on disk, superseding earlier successes (including other source files). If that write fails, no upload command is launched. Only a zero CLI exit followed by a persisted success receipt enables successful status. Failure, partial upload, timeout, unexpected process termination or success-receipt write failure leaves the persisted attempt unknown, including after reopening or reverting to earlier file bytes. Older-format receipts are readable until the next attempt replaces them; historical successes are not retained. Receipts are intentionally not included in settings export/import. Labels and paths are ordinary settings; credentials and mapping contents are not stored there.

- **Hardware state unknown**: no tracked success for this source, or the latest upload attempt has not persisted success.
- **Edited—not uploaded**: loaded file bytes differ from this source's tracked upload.
- **Upload reported successful**: loaded bytes and source match the latest app-managed attempt, whose CLI exited zero and success receipt was saved.

These are local history statements, **not verified hardware/readback state**. The CLI exposes no readback. The app cannot detect another tool's uploads, identify whether a different keyboard was connected, or detect the current hardware layer. Uploading a different file can invalidate assumptions about earlier receipts. Physically test the intended buttons/knobs and helper chain separately after any authorized upload.

## Development verification

`python -m pytest tests/test_mini_keyboard.py -q` tests immutable snapshots, schema rejection, orientations, atomic-save detection, last-valid retention, consent/cancellation, stdin process boundaries, timeout/failure behavior, receipts, main-thread event routing, shutdown and CLI/tray/settings entrypoints. Real bundled **validate only** is exercised if its assets are present; upload paths use fake tools/processes. No test performs a hardware upload or launches a real Tk window.

Packaging retains the existing `assets/**/*` package-data rule. A built-wheel inspection should check that executable, MIT license and provenance are present and the executable digest matches provenance. Real GUI appearance, actual file selection, USB upload and physical/helper behavior remain deployment acceptance checks, not claims made by these unit tests.
