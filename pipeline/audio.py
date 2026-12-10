"""The audio edition: a five-minute spoken brief, synthesised by MiMo-V2.5-TTS.

    python -m pipeline.audio --edition-json build/edition-2026-10-13-am.json \
        [--date 2026-10-13] [--edition am] [--script script.txt]

Two calls to the same MiMo endpoint, both outside the newspaper's editorial call:

1. ``mimo-v2.6-flash`` writes a plain-text radio script from the *vetted* edition
   JSON. The model never sees URLs (they are stripped from the copy first), and
   code enforces the word budget and the no-markup/no-URL contract. If that call
   fails, a deterministic narration built from the same copy is used instead.
2. ``mimo-v2.5-tts`` synthesises sentence-bounded chunks (the API context is 8k
   tokens and a five-minute script does not fit in one request). The WAV chunks
   are stitched into one file with the standard-library ``wave`` module, so the
   runner needs no ffmpeg and no extra Python packages.

Artefacts: ``build/audio-script-<date>-<edition>.txt`` (audit) and
``dist/global-brief-<date>-<edition>-audio.wav`` (the deliverable).
"""

from __future__ import annotations

import argparse
import base64
import copy
import datetime as dt
import io
import json
import os
import re
import sys
import time
import wave
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import content as content_helpers
from .config import (
    ConfigError,
    edition_label,
    load_config,
    normalize_date,
    normalize_edition,
    paths,
    resolve_audio_settings,
    resolve_model_settings,
)
from .editorial import EditorialError, _post_chat

__all__ = [
    "AudioError",
    "chunk_script",
    "main",
    "run",
    "stitch_wav",
]

WAV_MAGIC = b"RIFF"
WAVE_MAGIC = b"WAVE"


class AudioError(RuntimeError):
    """Script generation, synthesis or stitching failed."""


# ---------------------------------------------------------------------------
# Script: one extra, plain-text call to the flash model
# ---------------------------------------------------------------------------


def _script_system_prompt(settings: Mapping[str, Any]) -> str:
    """The radio director's brief. Budgets are stated here, enforced in code below."""
    return (
        "You are the news director of The Global Brief, an English-language daily "
        "newspaper. Turn the vetted edition copy supplied by the editor into a "
        "continuous radio bulletin.\n"
        "Write ONLY the words to be spoken, as plain text: no markdown, no headings, "
        "no quotes around the whole script, no bullet points, no stage directions, "
        "no URLs and no word-count line.\n"
        "Use only facts from the supplied copy. Do not invent facts, figures, names "
        "or sources, and never read out a source name, domain or URL.\n"
        "Structure: a one-sentence introduction naming the edition and date, the "
        "lead story, then geopolitics, technology, markets and finance, sport and "
        "culture in that order, linked by short spoken transitions, then a one-line "
        "close. Vary the phrasing so it sounds like a bulletin, not a list.\n"
        f"Aim for {settings['target_words']} words total — about five minutes at "
        f"{settings['words_per_minute']:g} words per minute. Do not shorten the "
        "bulletin below that; a holding sentence is worse than a complete story."
    )


def _copy_without_urls(content: Mapping[str, Any]) -> dict[str, Any]:
    """Deep copy of the edition copy with resolved source objects removed.

    DESIGN.md's invariant is that the model never sees URLs; the newspaper's
    editorial call enforces it via source_ids, and this call enforces it here.
    """
    sanitized = copy.deepcopy(dict(content))
    for _path, story in content_helpers.iter_stories(sanitized):
        story.pop("sources", None)
    return sanitized


def build_script_prompt(
    payload: Mapping[str, Any],
    config: Mapping[str, Any],
    run_date: dt.date,
    edition: str,
    settings: Mapping[str, Any],
) -> tuple[str, str]:
    """Return ``(system, user)`` messages for the narration-script call."""
    meta = {
        "edition": edition,
        "label": edition_label(config, edition),
        "date": run_date.strftime("%A, %d %B %Y"),
    }
    user = (
        "EDITION METADATA\n"
        + json.dumps(meta, ensure_ascii=False)
        + "\n\nVETTED EDITION COPY\n"
        + json.dumps(
            _copy_without_urls(content_helpers.edition_content(payload)),
            ensure_ascii=False,
            indent=1,
        )
    )
    return _script_system_prompt(settings), user


