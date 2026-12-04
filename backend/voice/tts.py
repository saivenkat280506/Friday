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
    for size, name in ((10**12, "trillion"), (10**9, "billion"), (10**6, "million"), (1000, "thousand")):
        if number >= size:
            if number >= size * 1000:
                break
            remainder = number % size
            return f"{_number_words(number // size)} {name}" + (f" {_number_words(remainder)}" if remainder else "")
    return " ".join(_SMALL_NUMBERS[int(digit)] for digit in str(number))


def _ordinal_words(number: int) -> str:
    if number in _ORDINALS:
        return _ORDINALS[number]
    words = _number_words(number)
    head, last = re.match(r"(.*[ -])?([a-z]+)$", words).groups()
    small = {_number_words(n): _ORDINALS[n] for n in range(1, 20)}
    last = small.get(last) or (last[:-1] + "ieth" if last.endswith("y") else last + "th")
    return (head or "") + last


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
        if 0 < tail < 10:
            return f"nineteen oh {_SMALL_NUMBERS[tail]}"
        return "nineteen hundred" if tail == 0 else f"nineteen {_number_words(tail)}"
    return _number_words(year)


_CURRENCIES = {"$": ("dollar", "cent"), "₹": ("rupee", "paisa"), "€": ("euro", "cent"), "£": ("pound", "penny")}
_PLURALS = {"paisa": "paise", "penny": "pence"}
_UNITS = {
    "°C": "degrees Celsius", "°F": "degrees Fahrenheit", "°": "degrees", "%": "percent",
    "KB": "kilobytes", "MB": "megabytes", "GB": "gigabytes", "TB": "terabytes",
    "GHz": "gigahertz", "MHz": "megahertz", "km/h": "kilometres per hour", "mph": "miles per hour",
    "km": "kilometres", "cm": "centimetres", "mm": "millimetres", "kg": "kilograms", "ms": "milliseconds",
}
_INTEGER = r"(?:\d{1,3}(?:,\d{2,3})+|\d+)(?!\d)"


def _decimal_words(value: str) -> str:
    """Words for "1,250.75" or "007"; long or zero-led runs are read digit by digit."""
    whole, *fractions = value.split(".")
    digits = whole.replace(",", "")
    if len(digits) > 15 or (len(digits) > 1 and digits[0] == "0") or (len(digits) >= 10 and "," not in whole):
        words = " ".join(_SMALL_NUMBERS[int(d)] for d in digits)
    else:
        words = _number_words(int(digits))
    if len(fractions) == 1:
        words += " point " + " ".join(_SMALL_NUMBERS[int(d)] for d in fractions[0])
    else:  # version numbers and addresses
        words += "".join(" point " + _number_words(int(part)) for part in fractions)
    return words


def _expand_numbers(text: str) -> str:
    """Spell out amounts, measurements and plain numbers."""
    def money(match: re.Match[str]) -> str:
        unit, minor = _CURRENCIES[match[1]]
        amount, scale = match[2], match[3]
        if scale:
            return f"{_decimal_words(amount)} {scale} {unit}s"
        whole, _, cents = amount.partition(".")
        if len(cents) not in (0, 2):
            return f"{_decimal_words(amount)} {unit}s"
        def count(number: str, name: str) -> str:
            plural = _PLURALS.get(name, name + "s")
            return f"{_decimal_words(number)} {name if number == '1' else plural}"
        result = count(whole, unit)
        if cents and int(cents):
            result += " and " + count(str(int(cents)), minor)
        return result

    text = re.sub(rf"([$₹€£])\s?({_INTEGER}(?:\.\d+)?)(?:\s(thousand|lakh|crore|million|billion|trillion)\b)?",
                  money, text)

    # Clock times without AM or PM.
    text = re.sub(r"(?<![\d:])(\d{1,2}):([0-5]\d)(?![\d:])",
                  lambda m: _number_words(int(m[1])) + " " + (
                      "o'clock" if m[2] == "00" else
                      f"oh {_SMALL_NUMBERS[int(m[2])]}" if m[2][0] == "0" else _number_words(int(m[2]))), text)

    # A dash between two short numbers is a range; a leading one is a minus sign.
    text = re.sub(r"(?<![\d-])(\d{1,3})\s?[–-]\s?(?=\d{1,3}(?![\d-]))", r"\1 to ", text)
    text = re.sub(r"(?<![\w.])[-−](?=\d)", "minus ", text)

    text = re.sub(r"(?<![A-Za-z\d])(\d+)(?:st|nd|rd|th)\b", lambda m: _ordinal_words(int(m[1])), text)

    units = "|".join(re.escape(u) for u in sorted(_UNITS, key=len, reverse=True))

    def measure(match: re.Match[str]) -> str:
        name = _UNITS[match[2]]
        if match[1] == "1":
            name = re.sub(r"^(\w+?)s\b", r"\1", name)
        return f"{_decimal_words(match[1])} {name}"

    text = re.sub(rf"(?<![\d.,])({_INTEGER}(?:\.\d+)?)\s?({units})(?![A-Za-z])", measure, text)

    # A bare four-digit number in this range is almost always a year.
    text = re.sub(r"(?<![\w.,])(19\d\d|20\d\d)(?![\w]|[.,]\d)", lambda m: _year_words(int(m[1])), text)

    def plain(match: re.Match[str]) -> str:
        words = _decimal_words(match[0])
        following = match.string[match.end():match.end() + 1]
        return words + (" " if following.isalpha() else "")

    # Digits glued to the end of a name ("MP3") are left for the voice to read.
    return re.sub(rf"(?<![A-Za-z\d]){_INTEGER}(?:\.\d+)*", plain, text)


def prepare_pronunciation(text: str) -> str:
    """Expand dates, times, numbers and the name FRIDAY for clearer spoken output."""
    if not text:
        return ""

    # Convert numeric ISO dates and written month dates without changing chat text.
    def iso_date(match: re.Match[str]) -> str:
        try:
            parsed = date(int(match[1]), int(match[2]), int(match[3]))
        except ValueError:
            return match[0]
        day = _ordinal_words(parsed.day)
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
        day = _ordinal_words(day_number)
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

    text = _expand_numbers(text)

    # Say the assistant's name as a word, never as letters.
    return re.sub(r"\bF\.R\.I\.D\.A\.Y\b(?:\.(?=\s+[a-z]))?|\bFRIDAY\b", "Friday", text)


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
