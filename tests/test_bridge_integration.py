import json
from unittest.mock import Mock
import pytest


def test_secure_storage_blank_unchanged_and_no_plaintext(tmp_path):
    from whisper_key.bridge_credentials import CredentialStore, StorageUnavailable
    api = Mock()
    api.CRED_TYPE_GENERIC = 1
    api.CRED_PERSIST_LOCAL_MACHINE = 2
    api.CredRead.return_value = {'CredentialBlob': json.dumps(['old-id', 'old-secret']).encode('utf-16-le')}
    store = CredentialStore(api=api, legacy_path=tmp_path / 'absent.json')
    store.save('', 'new-secret')
    payload = api.CredWrite.call_args.args[0]
    # pywin32 CredWrite requires Unicode and encodes its blob internally.
    assert isinstance(payload['CredentialBlob'], str)
    assert json.loads(payload['CredentialBlob']) == ['old-id', 'new-secret']
    api.CredWrite.reset_mock()
    store.save('', '')
    api.CredWrite.assert_not_called()
    with pytest.raises(StorageUnavailable, match='secure storage unavailable'):
        CredentialStore(api=False).save('id', 'secret')
    assert not list(tmp_path.iterdir())


def test_manager_reuses_http_failure_and_only_stops_owned_child():
    from whisper_key.bridge_manager import BridgeManager, Probe
    spawn = Mock()
    manager = BridgeManager({}, probe=lambda: Probe(True, False, 'Upstream unreachable'), spawn=spawn)
    assert manager.start() == 'Upstream unreachable'
    spawn.assert_not_called()
    assert 'not owned' in manager.restart()
    manager.stop()
    spawn.assert_not_called()
    child = Mock()
    child.poll.return_value = None
    spawn.return_value = child
    manager = BridgeManager({}, probe=lambda: Probe(False, False, 'Bridge unavailable'), spawn=spawn)
    manager.start()
    assert manager.owned
    args, kwargs = spawn.call_args
    assert '--upstream' in args[0]
    assert 'env' not in kwargs
    assert kwargs['stdin'] == -1
    manager.stop()
    child.wait.assert_called()
    assert not manager.owned


@pytest.mark.parametrize('config', [
    {'port': 0}, {'port': 65536}, {'upstream_url': 'http://example.com'},
    {'upstream_url': 'https://user:secret@example.com'},
    {'upstream_url': 'https://example.com?token=secret'},
])
def test_bridge_config_rejects_unsafe_values(config):
    from whisper_key.bridge_manager import BridgeOptions
    with pytest.raises(ValueError):
        BridgeOptions.from_config(config)


def test_bundled_bridge_loopback_limits_and_redacts_upstream(monkeypatch):
    import threading
    from urllib.request import urlopen
    from urllib.error import HTTPError
    from whisper_key import remote_bridge as bridge
    server = bridge.BridgeServer(0, ('private-id', 'private-token'), asr_url='https://example.com/asr', openapi_url='https://example.com/openapi.json')
    assert server.server_address[0] == '127.0.0.1'
    assert server.max_concurrent_clients == 1
    monkeypatch.setattr(bridge, 'urlopen', Mock(side_effect=OSError('private-token transcript')))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(HTTPError) as failure:
            urlopen(f'http://127.0.0.1:{server.server_port}/health')
        body = failure.value.read()
        assert failure.value.code == 502
        assert b'private' not in body and b'transcript' not in body
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    with pytest.raises(OverflowError):
        bridge.parse_content_length(Mock(headers={'Content-Length': str(51 * 1024 * 1024)}))
    upload, fields = bridge.parse_client_multipart('multipart/form-data; boundary=x', b'--x\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n\r\nwave\r\n--x--\r\n')
    payload, boundary = bridge.encode_upstream_multipart(upload)
    assert b'name="audio_file"' in payload and b'wave' in payload


