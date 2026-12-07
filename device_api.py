"""HTTP API for the Makkal Kural ESP32 voice device (Flask).

Flow:  ESP32 --(streamed 16 kHz mono 16-bit audio, POST /upload_audio)-->
          clean-up -> Whisper -> classifier -> Supabase
       ESP32 <--(spoken confirmation, raw 16 kHz mono PCM, same language as the user)--

Other routes
    GET /health                       wake-up / health check
    GET /prompt?name=...&lang=ta|en   spoken prompt as raw PCM (cached in memory)
    GET /result?request_id=...        NEW (v3.2): the saved complaint of one upload (ID in the
                                      X-Tracking-Id header + spoken confirmation). The ESP32 uses it
                                      when the normal reply was lost; 404 + X-Message while not saved yet.

Environment variables
---------------------
SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY   same values as the Streamlit service
DEVICE_TOKEN                              shared secret; ESP32 sends it as X-Device-Token
WHISPER_MODEL                             tiny / base (default) / small
MIN_RMS                                   optional, silence threshold (default 60, int16 scale)
LANG_MIN_MASS, NO_SPEECH_MAX,             optional speech-validation thresholds, see voice_ai.py
MIN_AVG_LOGPROB, MAX_COMPRESSION
"""

import io
import logging
import os
import secrets
import subprocess
import threading
import wave
from datetime import datetime, timezone

import numpy as np
from flask import Flask, Response, request

from classifier import classify_complaint
from voice_ai import _get_model, process_complaint_audio

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("device_api")

SAMPLE_RATE = 16000
MAX_SECONDS = 600                                    # 10 minutes of speech
MAX_BYTES = SAMPLE_RATE * 2 * MAX_SECONDS + 4096

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_BYTES

DEVICE_TOKEN = os.getenv("DEVICE_TOKEN", "").strip()
TABLE_NAME = os.getenv("SUPABASE_TABLE", "complaints")
MIN_RMS = float(os.getenv("MIN_RMS", "60"))          # int16 scale; below = "heard nothing"

_client = None


def get_client():
    global _client
    if _client is None:
        from supabase import create_client

        _client = create_client(
            os.environ["SUPABASE_URL"],
            os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ["SUPABASE_KEY"],
        )
    return _client


# ----------------------------------------------------------------------------
# Spoken prompts (Tamil first, English supported)
# ----------------------------------------------------------------------------
PROMPTS = {
    "welcome": {
        "ta": "வணக்கம்! மக்கள் குரல் ஏ ஐ சாதனத்திற்கு வரவேற்கிறோம். "
              "புகார் தெரிவிக்க பொத்தானை அழுத்தவும்.",
        "en": "Welcome to Makkal Kural A I. Press the button to register your complaint.",
    },
    "listening": {
        "ta": "தயவுசெய்து உங்கள் புகாரைச் சொல்லுங்கள். நாங்கள் கேட்டுக்கொண்டிருக்கிறோம்.",
        "en": "Please speak your complaint. I am listening.",
    },
    "nospeech": {
        "ta": "உங்கள் குரல் கேட்கவில்லை. தயவுசெய்து மீண்டும் முயற்சிக்கவும்.",
        "en": "I could not hear you. Please try again.",
    },
    "notclear": {
        "ta": "மன்னிக்கவும், உங்கள் புகார் சரியாக புரியவில்லை. தயவுசெய்து மீண்டும் முயற்சிக்கவும்.",
        "en": "Sorry, I could not understand the complaint. Please try again.",
    },
    "failed": {
        "ta": "மன்னிக்கவும், புகாரைப் பதிவு செய்ய முடியவில்லை. தயவுசெய்து மீண்டும் முயற்சிக்கவும்.",
        "en": "Sorry, the complaint could not be registered. Please try again.",
    },
}

_prompt_cache = {}
_prompt_lock = threading.Lock()