def _request_script(
    settings: Mapping[str, Any], system_prompt: str, user_prompt: str
) -> str:
    """One plain-text call, retrying transient failures like the editorial call."""
    if not settings.get("api_key"):
        raise AudioError(
            "BRIEF_LLM_API_KEY is not set; the narration script needs the flash model"
        )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    attempts = max(1, int(settings.get("retries", 3)))
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            # Reuse the single OpenAI SDK seam: it already handles MiMo's
            # no-json_object / thinking quirks and redacts the key from errors.
            return _post_chat(settings, messages)[0]
        except EditorialError as exc:
            last_error = exc
            message = str(exc)
            retryable = any(
                token in message
                for token in ("HTTP 429", "HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504", "failed:")
            )
            if not retryable or attempt == attempts:
                raise AudioError(f"narration script call failed: {message}") from exc
            delay = min(2**attempt, 20)
            print(
                f"warning: narration attempt {attempt}/{attempts} failed; retrying in {delay}s",
                file=sys.stderr,
            )
            time.sleep(delay)
    raise AudioError(f"narration script call failed: {last_error}")


def _clean_script(text: str) -> str:
    """Strip fences/markup/URLs from a model response; never speak a link."""
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    cleaned = re.sub(r"^\s*#+\s*", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", cleaned)  # markdown links
    cleaned = re.sub(r"https?://\S+|www\.\S+", "", cleaned)
    cleaned = re.sub(r"[*_`|>]+", "", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _trim_to_words(text: str, limit: int) -> str:
    """Cap a script at *limit* words, cutting back to the last full sentence."""
    words = text.split()
    if len(words) <= limit:
        return text
    trimmed = " ".join(words[:limit])
    last_end = max(trimmed.rfind("."), trimmed.rfind("!"), trimmed.rfind("?"))
    if last_end > len(trimmed) * 0.6:
        trimmed = trimmed[: last_end + 1]
    return trimmed.rstrip(" ,;:-")


def _section_of(path: str) -> str:
    """Spoken section name for a slot path from ``content.iter_stories``."""
    if path.startswith("tech"):
        return "technology"
    if path.startswith("money"):
        return "markets and finance"
    if path.startswith("sport"):
        return "sport"
    if path.startswith("culture"):
        return "culture"
    return ""  # lead and secondary belong to the front page


def fallback_script(
    payload: Mapping[str, Any],
    config: Mapping[str, Any],
    run_date: dt.date,
    edition: str,
    settings: Mapping[str, Any],
) -> str:
    """Deterministic narration from the same vetted copy (model-call fallback)."""
    content = content_helpers.edition_content(payload)
    parts = [
        f"This is The Global Brief, {edition_label(config, edition)}, "
        f"for {run_date.strftime('%A, %d %B %Y')}. Here are the stories shaping the day."
    ]
    current_section = ""
    for path, story in content_helpers.iter_stories(content):
        section = _section_of(path)
        if section and section != current_section:
            parts.append(f"Next, {section}.")
            current_section = section
        pieces = [str(story.get("headline") or "").strip()]
        pieces.extend(
            para.strip() for para in (story.get("paras") or []) if isinstance(para, str)
        )
        for piece in pieces:
            if piece and content_helpers.count_words(" ".join(parts)) < settings["target_words"]:
                parts.append(piece)
        if content_helpers.count_words(" ".join(parts)) >= settings["target_words"]:
            break
    parts.append("That concludes this edition of The Global Brief.")
    return _trim_to_words(" ".join(part for part in parts if part), settings["max_words"])


def _offline_script(script: str | Path) -> str:
    """Materialise a pre-recorded script (path or literal text) for offline runs."""
    candidate = Path(script)
    try:
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    except OSError:  # pragma: no cover - a literal can contain path-like characters
        pass
    return str(script)


# ---------------------------------------------------------------------------
# Text -> speech
# ---------------------------------------------------------------------------


def chunk_script(text: str, max_chars: int) -> list[str]:
    """Split on sentence boundaries; every chunk fits the TTS request budget."""
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        sentence = sentence.strip()
        if not sentence:
            continue
        if current and len(current) + len(sentence) + 1 <= max_chars:
            current = f"{current} {sentence}"
            continue
        if current:
            chunks.append(current)
            current = ""
        while len(sentence) > max_chars:  # a pathologically long single sentence
            cut = sentence.rfind(" ", 0, max_chars)
            if cut <= 0:
                cut = max_chars
            chunks.append(sentence[:cut].strip())
            sentence = sentence[cut:].lstrip()
        current = sentence
    if current:
        chunks.append(current)
    return [chunk for chunk in chunks if chunk]


def _tts_client(settings: Mapping[str, Any]) -> Any:
    try:
        from openai import OpenAI  # noqa: PLC0415
    except ModuleNotFoundError as exc:  # pragma: no cover
        raise AudioError("openai is not installed; run: pip install -r requirements.txt") from exc
    base_url = str(settings.get("base_url") or "").rstrip("/")
    if not base_url:
        raise AudioError("no TTS endpoint: set BRIEF_TTS_BASE_URL or config.audio.base_url")
    return OpenAI(
        api_key=settings["api_key"],
        base_url=base_url,
        timeout=float(settings.get("timeout_seconds", 180)),
        max_retries=0,  # retries belong to the loop below, so they cannot multiply
    )


def _synthesize_chunk(client: Any, settings: Mapping[str, Any], chunk: str, index: int) -> bytes:
    """One non-streaming chat completion whose ``message.audio.data`` is base64 WAV."""
    # The target text MUST be in the assistant message; the user message is the
    # optional style instruction (MiMo speech-synthesis v2.5 contract).
    messages = [
        {"role": "user", "content": settings["style"]},
        {"role": "assistant", "content": chunk},
    ]
    kwargs: dict[str, Any] = {
        "model": settings["model"],
        "messages": messages,
        "audio": {"format": settings["format"], "voice": settings["voice"]},
    }
    attempts = max(1, int(settings.get("retries", 3)))
    api_key = str(settings.get("api_key") or "")
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            completion = client.chat.completions.create(**kwargs)
            choices = list(completion.choices or [])
            if not choices:
                raise AudioError(f"TTS response for chunk {index} had no choices")
            audio = getattr(choices[0].message, "audio", None)
            data = audio.get("data") if isinstance(audio, Mapping) else getattr(audio, "data", None)
            if isinstance(data, str) and data.startswith("data:"):
                data = data.split(",", 1)[-1]
            if not data:
                raise AudioError(f"TTS response for chunk {index} contained no audio")
            blob = base64.b64decode(data, validate=False)
            if len(blob) < 44 or blob[:4] != WAV_MAGIC or blob[8:12] != WAVE_MAGIC:
                raise AudioError(f"TTS response for chunk {index} was not a WAV file")
            return blob
        except Exception as exc:  # SDK errors and malformed payloads both retry
            last_error = exc
            message = str(exc)
            if api_key and len(api_key) >= 6:
                message = message.replace(api_key, "***redacted***")
            if attempt == attempts:
                break
            delay = min(2**attempt, 20)
            print(
                f"warning: TTS chunk {index} attempt {attempt}/{attempts} failed "
                f"({message[:160]}); retrying in {delay}s",
                file=sys.stderr,
            )
            time.sleep(delay)
    raise AudioError(f"TTS chunk {index} failed after {attempts} attempt(s): {last_error}")


def stitch_wav(blobs: Sequence[bytes], destination: str | Path) -> float:
    """Concatenate PCM WAV chunks into one playable file; return seconds of audio."""
    params: tuple[int, int, int] | None = None
    frames: list[bytes] = []
    try:
        for blob in blobs:
            with wave.open(io.BytesIO(blob), "rb") as reader:
                current = (reader.getnchannels(), reader.getsampwidth(), reader.getframerate())
                if params is None:
                    params = current
                elif current != params:
                    raise AudioError(
                        f"TTS returned inconsistent WAV formats: {params} vs {current}"
                    )
                frames.append(reader.readframes(reader.getnframes()))
    except wave.Error as exc:
        raise AudioError(f"could not read a TTS WAV chunk: {exc}") from exc
    if params is None:
        raise AudioError("no audio chunks were synthesised")

    channels, sample_width, rate = params
    target = Path(destination)
    target.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(target), "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(sample_width)
        writer.setframerate(rate)
        for frame in frames:
            writer.writeframes(frame)
    total_frames = sum(len(frame) // (channels * sample_width) for frame in frames)
    return total_frames / rate


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run(
    edition_path: str | Path,
    run_date: dt.date | str | None = None,
    edition: str | None = None,
    *,
    config: Mapping[str, Any] | None = None,
    config_path: str | os.PathLike[str] | None = None,
    script: str | Path | None = None,
    tts_client: Any | None = None,
) -> dict[str, Any]:
    """Build the audio edition from ``build/edition-*.json`` and return a report."""
    edition_file = Path(edition_path)
    if not edition_file.is_file():
        raise AudioError(f"edition JSON not found: {edition_file}")
    payload = json.loads(edition_file.read_text(encoding="utf-8"))
    config = config or load_config(config_path)
    settings = resolve_audio_settings(config)
    if not settings["enabled"]:
        return {"status": "disabled", "reason": "audio.enabled is false"}

    date = normalize_date(run_date if run_date is not None else payload.get("run_date"))
    resolved_edition = normalize_edition(edition or payload.get("edition") or "AM")
    if not settings["api_key"]:
        raise AudioError(
            "no TTS key: set BRIEF_TTS_API_KEY / MIMO_API_KEY / BRIEF_LLM_API_KEY "
            "(or BRIEF_AUDIO_ENABLED=false)"
        )

    # The narration script: provided offline, otherwise one flash-model call with a
    # deterministic fallback so a transient model error cannot cost the audio edition.
    source = "provided"
    if script is not None:
        narration = _clean_script(_offline_script(script))
    else:
        model_settings = resolve_model_settings(config)
        system_prompt, user_prompt = build_script_prompt(
            payload, config, date, resolved_edition, settings
        )
        try:
            narration = _clean_script(_request_script(model_settings, system_prompt, user_prompt))
            if content_helpers.count_words(narration) < settings["min_words"]:
                raise AudioError(
                    f"narration script has {content_helpers.count_words(narration)} words, "
                    f"fewer than the {settings['min_words']}-word minimum"
                )
            source = model_settings["model"]
        except (AudioError, EditorialError, ConfigError) as exc:
            print(f"warning: using the deterministic narration ({exc})", file=sys.stderr)
            narration = fallback_script(payload, config, date, resolved_edition, settings)
            source = "fallback"
    narration = _trim_to_words(narration, settings["max_words"])
    word_count = content_helpers.count_words(narration)
    if word_count == 0:
        raise AudioError("the narration script is empty; refusing to call TTS")

    build_paths = paths(config)
    stem = {"date": date.isoformat(), "edition": resolved_edition.lower()}
    script_path = build_paths["build_dir"] / settings["script_filename_template"].format(**stem)
    audio_path = build_paths["dist_dir"] / settings["filename_template"].format(**stem)
    script_path.parent.mkdir(parents=True, exist_ok=True)
    script_path.write_text(narration + "\n", encoding="utf-8")

    chunks = chunk_script(narration, settings["chunk_chars"])
    client = tts_client if tts_client is not None else _tts_client(settings)
    blobs = []
    for index, chunk in enumerate(chunks, 1):
        blobs.append(_synthesize_chunk(client, settings, chunk, index))
        print(f"audio: synthesised chunk {index}/{len(chunks)}")

    seconds = stitch_wav(blobs, audio_path)
    minutes = seconds / 60.0
    report = {
        "status": "ok",
        "path": str(audio_path),
        "script_path": str(script_path),
        "script_source": source,
        "model": settings["model"],
        "voice": settings["voice"],
        "words": word_count,
        "chunks": len(chunks),
        "seconds": round(seconds, 1),
        "minutes": round(minutes, 1),
        "target_minutes": 5.0,
    }
    if abs(minutes - 5.0) > 1.5:
        report["warning"] = (
            f"audio is {minutes:.1f} minutes, away from the five-minute target"
        )
    print(
        f"wrote {audio_path} ({audio_path.stat().st_size:,} bytes, "
        f"{minutes:.1f} min, {word_count} words, {len(chunks)} chunks)"
    )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the five-minute audio edition")
    parser.add_argument("--edition-json", required=True, help="build/edition-<date>-<edition>.json")
    parser.add_argument("--date", default=None, help="run date, YYYY-MM-DD (default: from the JSON)")
    parser.add_argument("--edition", default=None, choices=["am", "pm", "AM", "PM"])
    parser.add_argument("--config", default=None)
    parser.add_argument(
        "--script",
        default=None,
        help="offline narration script (file or literal text); no flash-model call",
    )
    args = parser.parse_args(argv)
    try:
        report = run(
            args.edition_json,
            args.date,
            args.edition,
            config_path=args.config,
            script=args.script,
        )
    except (ConfigError, AudioError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI
    raise SystemExit(main())
