"""
Makkal Kural AI — Device API for the ESP32 voice unit.

Streamlit cannot receive raw HTTP uploads, so the ESP32 talks to this small
separate web service instead. It uses only the Python standard library plus the
project's own modules (database.py, voice_ai.py, classifier.py).

Start (Render sets PORT automatically):
    python api.py

Endpoints
    GET  /health                    -> {"ok":true}
    POST /upload_audio              -> records a complaint from a voice clip
                                       header  X-Device-Key: <DEVICE_API_KEY>
                                       body    WAV, 16-bit mono (what device.ino sends)
                                       optional headers: X-Location, X-Latitude, X-Longitude
    GET  /confirmation.wav?lang=en|ta
                                    -> short spoken confirmation (WAV, 16 kHz mono)
    GET  /tracking_id.wav?lang=en|ta&id=MKAI-123456
                                    -> the tracking ID spoken digit by digit (needs X-Device-Key)

Environment variables (names only; set the values on the server)
    SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY   database (same as the Streamlit app)
    DEVICE_API_KEY                            secret the ESP32 sends in X-Device-Key
    WHISPER_MODEL                             optional: tiny | base (default base)
    MIN_RMS                                   optional: silence threshold (default 100)
    TTS_TEMPO_EN / TTS_TEMPO_TA               optional: spoken-confirmation speed (default 1.12 / 1.15)
    TTS_TEMPO_ID                              optional: tracking-ID speed (default 1.0 = clearest)
    TTS_PEAK                                  optional: playback peak level 0.3-0.95 (default 0.85)
"""

from __future__ import annotations

import array
import hmac
import io
import json
import logging
import math
import os
import re
import secrets
import subprocess
import sys
import threading
import uuid
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import database
from classifier import classify_complaint

log = logging.getLogger("mka.api")

MAX_BODY_BYTES = 2_000_000      # about 60 s of 16 kHz mono; the device sends ~160 KB
MAX_SECONDS = 15
SPEECH_SAMPLE_RATES = range(8000, 48001)

_stt_lock = threading.Lock()
_confirm_cache: dict[str, bytes] = {}
_confirm_lock = threading.Lock()


# --------------------------------------------------------------------------
# Audio helpers
# --------------------------------------------------------------------------


def _wav_from_pcm(pcm: bytes, rate: int = 16000) -> bytes:
    """Canonical 44-byte-header WAV (mono, 16-bit) around raw PCM."""
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return out.getvalue()


def _rms(pcm: bytes) -> float:
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))


def inspect_wav(body: bytes) -> tuple[bytes, int, float]:
    """Validate the upload. Returns (wav_bytes, sample_rate, seconds). Raises ValueError."""
    try:
        with wave.open(io.BytesIO(body), "rb") as w:
            channels, width, rate = w.getnchannels(), w.getsampwidth(), w.getframerate()
            pcm = w.readframes(w.getnframes())
    except (wave.Error, EOFError) as exc:
        raise ValueError("body is not a valid WAV file") from exc
    if channels != 1 or width != 2:
        raise ValueError("audio must be 16-bit mono")
    if rate not in SPEECH_SAMPLE_RATES:
        raise ValueError("unsupported sample rate")
    seconds = len(pcm) / 2 / rate
    if seconds < 0.5:
        raise ValueError("recording too short")
    if seconds > MAX_SECONDS:
        raise ValueError("recording too long")
    # Re-wrap so Whisper always receives a clean header, even if the upload was cut short.
    return _wav_from_pcm(pcm, rate), rate, seconds


def _tone_wav(freq: int = 880, seconds: float = 0.4, rate: int = 16000) -> bytes:
    frames = array.array("h", (int(8000 * math.sin(2 * math.pi * freq * i / rate)) for i in range(int(rate * seconds))))
    if sys.byteorder == "big":
        frames.byteswap()
    return _wav_from_pcm(frames.tobytes(), rate)


def _env_float(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.getenv(name, default))
    except ValueError:
        value = default
    return min(high, max(low, value))


def _tempo(lang: str) -> float:
    if lang == "ta":
        return _env_float("TTS_TEMPO_TA", 1.15, 0.8, 1.5)
    return _env_float("TTS_TEMPO_EN", 1.12, 0.8, 1.5)


def _mp3_to_pcm(mp3: bytes, tempo: float, rate: int = 16000) -> bytes:
    """Decode TTS audio to raw 16-bit mono PCM.

    highpass : a small speaker cannot reproduce bass; sending it only adds rattle and distortion
    atempo   : speeds the voice up WITHOUT raising its pitch (gTTS speaks slowly, Tamil most of all)
    """
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", "pipe:0", "-af", f"highpass=f=250,atempo={tempo:.3f}",
         "-f", "s16le", "-ar", str(rate), "-ac", "1", "pipe:1"],
        input=mp3, capture_output=True, timeout=30, check=True,
    )
    return proc.stdout


