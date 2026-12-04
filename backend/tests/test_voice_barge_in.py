"""Barge-in gate in frontend/vad.js: what is heard over FRIDAY's own playback."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

VAD = Path(__file__).resolve().parents[2] / "frontend" / "vad.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _addressed(phrases):
    script = (
        f"const v = require({json.dumps(str(VAD))});"
        "const out = JSON.parse(process.argv[1]).map((raw) => {"
        "  const h = v.normalizeFridayAddress(v.stripInterruption(raw));"
        "  return v.addressedOverPlayback(h, v.interpret(h, {requireName: false}).type);"
        "});"
        "console.log(JSON.stringify(out));"
    )
    done = subprocess.run([NODE, "-e", script, json.dumps(phrases)],
                          capture_output=True, text=True, timeout=30, check=True)
    return dict(zip(phrases, json.loads(done.stdout)))


def test_bare_name_and_mid_phrase_name_interrupt_playback():
    # Regression: 4459baa dropped these, although the UI says "SAY FRIDAY TO INTERRUPT".
    result = _addressed(["Friday", "Friday?", "Hold on Friday, what is the weather",
                         "Actually Friday, open notes", "Friday, what time is it?",
                         "Hey Friday, stop.", "Wait, Friday, open Safari"])
    assert all(result.values()), result


def test_echo_of_reply_is_still_ignored():
    result = _addressed(["Your meeting with the design team starts at three thirty.",
                         "The weather in Hyderabad is sunny today.",
                         "I will remind you to call Priya in ten minutes."])
    assert not any(result.values()), result
