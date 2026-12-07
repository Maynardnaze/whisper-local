# remote_bridge.py
# Bundled localhost protocol adapter; adapted from Andrew Maynard's WhisperLocalBridge.
"""Bundled adaptation of Andrew Maynard's WhisperLocalBridge.

Local-only compatibility proxy for a Windows Whisper client.

Uses only the Python standard library. Credentials are read only from the user's
APPDATA configuration directory and are never written or logged.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import socket
import ssl
import sys
import threading
from email.parser import BytesParser
from email.policy import default
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, HTTPRedirectHandler, HTTPSHandler


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def urlopen(request, timeout, context=None):
    # A redirect must never carry CF Access credentials to a different destination.
    return build_opener(NoRedirect(), HTTPSHandler(context=context)).open(request, timeout=timeout)
from urllib.parse import urlencode

LOCAL_HOST = "127.0.0.1"
DEFAULT_PORT = 8178
MAX_BODY_BYTES = 50 * 1024 * 1024
MAX_CONCURRENT_CLIENTS = 1
CLIENT_SOCKET_TIMEOUT = 30.0
UPSTREAM_ASR_URL = "https://whisper.example.com/asr"
UPSTREAM_OPENAPI_URL = "https://whisper.example.com/openapi.json"


def cf_headers(credentials: tuple[str, str]) -> dict[str, str]:
    return {
        # The upstream Cloudflare rules reject urllib's default Python user agent.
        "User-Agent": "Mozilla/5.0 (compatible; WhisperLocalBridge/1.0)",
        "CF-Access-Client-Id": credentials[0],
        "CF-Access-Client-Secret": credentials[1],
    }


def parse_content_length(handler: BaseHTTPRequestHandler) -> int:
    value = handler.headers.get("Content-Length")
    if value is None:
        raise ValueError("Content-Length is required")
    try:
        length = int(value)
    except ValueError as exc:
        raise ValueError("invalid Content-Length") from exc
    if length < 0:
        raise ValueError("invalid Content-Length")
    if length > MAX_BODY_BYTES:
        raise OverflowError("request body exceeds 50 MiB limit")
    return length


def parse_client_multipart(content_type: str, payload: bytes) -> tuple[tuple[str, str, bytes], dict[str, str]]:
    """Return the uploaded file and safe text fields from an OpenAI-style form."""
    if not content_type.lower().startswith("multipart/form-data"):
        raise ValueError("Content-Type must be multipart/form-data")
    message = BytesParser(policy=default).parsebytes(
        b"Content-Type: " + content_type.encode("latin-1") + b"\r\nMIME-Version: 1.0\r\n\r\n" + payload
    )
    if not message.is_multipart():
        raise ValueError("invalid multipart request")
    upload: tuple[str, str, bytes] | None = None
    fields: dict[str, str] = {}
    for part in message.iter_parts():
        disposition = part.get_content_disposition()
        name = part.get_param("name", header="content-disposition")
        if disposition != "form-data" or not name:
            continue
        part_payload = part.get_payload(decode=True) or b""
        if name == "file" and part.get_filename() is not None and upload is None:
            filename = part.get_filename() or "audio"
            media_type = part.get_content_type() or "application/octet-stream"
            upload = (filename, media_type, part_payload)
        elif name in {"language", "prompt"} and name not in fields:
            charset = part.get_content_charset() or "utf-8"
            try:
                fields[name] = part_payload.decode(charset)
            except (LookupError, UnicodeDecodeError) as exc:
                raise ValueError("invalid text form field") from exc
    if upload is None:
        raise ValueError("multipart field 'file' is required")
    return upload, fields


def quote_multipart(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', "\\\"").replace("\r", "").replace("\n", "")


def encode_upstream_multipart(upload: tuple[str, str, bytes]) -> tuple[bytes, str]:
    """Build the upstream audio_file multipart upload."""
    boundary = "----WhisperLocalBridge" + secrets.token_hex(16)
    chunks: list[bytes] = []

    filename, media_type, audio = upload
    chunks.extend((
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="audio_file"; filename="{quote_multipart(filename)}"\r\n'.encode(),
        f"Content-Type: {media_type}\r\n\r\n".encode("latin-1", "replace"), audio, b"\r\n",
    ))
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), boundary


class BridgeHandler(BaseHTTPRequestHandler):
    server: "BridgeServer"
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Deliberately no request/header/body logging: requests may contain speech.
        return

    def _json_error(self, status: HTTPStatus, message: str) -> None:
        body = json.dumps({"error": {"message": message, "type": "proxy_error"}}).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _proxy_error(self) -> None:
        self._json_error(HTTPStatus.BAD_GATEWAY, "upstream service is unavailable")

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] != "/health":
            self._json_error(HTTPStatus.NOT_FOUND, "not found")
            return
        request = Request(self.server.openapi_url, headers=cf_headers(self.server.credentials), method="GET")
        try:
            with urlopen(request, timeout=self.server.upstream_timeout, context=self.server.ssl_context) as response:
                response.read(1024)  # Prove the endpoint responds; do not expose its content.
        except (HTTPError, URLError, OSError, ValueError):
            self._proxy_error()
            return
        body = b'{"status":"ok"}'
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if self.path.split("?", 1)[0] != "/v1/audio/transcriptions":
            self._json_error(HTTPStatus.NOT_FOUND, "not found")
            return
        try:
            length = parse_content_length(self)
        except OverflowError:
            self._json_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request body exceeds 50 MiB limit")
            return
        except ValueError:
            self._json_error(HTTPStatus.BAD_REQUEST, "invalid request body")
            return
        payload = self.rfile.read(length)
        if len(payload) != length:
            self._json_error(HTTPStatus.BAD_REQUEST, "incomplete request body")
            return
        try:
            upload, fields = parse_client_multipart(self.headers.get("Content-Type", ""), payload)
            upstream_body, boundary = encode_upstream_multipart(upload)
        except ValueError:
            self._json_error(HTTPStatus.BAD_REQUEST, "invalid multipart request")
            return
        headers = cf_headers(self.server.credentials)
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        headers["Accept"] = "application/json"
        # The upstream OpenAPI defines these options as query parameters, not form fields.
        options = {"output": "json", "task": "transcribe"}
        if "language" in fields:
            options["language"] = fields["language"]
        if "prompt" in fields:
            options["initial_prompt"] = fields["prompt"]
        separator = "&" if "?" in self.server.asr_url else "?"
        url = self.server.asr_url + separator + urlencode(options)
        request = Request(url, data=upstream_body, headers=headers, method="POST")
        try:
            with urlopen(request, timeout=self.server.upstream_timeout, context=self.server.ssl_context) as response:
                response_body = response.read(MAX_BODY_BYTES + 1)
                if len(response_body) > MAX_BODY_BYTES:
                    raise OSError("upstream response too large")
                # /asr labels even output=json as text/plain; expose the OpenAI JSON type.
                content_type = "application/json"
                status = response.status
        except HTTPError as exc:
            # Do not relay upstream error bodies, which might disclose internals.
            if 400 <= exc.code < 500:
                self._json_error(HTTPStatus.BAD_REQUEST, "upstream rejected the transcription request")
            else:
                self._proxy_error()
            return
        except (URLError, OSError, ValueError):
            self._proxy_error()
            return
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(response_body)))
        self.end_headers()
        self.wfile.write(response_body)

    def do_PUT(self) -> None:
        self._json_error(HTTPStatus.METHOD_NOT_ALLOWED, "method not allowed")

    do_DELETE = do_PUT
    do_PATCH = do_PUT


class BridgeServer(ThreadingHTTPServer):
    """HTTP server constrained to the IPv4 localhost loopback address."""

    daemon_threads = True
    allow_reuse_address = False

    def server_bind(self) -> None:
        # Windows SO_REUSEADDR permits a competing listener to steal this port.
        if sys.platform == 'win32':
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request: Any, client_address: tuple[str, int]) -> None:
        # Client disconnects and malformed input must not write request details to stderr.
        return

    def __init__(self, port: int, credentials: tuple[str, str], *, asr_url: str = UPSTREAM_ASR_URL,
                 openapi_url: str = UPSTREAM_OPENAPI_URL, upstream_timeout: float = 30.0,
                 client_timeout: float = CLIENT_SOCKET_TIMEOUT,
                 max_concurrent_clients: int = MAX_CONCURRENT_CLIENTS) -> None:
        if client_timeout <= 0:
            raise ValueError("client_timeout must be positive")
        if max_concurrent_clients < 1:
            raise ValueError("max_concurrent_clients must be at least 1")
        super().__init__((LOCAL_HOST, port), BridgeHandler)
        self.credentials = credentials
        self.asr_url = asr_url
        self.openapi_url = openapi_url
        self.upstream_timeout = upstream_timeout
        self.client_timeout = client_timeout
        self.max_concurrent_clients = max_concurrent_clients
        self._client_slots = threading.BoundedSemaphore(max_concurrent_clients)
        self.ssl_context = ssl.create_default_context()

    def get_request(self) -> tuple[Any, tuple[str, int]]:
        request, client_address = super().get_request()
        request.settimeout(self.client_timeout)
        return request, client_address

    def process_request(self, request: Any, client_address: tuple[str, int]) -> None:
        """Run at most the configured number of client handlers at once."""
        if not self._client_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            thread = threading.Thread(
                target=self._process_request_with_slot,
                args=(request, client_address),
                daemon=True,
            )
            thread.start()
        except BaseException:
            self._client_slots.release()
            self.shutdown_request(request)
            raise

    def _process_request_with_slot(self, request: Any, client_address: tuple[str, int]) -> None:
        try:
            self.process_request_thread(request, client_address)
        finally:
            self._client_slots.release()


def main(argv: list[str] | None = None) -> int:
    from .bridge_credentials import CredentialStore
    from .bridge_manager import BridgeOptions
    parser = argparse.ArgumentParser(description="Local-only Whisper API compatibility bridge")
    parser.add_argument('--port', type=int, default=DEFAULT_PORT)
    parser.add_argument('--upstream', default='https://whisper.example.com')
    parser.add_argument('--timeout', type=float, default=30)
    parser.add_argument('--managed', action='store_true')
    args = parser.parse_args(argv)
    try:
        options = BridgeOptions.from_config(dict(port=args.port, upstream_url=args.upstream, timeout=args.timeout))
        credentials = CredentialStore().load()
        server = BridgeServer(options.port, credentials,
                              asr_url=options.upstream_url + '/asr',
                              openapi_url=options.upstream_url + '/openapi.json',
                              upstream_timeout=options.timeout)
    except Exception:
        # No raw provider exception, URL, credentials or response body in diagnostics.
        return 2
    if args.managed:
        def watch_parent():
            try:
                stream = getattr(sys.stdin, 'buffer', sys.stdin)
                if stream is not None:
                    stream.read()
            finally:
                server.shutdown()
        threading.Thread(target=watch_parent, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