def tts_pcm(text, lang):
    """Spoken text -> raw 16 kHz mono signed 16-bit little-endian PCM.

    Slightly slowed (easier for elderly listeners), loudness-normalised and
    limited so it is clear but does not distort on the small speaker.

    v3.3: -16 LUFS with a -2 dB ceiling. (v3.2 used -20 LUFS and the voice became too
    quiet; the original -14 LUFS / -0.4 dB was very hot.) Final volume is set on the
    device with PLAY_GAIN_PCT, whose soft limiter protects the speaker.
    """
    from gtts import gTTS

    mp3 = io.BytesIO()
    gTTS(text=text, lang=lang).write_to_fp(mp3)
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", "pipe:0",
         "-af", "atempo=0.92,loudnorm=I=-16:TP=-2:LRA=7,alimiter=limit=0.8",
         "-f", "s16le", "-ar", "16000", "-ac", "1", "pipe:1"],
        input=mp3.getvalue(), capture_output=True, check=True, timeout=60,
    )
    return proc.stdout


def prompt_pcm(name, lang):
    lang = "en" if lang == "en" else "ta"
    key = (name, lang)
    with _prompt_lock:
        if key in _prompt_cache:
            return _prompt_cache[key]
    pcm = tts_pcm(PROMPTS[name][lang], lang)
    with _prompt_lock:
        _prompt_cache[key] = pcm
    return pcm


def confirmation_text(tracking_id, lang):
    digits = ", ".join(tracking_id.split("-")[-1])
    if lang == "en":
        return ("Your complaint has been registered successfully. "
                f"Your tracking number is M K A I, {digits}. "
                "Press the button again to register another complaint.")
    return ("உங்கள் புகார் வெற்றிகரமாக பதிவு செய்யப்பட்டது. "
            f"உங்கள் புகார் எண் எம் கே ஏ ஐ, {digits}. "
            "மீண்டும் புகார் தெரிவிக்க விரும்பினால் பொத்தானை அழுத்தவும்.")


def reply_lang(detected):
    """English only when Whisper is sure it was English; otherwise Tamil."""
    return "en" if str(detected).lower().startswith("en") else "ta"


# ----------------------------------------------------------------------------
# Error replies (short ASCII X-Message for the OLED + optional spoken audio)
# ----------------------------------------------------------------------------
def fail(status, message, prompt=None, lang="ta"):
    log.warning("reply %s: %s", status, message)
    pcm = b""
    if prompt:
        try:
            pcm = prompt_pcm(prompt, lang)
        except Exception as exc:  # noqa: BLE001 - the text error still reaches the OLED
            log.error("error prompt failed: %s", exc)
    headers = {"X-Message": message}
    if pcm:
        headers["X-Audio"] = "1"
    return Response(pcm, status=status, headers=headers, mimetype="audio/L16")


# ----------------------------------------------------------------------------
# Audio handling
# ----------------------------------------------------------------------------
def extract_pcm(body):
    """Return raw 16-bit mono 16 kHz PCM bytes from either raw PCM or a WAV body.

    The device streams its recording while it is still being spoken, so a WAV
    header may carry a placeholder length; the declared data size is ignored.
    """
    if body[:4] == b"RIFF" and body[8:12] == b"WAVE":
        pos = body.find(b"data", 12)
        if pos < 0 or body[12:16] != b"fmt ":
            raise ValueError("Invalid WAV data")
        channels = int.from_bytes(body[22:24], "little")
        rate = int.from_bytes(body[24:28], "little")
        bits = int.from_bytes(body[34:36], "little")
        if channels != 1 or bits != 16:
            raise ValueError("Need 16-bit mono audio")
        if rate != SAMPLE_RATE:
            raise ValueError("Need 16 kHz audio")
        return body[pos + 8:]
    return body


