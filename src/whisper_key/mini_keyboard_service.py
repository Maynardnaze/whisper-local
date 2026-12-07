# mini_keyboard_service.py
# Live file state and explicit upload transactions, independent of Tk. Private
# receipts describe tool-reported app uploads, never hardware readback.
import json
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from .mini_keyboard import MAX_BYTES, parse_snapshot


def canonical(path):
    return os.path.normcase(str(Path(path).resolve()))


def default_receipt_path():
    # Receipts are machine-local state, intentionally excluded from settings export.
    base = Path(os.environ['LOCALAPPDATA']) if os.environ.get('LOCALAPPDATA') else Path.home() / '.local' / 'share'
    return base / 'whisperkey' / 'mini-keyboard' / 'upload-receipts.json'


class ReceiptStore:
    """Private local receipts, not hardware readback or portable settings."""
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def _read(self):
        try:
            if self.path.stat().st_size > 1024 * 1024:
                return {}
            data = json.loads(self.path.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def fingerprint(self, source):
        data = self._read()
        if 'latest_attempt' in data:
            receipt = data['latest_attempt']
            if not isinstance(receipt, dict) or receipt.get('source') != canonical(source) or receipt.get('state') != 'success':
                return None
        else:
            # Read older receipts until the next attempt replaces their authority.
            receipt = data.get(canonical(source), {})
        return receipt.get('sha256') if isinstance(receipt, dict) else None

    def begin_attempt(self, snapshot):
        self._save(snapshot, 'unknown')

    def record(self, snapshot):
        self._save(snapshot, 'success')

    def _save(self, snapshot, state):
        with self.lock:
            # Only the latest attempt is authoritative, even across source files.
            # Do not retain old successes that could masquerade as current state.
            data = {'latest_attempt': {
                'source': canonical(snapshot.path),
                'sha256': snapshot.fingerprint,
                'state': state,
                'reported_at': datetime.now(timezone.utc).isoformat(),
            }}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix='.mini-keyboard-', dir=self.path.parent)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                    json.dump(data, stream, indent=2)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, self.path)
            finally:
                if os.path.exists(name):
                    os.unlink(name)


class Controller:
    def __init__(self, tool, receipts):
        self.tool, self.receipts = tool, receipts
        self.lock = threading.Lock()

    def status(self, snapshot):
        fingerprint = self.receipts.fingerprint(snapshot.path)
        if not fingerprint:
            return 'Hardware state unknown'
        return 'Upload reported successful' if fingerprint == snapshot.fingerprint else 'Edited—not uploaded'

    def prepare(self, snapshot):
        with self.lock:
            return self.tool.run('validate', snapshot.data)

    def upload(self, snapshot, *, confirmed):
        if confirmed is not True:
            return None
        with self.lock:
            self.tool.run('validate', snapshot.data)
            try:
                self.receipts.begin_attempt(snapshot)
            except OSError as exc:
                raise ValueError('Could not persist unknown hardware state. No upload command was launched.') from exc
            result = self.tool.run('upload', snapshot.data)
            try:
                self.receipts.record(snapshot)
            except OSError as exc:
                raise ValueError('Upload reported successful, but the local receipt could not be saved; hardware state is not verified') from exc
            return result


class Session:
    """Workers send data only; the UI polls events on its own thread."""
    def __init__(self, controller):
        from queue import Queue
        self.controller = controller
        self.events = Queue()
        self.busy = False
        self.closed = False

    def submit(self, operation, snapshot, *, confirmed=False):
        if self.closed or self.busy or operation not in ('validate', 'prepare', 'upload'):
            return False
        if operation == 'upload' and confirmed is not True:
            return False
        self.busy = True
        def work():
            try:
                if operation == 'upload':
                    result = self.controller.upload(snapshot, confirmed=True)
                    event = 'uploaded'
                else:
                    result = self.controller.prepare(snapshot)
                    event = 'prepared' if operation == 'prepare' else 'validated'
                self.events.put((event, snapshot, result))
            except Exception as exc:
                self.events.put(('error', snapshot, str(exc)))
        # Non-daemon so an already confirmed upload can finish and save its receipt
        # even if the user closes the window while the tool is running.
        threading.Thread(target=work, name='mini-keyboard-operation', daemon=False).start()
        return True

    def complete(self):
        self.busy = False

    def close(self):
        self.closed = True


class MappingWatcher:
    """Poll bytes (not mtime) to catch same-size edits and atomic replacements."""
    def __init__(self, path, debounce=0.35):
        self.path = Path(path)
        self.debounce = debounce
        self.snapshot = None
        self.error = ''
        self.pending = None
        self.applied = None
        self.since = 0

    def poll(self, now=None):
        now = time.monotonic() if now is None else now
        try:
            with self.path.open('rb') as stream:
                data = stream.read(MAX_BYTES + 1)
            identity = sha256(data).hexdigest()
            error = ''
        except OSError:
            data, identity, error = b'', 'unreadable', 'Mapping file is missing or unreadable'
        if identity != self.pending:
            self.pending, self.since = identity, now
            return False
        if identity == self.applied or now - self.since < self.debounce:
            return False
        self.applied = identity
        try:
            if error:
                raise ValueError(error)
            self.snapshot = parse_snapshot(self.path, data)
            self.error = ''
        except ValueError as exc:
            self.error = str(exc)
        return True
