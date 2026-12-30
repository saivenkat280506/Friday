# FRIDAY

A local-first macOS voice assistant that reads your calendar and reminders, reports on your Mac, and asks before it does anything consequential.

FRIDAY is built on the [JARVIS](https://github.com/saivenkat280506/JARVIS) codebase by the same author. The core (routing, agent, voice, approvals, screen control) is shared; an earlier, separate FRIDAY prototype remains in the git history.

## What differs from JARVIS

| Area | FRIDAY |
|---|---|
| Persona | Plain-spoken assistant with a light Irish turn of phrase; addresses you as `boss` by default |
| Calendar | Reads Calendar app events alongside pending reminders |
| Mac readings | Spoken status report, daily briefing and an honest CPU heat answer |
| Slow lookups | Says it is checking while a search runs |
| Audio | Soft limiter on synthesised speech |
| Interface | Orange theme layered over the shared layout |

## Engineering decisions

**1. Calendar access is read-only and injection-safe.** [`backend/tools/schedule.py`](backend/tools/schedule.py) queries Calendar through a fixed JavaScript for Automation script. The date window is passed as arguments, never pasted into the script, and questions about your own diary are not sent to web search.

**2. Facts about the Mac come from the Mac.** Status, briefing and temperature requests are routed by rule in [`backend/agent/router.py`](backend/agent/router.py), so a small model cannot invent readings. macOS only exposes CPU temperature to administrators, so [`backend/tools/system.py`](backend/tools/system.py) says so and reports throttling and load instead.

**3. A name that is also a weekday.** "Friday, open Notes" addresses the assistant; "what's on Friday" does not. [`backend/agent/router.py`](backend/agent/router.py) uses surrounding words to tell them apart and tolerates common mishearings, covered by [`backend/tests/test_friday_name.py`](backend/tests/test_friday_name.py).

**4. Loud speech is eased, not clipped.** [`backend/voice/tts.py`](backend/voice/tts.py) applies a sample-wise `tanh` knee to peaks, so streamed chunks join without a jump in volume.

**5. Actions need approval and are not silently replayed.** Approvals are single-use and bound to exact arguments ([`backend/security/approval.py`](backend/security/approval.py)). A ledger ([`backend/storage/action_ledger.py`](backend/storage/action_ledger.py)) marks interrupted actions as unknown or cancelled instead of running them again.

## Architecture

```mermaid
flowchart TD
    Mic["Voice in the Tauri window"] --> STT["faster-whisper"]
    STT --> Router["Rule router"]
    Text["Typed text"] --> Router
    Router -->|simple commands| Tools
    Router -->|own diary and Mac readings| Local["Calendar, reminders, system status"]
    Router -->|search| Web["Web search, summarised without tools"]
    Router -->|news, weather| Feeds["Headlines and forecast, no model call"]
    Router -->|conversation| LLM["Ollama: qwen3.5:4b"]
    Router -->|other actions| Agent["LangGraph agent"]
    Agent --> LLM
    Agent --> Gate["Approval and action ledger"]
    Gate --> Tools["Files, apps, browser, Swift helper"]
    Local --> TTS["Pocket TTS with soft limiter"]
    Web --> TTS
    Feeds --> TTS
    LLM --> TTS
    Tools --> TTS
```

## Tech stack

| Layer | Technology | Role |
|---|---|---|
| Desktop shell | Tauri 2, Rust | Window, single-instance lock, supervising the backend and Ollama |
| Interface | HTML, CSS, JavaScript (no framework), Web Audio | Voice screen, console, voice activity detection |
| Local API | FastAPI, Uvicorn on `127.0.0.1:8765` | Streaming bridge between the UI and Python |
| Agent | LangGraph with SQLite checkpoints | Tool-using workflow |
| Language and vision model | Ollama, `qwen3.5:4b`, httpx | Chat, planning, screen and camera questions |
| Speech to text | faster-whisper with Silero VAD, PyAV | Live captions and final transcripts |
| Text to speech | Pocket TTS, NumPy | Streamed voice from a reference sample |
| Mac control | Swift (AppKit, Accessibility APIs, Vision), AppleScript, JavaScript for Automation | Screen control, overlay, Calendar |
| Browser control | Chrome DevTools Protocol, websockets | Observing and acting on pages |
| Storage and config | SQLite, pydantic, pydantic-settings | Memory, reminders, tasks, approvals |
| Tests | pytest, Node test runner | Backend and voice detection |

## Quickstart

Requires macOS, Python 3.12, [Rust](https://rustup.rs/) 1.90 or newer, Xcode Command Line Tools and [Ollama](https://ollama.com/download).

```bash
git clone https://github.com/saivenkat280506/Friday.git
cd Friday

python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r backend/requirements.txt

cargo install tauri-cli --version "^2" --locked
ollama pull qwen3.5:4b
cp backend/.env.example backend/.env   # optional
cargo tauri dev
```

The first run downloads the Whisper and Pocket TTS models. Pocket TTS voice cloning uses gated weights: if speech fails to start, accept the terms for [`kyutai/pocket-tts`](https://huggingface.co/kyutai/pocket-tts) and run `hf auth login`.

macOS asks for permissions as features need them: Microphone, Accessibility, Screen Recording, Camera, Contacts, and Automation (required to read Calendar).

To build and open the app bundle in one step, run `bash scripts/friday-launcher.sh`.

### Configuration

Set these in `backend/.env`:

| Variable | Default | Purpose |
|---|---|---|
| `FRIDAY_TITLE` | `boss` | How FRIDAY addresses you |
| `OLLAMA_BASE_URL` | `http://127.0.0.1:11434` | Ollama address (loopback only) |
| `LLM_MODEL`, `VISION_MODEL` | `qwen3.5:4b` | Models to use |
| `LLM_NUM_CTX`, `DECK_NUM_CTX` | `2048`, `8192` | Context window sizes |
| `LLM_TEMPERATURE` | `0.3` | Sampling temperature |
| `STT_FINAL_MODEL`, `STT_MODEL_NAME` | `small.en`, `base.en` | Whisper models for final text and captions |
| `CDP_HOST`, `CDP_PORT` | `127.0.0.1`, `9222` | Chrome remote debugging endpoint |

Set `OLLAMA_BIN` in your shell if Ollama is installed somewhere unusual.

### Things to say

- "What's on my calendar today?"
- "Daily briefing" or "system status"
- "What's the CPU temperature?"
- "Remind me to stretch in 20 minutes"
- "Find my resume", then "open the first one"

### Tests

```bash
(cd backend && ../.venv/bin/python -m pytest -q)
node scripts/test_vad.mjs        # needs Node.js
.venv/bin/python scripts/eval_understanding.py --misses
```

## Project structure

```
backend/
  agent/       routing, streaming brain, LangGraph runtime, persona
  voice/       speech to text, text to speech, pipeline
  tools/       calendar, files, apps, browser, messaging, screen control
  hands/       Swift helper and overlay
  security/    approvals
  storage/     SQLite stores and action ledger
  scheduler/   reminders
  tests/       pytest suite
  bridge.py    FastAPI service
frontend/      web interface and FRIDAY theme
src-tauri/     Rust shell
scripts/       launcher, evaluation, voice checks, icons
docs/          failure points and gaps
```

## Limitations

- macOS only. It depends on Apple APIs and command-line tools.
- Run it from the source checkout. The build does not bundle Python, the dependencies or the models.
- It uses port 8765, the same as JARVIS, so run only one of them at a time.
- The local API rejects foreign browser origins but has no password, so any program on the Mac can send it commands.
- Risky buttons are recognised by English words in their names, and there is no speaker identification.
- A small local model can get details wrong.
- Search, news and weather requests leave the Mac, and the UI loads Google Fonts. Speech and model inference stay local.

More detail: [known failure points](docs/FAILURE_POINTS.md) and [gaps and next steps](docs/AGENTIC_GAPS.md).

## License and credits

`src-tauri/Cargo.toml` declares MIT. The repository does not yet include a `LICENSE` file. The persona is modelled on F.R.I.D.A.Y. from the Marvel films; this project is not affiliated with Marvel.
