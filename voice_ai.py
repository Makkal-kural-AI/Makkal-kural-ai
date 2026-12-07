"""Tamil/English speech processing using faster-whisper.

process_complaint_audio(wav_bytes) pipeline
-------------------------------------------
1. Language: Whisper's own language probabilities, but only Tamil and English
   are allowed. Anything else (Thai, Arabic, ...) means noise or unsupported
   speech and the clip is rejected instead of being saved as text.
2. Transcribe in that language (never auto-detect over 99 languages).
3. Filter the result: drop segments Whisper itself flags as non-speech or
   low-confidence, repetition loops ("Bu da Bu da ..."), stock hallucinations
   and text written in the wrong script.
4. Tamil: translate the Tamil-script transcript through bounded external text
   translators first. Use Whisper audio translation only as a fallback. If no
   good translation is available, keep the Tamil text with a
   "[Translation pending]" prefix rather than accepting transliteration.

Returns None when the audio is not an acceptable complaint, otherwise
{"original", "english", "language", "translated"}.

Optional environment variables (defaults are starting values, tune from the
log lines this module prints):
    WHISPER_MODEL    tiny / base / small (default)
    LANG_MIN_MASS    0.25  minimum Tamil+English share of Whisper's language probabilities
    NO_SPEECH_MAX    0.6   segment dropped above this no-speech probability (with low logprob)
    MIN_AVG_LOGPROB  -1.5  segment dropped below this average log-probability
    MAX_COMPRESSION  2.4   segment dropped above this compression ratio (repetition)
    TRANSLATION_BUDGET_SECONDS 15  total time allowed for external translation
"""

import io
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections import Counter
from urllib.parse import quote
from urllib.request import Request, urlopen

log = logging.getLogger("voice_ai")

PENDING_PREFIX = "[Translation pending] "

LANG_MIN_MASS = float(os.getenv("LANG_MIN_MASS", "0.25"))
NO_SPEECH_MAX = float(os.getenv("NO_SPEECH_MAX", "0.6"))
MIN_AVG_LOGPROB = float(os.getenv("MIN_AVG_LOGPROB", "-1.5"))
MAX_COMPRESSION = float(os.getenv("MAX_COMPRESSION", "2.4"))
TRANSLATION_BUDGET_SECONDS = max(1.0, float(os.getenv("TRANSLATION_BUDGET_SECONDS", "15")))

_MODEL_LOCK = threading.Lock()          # one Whisper job at a time
_TAMIL_RE = re.compile(r"[\u0B80-\u0BFF]")
_ROMANIZED_TAMIL_HINTS = {
    "engal", "ungal", "veetil", "veetla", "veedu", "thiruvil", "theruvil",
    "tanir", "tannir", "thanneer", "thaneer", "thanni", "varah", "vara",
    "varavilai", "varavillai", "varavilla", "varala", "villain", "vellay",
    "illai", "illa", "neer", "kudineer", "nandri", "bandri", "vatil", "kingle",
}
_STRONG_ROMANIZED_TAMIL_HINTS = {
    "engal", "ungal", "veetil", "veetla", "vatil", "thanneer", "thaneer",
    "tannir", "thanni", "varavilai", "varavillai", "varavilla", "varala",
    "illai", "illa", "nandri", "bandri",
}

# Phrases Whisper is known to invent on silence / noise.
_STOCK_HALLUCINATIONS = {
    "thank you", "thanks", "thanks for watching", "thank you for watching",
    "please subscribe", "subscribe", "bye", "bye bye", "you", "okay", "ok",
    "நன்றி",
}


_LOAD_LOCK = threading.Lock()
_model = None


