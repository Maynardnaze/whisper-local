from pathlib import Path

import pytest

from whisper_key import mini_keyboard as mk


MAPPING = b'''orientation: normal
rows: 1
columns: 2
knobs: 1
layers:
  - buttons: [[ctrl-c, f13]]
    knobs: [{ccw: volumedown, press: mute, cw: volumeup}]
'''


@pytest.mark.parametrize('data', [
    MAPPING + b'rows: 1\n',
    MAPPING.replace(b'rows: 1', b'rows: true'),
    MAPPING.replace(b'rows: 1', b'rows: 999'),
    MAPPING.replace(b'[[ctrl-c, f13]]', b'[[ctrl-c]]'),
    MAPPING.replace(b'normal', b'sideways'),
    MAPPING.replace(b'ctrl-c', b'!!python/object:thing {}'),
    MAPPING.replace(b'ctrl-c', b'null'),
    MAPPING.replace(b'ccw:', b'wrong:'),
    b'x' * (mk.MAX_BYTES + 1),
    b'&a [*a]',
])
def test_rejects_unsafe_or_malformed_mapping(data):
    with pytest.raises(ValueError):
        mk.parse_snapshot('mapping.yaml', data)


def test_vertical_dimensions_are_already_oriented():
    vertical = MAPPING.replace(b'normal', b'clockwise').replace(b'[[ctrl-c, f13]]', b'[[ctrl-c], [f13]]')
    snap = mk.parse_snapshot('mapping.yaml', vertical)
    assert snap.layers[0].buttons == (('ctrl-c',), ('f13',))


def test_confirmed_upload_uses_validated_snapshot_and_persists_only_success(tmp_path):
    from whisper_key.mini_keyboard_service import Controller, ReceiptStore
    path = tmp_path / 'mapping.yaml'
    path.write_bytes(MAPPING)
    calls = []
    class Tool:
        def run(self, command, data):
            calls.append((command, data))
            return 'config is valid' if command == 'validate' else 'done'
    store = ReceiptStore(tmp_path / 'private' / 'receipts.json')
    controller = Controller(Tool(), store)
    snap = mk.read_snapshot(path)
    assert controller.status(snap) == 'Hardware state unknown'
    assert controller.prepare(snap) == 'config is valid'
    assert [c[0] for c in calls] == ['validate']
    path.write_bytes(MAPPING.replace(b'ctrl-c', b'ctrl-v'))
    controller.upload(snap, confirmed=False)
    assert len(calls) == 1
    controller.upload(snap, confirmed=True)
    assert calls == [('validate', MAPPING), ('validate', MAPPING), ('upload', MAPPING)]
    assert controller.status(snap) == 'Upload reported successful'
    assert controller.status(mk.read_snapshot(path)) == 'Edited—not uploaded'
    assert ReceiptStore(store.path).fingerprint(snap.path) == snap.fingerprint


@pytest.mark.parametrize('failure', [ValueError('partial upload'), ValueError('upload timed out')])
def test_failed_attempt_invalidates_old_success_even_after_revert_and_reopen(tmp_path, failure):
    import json
    from whisper_key.mini_keyboard_service import Controller, ReceiptStore, canonical
    store = ReceiptStore(tmp_path / 'receipt.json')
    old = mk.parse_snapshot(tmp_path / 'map.yaml', MAPPING)
    changed = mk.parse_snapshot(old.path, MAPPING.replace(b'f13', b'f14'))
    other = mk.parse_snapshot(tmp_path / 'other.yaml', MAPPING)
    store.record(old)
    class Tool:
        def run(self, command, data):
            if command == 'upload':
                # The on-disk invalidation must precede any hardware command.
                reopened = ReceiptStore(store.path)
                assert reopened.fingerprint(old.path) is None
                raise failure
            return 'valid'
    controller = Controller(Tool(), store)
    assert controller.status(old) == 'Upload reported successful'
    with pytest.raises(ValueError, match=str(failure)):
        controller.upload(changed, confirmed=True)
    reopened = Controller(Tool(), ReceiptStore(store.path))
    for snapshot in (old, changed, other):
        assert reopened.status(snapshot) == 'Hardware state unknown'
    attempt = json.loads(store.path.read_text())['latest_attempt']
    assert attempt['source'] == canonical(changed.path)
    assert attempt['sha256'] == changed.fingerprint
    assert attempt['state'] == 'unknown'