def clean_audio(pcm):
    """DC removal + ~70 Hz high-pass + level normalisation + soft limiter.

    Returns (wav_bytes, stats). Pure numpy so no extra dependency is needed.
    """
    pcm = pcm[: len(pcm) // 2 * 2]
    x = np.frombuffer(pcm, dtype="<i2").astype(np.float64) / 32768.0
    stats = {"seconds": len(x) / SAMPLE_RATE}
    if len(x) == 0:
        return b"", stats
    stats["raw_rms"] = float(np.sqrt(np.mean(x * x)) * 32768)
    stats["raw_peak"] = float(np.max(np.abs(x)) * 32768)
    stats["clipped_pct"] = float(np.mean(np.abs(x) > 0.985) * 100)

    x = x - x.mean()
    k = 200                                    # 12.5 ms running mean -> ~70 Hz high-pass
    xp = np.pad(x, (k // 2, k - k // 2 - 1), mode="edge")
    c = np.concatenate(([0.0], np.cumsum(xp)))
    x = x - (c[k:] - c[:-k]) / k

    p995 = float(np.percentile(np.abs(x), 99.5))
    gain = 1.0 if p995 < 1e-4 else min(max(0.5 / p995, 0.5), 30.0)
    stats["gain"] = gain
    y = np.tanh(x * gain / 0.9) * 0.9          # transparent for small values, no hard clipping
    out = (y * 32767).astype("<i2")

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(out.tobytes())
    return buf.getvalue(), stats


# ----------------------------------------------------------------------------
# Database
# ----------------------------------------------------------------------------
def find_existing(request_id):
    """Row already saved for this device request id (duplicate-retry guard)."""
    if not request_id:
        return None
    try:
        table = get_client().table(TABLE_NAME)
        try:
            res = (table.select("tracking_id,category,original_language,description,translation_status")
                   .eq("source_id", request_id).limit(1).execute())
        except Exception as exc:
            if "translation_status" not in str(exc).lower():
                raise
            log.warning("translation_status column missing; apply the supplied SQL migration")
            res = (table.select("tracking_id,category,original_language,description")
                   .eq("source_id", request_id).limit(1).execute())
        rows = getattr(res, "data", None) or []
        return rows[0] if rows else None
    except Exception as exc:  # noqa: BLE001
        log.error("duplicate check failed: %s", exc)
        return None


def save_complaint(category, english, original, language, location, request_id, translation_status):
    """Insert with a fresh tracking id (retry on the rare collision)."""
    for _ in range(3):
        tracking_id = f"MKAI-{secrets.randbelow(900000) + 100000}"
        row = {
            "tracking_id": tracking_id,
            "category": category,
            "description": english,
            "complaint_text": english,
            "description_original": original,
            "original_language": language,
            "translation_status": translation_status,
            "location": location or "Not provided",
            "status": "Submitted",
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        if request_id:
            row["source_id"] = request_id
        try:
            try:
                get_client().table(TABLE_NAME).insert(row).execute()
            except Exception as exc:  # noqa: BLE001 - database may lack the newer columns
                msg = str(exc).lower()
                missing_optional = [c for c in ("description_original", "original_language", "source_id", "translation_status") if c in msg]
                if missing_optional:
                    log.warning("retrying insert without optional columns: %s", exc)
                    for column in missing_optional:
                        row.pop(column, None)
                    get_client().table(TABLE_NAME).insert(row).execute()
                else:
                    raise
            return tracking_id
        except Exception as exc:  # noqa: BLE001
            log.error("insert failed: %s", exc)
            if "duplicate" not in str(exc).lower():
                break
    return None


def saved_translation_status(row):
    status = str(row.get("translation_status") or "").strip()
    if status:
        return status[:48]
    description = str(row.get("description") or "")
    return "pending_legacy" if description.startswith("[Translation pending]") else "unknown_legacy"


def success_reply(tracking_id, category, lang, translation_status="unknown"):
    try:
        pcm = tts_pcm(confirmation_text(tracking_id, lang), lang)
    except Exception as exc:  # noqa: BLE001 - complaint is saved, audio is a bonus
        log.error("tts failed: %s", exc)
        pcm = b""
    return Response(
        pcm,
        mimetype="audio/L16",
        headers={"X-Tracking-Id": tracking_id, "X-Category": category, "X-Lang": lang,
                 "X-Translation-Status": translation_status},
    )


# ----------------------------------------------------------------------------
# Routes
# ----------------------------------------------------------------------------
def authorised():
    return not DEVICE_TOKEN or request.headers.get("X-Device-Token") == DEVICE_TOKEN


@app.get("/health")
def health():
    return "ok"


@app.get("/prompt")
def prompt():
    if not authorised():
        return fail(401, "Bad device token")
    name = request.args.get("name", "")
    if name not in PROMPTS:
        return fail(404, "Unknown prompt")
    try:
        pcm = prompt_pcm(name, request.args.get("lang", "ta"))
    except Exception as exc:  # noqa: BLE001
        log.error("prompt failed: %s", exc)
        return fail(500, "Prompt error")
    return Response(pcm, mimetype="audio/L16")


@app.get("/result")
def result():
    """Saved complaint of one upload (same X-Request-Id the device sent), for lost replies."""
    if not authorised():
        return fail(401, "Bad device token")
    request_id = request.args.get("request_id", "").strip()[:64]
    existing = find_existing(request_id)
    if not existing:
        return fail(404, "Not ready")
    return success_reply(existing["tracking_id"], existing.get("category") or "Other",
                         reply_lang(existing.get("original_language") or "ta"), saved_translation_status(existing))


@app.post("/upload_audio")
def upload_audio():
    if not authorised():
        return fail(401, "Bad device token")

    request_id = request.headers.get("X-Request-Id", "").strip()[:64] or None

    # Drain the streamed request body before network/database work. Otherwise
    # a long upload can fill the TCP receive window while find_existing waits
    # on Supabase, blocking the ESP32's TLS writes (short clips may fit first).
    try:
        pcm = extract_pcm(request.get_data(cache=False))
    except ValueError as exc:
        return fail(400, str(exc), "failed")
    log.info("audio upload body received: request=%s pcm_bytes=%d", request_id or "(none)", len(pcm))

    # Retry of a complaint that was already saved: answer again, do not duplicate.
    existing = find_existing(request_id)
    if existing:
        log.info("duplicate request %s -> %s", request_id, existing["tracking_id"])
        return success_reply(existing["tracking_id"], existing.get("category") or "Other",
                             reply_lang(existing.get("original_language") or "ta"), saved_translation_status(existing))

    if len(pcm) < SAMPLE_RATE * 2 // 2:        # under half a second
        return fail(422, "Heard nothing", "nospeech")

    wav, stats = clean_audio(pcm)
    log.info("audio stats: %s", {k: round(v, 2) for k, v in stats.items()})
    if stats.get("raw_rms", 0) < MIN_RMS:
        return fail(422, "Heard nothing", "nospeech")

    try:
        result = process_complaint_audio(wav)
    except Exception as exc:  # noqa: BLE001
        log.exception("speech processing failed (%s): %s", type(exc).__name__, exc)
        # Give device-only debugging a useful category without exposing model
        # paths, request data, or raw exception details in the HTTP response.
        if isinstance(exc, ModuleNotFoundError):
            reason = f"missing module {exc.name or 'unknown'}"
        else:
            reason = type(exc).__name__
        return fail(500, f"Speech engine error ({reason})", "failed")
    if not result:
        # voice_ai.py logs the exact reason (language, no-speech, repetition, script).
        return fail(422, "Could not understand", "notclear")

    lang = reply_lang(result["language"])
    # Classify the English text; if the translation is still pending, or the
    # English finds nothing, try the Tamil original (classifier.py knows Tamil keywords).
    translated = result.get("translated", True)
    category = classify_complaint(result["english"]) if translated else "Other"
    if category == "Other" and result["original"] != result["english"]:
        category = classify_complaint(result["original"])
    location = request.headers.get("X-Location", "")
    tracking_id = save_complaint(category, result["english"], result["original"],
                                 result["language"], location, request_id,
                                 result.get("translation_status", "unknown"))
    if not tracking_id:
        return fail(500, "Database error", "failed", lang)
    translation_status = result.get("translation_status", "unknown")
    log.info("saved %s [%s] lang=%s translated=%s translation_status=%s %r", tracking_id, category,
             result["language"], translated, translation_status, result["english"])
    return success_reply(tracking_id, category, lang, translation_status)


def _warm_up():
    """Load Whisper and pre-build the common prompts so the first request is fast."""
    try:
        _get_model()
        for name in ("listening", "welcome"):
            for lang in ("ta", "en"):
                prompt_pcm(name, lang)
    except Exception as exc:  # noqa: BLE001
        log.error("warm-up failed: %s", exc)


if os.getenv("PRELOAD_MODELS", "1") == "1":
    threading.Thread(target=_warm_up, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8080")))
