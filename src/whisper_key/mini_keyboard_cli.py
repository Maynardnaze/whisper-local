# mini_keyboard_cli.py
# CH57x process boundary: verify bundled provenance, feed immutable stdin bytes,
# bound output and timeout, and never invoke a shell or automatic hardware action.
import json
import os
import re
import subprocess
import threading
from hashlib import sha256
from pathlib import Path

OUTPUT_LIMIT = 8192
ASSETS = Path(__file__).parent / 'assets' / 'tools'


def clean_output(data):
    text = data[:OUTPUT_LIMIT].decode('utf-8', errors='replace')
    text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', text)
    import unicodedata
    return ''.join(c for c in text if c in '\n\t' or not unicodedata.category(c).startswith('C'))


class Tool:
    def __init__(self, override=''):
        self.external = bool(override)
        self.path = Path(override) if override else ASSETS / 'windows' / 'ch57x-keyboard-tool.exe'
        if not self.path.is_absolute() or str(self.path).startswith(('\\\\', '//')) or self.path.suffix.lower() != '.exe':
            raise ValueError('Choose an absolute local .exe path, not a script or network share')
        self.path = self.path.resolve()
        self.description = ('External tool (user-selected, not bundled/hash-verified)' if self.external
                            else 'Bundled CH57x v1.7.0 (hash checked before each command)')

    def verify(self):
        if not self.path.is_file():
            raise ValueError('CH57x executable is missing; choose a tool in Settings')
        if not self.external:
            try:
                provenance = json.loads((ASSETS / 'ch57x-provenance.json').read_text(encoding='utf-8'))
                expected = provenance['executable_sha256']
                digest = sha256(self.path.read_bytes()).hexdigest()
            except (OSError, ValueError, KeyError) as exc:
                raise ValueError('Bundled tool hash/provenance could not be checked') from exc
            if digest != expected:
                raise ValueError('Bundled tool hash mismatch; reinstall the trusted bundle')

    def run(self, command, data, timeout=20):
        if command not in ('validate', 'upload'):
            raise ValueError('Unsupported CH57x command')
        self.verify()
        captured = bytearray()
        try:
            process = subprocess.Popen(
                [str(self.path), command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, shell=False, cwd=str(self.path.parent),
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            )
            def drain():
                try:
                    while block := process.stdout.read(4096):
                        captured.extend(block[:max(0, OUTPUT_LIMIT - len(captured))])
                finally:
                    process.stdout.close()
            def feed():
                try:
                    process.stdin.write(data)
                    process.stdin.flush()
                except (OSError, BrokenPipeError):
                    pass
                finally:
                    process.stdin.close()
            reader = threading.Thread(target=drain, daemon=True)
            writer = threading.Thread(target=feed, daemon=True)
            reader.start()
            writer.start()
            try:
                code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                process.kill()
                process.wait(timeout=5)
                raise ValueError(f'CH57x {command} timed out; hardware state is unknown') from exc
            finally:
                reader.join(timeout=2)
                writer.join(timeout=2)
            output = clean_output(bytes(captured)).strip()
            if code:
                raise ValueError(f'CH57x {command} failed (exit {code}): {output or "No output"}')
            return output or f'CH57x {command} exited successfully'
        except OSError as exc:
            raise ValueError('Could not start CH57x executable; check the selected tool and permissions') from exc