def _get_model():
    """Load Whisper once. The lock matters: the start-up warm-up thread and the
    first request could otherwise both load the model and double the memory use."""
    global _model
    with _LOAD_LOCK:
        if _model is None:
            from faster_whisper import WhisperModel
            started = time.monotonic()
            model_name = os.getenv("WHISPER_MODEL", "small")
            _model = WhisperModel(
                model_name,
                device="cpu",
                compute_type=os.getenv("WHISPER_COMPUTE_TYPE", "int8"),
                cpu_threads=int(os.getenv("WHISPER_CPU_THREADS", "0")),
                num_workers=1,
            )
            log.info("faster-whisper model %s (compute=%s) loaded in %.2fs", model_name,
                     os.getenv("WHISPER_COMPUTE_TYPE", "int8"), time.monotonic() - started)
        return _model


# ----------------------------------------------------------------------------
# Text checks (pure functions)
# ----------------------------------------------------------------------------
def _has_tamil(text):
    return bool(_TAMIL_RE.search(text or ""))


def _words(text):
    return [w for w in re.split(r"[\s.,!?;:\"'()\[\]\-\u2013\u2014]+", (text or "").lower()) if w]


def _is_repetitive(text):
    """True for loops such as 'Bu da Bu da Bu da ...'."""
    words = _words(text)
    n_words = len(words)
    if n_words < 4:
        return False
    if n_words >= 6 and len(set(words)) / n_words < 0.4:
        return True
    for n in (1, 2, 3):
        grams = Counter(tuple(words[i:i + n]) for i in range(n_words - n + 1))
        _, count = grams.most_common(1)[0]
        if count >= 4 and count * n / n_words >= 0.6:
            return True
    return False


def _is_stock_hallucination(text):
    return " ".join(_words(text)) in _STOCK_HALLUCINATIONS


def _looks_like_romanized_tamil(text):
    """Catch common Tamil words returned in Latin script instead of translated English."""
    words = _words(text)
    hints = sum(word in _ROMANIZED_TAMIL_HINTS for word in words)
    return bool(_STRONG_ROMANIZED_TAMIL_HINTS.intersection(words)) or hints >= 2


def _script_ok(text, lang):
    """Tamil must contain a fair share of Tamil script (English civic words like "street light" are allowed); English must be Latin."""
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 3:
        return False
    if lang == "ta":
        tamil = sum("\u0B80" <= c <= "\u0BFF" for c in letters)
        return tamil / len(letters) >= 0.3
    latin = sum(c.isascii() for c in letters)
    return latin / len(letters) >= 0.9


def _clean_transcript(result, lang):
    """Keep only trustworthy segments; return the text or None."""
    segments = result.get("segments") or []
    if not segments:
        pieces = [str(result.get("text") or "").strip()]
    else:
        pieces = []
        for seg in segments:
            text = str(seg.get("text") or "").strip()
            if not text:
                continue
            logprob = float(seg.get("avg_logprob", 0.0))
            no_speech = float(seg.get("no_speech_prob", 0.0))
            comp = float(seg.get("compression_ratio", 0.0))
            if comp > MAX_COMPRESSION or logprob < MIN_AVG_LOGPROB or (no_speech > NO_SPEECH_MAX and logprob < -1.0):
                log.info("dropped segment %r logprob=%.2f no_speech=%.2f compression=%.2f",
                         text[:60], logprob, no_speech, comp)
                continue
            pieces.append(text)
    text = " ".join(p for p in pieces if p).strip()
    if not text:
        return None
    if _is_repetitive(text):
        log.info("rejected: repetition loop %r", text[:80])
        return None
    if _is_stock_hallucination(text):
        log.info("rejected: stock hallucination %r", text)
        return None
    if not _script_ok(text, lang):
        log.info("rejected: wrong script for lang=%s %r", lang, text[:80])
        return None
    return text