def test_windows_bridge_rejects_reuse_enabled_competing_listener():
    import socket
    import sys
    from whisper_key.remote_bridge import BridgeServer
    if sys.platform != 'win32':
        pytest.skip('Windows exclusive bind semantics')
    server = BridgeServer(0, ('fake-id', 'fake-secret'))
    try:
        with socket.socket() as competitor:
            competitor.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            with pytest.raises(OSError):
                competitor.bind(server.server_address)
                competitor.listen()
        assert not server.allow_reuse_address
        assert server.socket.getsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE) == 1
    finally:
        server.server_close()


def test_managed_eof_exits_with_client_slot_held_and_excess_connection(monkeypatch):
    import socket
    import threading
    from whisper_key import remote_bridge as bridge
    from whisper_key.bridge_credentials import CredentialStore
    server = bridge.BridgeServer(0, ('fake-id', 'fake-secret'), client_timeout=5)
    first_handler = threading.Event()
    second_accepted = threading.Event()
    parent_eof = threading.Event()
    finished = threading.Event()
    handlers = []
    accepted = []
    original_handler = server.process_request_thread
    original_admit = server.process_request

    def handle(request, address):
        handlers.append(address)
        first_handler.set()
        original_handler(request, address)

    def admit(request, address):
        accepted.append(address)
        if len(accepted) == 2:
            second_accepted.set()
        original_admit(request, address)

    def run():
        try:
            assert bridge.main(['--managed']) == 0
        finally:
            finished.set()

    monkeypatch.setattr(server, 'process_request_thread', handle)
    monkeypatch.setattr(server, 'process_request', admit)
    monkeypatch.setattr(bridge, 'BridgeServer', lambda *a, **kw: server)
    monkeypatch.setattr(CredentialStore, 'load', lambda self: ('fake-id', 'fake-secret'))
    monkeypatch.setattr(bridge.sys, 'stdin', Mock(buffer=Mock(read=lambda: parent_eof.wait(5))))
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    clients = []
    try:
        clients.append(socket.create_connection(('127.0.0.1', server.server_port), timeout=1))
        assert first_handler.wait(1)
        clients.append(socket.create_connection(('127.0.0.1', server.server_port), timeout=1))
        assert second_accepted.wait(1)
        parent_eof.set()
        assert finished.wait(1.5), 'stdin EOF shutdown blocked by saturated client slots'
        assert len(handlers) == 1  # Excess connections must not spawn waiting workers.
        assert clients[1].recv(1) == b''
    finally:
        parent_eof.set()
        for client in clients:
            client.close()
        worker.join(timeout=6)
        server.server_close()
    assert not worker.is_alive()


def test_remote_runtime_disables_streaming_and_does_not_touch_local():
    from whisper_key.main import prepare_remote_runtime
    cm = Mock(config={'whisper': {'backend': 'faster_whisper'}, 'bridge': {'enabled': True}})
    streaming = {'streaming_enabled': True}
    assert prepare_remote_runtime(cm, streaming) is None
    assert streaming['streaming_enabled']
    cm.config['whisper'] = {'backend': 'openai_remote', 'base_url': 'http://127.0.0.1:8178'}
    with pytest.warns(UserWarning, match='Streaming disabled'):
        manager = prepare_remote_runtime(cm, streaming, start=False)
    assert not streaming['streaming_enabled']
    assert manager is not None
    manager.stop(close=True)


def test_settings_remote_validation_precedes_writes_and_secrets_never_yaml():
    from whisper_key.settings_ui import _save_all, save_bridge_credentials
    cm = Mock(config={'whisper': {'backend': 'openai_remote'}, 'bridge': {}})
    var = lambda value: Mock(get=lambda: value)
    with pytest.raises(ValueError):
        _save_all(cm, {'bridge.port': var('0')})
    cm.update_user_setting.assert_not_called()
    _save_all(cm, {'whisper.backend': var('openai_remote'), 'bridge.port': var('8178'),
                   '_credential.client_secret': var('DO-NOT-SAVE')})
    assert 'DO-NOT-SAVE' not in str(cm.update_user_setting.call_args_list)
    store = Mock()
    save_bridge_credentials('new-id', '', store)
    store.save.assert_called_once_with('new-id', '')
    store.load.assert_not_called()


