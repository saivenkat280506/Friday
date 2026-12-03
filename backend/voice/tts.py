"""Local Text-to-Speech (TTS) Module for FRIDAY.

Uses local pocket-tts with conditioned voice cloning on assets/voices/friday_voice_clean.wav.
Provides clean text synthesis, temporary file generation, safe macOS afplay playback,
and guaranteed cleanup of temporary audio files.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Iterator, Optional

import numpy as np
import soundfile as sf
import torch

from config.settings import settings

logger = logging.getLogger(__name__)


_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}
_SMALL_NUMBERS = ("zero", "one", "two", "three", "four", "five", "six", "seven",
                  "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen",
                  "fifteen", "sixteen", "seventeen", "eighteen", "nineteen")
_TENS = ("", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")
_ORDINALS = {1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth",
             6: "sixth", 7: "seventh", 8: "eighth", 9: "ninth", 10: "tenth",
             11: "eleventh", 12: "twelfth", 13: "thirteenth", 14: "fourteenth",
             15: "fifteenth", 16: "sixteenth", 17: "seventeenth", 18: "eighteenth",
             19: "nineteenth", 20: "twentieth", 21: "twenty-first", 22: "twenty-second",
             23: "twenty-third", 24: "twenty-fourth", 25: "twenty-fifth",
             26: "twenty-sixth", 27: "twenty-seventh", 28: "twenty-eighth",
             29: "twenty-ninth", 30: "thirtieth", 31: "thirty-first"}


def _number_words(number: int) -> str:
    if number < 20:
        return _SMALL_NUMBERS[number]
    if number < 100:
        return _TENS[number // 10] + (f"-{_SMALL_NUMBERS[number % 10]}" if number % 10 else "")
    if number < 1000:
        remainder = number % 100
        return _SMALL_NUMBERS[number // 100] + " hundred" + (f" {_number_words(remainder)}" if remainder else "")
    if number < 10000:
        remainder = number % 1000
        return _number_words(number // 1000) + " thousand" + (f" {_number_words(remainder)}" if remainder else "")
    return str(number)


def _year_words(year: int) -> str:
    if 2000 <= year <= 2099:
        tail = year % 100
        if tail == 0:
            return "two thousand"
        if tail < 10:
            return f"twenty oh {_SMALL_NUMBERS[tail]}"
        return f"twenty {_number_words(tail)}"
    if 1900 <= year <= 1999:
        tail = year % 100
        return "nineteen hundred" if tail == 0 else f"nineteen {_number_words(tail)}"
    return _number_words(year)


def prepare_pronunciation(text: str) -> str:
    """Expand common dates, clock times, and FRIDAY for clearer spoken output."""
    if not text:
        return ""

    # Convert numeric ISO dates and written month dates without changing chat text.
    def iso_date(match: re.Match[str]) -> str:
        try:
            parsed = date(int(match[1]), int(match[2]), int(match[3]))
        except ValueError:
            return match[0]
        day = _ORDINALS.get(parsed.day, _number_words(parsed.day) + "th")
        return f"{parsed.strftime('%B')} {day}, {_year_words(parsed.year)}"

    text = re.sub(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", iso_date, text)

    month_names = "|".join(sorted(_MONTHS, key=len, reverse=True))
    short_months = {name[:3]: name for name in _MONTHS}
    month_pattern = re.compile(
        rf"\b(?P<month>{month_names}|{'|'.join(short_months)})\s+"
        rf"(?P<day>\d{{1,2}})(?:st|nd|rd|th)?"
        rf"(?:,?\s+(?P<year>\d{{4}}))?\b", re.IGNORECASE)

    def written_date(match: re.Match[str]) -> str:
        month = match.group("month").lower()
        month = short_months.get(month, month)
        day_number = int(match.group("day"))
        if month not in _MONTHS or not 1 <= day_number <= 31:
            return match[0]
        day = _ORDINALS.get(day_number, _number_words(day_number) + "th")
        year = match.group("year")
        return f"{month.title()} {day}" + (f", {_year_words(int(year))}" if year else "")

    text = month_pattern.sub(written_date, text)

    def spoken_time(match: re.Match[str]) -> str:
        hour, minute = int(match[1]), int(match[2])
        second, meridiem, zone = match[3], (match[4] or "").lower().replace(".", ""), (match[5] or "").upper()
        if hour > 23:
            return match[0]
        if not meridiem and not zone and hour < 13:
            # Leave unmarked values such as durations or ratios alone.
            return match[0]
        if not meridiem and hour >= 13:
            meridiem = "pm"
        if not meridiem and zone in {"UTC", "GMT"}:
            meridiem = ""
        hour12 = hour % 12 or 12
        result = _number_words(hour12)
        if minute == 0:
            result += " o'clock"
        elif minute < 10:
            result += " oh " + _SMALL_NUMBERS[minute]
        else:
            result += " " + _number_words(minute)
        if second is not None:
            result += " and " + _number_words(int(second)) + " seconds"
        if meridiem:
            result += " " + ("A M" if meridiem == "am" else "P M")
        if zone == "IST":
            result += " Indian Standard Time"
        elif zone in {"UTC", "GMT"}:
            result += " " + " ".join(zone)
        return result

    text = re.sub(
        r"(?<!\d)(\d{1,2}):([0-5]\d)(?::([0-5]\d))?\s*"
        r"(A\.?M\.?|P\.?M\.?)?(?:\s+(IST|UTC|GMT))?(?!\d)",
        spoken_time, text, flags=re.IGNORECASE)

    # Keep a weekday in a written date as a weekday, then spell the assistant's name.
    text = re.sub(r"\bFriday(?=,?\s+(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d)",
                  "__FRIDAY_WEEKDAY__", text, flags=re.IGNORECASE)
    text = re.sub(r"\bF\.?\s*R\.?\s*I\.?\s*D\.?\s*A\.?\s*Y\.?\b", "F. R. I. D. A. Y", text, flags=re.IGNORECASE)
    text = re.sub(r"\bFriday\b", "F. R. I. D. A. Y", text, flags=re.IGNORECASE)
    return text.replace("__FRIDAY_WEEKDAY__", "Friday")


@dataclass
class TTSResult:
    """Result of text-to-speech synthesis and playback."""
    text: str
    latency_sec: float
    audio_duration_sec: float
    played: bool = False
    error: Optional[str] = None
    playback_duration_sec: Optional[float] = None
    playback_start_timestamp: Optional[float] = None


def sanitize_text_for_speech(raw_text: str) -> str:
    """Normalize text into clean conversational English for natural speech synthesis.

    Strips markdown artifacts, code blocks, excessive symbols, and chain-of-thought tags.
    """
    if not raw_text:
        return ""

    text = raw_text.strip()

    # Strip reasoning tags if present
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    text = re.sub(r"</?think>", "", text)

    # Strip markdown code blocks ```...```
    text = re.sub(r"```[\w]*\n?.*?```", "code block omitted.", text, flags=re.DOTALL)

    # Strip inline code `code`
    text = re.sub(r"`([^`]+)`", r"\1", text)

    # Strip markdown headers (e.g. ### Header)
    text = re.sub(r"^\s*#{1,6}\s*", "", text, flags=re.MULTILINE)

    # Strip markdown bold/italics (***text***, **text**, *text*, _text_)
    text = re.sub(r"\*{1,3}([^*]+)\*{1,3}", r"\1", text)
    text = re.sub(r"_{1,3}([^_]+)_{1,3}", r"\1", text)

    # Strip markdown links [link text](url) -> link text
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)

    # Strip bullet points and list markers at line start
    text = re.sub(r"^\s*[-*+]\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*\d+\.\s+", "", text, flags=re.MULTILINE)

    # Strip technical IDs in parentheses, e.g. (ID: rem_68558e82) or (id: 12345)
    text = re.sub(r"\s*\((?:ID:?\s*|id:?\s*)?[a-zA-Z0-9_\-]{6,}\)", "", text)

    # Strip UTC timezone offsets, e.g. (UTC+05:30)
    text = re.sub(r"\s*\(UTC[+-][\d:]+\)", "", text)

    # Strip empty parentheses ()
    text = re.sub(r"\(\s*\)", "", text)

    # Clean up JSON or curly brace blocks if any
    text = re.sub(r"\{[^{}]*\}", "", text)

    # Replace underscores in file names/identifiers with spaces for natural speech
    text = re.sub(r"(\w)_(\w)", r"\1 \2", text)

    # Strip stray asterisks
    text = text.replace("*", "")

    # Normalize multiple whitespaces and newlines into clean spaces
    text = re.sub(r"\s+", " ", text).strip()

    return text



class TextToSpeechEngine:
    """Local Text-to-Speech Engine backed by Pocket TTS."""

    def __init__(
        self,
        voice_prompt_path: Path | str | None = None,
        sample_rate: int | None = None,
    ) -> None:
        self.voice_prompt_path = Path(voice_prompt_path or settings.voice_clean_path).resolve()
        self.sample_rate = sample_rate or settings.tts_sample_rate
        self._model = None
        self._voice_state = None
        self._lock = threading.RLock()
        self._current_process: Optional[subprocess.Popen] = None
        self._process_lock = threading.Lock()


    @property
    def model(self):
        """Lazy load and return the TTSModel instance."""
        if self._model is None:
            with self._lock:
                if self._model is None:
                    self.load()
        return self._model

    def load(self) -> None:
        """Load the TTS model and initialize voice conditioning state."""
        t0 = time.perf_counter()
        logger.info("Loading Pocket TTS model...")
        try:
            from pocket_tts import TTSModel

            self._model = TTSModel.load_model()
            load_sec = time.perf_counter() - t0
            logger.info("Pocket TTS loaded in %.2fs (sample_rate=%d)", load_sec, self._model.sample_rate)

            # Compute voice conditioning state from clean voice sample
            if not self.voice_prompt_path.is_file():
                raise FileNotFoundError(f"Voice sample not found at: {self.voice_prompt_path}")

            t_cond = time.perf_counter()
            self._voice_state = self._model.get_state_for_audio_prompt(
                str(self.voice_prompt_path),
                truncate=True,
            )
            logger.info("Voice conditioning extracted in %.2fs", time.perf_counter() - t_cond)

        except Exception as exc:
            logger.error("Failed to initialize Pocket TTS engine: %s", exc)
            raise RuntimeError(f"TTS Engine initialization failed: {exc}") from exc

    def synthesize(self, text: str) -> tuple[np.ndarray, int, float]:
        """Synthesize text to audio samples.

        Args:
            text: Text to synthesize.

        Returns:
            tuple[np.ndarray, int, float]: (audio_samples, sample_rate, latency_sec)
        """
        clean_text = prepare_pronunciation(sanitize_text_for_speech(text))
        if not clean_text:
            return np.zeros(0, dtype=np.float32), self.sample_rate, 0.0

        t0 = time.perf_counter()
        with self._lock:
            # Ensure model and voice state are loaded
            _ = self.model
            if self._voice_state is None:
                self._voice_state = self._model.get_state_for_audio_prompt(
                    str(self.voice_prompt_path),
                    truncate=True,
                )

            # Generate audio tensor
            audio_tensor: torch.Tensor = self._model.generate_audio(
                self._voice_state,
                clean_text,
                copy_state=True,
            )

        latency_sec = time.perf_counter() - t0
        audio_np = audio_tensor.detach().cpu().numpy().astype(np.float32)
        sr = getattr(self._model, "sample_rate", self.sample_rate)
        return audio_np, sr, latency_sec

    def stream_pcm(self, text: str, stop: threading.Event) -> Iterator[bytes]:
        """Yield 16-bit mono audio as it is generated; set stop to cancel."""
        clean_text = prepare_pronunciation(sanitize_text_for_speech(text))
        if not clean_text:
            return
        with self._lock:
            model = self.model
            for chunk in model.generate_audio_stream(self._voice_state, clean_text,
                                                     copy_state=True, stop=stop):
                if stop.is_set():
                    continue  # drain so the generator's worker threads finish cleanly
                samples = np.clip(chunk.detach().cpu().numpy(), -1.0, 1.0)
                yield (samples * 32767).astype("<i2").tobytes()

    def speak(self, text: str) -> TTSResult:
        """Synthesize text, write to a safe temp file, play via afplay, and clean up.

        Args:
            text: Text to speak.

        Returns:
            TTSResult: Details on synthesis latency, audio duration, and playback status.
        """
        clean_text = sanitize_text_for_speech(text)
        if not clean_text:
            return TTSResult(
                text=text,
                latency_sec=0.0,
                audio_duration_sec=0.0,
                played=False,
            )

        try:
            audio_np, sr, latency_sec = self.synthesize(clean_text)
            if len(audio_np) == 0:
                return TTSResult(
                    text=clean_text,
                    latency_sec=latency_sec,
                    audio_duration_sec=0.0,
                    played=False,
                )

            audio_duration_sec = len(audio_np) / sr

            # Write to a secure temporary WAV file
            temp_fd, temp_path = tempfile.mkstemp(prefix="friday_speech_", suffix=".wav")
            os.close(temp_fd)

            try:
                sf.write(temp_path, audio_np, sr)

                # Play via macOS built-in afplay
                t_play_start = time.perf_counter()
                played = self._play_audio_file(temp_path)
                playback_duration_sec = time.perf_counter() - t_play_start if played else None

                return TTSResult(
                    text=clean_text,
                    latency_sec=latency_sec,
                    audio_duration_sec=audio_duration_sec,
                    played=played,
                    playback_duration_sec=playback_duration_sec,
                    playback_start_timestamp=t_play_start if played else None,
                )
            finally:
                # Guaranteed cleanup of temporary audio file
                if os.path.exists(temp_path):
                    try:
                        os.unlink(temp_path)
                    except OSError as err:
                        logger.warning("Failed to remove temporary audio file %s: %s", temp_path, err)

        except Exception as exc:
            logger.error("TTS synthesis or playback failed: %s", exc)
            return TTSResult(
                text=clean_text,
                latency_sec=0.0,
                audio_duration_sec=0.0,
                played=False,
                error=str(exc),
            )

    def _play_audio_file(self, wav_path: str) -> bool:
        """Play a WAV file via /usr/bin/afplay and wait for completion."""
        afplay_bin = "/usr/bin/afplay"
        if not os.path.isfile(afplay_bin):
            logger.error("macOS afplay utility not found at %s", afplay_bin)
            return False

        try:
            with self._process_lock:
                self._current_process = subprocess.Popen(
                    [afplay_bin, wav_path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )

            # Wait for playback to finish
            self._current_process.wait()
            return self._current_process.returncode == 0
        except Exception as exc:
            logger.error("afplay execution failed: %s", exc)
            return False
        finally:
            with self._process_lock:
                self._current_process = None

    def stop_playback(self) -> None:
        """Terminate active speech playback process if currently running."""
        with self._process_lock:
            if self._current_process and self._current_process.poll() is None:
                try:
                    self._current_process.terminate()
                    self._current_process.wait(timeout=0.5)
                except Exception as exc:
                    logger.debug("Failed to terminate active afplay process: %s", exc)
                finally:
                    self._current_process = None
