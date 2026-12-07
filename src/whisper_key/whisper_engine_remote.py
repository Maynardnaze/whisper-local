# whisper_engine_remote.py
# Sends the pipeline's mono 16 kHz audio to a trusted OpenAI-compatible bridge.
# Keeps model selection and error reporting in the app without loading local STT.
import io
import json
import logging
import math
import uuid
import wave
from urllib.request import Request, urlopen

import numpy as np


class WhisperEngineRemote:
    def __init__(self, model_key='tiny', base_url='http://127.0.0.1:8178',
                 timeout=120, language=None, initial_prompt='', vad_manager=None,
                 log_transcriptions=False, task='transcribe', languages=None,
                 hotwords=None):
        self.model_key = model_key
        self.base_url = base_url.rstrip('/')
        self.timeout = float(timeout)
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError('Remote timeout must be a finite positive number of seconds')
        self.language = None if language == 'auto' else language
        self.initial_prompt = initial_prompt or None
        self.vad_manager = vad_manager
        self.log_transcriptions = log_transcriptions
        self.task = task
        self.hotwords = ', '.join(hotwords) if hotwords else None
        from .dictation_languages import normalize_languages
        self.allowed_languages = normalize_languages(languages)
        self.last_error = None
        self.last_language_outsider = None
        self.logger = logging.getLogger(__name__)

    def is_loading(self):
        return False

    def change_model(self, new_model_key, progress_callback=None):
        self.model_key = new_model_key
        if progress_callback:
            progress_callback('Remote model ready!')

    def transcribe_audio(self, audio_data):
        self.last_error = None
        self.last_language_outsider = None
        if audio_data is None or len(audio_data) == 0:
            return None
        try:
            if self.task != 'transcribe':
                raise ValueError('Remote bridge supports transcribe only; translation is unavailable')
            if self.vad_manager and self.vad_manager.is_available():
                if not self.vad_manager.check_audio_for_speech(audio_data):
                    return None
            buffer = io.BytesIO()
            pcm = (np.clip(np.asarray(audio_data).flatten(), -1, 1) * 32767).astype('<i2')
            with wave.open(buffer, 'wb') as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(16000)
                wav.writeframes(pcm.tobytes())
            boundary = uuid.uuid4().hex
            fields = {'model': self.model_key}
            language = self.language
            if language in (None, 'auto') and len(self.allowed_languages) == 1:
                language = self.allowed_languages[0]
            if language and language != 'auto':
                fields['language'] = language
            # OpenAI has no hotwords field; provide vocabulary as prompt context.
            prompt = ' '.join(part for part in (self.initial_prompt, self.hotwords) if part)
            if prompt:
                fields['prompt'] = prompt
            body = bytearray()
            for name, value in fields.items():
                body.extend(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode('utf-8'))
            body.extend(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.wav"\r\nContent-Type: audio/wav\r\n\r\n'.encode())
            body.extend(buffer.getvalue())
            body.extend(f'\r\n--{boundary}--\r\n'.encode())
            api_base = self.base_url if self.base_url.endswith('/v1') else self.base_url + '/v1'
            request = Request(api_base + '/audio/transcriptions', data=bytes(body),
                              headers={'Content-Type': f'multipart/form-data; boundary={boundary}'})
            with urlopen(request, timeout=self.timeout) as response:
                result = json.load(response)
            text = result['text'].strip()
            if self.log_transcriptions:
                self.logger.info('Transcribed text: %r', text)
            return text or None
        except Exception as exc:
            from urllib.error import HTTPError
            if self.task != 'transcribe':
                self.last_error = 'Remote bridge supports transcribe only; translation is unavailable'
            elif isinstance(exc, TimeoutError):
                self.last_error = 'Remote connection timed out'
            elif isinstance(exc, HTTPError):
                self.last_error = f'Remote service returned HTTP {exc.code}'
            else:
                self.last_error = 'Remote service unavailable or invalid response'
            self.logger.error('Remote transcription failed: %s', self.last_error)
            return None