# ----------------------------------------------------------------------------
# Whisper calls
# ----------------------------------------------------------------------------
def _choose_language(model, path):
    """Return the selected language and Tamil/English probability mass."""
    from faster_whisper import decode_audio

    started = time.monotonic()
    audio = decode_audio(path, sampling_rate=16000)
    with _MODEL_LOCK:
        _, _, all_probs = model.detect_language(audio)
    probabilities = dict(all_probs or [])
    p_ta = float(probabilities.get("ta", 0.0))
    p_en = float(probabilities.get("en", 0.0))
    top = sorted(probabilities.items(), key=lambda kv: kv[1], reverse=True)[:3]
    log.info("faster-whisper language detection took %.2fs; ta=%.2f en=%.2f top3=%s",
             time.monotonic() - started, p_ta, p_en,
             [(k, round(float(v), 2)) for k, v in top])
    return ("ta" if p_ta >= p_en else "en"), p_ta, p_en


def _transcribe(model, path, language, task):
    started = time.monotonic()
    options = {}
    if language == "ta" and task == "transcribe":
        # Compact village-service vocabulary helps preserve common civic terms and acronyms.
        options["initial_prompt"] = (
            "ஊராட்சி, பஞ்சாயத்து, எம்.எல்.ஏ. (MLA), எம்.பி. (MP), தொகுதி, வார்டு, "
            "மாவட்ட ஆட்சியர், குடிநீர், குழாய், ஆழ்துளைக் கிணறு, மின்சாரம், மின்தடை, "
            "தெருவிளக்கு, சாலை, பள்ளம், வடிகால், சாக்கடை, குப்பை, ரேஷன் கடை, "
            "ஓய்வூதியம், பள்ளி, அங்கன்வாடி, அரசு மருத்துவமனை, பேருந்து, விவசாயம், பட்டா."
        )
    elif language == "ta" and task == "translate":
        options["initial_prompt"] = (
            "Tamil village public-service complaint. Translate the meaning into natural English; "
            "preserve names and acronyms. Terms: MLA, MP, panchayat, constituency, ward, "
            "water supply, power cut, street light, road, drainage, ration shop, pension, "
            "school, hospital, bus, agriculture, land patta."
        )
    with _MODEL_LOCK:
        segments, info = model.transcribe(
            path,
            language=language,
            task=task,
            beam_size=5,
            temperature=0.0,
            condition_on_previous_text=False,
            no_speech_threshold=NO_SPEECH_MAX,
            log_prob_threshold=-1.0,
            compression_ratio_threshold=MAX_COMPRESSION,
            **options,
        )
        # faster-whisper returns a lazy generator; consume it while holding the model lock.
        segments = list(segments)
    normalized = {
        "text": " ".join(segment.text.strip() for segment in segments if segment.text.strip()),
        "segments": [
            {
                "text": segment.text,
                "avg_logprob": segment.avg_logprob,
                "no_speech_prob": segment.no_speech_prob,
                "compression_ratio": segment.compression_ratio,
            }
            for segment in segments
        ],
    }
    log.info("faster-whisper %s (%s) took %.2fs", task, language or info.language,
             time.monotonic() - started)
    return normalized, info


# ----------------------------------------------------------------------------
# Tamil text -> English (free, standard library only; same routes the
# Streamlit submit form already uses)
# ----------------------------------------------------------------------------
def _translate_via_google_endpoint(text, timeout=8):
    url = ("https://translate.googleapis.com/translate_a/single"
           "?client=gtx&sl=ta&tl=en&dt=t&q=" + quote(text))
    req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return "".join(part[0] for part in (data[0] or []) if part and part[0]).strip()


def _chunk_text(text, limit=450):
    chunks, current = [], ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if len(candidate.encode("utf-8")) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
        current = word.encode("utf-8")[:limit].decode("utf-8", "ignore")
    if current:
        chunks.append(current)
    return chunks


def _translate_via_mymemory(text, deadline):
    parts = []
    for chunk in _chunk_text(text)[:12]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("translation time budget exceeded")
        url = ("https://api.mymemory.translated.net/get?q=" + quote(chunk)
               + "&langpair=" + quote("ta|en"))
        req = Request(url, headers={"User-Agent": "MakkalKuralAI/1.0"})
        with urlopen(req, timeout=min(8.0, remaining)) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        out = str((data.get("responseData") or {}).get("translatedText") or "").strip()
        if str(data.get("responseStatus")) != "200" or not out or out.upper().startswith("MYMEMORY WARNING"):
            raise RuntimeError("MyMemory refused the request")
        parts.append(out)
    return " ".join(parts)