@pytest.mark.parametrize('stage', ['before', 'after'])
@pytest.mark.parametrize('boundary', ['replace', 'fsync'])
def test_receipt_persistence_failure_never_claims_new_success(tmp_path, monkeypatch, stage, boundary):
    from whisper_key import mini_keyboard_service as service
    store = service.ReceiptStore(tmp_path / 'receipt.json')
    old = mk.parse_snapshot(tmp_path / 'map.yaml', MAPPING)
    new = mk.parse_snapshot(old.path, MAPPING.replace(b'f13', b'f14'))
    store.record(old)
    calls = []
    real = getattr(service.os, boundary)
    writes = []
    def fail_write(*args, **kwargs):
        writes.append(True)
        if len(writes) == (1 if stage == 'before' else 2):
            raise OSError('disk unavailable')
        return real(*args, **kwargs)
    monkeypatch.setattr(service.os, boundary, fail_write)
    class Tool:
        def run(self, command, data):
            calls.append(command)
            return 'ok'
    controller = service.Controller(Tool(), store)
    with pytest.raises(ValueError, match='No upload command was launched' if stage == 'before' else 'receipt could not be saved'):
        controller.upload(new, confirmed=True)
    reopened = service.Controller(Tool(), service.ReceiptStore(store.path))
    assert calls == (['validate'] if stage == 'before' else ['validate', 'upload'])
    assert reopened.status(new) != 'Upload reported successful'
    assert reopened.status(old) == ('Upload reported successful' if stage == 'before' else 'Hardware state unknown')
    assert not list(tmp_path.glob('.mini-keyboard-*'))


def test_failed_upload_leaves_unknown_attempt(tmp_path):
    from whisper_key.mini_keyboard_service import Controller, ReceiptStore
    class Tool:
        def run(self, command, data):
            if command == 'upload':
                raise ValueError('device not found')
            return 'valid'
    store = ReceiptStore(tmp_path / 'receipt.json')
    controller = Controller(Tool(), store)
    with pytest.raises(ValueError, match='device not found'):
        controller.upload(mk.parse_snapshot(tmp_path / 'map.yaml', MAPPING), confirmed=True)
    assert store.path.exists()
    assert ReceiptStore(store.path).fingerprint(tmp_path / 'map.yaml') is None


def test_watcher_debounces_content_and_keeps_last_valid_on_invalid(tmp_path):
    from whisper_key.mini_keyboard_service import MappingWatcher
    path = tmp_path / 'mapping.yaml'
    path.write_bytes(MAPPING)
    watcher = MappingWatcher(path, debounce=0.3)
    assert watcher.poll(0) is False
    assert watcher.poll(0.4) is True
    previous = watcher.snapshot
    replacement = path.with_suffix('.tmp')
    replacement.write_bytes(MAPPING.replace(b'f13', b'f14'))
    replacement.replace(path)
    assert watcher.poll(1) is False
    assert watcher.poll(1.4) is True
    assert watcher.snapshot.fingerprint != previous.fingerprint
    previous = watcher.snapshot
    path.write_bytes(b'invalid: mapping')
    watcher.poll(2)
    assert watcher.poll(2.4) is True
    assert watcher.error
    assert watcher.snapshot is previous


def test_bundled_cli_validates_snapshot_without_hardware():
    from whisper_key.mini_keyboard_cli import Tool
    tool = Tool()
    if not tool.path.exists():
        pytest.skip('bundled asset not installed')
    assert 'valid' in tool.run('validate', MAPPING).lower()
    with pytest.raises(ValueError, match='Unsupported'):
        tool.run('erase', MAPPING)