def polish_pcm(pcm: bytes, rate: int = 16000) -> bytes:
    """Make clips play cleanly on the speaker.

    * Peak-normalise to TTS_PEAK of full scale: every clip is equally loud, and none is so hot
      that the amplifier or speaker distorts.
    * 10 ms fade-in / fade-out: removes the click that makes a "kir-kir" sound at start and end.
    * Short silence before and after: the amplifier is awake before the voice starts.
    """
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    if not samples:
        return b""
    peak = max(max(samples), -min(samples), 1)
    target = _env_float("TTS_PEAK", 0.85, 0.3, 0.95) * 32767
    gain = min(target / peak, 8.0)                      # never boost near-silence into noise
    out = array.array("h", (max(-32768, min(32767, int(v * gain))) for v in samples))
    fade = min(int(rate * 0.010), len(out) // 2)
    for i in range(fade):
        k = i / fade
        out[i] = int(out[i] * k)
        out[len(out) - 1 - i] = int(out[len(out) - 1 - i] * k)
    head = array.array("h", [0] * int(rate * 0.12))
    tail = array.array("h", [0] * int(rate * 0.15))
    result = head + out + tail
    if sys.byteorder == "big":
        result.byteswap()
    return result.tobytes()


def confirmation_wav(lang: str) -> bytes:
    """Spoken confirmation (the wording from voice_ai.py) as 16 kHz mono WAV, cached.
    Falls back to a beep if speech cannot be generated."""
    lang = "ta" if str(lang).lower().startswith("ta") else "en"
    with _confirm_lock:
        if lang in _confirm_cache:
            return _confirm_cache[lang]
    try:
        import voice_ai

        pcm = polish_pcm(_mp3_to_pcm(voice_ai.confirmation_audio(lang), _tempo(lang)))
        data = _wav_from_pcm(pcm, 16000)
        if len(data) < 4000:
            raise RuntimeError("converted audio is empty")
    except Exception as exc:  # no internet for gTTS, missing ffmpeg, ...
        log.warning("Spoken confirmation unavailable (%s); using a beep", exc)
        return _tone_wav()
    with _confirm_lock:
        _confirm_cache[lang] = data
    return data


_TAMIL_DIGITS = ["பூஜ்ஜியம்", "ஒன்று", "இரண்டு", "மூன்று", "நான்கு", "ஐந்து", "ஆறு", "ஏழு", "எட்டு", "ஒன்பது"]
_ID_RE = re.compile(r"^MKAI-(\d{6,9})$")
_id_cache: dict[tuple[str, str], bytes] = {}


def spoken_tracking_text(lang: str, tracking_id: str) -> str:
    """Tracking ID as words: letters spelled out, digits one by one in groups of three,
    so the commas and full stops give natural pauses."""
    digits = _ID_RE.match(tracking_id).group(1)
    groups = [digits[i:i + 3] for i in range(0, len(digits), 3)]
    if lang == "ta":
        spoken = ". ".join(", ".join(_TAMIL_DIGITS[int(d)] for d in g) for g in groups)
        return f"உங்கள் புகார் எண் எம் கே ஏ ஐ. {spoken}."
    spoken = ". ".join(", ".join(g) for g in groups)
    return f"Your tracking ID is M K A I. {spoken}."


def tracking_id_wav(lang: str, tracking_id: str) -> bytes:
    """The tracking ID spoken clearly (default speed 1.0: numbers must not be rushed)."""
    lang = "ta" if str(lang).lower().startswith("ta") else "en"
    if not _ID_RE.match(tracking_id or ""):
        raise ValueError("invalid tracking id")
    key = (lang, tracking_id)
    with _confirm_lock:
        if key in _id_cache:
            return _id_cache[key]
    try:
        from gtts import gTTS

        mp3 = io.BytesIO()
        gTTS(text=spoken_tracking_text(lang, tracking_id), lang=lang).write_to_fp(mp3)
        tempo = _env_float("TTS_TEMPO_ID", 1.0, 0.8, 1.3)
        data = _wav_from_pcm(polish_pcm(_mp3_to_pcm(mp3.getvalue(), tempo)), 16000)
        if len(data) < 4000:
            raise RuntimeError("converted audio is empty")
    except Exception as exc:
        log.warning("Spoken tracking ID unavailable (%s); using a beep", exc)
        return _tone_wav()
    with _confirm_lock:
        if len(_id_cache) > 100:
            _id_cache.clear()
        _id_cache[key] = data
    return data


# --------------------------------------------------------------------------
# Complaint creation
# --------------------------------------------------------------------------


def _clean_header(value: str | None, limit: int = 80) -> str:
    text = "".join(ch for ch in (value or "") if ch.isprintable()).strip()
    return text[:limit]


def _coordinate(value: str | None, low: float, high: float):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if low <= number <= high and not math.isnan(number) else None


def _new_tracking_id() -> str:
    for _ in range(5):
        tid = f"MKAI-{secrets.randbelow(900000) + 100000}"
        if not database.get_complaint_by_tracking_id(tid):
            return tid
    return f"MKAI-{uuid.uuid4().int % 10**9:09d}"


def transcribe(wav: bytes):
    import voice_ai

    with _stt_lock:
        return voice_ai.process_complaint_audio(wav)


def create_complaint_from_audio(body: bytes, headers) -> tuple[int, dict]:
    """Whole upload pipeline. Returns (http_status, json_body)."""
    expected = database.get_setting("DEVICE_API_KEY")
    if not expected:
        return 503, {"ok": False, "error": "device_key_not_configured"}
    supplied = headers.get("X-Device-Key", "")
    if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        return 401, {"ok": False, "error": "bad_device_key"}

    try:
        wav, _rate, seconds = inspect_wav(body)
    except ValueError as exc:
        return 400, {"ok": False, "error": "bad_audio", "detail": str(exc)}

    pcm_rms = _rms(wav[44:])
    if pcm_rms < float(os.getenv("MIN_RMS", "100")):
        return 422, {"ok": False, "error": "no_speech"}

    try:
        result = transcribe(wav)
    except Exception as exc:
        log.exception("Speech recognition failed")
        return 500, {"ok": False, "error": "speech_recognition_failed"}
    if not result:
        return 422, {"ok": False, "error": "no_speech"}

    original, english, language = result["original"], result["english"], result["language"]
    category = classify_complaint(f"{english} {original}")
    description = english if original == english else f"{english}\n[Original ({language}): {original}]"

    tracking_id = _new_tracking_id()
    saved = database.save_complaint(
        {
            "tracking_id": tracking_id,
            "category": category,
            "description": description,
            "location": _clean_header(headers.get("X-Location")) or "Voice device",
            "latitude": _coordinate(headers.get("X-Latitude"), -90, 90),
            "longitude": _coordinate(headers.get("X-Longitude"), -180, 180),
            "status": "Submitted",
            "source_id": f"esp32-{uuid.uuid4().hex[:12]}",
        }
    )
    if not saved:
        return 502, {"ok": False, "error": "database_save_failed"}
    log.info("Saved %s (%s, %.1fs, lang=%s)", tracking_id, category, seconds, language)
    return 200, {"ok": True, "tracking_id": tracking_id, "category": category, "language": language}


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    server_version = "MakkalKuralAPI/1.0"
    timeout = 120  # seconds a client may stall before the connection is dropped

    def log_message(self, fmt, *args):  # never log headers; keep the request line only
        log.info("%s - %s", self.address_string(), fmt % args)

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, obj: dict) -> None:
        self._send(status, json.dumps(obj, separators=(",", ":")).encode("utf-8"), "application/json")

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ("/", "/health"):
            self._json(200, {"ok": True})
        elif url.path == "/confirmation.wav":
            lang = parse_qs(url.query).get("lang", ["en"])[0]
            self._send(200, confirmation_wav(lang), "audio/wav")
        elif url.path == "/tracking_id.wav":
            expected = database.get_setting("DEVICE_API_KEY")
            if not expected:
                return self._json(503, {"ok": False, "error": "device_key_not_configured"})
            if not hmac.compare_digest(self.headers.get("X-Device-Key", "").encode("utf-8"), expected.encode("utf-8")):
                return self._json(401, {"ok": False, "error": "bad_device_key"})
            query = parse_qs(url.query)
            try:
                audio = tracking_id_wav(query.get("lang", ["en"])[0], query.get("id", [""])[0])
            except ValueError:
                return self._json(400, {"ok": False, "error": "bad_tracking_id"})
            self._send(200, audio, "audio/wav")
        else:
            self._json(404, {"ok": False, "error": "not_found"})

    def do_POST(self):
        if urlparse(self.path).path != "/upload_audio":
            return self._json(404, {"ok": False, "error": "not_found"})
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._json(411, {"ok": False, "error": "content_length_required"})
        if length <= 44:
            return self._json(400, {"ok": False, "error": "empty_body"})
        if length > MAX_BODY_BYTES:
            return self._json(413, {"ok": False, "error": "too_large"})

        # Check the key before reading a large body.
        expected = database.get_setting("DEVICE_API_KEY")
        if expected and not hmac.compare_digest(self.headers.get("X-Device-Key", "").encode("utf-8"), expected.encode("utf-8")):
            return self._json(401, {"ok": False, "error": "bad_device_key"})

        body = bytearray()
        try:
            while len(body) < length:
                chunk = self.rfile.read(min(65536, length - len(body)))
                if not chunk:
                    break
                body.extend(chunk)
        except OSError:
            return  # client went away
        if len(body) < length:
            return self._json(400, {"ok": False, "error": "incomplete_upload"})

        status, payload = create_complaint_from_audio(bytes(body), self.headers)
        self._json(status, payload)


def make_server(port: int, host: str = "0.0.0.0") -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    port = int(os.getenv("PORT", "8000"))
    if os.getenv("PRELOAD_WHISPER", "1") == "1":
        def _warm():
            try:
                import voice_ai

                voice_ai._get_model()
                log.info("Speech model loaded")
            except Exception as exc:
                log.warning("Speech model could not be preloaded: %s", exc)

        threading.Thread(target=_warm, daemon=True).start()
    if not database.get_setting("DEVICE_API_KEY"):
        log.warning("DEVICE_API_KEY is not set: /upload_audio will refuse every request")
    log.info("Device API listening on port %s", port)
    make_server(port).serve_forever()


if __name__ == "__main__":
    main()