def test_main_owns_bridge_cleanup_even_if_state_shutdown_fails():
    from whisper_key.main import shutdown_app
    manager = Mock()
    state = Mock()
    state.shutdown.side_effect = RuntimeError('shutdown failed')
    with pytest.raises(RuntimeError):
        shutdown_app(None, state, Mock(), bridge_manager=manager)
    manager.stop.assert_called_once_with(close=True)


def test_processing_tab_has_masked_unloaded_credentials(monkeypatch):
    import tkinter as tk
    from whisper_key import settings_ui as ui
    widgets = []
    class Widget:
        def __init__(self, *args, **kwargs):
            self.options = kwargs
            widgets.append(self)
        def pack(self, **kwargs): pass
        def configure(self, **kwargs): self.options.update(kwargs)
    monkeypatch.setattr(ui, '_frame', lambda *a: {'inner': None})
    monkeypatch.setattr(ui, '_row', lambda tab, path, label, fn, index, **kw: fn(None))
    monkeypatch.setattr(ui, '_check', lambda *a, **kw: None)
    monkeypatch.setattr(ui, '_footnote', lambda *a: None)
    monkeypatch.setattr(ui, '_entry', lambda *a: Widget())
    monkeypatch.setattr(ui, '_combo', lambda *a: Widget())
    monkeypatch.setattr(tk, 'Button', Widget)
    monkeypatch.setattr(tk, 'Label', Widget)
    vars_ = {}
    ui._build_processing_tab(tk.Tcl(), Mock(config={}), vars_, {})
    assert vars_['_credential.client_id'].get() == ''
    assert vars_['_credential.client_secret'].get() == ''
    assert len([w for w in widgets if w.options.get('show') == '*']) == 2
    assert 'bridge.upstream_url' in vars_ and 'whisper.backend' in vars_


def test_tray_bridge_controls_dispatch_without_blocking():
    from whisper_key.system_tray import SystemTray
    tray = object.__new__(SystemTray)
    tray.bridge_manager = Mock()
    tray.notify = Mock()
    tray._bridge_action('restart')
    tray.bridge_manager.dispatch.assert_called_once()
    assert tray.bridge_manager.dispatch.call_args.args[0] == 'restart'


def test_bridge_completion_refreshes_native_menu_via_ui_dispatch(monkeypatch):
    from whisper_key import system_tray as mod
    tray = object.__new__(mod.SystemTray)
    tray.bridge_manager = Mock(status='Unknown/checking')
    tray.config_manager = Mock(config={'whisper': {'backend': 'openai_remote'}})
    tray.notify = Mock()
    tray.logger = Mock()
    tray._create_menu = lambda: mod.pystray.Menu(*tray._bridge_menu_items())
    icon = mod.pystray.Icon('test-bridge', menu=tray._create_menu())
    tray.icon = icon
    native_text = []
    icon._update_menu = lambda: native_text.append(next(iter(icon.menu)).text)
    queued = []
    monkeypatch.setattr(mod.platform_app, 'run_on_ui_thread', queued.append)
    tray._bridge_action('restart')
    callback = tray.bridge_manager.dispatch.call_args.args[1]
    tray.bridge_manager.status = 'GPU server connected'
    callback('GPU server connected')
    assert queued, 'Completion must dispatch a native menu refresh, not just notify'
    assert native_text == []
    for callback in queued:
        callback()
    assert native_text == ['Remote: GPU server connected']
    tray.notify.assert_called_once_with('GPU server connected')