def _good_english(result, source):
    if not result or not result.strip() or _has_tamil(result) or _looks_like_romanized_tamil(result):
        return False
    return " ".join(result.split()).casefold() != " ".join(source.split()).casefold()


def _translate_text(tamil_text):
    """Return translated text, timeout flag, transliteration flag, and provider."""
    text = tamil_text[:4500]
    started = time.monotonic()
    deadline = started + TRANSLATION_BUDGET_SECONDS
    transliteration_seen = False
    for name, func in (("Google", _translate_via_google_endpoint), ("MyMemory", _translate_via_mymemory)):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            elapsed = time.monotonic() - started
            log.warning("translation budget exceeded after %.2fs", elapsed)
            return "", True, transliteration_seen, ""
        try:
            result = func(text, min(8.0, remaining)) if name == "Google" else func(text, deadline)
            if _good_english(result, text):
                elapsed = time.monotonic() - started
                log.info("translation succeeded via %s in %.2fs", name, elapsed)
                return result.strip(), False, transliteration_seen, f"external_{name.lower()}"
            transliteration_seen = transliteration_seen or _looks_like_romanized_tamil(result)
            log.warning("%s translation was empty, still Tamil, or likely transliterated", name)
        except Exception as exc:  # noqa: BLE001 - try the next service
            log.warning("%s translation failed: %s", name, type(exc).__name__)
    elapsed = time.monotonic() - started
    expired = elapsed >= TRANSLATION_BUDGET_SECONDS
    if expired:
        log.warning("translation budget exceeded after %.2fs", elapsed)
    else:
        log.info("external translation attempts completed in %.2fs", elapsed)
    return "", expired, transliteration_seen, ""


