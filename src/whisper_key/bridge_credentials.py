# bridge_credentials.py
# Secure bridge credential storage and explicit legacy migration.
"""CF Access credentials: Windows vault only for writes; private legacy reads.

Never include credentials or provider exception text in diagnostics.
"""
import json
import os
from pathlib import Path

TARGET = 'WhisperLocal/RemoteBridge/CloudflareAccess'


class StorageUnavailable(RuntimeError):
    pass


class CredentialStore:
    def __init__(self, api=None, legacy_path=None):
        if api is None:
            try:
                import win32cred
                api = win32cred
            except ImportError:
                api = False
        self.api = api
        self.legacy_path = legacy_path

    def _legacy(self):
        path = self.legacy_path
        if path is None:
            appdata = os.environ.get('APPDATA')
            if not appdata:
                raise StorageUnavailable('Bridge credentials not configured')
            path = Path(appdata) / 'whisper-local-bridge' / 'config.json'
        try:
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            return self._validate([data['cf_access_client_id'], data['cf_access_client_secret']])
        except Exception:
            raise StorageUnavailable('Bridge credentials not configured') from None

    @staticmethod
    def _validate(values):
        if not isinstance(values, (list, tuple)) or len(values) != 2 or not all(
            isinstance(v, str) and v.strip() and '\r' not in v and '\n' not in v for v in values
        ):
            raise StorageUnavailable('Invalid bridge credentials')
        return tuple(values)

    def load(self):
        if self.api:
            try:
                item = self.api.CredRead(TARGET, self.api.CRED_TYPE_GENERIC)
            except Exception as exc:
                # Only a missing target permits legacy fallback; vault failure fails closed.
                if (getattr(exc, 'winerror', None) or (exc.args[0] if exc.args else None)) != 1168:
                    raise StorageUnavailable('secure storage unavailable') from None
            else:
                try:
                    blob = item['CredentialBlob']
                    if isinstance(blob, bytes):
                        blob = blob.decode('utf-16-le')
                    return self._validate(json.loads(blob))
                except Exception:
                    raise StorageUnavailable('Invalid stored bridge credentials') from None
        return self._legacy()

    def migrate_legacy(self):
        client_id, client_secret = self._legacy()
        self.save(client_id, client_secret)

    def save(self, client_id='', client_secret=''):
        if not client_id and not client_secret:
            return
        if not self.api:
            raise StorageUnavailable('secure storage unavailable: Windows Credential Manager required')
        if not client_id or not client_secret:
            previous = self.load()
            client_id = client_id or previous[0]
            client_secret = client_secret or previous[1]
        values = self._validate([client_id, client_secret])
        try:
            self.api.CredWrite({'Type': self.api.CRED_TYPE_GENERIC, 'TargetName': TARGET,
                                'UserName': 'CloudflareAccess',
                                'CredentialBlob': json.dumps(values),
                                'Persist': self.api.CRED_PERSIST_LOCAL_MACHINE}, 0)
        except Exception:
            raise StorageUnavailable('secure storage unavailable: credential save failed') from None