@pytest.mark.parametrize('complete_before_start', [True, False])
def test_initial_bridge_completion_refreshes_tray_without_startup_notification(monkeypatch, complete_before_start):
    from whisper_key import system_tray as mod
    from whisper_key.main import setup_system_tray
    monkeypatch.setattr(mod.SystemTray, '_check_tray_availability', lambda self: False)
    manager = Mock(status='Unknown/checking')
    tray = setup_system_tray({}, Mock(config={'whisper': {'backend': 'openai_remote'}}),
                             Mock(), None, bridge_manager=manager)
    manager.dispatch.assert_called_once()
    action, complete = manager.dispatch.call_args.args
    assert action == 'start'
    tray.notify = Mock()
    tray._create_menu = lambda: mod.pystray.Menu(*tray._bridge_menu_items())
    tray.icons = {'idle': None}
    if complete_before_start:
        manager.status = 'GPU server connected'
        complete(manager.status)  # No icon exists yet.
    native_text = []
    original_icon = mod.pystray.Icon

    def make_icon(**kwargs):
        icon = original_icon(**kwargs)
        icon._update_menu = lambda: native_text.append(next(iter(icon.menu)).text)
        icon.run_detached = icon.update_menu  # Exercise menu rebuild, never create a native tray.
        return icon

    monkeypatch.setattr(mod.pystray, 'Icon', make_icon)
    monkeypatch.setattr(mod.platform_app, 'run_on_ui_thread', lambda callback: callback())
    assert tray.start()
    if not complete_before_start:
        native_text.clear()
        manager.status = 'GPU server connected'
        complete(manager.status)
    assert native_text[-1] == 'Remote: GPU server connected'
    tray.notify.assert_not_called()


def test_remote_errors_do_not_log_transcripts_or_tokens(monkeypatch, caplog):
    import numpy as np
    from whisper_key import whisper_engine_remote as remote
    monkeypatch.setattr(remote, 'urlopen', Mock(side_effect=OSError('TOKEN-SECRET TRANSCRIPT')))
    engine = remote.WhisperEngineRemote()
    assert engine.transcribe_audio(np.zeros(160)) is None
    assert 'TOKEN-SECRET' not in caplog.text + engine.last_error
    assert 'TRANSCRIPT' not in caplog.text + engine.last_error


def test_legacy_migration_only_explicit_and_vault_errors_redacted(tmp_path):
    from whisper_key.bridge_credentials import CredentialStore, StorageUnavailable
    legacy = tmp_path / 'legacy.json'
    legacy.write_text(json.dumps({'cf_access_client_id': 'fake-id', 'cf_access_client_secret': 'fake-secret'}))
    api = Mock(CRED_TYPE_GENERIC=1, CRED_PERSIST_LOCAL_MACHINE=2)
    missing = OSError(1168, 'not found')
    api.CredRead.side_effect = missing
    store = CredentialStore(api=api, legacy_path=legacy)
    assert store.load() == ('fake-id', 'fake-secret')
    api.CredWrite.assert_not_called()
    store.migrate_legacy()
    api.CredWrite.assert_called_once()
    assert legacy.exists()  # Never silently remove the only recovery copy.
    api.CredWrite.side_effect = RuntimeError('fake-secret')
    with pytest.raises(StorageUnavailable) as error:
        store.migrate_legacy()
    assert 'fake-secret' not in str(error.value)


def test_refusal_vs_http_failure_probe(monkeypatch):
    import errno
    from urllib.error import URLError, HTTPError
    from whisper_key import bridge_manager as bm
    opener = Mock()
    monkeypatch.setattr(bm, 'build_opener', lambda *args: opener)
    opener.open.side_effect = URLError(ConnectionRefusedError(errno.ECONNREFUSED, 'refused'))
    assert not bm.probe_connection('http://127.0.0.1:8178').listener
    opener.open.side_effect = HTTPError('http://localhost', 502, 'bad', {}, None)
    assert bm.probe_connection('http://127.0.0.1:8178').listener
    opener.open.side_effect = TimeoutError('secret detail')
    assert bm.probe_connection('http://127.0.0.1:8178').listener


def test_bridge_never_follows_redirect_with_credentials():
    from whisper_key.remote_bridge import NoRedirect
    from urllib.request import Request
    assert NoRedirect().redirect_request(Request('https://example.com'), None, 302, 'Found', {}, 'https://evil.example') is None


