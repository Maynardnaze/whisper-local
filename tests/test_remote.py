"""Remote engine contract; real loopback HTTP, no GPU/model downloads."""
import importlib
import io
import json
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import threading
import unittest
import wave

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))


class RemoteTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.status = 200
        self.delay = 0
        self.response = b'{"text":" Hello remote. ","language":"en","segments":[]}'
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                message = BytesParser(policy=default).parsebytes(
                    ('Content-Type: ' + self.headers['Content-Type'] + '\r\n\r\n').encode() + body)
                fields = {part.get_param('name', header='content-disposition'): part.get_payload(decode=True)
                          for part in message.iter_parts()}
                owner.requests.append((self.path, fields, self.headers))
                import time
                time.sleep(owner.delay)
                try:
                    self.send_response(owner.status)
                    self.end_headers()
                    self.wfile.write(owner.response)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass  # Expected when a timeout test disconnects first.

            def log_message(self, format, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f'http://127.0.0.1:{self.server.server_port}'

    def engine(self, **kwargs):
        module = importlib.import_module('whisper_key.whisper_engine_remote')
        return module.WhisperEngineRemote(base_url=self.url, **kwargs)

    def test_posts_pcm_wav_with_current_model_language_prompt(self):
        engine = self.engine(model_key='large-v3', language='fr', initial_prompt='Café context')
        self.assertEqual(engine.transcribe_audio(np.array([-1., 0., 1.], dtype=np.float32)), 'Hello remote.')
        path, fields, headers = self.requests[0]
        self.assertEqual(path, '/v1/audio/transcriptions')
        self.assertEqual(fields['model'], b'large-v3')
        self.assertEqual(fields['language'], b'fr')
        self.assertEqual(fields['prompt'].decode(), 'Café context')
        self.assertIsNone(headers.get('Authorization'))
        with wave.open(io.BytesIO(fields['file'])) as wav:
            self.assertEqual((wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()), (1, 2, 16000, 3))
        self.assertIsNone(engine.last_error)

    def test_model_change_updates_request_and_completes_ui_callback(self):
        engine = self.engine()
        messages = []
        engine.change_model('medium', messages.append)
        self.assertFalse(engine.is_loading())
        self.assertIn('ready', messages[-1].lower())
        engine.language = 'de'
        engine.initial_prompt = 'Changed by app rule'
        engine.transcribe_audio(np.ones(16))
        fields = self.requests[-1][1]
        self.assertEqual(fields['model'], b'medium')
        self.assertEqual(fields['language'], b'de')
        self.assertEqual(fields['prompt'], b'Changed by app rule')

    def test_vad_silence_skips_upload(self):
        from unittest.mock import Mock
        vad = Mock()
        vad.is_available.return_value = True
        vad.check_audio_for_speech.return_value = False
        engine = self.engine(vad_manager=vad)
        self.assertIsNone(engine.transcribe_audio(np.ones(16)))
        self.assertIsNone(engine.last_error)
        self.assertEqual(self.requests, [])

    def test_main_selects_remote_before_local_import_or_gpu_onboarding(self):
        import ast
        import builtins
        from unittest.mock import patch
        source = (Path(__file__).resolve().parents[1] / 'src/whisper_key/main.py').read_text(encoding='utf-8')
        tree = ast.parse(source)
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name in ('setup_whisper_engine', 'run_gpu_onboarding')]
        namespace = {'__package__': 'whisper_key'}
        exec(compile(ast.Module(body=functions, type_ignores=[]), 'main.py', 'exec'), namespace)
        real_import = builtins.__import__

        def guarded(name, *args, **kwargs):
            if name in ('whisper_engine', 'whisper_engine_cpp', 'hardware_detection', 'onboarding'):
                raise AssertionError('Local backend touched: ' + name)
            return real_import(name, *args, **kwargs)

        cfg = {'backend': 'openai_remote', 'model': 'large-v3', 'base_url': self.url,
               'timeout': 7, 'language': 'auto', 'initial_prompt': 'Context'}
        with patch('builtins.__import__', side_effect=guarded):
            engine = namespace['setup_whisper_engine'](cfg, None, None)
            self.assertIs(namespace['run_gpu_onboarding'](None, cfg), cfg)
        self.assertEqual(engine.timeout, 7)
        self.assertEqual(engine.transcribe_audio(np.ones(16)), 'Hello remote.')

    def test_remote_settings_survive_config_override_filter(self):
        from ruamel.yaml import YAML
        from tests.test_smoke import fake_platform_modules, reimport_under
        reimport_under(self, fake_platform_modules())
        from whisper_key.config_manager import _compute_overrides
        defaults = YAML().load((Path(__file__).resolve().parents[1] / 'src/whisper_key/config.defaults.yaml').read_text(encoding='utf-8'))
        config = {'whisper': {'backend': 'openai_remote', 'base_url': self.url, 'timeout': 9, 'model': 'custom-gpu'}}
        overrides = _compute_overrides(config, defaults)
        self.assertEqual(overrides, config)

    def test_errors_report_failure_and_clear_on_next_request(self):
        engine = self.engine()
        for status, response in [(503, b'Unavailable'), (200, b'not-json'), (200, b'{}'),
                                 (200, b'{"text":null}'), (200, b'{"text":123}')]:
            with self.subTest(status=status, response=response):
                self.status, self.response = status, response
                self.assertIsNone(engine.transcribe_audio(np.ones(16)))
                self.assertTrue(engine.last_error)
        self.response = b'{"text":"recovered"}'
        self.assertEqual(engine.transcribe_audio(np.ones(16)), 'recovered')
        self.assertIsNone(engine.last_error)

    def test_auto_omits_language_and_empty_input_does_not_upload(self):
        engine = self.engine(language='auto')
        self.assertIsNone(engine.transcribe_audio(np.array([])))
        self.assertIsNone(engine.transcribe_audio(None))
        self.assertEqual(self.requests, [])
        engine.transcribe_audio(np.ones(16))
        self.assertNotIn('language', self.requests[-1][1])
        self.assertNotIn('prompt', self.requests[-1][1])

    def test_single_allowed_language_is_sent_unless_explicit_override(self):
        engine = self.engine(language='auto', languages=['fr'])
        engine.transcribe_audio(np.ones(16))
        self.assertEqual(self.requests[-1][1].get('language'), b'fr')
        engine.language = 'de'
        engine.transcribe_audio(np.ones(16))
        self.assertEqual(self.requests[-1][1]['language'], b'de')

    def test_hotwords_are_included_as_prompt_context(self):
        engine = self.engine(initial_prompt='Context.', hotwords=['Hermes', 'Nous'])
        engine.transcribe_audio(np.ones(16))
        self.assertEqual(self.requests[-1][1]['prompt'], b'Context. Hermes, Nous')

    def test_invalid_timeout_rejected_at_setup(self):
        for value in (0, -1, float('nan'), float('inf')):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.engine(timeout=value)

    def test_serve_builds_remote_without_local_model_imports(self):
        import builtins
        from types import SimpleNamespace
        from unittest.mock import patch
        from whisper_key.local_server import _build_engine
        cfg = {'backend': 'openai_remote', 'model': 'gpu-model', 'base_url': self.url}
        config_module = SimpleNamespace(ConfigManager=lambda **kwargs: SimpleNamespace(get_whisper_config=lambda: cfg))
        real_import = builtins.__import__

        def guarded(name, *args, **kwargs):
            if name in ('whisper_engine', 'model_registry', 'voice_activity_detection'):
                raise AssertionError('Local model stack touched: ' + name)
            return real_import(name, *args, **kwargs)

        with patch.dict(sys.modules, {'whisper_key.config_manager': config_module}), patch('builtins.__import__', side_effect=guarded):
            engine = _build_engine()
        self.assertEqual(engine.model_key, 'gpu-model')
        self.assertEqual(engine.transcribe_audio(np.ones(16)), 'Hello remote.')

    def test_timeout_returns_pipeline_error_without_retry(self):
        self.delay = 0.2
        engine = self.engine(timeout=0.03)
        self.assertIsNone(engine.transcribe_audio(np.ones(16)))
        self.assertIn('timed out', engine.last_error.lower())
        self.assertEqual(len(self.requests), 1)

    def test_v1_base_url_is_not_duplicated(self):
        engine = self.engine()
        engine.base_url = self.url + '/v1'
        engine.transcribe_audio(np.ones(16))
        self.assertEqual(self.requests[-1][0], '/v1/audio/transcriptions')

    def test_empty_remote_text_is_silence_not_error(self):
        self.response = b'{"text":"   "}'
        engine = self.engine()
        self.assertIsNone(engine.transcribe_audio(np.ones(16)))
        self.assertIsNone(engine.last_error)

    def test_translate_is_explicit_failure_without_http_or_fallback(self):
        engine = self.engine(task='translate')
        self.assertIsNone(engine.transcribe_audio(np.ones(16)))
        self.assertIn('transcribe', engine.last_error)
        self.assertEqual(self.requests, [])


if __name__ == '__main__':
    unittest.main()