# ----------------------------------------------------------------------------
# Public API
# ----------------------------------------------------------------------------
def process_complaint_audio(audio_bytes):
    """Return original transcript, English translation and language (or None)."""

    if not audio_bytes:
        return None

    path = None

    try:
        with tempfile.NamedTemporaryFile(
            suffix=".wav", delete=False
        ) as tmp:
            tmp.write(audio_bytes)
            path = tmp.name

        model = _get_model()

        try:
            language, p_ta, p_en = _choose_language(model, path)
        except Exception:
            # Some faster-whisper/CTranslate2 builds can fail in the separate
            # detect_language call. Use the documented transcribe auto-detect
            # path as a fallback so that detector-specific failures do not
            # reject otherwise valid Tamil or English recordings.
            log.exception("separate language detection failed; falling back to transcribe auto-detection")
            language = None

        if language is None:
            transcription, info = _transcribe(model, path, None, "transcribe")
            language = info.language
            probability = float(info.language_probability or 0.0)
            if language not in ("ta", "en"):
                log.info("rejected: auto-detected unsupported language=%s probability=%.2f", language, probability)
                return None
            if probability < LANG_MIN_MASS:
                log.info("rejected: low auto-detected language confidence=%.2f < %.2f", probability, LANG_MIN_MASS)
                return None
        else:
            if p_ta + p_en < LANG_MIN_MASS:
                log.info("rejected: not Tamil/English (ta+en=%.2f < %.2f)", p_ta + p_en, LANG_MIN_MASS)
                return None
            transcription, _ = _transcribe(model, path, language, "transcribe")

        original = _clean_transcript(transcription, language)
        if not original:
            return None

        # Tamil spoken in Latin-script Tanglish can be detected as English and
        # then saved as a phonetic English hallucination. Strong Tamil-word
        # clues trigger a Tamil-script transcription retry and the normal
        # audio-to-English translation path instead.
        if language == "en" and _looks_like_romanized_tamil(original):
            log.info("English transcript looks like Tanglish; retrying Tamil transcription")
            tamil_transcription, _ = _transcribe(model, path, "ta", "transcribe")
            tamil_original = _clean_transcript(tamil_transcription, "ta")
            if tamil_original:
                original = tamil_original
            language = "ta"

        if language == "en":
            return {"original": original, "english": original, "language": "en", "translated": True,
                    "translation_status": "english_input"}

        # Tamil: translate the Tamil-script transcript first. Whisper's direct
        # audio translation can produce fluent but unrelated English; only use
        # it when the text translators cannot return a usable result.
        english = ""
        whisper_failure = "unusable"
        translation_timed_out = False
        transliteration_seen = False
        translation_status = ""
        tamil_script_source = _has_tamil(original)

        # Text translation preserves the ASR transcript as the translation source,
        # avoiding acceptance of a fluent-sounding audio-translation hallucination.
        if tamil_script_source:
            english, translation_timed_out, transliteration_seen, translation_status = _translate_text(original)
            if english:
                log.info("using %s translation of Tamil transcript", translation_status)

        # Never substitute an unverified, fluent-sounding Whisper translation
        # when we have a Tamil-script source. If both text translators fail,
        # retain the original as pending rather than store unrelated English.
        # Direct audio translation remains available for unrecovered Tanglish.
        if not english and not tamil_script_source:
            try:
                translated_audio, _ = _transcribe(model, path, "ta", "translate")
                whisper_english = _clean_transcript(translated_audio, "en") or ""
                if _good_english(whisper_english, original):
                    english = whisper_english
                    translation_status = "whisper"
                    log.info("using Whisper audio translation fallback")
                else:
                    whisper_failure = "transliteration" if _looks_like_romanized_tamil(whisper_english) else "unusable"
                    log.warning("Whisper audio translation fallback was empty, transliterated, or invalid")
            except Exception as exc:  # noqa: BLE001
                whisper_failure = "error"
                log.warning("Whisper translate failed: %s", type(exc).__name__)

        # For Tanglish/Latin source text, try translating the transcript after
        # direct audio translation. A Tamil-script source was already translated above.
        if not english and not tamil_script_source:
            english, translation_timed_out, transliteration_seen, translation_status = _translate_text(original)
            if transliteration_seen:
                log.warning("external translation returned likely Romanized Tamil")
        if not english and translation_timed_out:
            translation_status = "pending_external_timeout"
            log.warning("saving Tamil transcript as pending after translation budget expired")
        elif not english and (transliteration_seen or whisper_failure == "transliteration"):
            translation_status = "pending_transliteration"
        elif not english:
            translation_status = "pending_whisper_error" if whisper_failure == "error" else "pending_untranslated"
        if english:
            return {"original": original, "english": english, "language": "ta", "translated": True,
                    "translation_status": translation_status}

        log.warning("no English translation available; storing Tamil as pending")
        return {"original": original, "english": PENDING_PREFIX + original,
                "language": "ta", "translated": False, "translation_status": translation_status}

    finally:
        if path and os.path.exists(path):
            os.remove(path)


def transcribe_audio_bytes(audio_bytes):
    result = process_complaint_audio(audio_bytes)
    return result["original"] if result else None


def listening_prompt(language="en"):
    """Return the listening prompt in the requested language."""

    from gtts import gTTS

    tamil = str(language).lower().startswith("ta")

    message = (
        "இப்போது பேசுங்க"
        if tamil
        else "Speak now"
    )

    output = io.BytesIO()

    gTTS(
        text=message,
        lang="ta" if tamil else "en"
    ).write_to_fp(output)

    return output.getvalue()


def confirmation_audio(language="en"):
    """Return complaint registration confirmation."""

    from gtts import gTTS

    tamil = str(language).lower().startswith("ta")

    message = (
        "உங்கள் புகார் பதிவு செய்யப்பட்டது"
        if tamil
        else "Your complaint has been registered"
    )

    output = io.BytesIO()

    gTTS(
        text=message,
        lang="ta" if tamil else "en"
    ).write_to_fp(output)

    return output.getvalue()