def test_corrupted_bundle_never_launches(tmp_path, monkeypatch):
    from whisper_key.mini_keyboard_cli import Tool
    tool = Tool()
    tool.path = tmp_path / 'corrupt.exe'
    tool.path.write_bytes(b'corrupt')
    monkeypatch.setattr('subprocess.Popen', lambda *a, **k: pytest.fail('must not execute corrupt binary'))
    with pytest.raises(ValueError, match='hash'):
        tool.run('validate', MAPPING)


def test_external_tool_requires_absolute_executable_path(tmp_path):
    from whisper_key.mini_keyboard_cli import Tool, clean_output
    for path in ['tool.exe', str(tmp_path / 'script.cmd'), r'\\\\server\\share\\tool.exe']:
        with pytest.raises(ValueError):
            Tool(path)
    assert '\x1b' not in clean_output(b'\x1b[31mBAD\x00\x07')
    assert len(clean_output(b'x' * 20000)) <= 8200


def test_ui_session_queues_workers_and_keeps_receipt_after_close(tmp_path):
    import threading
    from whisper_key.mini_keyboard_service import Controller, ReceiptStore, Session
    class Tool:
        def run(self, command, data):
            assert threading.current_thread() is not threading.main_thread()
            return 'ok'
    store = ReceiptStore(tmp_path / 'receipt.json')
    session = Session(Controller(Tool(), store))
    snapshot = mk.parse_snapshot(tmp_path / 'mapping.yaml', MAPPING)
    assert session.submit('upload', snapshot) is False  # never implicit consent
    assert session.submit('prepare', snapshot)
    event, snap, result = session.events.get(timeout=2)
    assert (event, snap, result) == ('prepared', snapshot, 'ok')
    session.complete()
    assert session.submit('upload', snapshot, confirmed=True)
    session.close()
    event, snap, result = session.events.get(timeout=2)
    assert event == 'uploaded'
    assert store.fingerprint(snapshot.path) == snapshot.fingerprint


def test_upload_confirmation_describes_snapshot_and_all_layers():
    from whisper_key.mini_keyboard_ui import confirmation, knob_side
    snap = mk.parse_snapshot('mapping.yaml', MAPPING)
    text = confirmation(snap, 'External tool')
    assert snap.path in text and snap.fingerprint in text
    assert 'all configured layers' in text.lower() and '1 × 2' in text
    assert 'omitted layers may remain unchanged' in text.lower()
    assert 'overwrite ALL layers' not in text
    docs = (Path(mk.__file__).parents[2] / 'docs' / 'mini-keyboard.md').read_text(encoding='utf-8')
    assert 'omitted layers may remain unchanged' in docs.lower()
    assert 'ALL layers are overwritten' not in docs
    assert 'External tool' in text
    assert [knob_side(o) for o in ('normal', 'upsidedown', 'clockwise', 'counterclockwise')] == ['right', 'left', 'bottom', 'top']


