# bridge_manager.py
# Owned bridge lifecycle and sanitized connection diagnostics.
"""Own only our Popen, never a PID discovered by port inspection."""
from dataclasses import dataclass
import errno
import json
import math
import socket
import subprocess
import sys
import threading
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import build_opener, ProxyHandler


@dataclass(frozen=True)
class BridgeOptions:
    port: int = 8178
    upstream_url: str = 'https://whisper.example.com'
    timeout: float = 30

    @classmethod
    def from_config(cls, config):
        try:
            port = int(config.get('port', 8178))
            timeout = float(config.get('timeout', 30))
            url = config.get('upstream_url', cls.upstream_url).rstrip('/')
            parsed = urlsplit(url)
            if not 1 <= port <= 65535 or not math.isfinite(timeout) or not 0 < timeout <= 300:
                raise ValueError()
            if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError()
            if any(c.isspace() for c in url):
                raise ValueError()
            parsed.port
        except (ValueError, TypeError, AttributeError):
            raise ValueError('Invalid bridge configuration: require port 1–65535, HTTPS upstream without credentials/query, timeout 1–300s') from None
        return cls(port, url, timeout)


@dataclass(frozen=True)
class Probe:
    listener: bool
    connected: bool
    message: str


def probe_connection(base_url, timeout=3):
    """Refusal is the ONLY condition that permits spawning a listener."""
    try:
        with build_opener(ProxyHandler({})).open(base_url.rstrip('/').removesuffix('/v1') + '/health', timeout=timeout) as response:
            data = json.loads(response.read(4096))
            if response.status == 200 and data.get('status') == 'ok':
                return Probe(True, True, 'GPU server connected')
            return Probe(True, False, 'Unknown listener response')
    except HTTPError:
        return Probe(True, False, 'Upstream unreachable (bridge is listening)')
    except (URLError, OSError) as exc:
        reason = getattr(exc, 'reason', exc)
        if isinstance(reason, ConnectionRefusedError) or getattr(reason, 'errno', None) in (errno.ECONNREFUSED, 10061):
            return Probe(False, False, 'Bridge unavailable')
        return Probe(True, False, 'Unknown/checking: listener timed out or could not be verified')
    except (ValueError, TypeError):
        return Probe(True, False, 'Unknown listener response')


class BridgeManager:
    def __init__(self, config, *, probe=None, spawn=subprocess.Popen):
        self.options = BridgeOptions.from_config(config)
        self.base_url = f'http://127.0.0.1:{self.options.port}'
        self._probe = probe or (lambda: probe_connection(self.base_url))
        self._spawn = spawn
        self._child = None
        self._lock = threading.RLock()
        self._closed = False
        self._verified = False
        self.status = 'Unknown/checking'

    @property
    def verified_child(self):
        return self.owned and self._verified

    @property
    def owned(self):
        return self._child is not None and self._child.poll() is None

    def check(self):
        state = self._probe()
        self.status = state.message
        self._verified = self.owned and state.connected
        if self._child is not None and not self.owned and not state.listener:
            self.status = 'Bridge unavailable: child exited; check secure credentials and configuration'
        return self.status

    def start(self):
        with self._lock:
            if self._closed:
                return 'Bridge manager stopped'
            state = self._probe()
            self.status = state.message
            if self.owned or state.listener:
                return self.status
            try:
                executable = sys.executable
                if executable.lower().endswith('pythonw.exe'):
                    executable = executable[:-11] + 'python.exe'
                self._child = self._spawn([
                    executable, '-m', 'whisper_key.remote_bridge',
                    '--port', str(self.options.port), '--upstream', self.options.upstream_url,
                    '--timeout', str(self.options.timeout), '--managed',
                ], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                self.status = 'Unknown/checking: bridge starting'
            except OSError:
                self.status = 'Bridge unavailable: child could not start'
            return self.status

    def stop(self, close=False):
        with self._lock:
            if close:
                self._closed = True
            child = self._child
            if child is not None and child.poll() is None:
                # EOF asks child to gracefully shut down, including after parent death.
                if child.stdin:
                    child.stdin.close()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.terminate()
                    try:
                        child.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=3)
            self._child = None
            self._verified = False
            self.status = 'Bridge stopped (external listeners are untouched)'
            return self.status

    def restart(self):
        with self._lock:
            if not self.owned and self._probe().listener:
                return 'Restart refused: existing listener is not owned by Whisper Local. Stop it manually first.'
            self.stop()
            return self.start()

    def dispatch(self, action, callback=None):
        def work():
            try:
                message = getattr(self, action)()
                if action in ('start', 'restart') and self.owned:
                    import time
                    for _ in range(10):
                        if self._closed:
                            break
                        time.sleep(0.2)
                        message = self.check()
                        if self._verified or not self.owned:
                            break
            except Exception:
                message = 'Bridge operation failed (details withheld)'
            self.status = message
            if callback:
                callback(message)
        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        return worker