def test_bundled_defaults_keep_bridge_keys():
    from pathlib import Path
    from ruamel.yaml import YAML
    cfg = YAML().load((Path(__file__).parents[1] / 'src/whisper_key/config.defaults.yaml').read_text(encoding='utf-8'))
    assert cfg['bridge'] == {'enabled': False, 'port': 8178, 'upstream_url': 'https://whisper.example.com', 'timeout': 30}


def test_app_restart_stops_owned_child_before_relaunch(monkeypatch):
    import subprocess
    from whisper_key.system_tray import SystemTray
    from whisper_key import system_tray as mod
    events = []
    tray = object.__new__(SystemTray)
    tray.bridge_manager = Mock()
    tray.bridge_manager.stop.side_effect = lambda **kw: events.append('stop')
    tray.logger = Mock()
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: events.append('spawn'))
    monkeypatch.setattr(mod.os, 'kill', lambda *a: None)
    tray._restart_application_worker()
    assert events == ['stop', 'spawn']


def test_pythonw_launch_uses_console_interpreter_with_hidden_window(monkeypatch):
    from whisper_key import bridge_manager as bm
    monkeypatch.setattr(bm.sys, 'executable', 'C:/Python/pythonw.exe')
    spawn = Mock()
    manager = bm.BridgeManager({}, probe=lambda: bm.Probe(False, False, 'Bridge unavailable'), spawn=spawn)
    manager.start()
    assert spawn.call_args.args[0][0] == 'C:/Python/python.exe'


def test_start_worker_updates_health_without_ui_blocking():
    from whisper_key.bridge_manager import BridgeManager, Probe
    probe = Mock(side_effect=[Probe(False, False, 'Bridge unavailable'), Probe(True, True, 'GPU server connected')])
    child = Mock()
    child.poll.return_value = None
    manager = BridgeManager({}, probe=probe, spawn=Mock(return_value=child))
    worker = manager.dispatch('start')
    worker.join(timeout=3)
    assert not worker.is_alive()
    assert manager.status == 'GPU server connected'
    assert manager.verified_child
    manager.stop(close=True)
    assert not manager.verified_child


def test_actual_pystray_bridge_menu_actions_and_dynamic_status():
    from whisper_key.system_tray import SystemTray
    tray = object.__new__(SystemTray)
    tray.bridge_manager = Mock(status='Unknown/checking')
    tray.config_manager = Mock(config={'whisper': {'backend': 'openai_remote'}})
    tray.notify = Mock()
    items = tray._bridge_menu_items()
    assert items[0].text == 'Remote: Unknown/checking'
    tray.bridge_manager.status = 'GPU server connected'
    assert items[0].text == 'Remote: GPU server connected'
    for item in items[1:]:
        item(None)
    assert [c.args[0] for c in tray.bridge_manager.dispatch.call_args_list] == ['check', 'start', 'stop', 'restart', 'check']


def test_startup_rejects_managed_port_mismatch_before_spawn():
    from whisper_key.main import prepare_remote_runtime
    cm = Mock(config={'whisper': {'backend': 'openai_remote', 'base_url': 'http://0.0.0.0:8178'}, 'bridge': {'enabled': True}})
    with pytest.raises(ValueError, match='Managed bridge'):
        prepare_remote_runtime(cm, {}, start=False)


def test_manager_never_terminates_exited_process_and_no_respawn_after_close():
    from whisper_key.bridge_manager import BridgeManager, Probe
    child = Mock()
    child.poll.return_value = 2
    spawn = Mock(return_value=child)
    manager = BridgeManager({}, probe=lambda: Probe(False, False, 'Bridge unavailable'), spawn=spawn)
    manager.start()
    assert not manager.owned
    assert 'child exited' in manager.check()
    manager.stop(close=True)
    child.terminate.assert_not_called()
    manager.start()
    assert spawn.call_count == 1