def test_window_renders_layers_and_cancel_never_uploads(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from whisper_key.mini_keyboard_service import Controller, ReceiptStore
    from whisper_key import mini_keyboard_ui as ui
    widgets = []
    class Widget:
        def __init__(self, *args, **kwargs):
            self.kwargs = kwargs
            widgets.append(self)
        def pack(self, *args, **kwargs): pass
        def grid(self, *args, **kwargs): self.position = kwargs
        def configure(self, **kwargs): self.kwargs.update(kwargs)
        def destroy(self): pass
        def winfo_children(self): return []
        def add(self, *args, **kwargs): pass
        def select(self, *args): return ''
        def index(self, *args): return 0
    fake = SimpleNamespace(Frame=Widget, Label=Widget, Button=Widget,
                           Notebook=Widget, LabelFrame=Widget,
                           messagebox=SimpleNamespace(askyesno=lambda *a, **k: False))
    fake.ttk = fake
    monkeypatch.setitem(sys.modules, 'tkinter', fake)
    monkeypatch.setitem(sys.modules, 'tkinter.ttk', fake)
    monkeypatch.setitem(sys.modules, 'tkinter.messagebox', fake.messagebox)
    tool = MagicMock(description='Bundled')
    controller = Controller(tool, ReceiptStore(tmp_path / 'receipt.json'))
    root = MagicMock()
    window = ui.Window(root, {'labels': {}}, controller)
    snap = mk.parse_snapshot(tmp_path / 'map.yaml', MAPPING.replace(
        b'columns: 2', b'columns: 4').replace(b'[[ctrl-c, f13]]', b'[[ctrl-c, f13, ctrl-c, f13]]'))
    window.accept_mapping(snap, '')
    assert any('Copy' in str(w.kwargs.get('text', '')) for w in widgets)
    assert any('ctrl-c' in str(w.kwargs.get('text', '')) for w in widgets)
    key_labels = [w for w in widgets if w.kwargs.get('relief') == 'ridge']
    # Pixel wrapping, not a conflicting font/DPI-dependent character width.
    assert key_labels and all('width' not in w.kwargs for w in key_labels)
    assert all(w.kwargs['wraplength'] <= 160 for w in key_labels)
    assert {w.position['column'] for w in key_labels} == {0, 1, 2, 3}
    knob_label = next(w for w in widgets if w.kwargs.get('relief') == 'groove')
    # Bound configured content + padding; reserve 64px for frames/notebook.
    # Actual themed/DPI rendering remains a separate live acceptance check.
    configured_width = sum(w.kwargs['wraplength'] + 2 * w.kwargs['padding'] + 4 for w in key_labels)
    configured_width += knob_label.kwargs['wraplength'] + 2 * knob_label.kwargs['padding'] + 4
    root.geometry.assert_called_once_with('980x720')
    assert configured_width <= 980 - 64
    window.session.busy = True
    window.session.events.put(('prepared', snap, 'valid'))
    window.poll()
    tool.run.assert_not_called()
    window.accept_mapping(snap, 'Invalid YAML')
    assert window.upload_button.kwargs['state'] == 'disabled'
    window.close()
    before = root.after.call_count
    window.poll()
    assert root.after.call_count == before


def test_cli_dispatches_before_app_instance_guard(monkeypatch):
    import sys
    from whisper_key import main, mini_keyboard_ui
    called = []
    monkeypatch.setattr(sys, 'argv', ['whisper-local', '--mini-keyboard'])
    monkeypatch.setattr(mini_keyboard_ui, 'run_window', lambda: called.append(True), raising=False)
    monkeypatch.setattr(main, 'guard_against_multiple_instances', lambda *a: pytest.fail('main app guard reached'))
    with pytest.raises(SystemExit) as exit:
        main.main()
    assert exit.value.code == 0 and called == [True]


def test_settings_defaults_and_custom_labels_survive_override_save():
    from ruamel.yaml import YAML
    from whisper_key.config_manager import _compute_overrides
    defaults = YAML(typ='safe').load((Path(mk.__file__).parent / 'config.defaults.yaml').read_text(encoding='utf-8'))
    assert defaults['mini_keyboard'] == {'mapping_path': '', 'tool_path': '', 'labels': {}}
    config = dict(defaults)
    config['mini_keyboard'] = {'mapping_path': 'C:/mapping.yaml', 'tool_path': '', 'labels': {'f13': 'My helper'}}
    overrides = _compute_overrides(config, defaults)
    assert overrides['mini_keyboard']['labels'] == {'f13': 'My helper'}


def test_tray_opens_separate_mini_keyboard_process():
    from unittest.mock import MagicMock
    from whisper_key.system_tray import SystemTray
    tray = object.__new__(SystemTray)
    tray._run_module_in_window = MagicMock()
    tray._open_mini_keyboard()
    tray._run_module_in_window.assert_called_once_with('--mini-keyboard', windowless=True)


def test_secondary_window_lock_never_takes_over_main_instance(monkeypatch):
    from whisper_key import mini_keyboard_ui as ui
    from whisper_key.platform import instance_lock
    names = []
    monkeypatch.setattr(instance_lock, 'acquire_lock', lambda name: names.append(name))
    ui.run_window()
    assert names == ['WhisperLocalMiniKeyboard']


def test_settings_mini_keyboard_tab_has_browse_and_explicit_save_open(monkeypatch):
    from unittest.mock import MagicMock
    from whisper_key import settings_ui
    import tkinter as tk
    buttons = []
    class Var:
        def __init__(self, **kwargs): self.value = kwargs.get('value')
        def get(self): return self.value
        def set(self, value): self.value = value
    def button(parent, **kwargs):
        buttons.append(kwargs)
        return MagicMock()
    monkeypatch.setattr(tk, 'StringVar', Var)
    monkeypatch.setattr(tk, 'Frame', lambda *a, **k: MagicMock())
    monkeypatch.setattr(tk, 'Button', button)
    monkeypatch.setattr(settings_ui, '_entry', lambda *a: MagicMock())
    monkeypatch.setattr(settings_ui, '_frame', lambda *a: {'inner': MagicMock()})
    monkeypatch.setattr(settings_ui, '_footnote', lambda *a: None)
    monkeypatch.setattr(settings_ui, '_row', lambda tab, path, label, fn, index, **k: fn(MagicMock()))
    cm = MagicMock(config={'mini_keyboard': {'mapping_path': 'C:/map.yaml', 'tool_path': ''}})
    vars_ = {}
    monkeypatch.setattr(settings_ui, 'open_mini_keyboard', MagicMock(), raising=False)
    settings_ui._build_mini_keyboard_tab(MagicMock(), cm, vars_, {})
    assert set(vars_) == {'mini_keyboard.mapping_path', 'mini_keyboard.tool_path'}
    assert len([b for b in buttons if b['text'] == 'Browse…']) == 2
    next(b for b in buttons if b['text'] == 'Save paths & open live sheet')['command']()
    assert cm.update_user_setting.call_count == 2
    settings_ui.open_mini_keyboard.assert_called_once()


def test_close_during_confirmation_has_no_late_tk_calls(tmp_path, monkeypatch):
    # Reuse the widget-free view path: no real Tk window is created.
    from unittest.mock import MagicMock
    from whisper_key import mini_keyboard_ui as ui
    from whisper_key.mini_keyboard_service import Session, Controller, ReceiptStore
    from tkinter import messagebox
    window = object.__new__(ui.Window)
    window.closed = False
    window.root = MagicMock()
    window.notice = MagicMock()
    window.snapshot = None
    window.error = ''
    window.validate_button = MagicMock()
    window.upload_button = MagicMock()
    window.stop = __import__('threading').Event()
    window.controller = Controller(MagicMock(description='bundled'), ReceiptStore(tmp_path / 'receipt.json'))
    window.session = Session(window.controller)
    window.session.events.put(('prepared', mk.parse_snapshot('map.yaml', MAPPING), 'ok'))
    def confirm(*args, **kwargs):
        window.close()
        window.notice.configure.reset_mock()
        return False
    monkeypatch.setattr(messagebox, 'askyesno', confirm)
    window.poll()
    window.notice.configure.assert_not_called()
    window.root.after.assert_not_called()


def test_snapshot_copies_mutable_input():
    data = bytearray(MAPPING)
    snap = mk.parse_snapshot('map.yaml', data)
    data[0] = 120
    assert snap.data == MAPPING


def test_receipts_default_to_local_appdata_without_creating_it(tmp_path, monkeypatch):
    from whisper_key.mini_keyboard_service import default_receipt_path
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'local'))
    path = default_receipt_path()
    assert path == tmp_path / 'local' / 'whisperkey' / 'mini-keyboard' / 'upload-receipts.json'
    assert not path.exists()


def test_cli_boundary_uses_stdin_hides_window_and_bounds_output(tmp_path, monkeypatch):
    import io
    import os
    import subprocess
    from whisper_key.mini_keyboard_cli import Tool
    exe = tmp_path / 'chosen.exe'
    exe.write_bytes(b'not executed')
    calls = []
    class Input(io.BytesIO):
        def close(self):
            calls.append(self.getvalue())
            super().close()
    class Process:
        def __init__(self, args, **kwargs):
            calls.append((args, kwargs))
            self.stdin = Input()
            self.stdout = io.BytesIO(b'\x1b[31m' + b'x' * 50000)
        def wait(self, timeout): return 0
    monkeypatch.setattr(subprocess, 'Popen', Process)
    result = Tool(str(exe)).run('validate', MAPPING)
    args, kwargs = calls[0]
    assert args == [str(exe), 'validate']
    assert kwargs['shell'] is False and kwargs['stdin'] == subprocess.PIPE
    assert kwargs['creationflags'] == (subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    assert calls[1] == MAPPING and len(result) <= 8192 and '\x1b' not in result


def test_timeout_kills_process_and_never_records_receipt(tmp_path, monkeypatch):
    import io
    import subprocess
    from whisper_key.mini_keyboard_cli import Tool
    exe = tmp_path / 'chosen.exe'
    exe.write_bytes(b'not executed')
    killed = []
    class Process:
        def __init__(self, *a, **k):
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO(b'')
        def wait(self, timeout):
            if not killed:
                raise subprocess.TimeoutExpired('validate', timeout)
            return -1
        def kill(self): killed.append(True)
    monkeypatch.setattr(subprocess, 'Popen', Process)
    with pytest.raises(ValueError, match='timed out'):
        Tool(str(exe)).run('validate', MAPPING, timeout=0.01)
    assert killed == [True]


def test_validation_failure_never_launches_upload(tmp_path):
    from whisper_key.mini_keyboard_service import Controller, ReceiptStore
    calls = []
    class Tool:
        def run(self, command, data):
            calls.append(command)
            raise ValueError('invalid chord')
    controller = Controller(Tool(), ReceiptStore(tmp_path / 'receipt.json'))
    with pytest.raises(ValueError, match='invalid chord'):
        controller.upload(mk.parse_snapshot('map.yaml', MAPPING), confirmed=True)
    assert calls == ['validate']
    assert not controller.receipts.path.exists()


def test_packaging_declares_bundled_tools_and_provenance():
    import tomllib
    root = Path(mk.__file__).parents[2]
    config = tomllib.loads((root / 'pyproject.toml').read_text(encoding='utf-8'))
    patterns = config['tool']['setuptools']['package-data']['whisper_key']
    assert 'assets/**/*' in patterns
    assets = Path(mk.__file__).parent / 'assets' / 'tools'
    for relative in ('windows/ch57x-keyboard-tool.exe', 'ch57x-LICENSE.txt', 'ch57x-provenance.json'):
        if not (assets / relative).exists():
            pytest.skip('bundled asset not installed')
        assert str(Path('assets/tools') / relative) in {str(p.relative_to(Path(mk.__file__).parent)) for p in Path(mk.__file__).parent.glob('assets/**/*') if p.is_file()}


def test_output_strips_unicode_controls():
    from whisper_key.mini_keyboard_cli import clean_output
    assert clean_output('safe\u202eevil\x9b\x00'.encode()) == 'safeevil'


def test_snapshot_is_immutable_and_labels_do_not_replace_chords(tmp_path):
    path = tmp_path / 'mapping.yaml'
    path.write_bytes(MAPPING)
    snap = mk.read_snapshot(path)
    path.write_bytes(b'changed')
    assert snap.data == MAPPING
    assert snap.rows == 1 and snap.columns == 2
    assert snap.layers[0].buttons == (('ctrl-c', 'f13'),)
    assert mk.friendly('ctrl-c', {}) == 'Copy'
    assert mk.friendly('f13', {'f13': 'Pause Brave then hold to dictate'}) == 'Pause Brave then hold to dictate'
    assert 'configurable' in mk.friendly('f13', {})
