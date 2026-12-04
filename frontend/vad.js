/**
 * Voice activity detection and speech text helpers. No DOM access, so it can be
 * tested with Node (see scripts/test_vad.mjs).
 *
 * The detector tracks the room's noise floor, needs sustained energy to start
 * (so clicks are ignored), keeps audio from just before the start (so the first
 * syllable survives) and uses a lower threshold to end (hysteresis). The backend
 * then runs Silero VAD over each phrase, which rejects loud non-speech.
 */
(function (root) {
  const DEFAULTS = {
    frameMs: 20, preRollMs: 400, windowFrames: 10, startFrames: 6,
    endSilenceMs: 800, minVoicedMs: 250, maxPhraseMs: 15000,
    minStart: 0.012, minEnd: 0.008, startRatio: 3, endRatio: 1.8,
  };

  function rms(frame) {
    let sum = 0, mean = 0;
    for (let i = 0; i < frame.length; i++) mean += frame[i];
    mean /= frame.length || 1;
    for (let i = 0; i < frame.length; i++) sum += (frame[i] - mean) ** 2;
    return Math.sqrt(sum / (frame.length || 1));
  }

  class VoiceDetector {
    constructor(options = {}) {
      this.o = { ...DEFAULTS, ...options };
      this.noise = 0.004;
      this.reset();
    }

    reset() {
      this.speaking = false;
      this.recent = [];
      this.preRoll = [];
      this.phrase = [];
      this.levels = [];
      this.silentMs = 0;
      this.voicedMs = 0;
    }

    /** Feed one frame. Returns {level, started, phrase} where phrase is set at the end of speech. */
    push(frame) {
      const o = this.o;
      const level = rms(frame);
      const startAt = Math.max(o.minStart, this.noise * o.startRatio);
      const endAt = Math.max(o.minEnd, this.noise * o.endRatio);
      const result = { level, started: false, ended: false, voicedMs: 0, phrase: null };

      if (!this.speaking) {
        // Fall quickly to quieter rooms, rise slowly so speech is not learned as noise.
        const rate = level < this.noise ? 0.1 : level < startAt ? 0.02 : 0.002;
        this.noise += (level - this.noise) * rate;
        this.preRoll.push(frame);
        if (this.preRoll.length > o.preRollMs / o.frameMs) this.preRoll.shift();
        this.recent.push(level >= startAt);
        if (this.recent.length > o.windowFrames) this.recent.shift();
        const loud = this.recent.filter(Boolean).length;
        if (loud >= o.startFrames) {
          this.speaking = true;
          this.phrase = this.preRoll.slice();
          this.voicedMs = loud * o.frameMs;
          this.silentMs = 0;
          result.started = true;
        }
        return result;
      }

      this.phrase.push(frame);
      this.levels.push(level);
      if (level >= endAt) {
        this.silentMs = 0;
        this.voicedMs += o.frameMs;
      } else {
        this.silentMs += o.frameMs;
      }
      const tooLong = this.phrase.length * o.frameMs >= o.maxPhraseMs;
      if (this.silentMs >= o.endSilenceMs || tooLong) {
        if (tooLong) {
          // Never found silence: a fan or music started. Learn it as the new floor.
          const sorted = this.levels.slice().sort((a, b) => a - b);
          this.noise = Math.max(this.noise, sorted[Math.floor(sorted.length * 0.2)]);
        }
        result.ended = true;
        result.voicedMs = this.voicedMs;
        if (this.voicedMs >= o.minVoicedMs) result.phrase = this.phrase;
        this.reset();
      }
      return result;
    }
  }

  /** 16-bit mono WAV from an array of Float32Array frames. */
  function encodeWav(frames, sampleRate) {
    const length = frames.reduce((n, f) => n + f.length, 0);
    const view = new DataView(new ArrayBuffer(44 + length * 2));
    const text = (at, s) => [...s].forEach((c, i) => view.setUint8(at + i, c.charCodeAt(0)));
    text(0, "RIFF"); view.setUint32(4, 36 + length * 2, true); text(8, "WAVE");
    text(12, "fmt "); view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
    view.setUint32(24, sampleRate, true); view.setUint32(28, sampleRate * 2, true);
    view.setUint16(32, 2, true); view.setUint16(34, 16, true);
    text(36, "data"); view.setUint32(40, length * 2, true);
    let at = 44;
    for (const f of frames) {
      for (let i = 0; i < f.length; i++, at += 2) {
        const s = Math.max(-1, Math.min(1, f[i]));
        view.setInt16(at, s < 0 ? s * 0x8000 : s * 0x7fff, true);
      }
    }
    return view.buffer;
  }

  const FRIDAY_ALIASES = new Set(["friday", "freddy", "freddie", "fryday", "frydie", "fridey"]);

  /** Correct common ASR spellings when they are clearly used to address Friday. */
  function normalizeFridayAddress(heard) {
    return String(heard || "").replace(
      /^(\s*(?:hi|hey|hello|good morning|good afternoon|good evening)\s*[, ]\s*)(freddy|freddie|fryday|frydie|fridey)\b/i,
      "$1Friday",
    ).replace(
      /^(\s*)(freddy|freddie|fryday|frydie|fridey)(?=\s*[,!:])/i,
      "$1Friday",
    );
  }

  /** True only when Friday is explicitly addressed at the start of a phrase. */
  function isAddressedToFriday(heard) {
    const text = normalizeFridayAddress(heard);
    return /^\s*(?:(?:hey|hi|okay|ok)[, ]+)?(?:friday|freddy|freddie|fryday|frydie|fridey)\b/i.test(text);
  }

  /** Text after the wake word, or null if the phrase did not open with it. */
  function afterWakeWord(heard) {
    const words = [...heard.matchAll(/[A-Za-z']+/g)];
    for (let start = 0; start < Math.min(3, words.length); start++) {
      for (const size of [1, 2]) {
        const group = words.slice(start, start + size);
        if (group.length < size) continue;
        const name = group.map((w) => w[0].toLowerCase().replace(/[^a-z]/g, "")).join("");
        const last = group[group.length - 1];
        const rest = heard.slice(last.index + last[0].length);
        const directAddress = !rest.trim() || /^[,.!?:-]/.test(rest)
          || /^\s+(?:what|who|when|where|why|how|tell|can|could|would|open|close|turn|play|pause|stop|search|show|check|find|set|remind|scroll|click|type)\b/i.test(rest);
        if (FRIDAY_ALIASES.has(name) && directAddress) {
          return rest.replace(/^[\s,.!?:-]+/, "").trim();
        }
      }
    }
    return null;
  }

  // Phrases Whisper tends to invent from breaths and background noise.
  const NOISE_TEXT = /^(you|thank you|thanks|thanks for watching|bye|uh+|um+|hm+|mm+|ah|oh|huh|mm+[- ]?hm+|mhm+|uh[- ]huh)?[\s.!?,]*$/i;
  // Anything short that agrees, however it opens: "um yes", "so, go ahead".
  const AGREEMENT = /\b(yes|yeah|yep|sure|ok(?:ay)?|confirm(?:ed)?|proceed|approved?|go ahead|do it|send (?:it|that|this|the message))\b/i;
  const AFFIRMATIVE = /^(yes|yeah|yep|sure|ok|okay|confirm|confirmed|proceed|approve|approved|go ahead|do it)\b/i;
  // Approving a message waiting to be sent: "send it", "yes, send the message".
  // Must match _SEND_YES/_SEND_NO in backend/agent/brain.py: a strict list, nothing in front.
  const SEND_APPROVAL = /^(?:yes|yeah|yep|sure|ok|okay|confirm(?:ed)?|approved?|go ahead|yes please|(?:(?:yes|yeah|ok|okay)[,.!]? )?(?:please )?send(?: it| that| the message)(?: now| please)?|(?:yes|yeah|ok|okay)[,.!]? (?:go ahead|please|confirm(?:ed)?))[.!]*$/i;
  const SEND_REFUSAL = /\b(?:no|nope|nah|don'?t|do not|cancel|wait|hold on|stop|never ?mind|not yet|forget)\b/i;
  const approvalWords = (text) => String(text || "").trim()
    .replace(/^\s*(?:(?:hey|hi|ok|okay)[\s,]+)?(?:friday|fryday|fridey|frydie)\b[\s,.!:]*|[\s,]+(?:friday|fryday|fridey|frydie)[\s.!]*$/gi, "")
    .split(/\s+/).join(" ").replace(/^[\s,]+|[\s,]+$/g, "");
  const QUICK_APPROVAL_MS = 10000;
  const SLEEP = /^(stop listening|go to sleep|voice mode off|turn off voice mode)[\s.!]*$/i;

  // Single words that mean something on their own. Others are usually a stray
  // fragment ("Tool.") caught from the room.
  const LONE_COMMANDS = new Set(("yes no yeah yep nope okay ok sure confirm cancel mute unmute louder quieter pause "
    + "resume stop quiet play next skip previous hello hi hey thanks help time date news weather battery status "
    + "continue why how when where who what really repeat again friday scroll enter back refresh halt").split(" "));
  const isFragment = (text) => {
    const found = words(text);
    return found.length === 1 && !LONE_COMMANDS.has(found[0]);
  };

  /**
   * Decide what to do with a transcript.
   * Returns {type: "ignore" | "name" | "sleep" | "confirm-needs-name" | "command", text}.
   */
  function interpret(heard, { requireName = false, expectingCommand = false, needsApproval = false, expectingAnswer = false, quickApproval = false } = {}) {
    const text = normalizeFridayAddress(heard).trim();
    if (/^(?:bye|goodbye|see you|take care)[, ]+(?:friday)?[.! ]*$/i.test(text)) {
      return { type: "farewell", text };
    }
    if (/^(?:hi|hey|hello|good morning|good afternoon|good evening)[, ]+friday[.! ]*$/i.test(text)) {
      return { type: "greeting", text };
    }
    const named = afterWakeWord(text);
    if (named === "") return { type: "name", text: "" };
    if (named === null && NOISE_TEXT.test(text)) return { type: "ignore", text };
    if (named === null && requireName && !expectingCommand) return { type: "ignore", text };
    const command = named ?? text;
    // A lone unknown word is accepted only as the answer to a question.
    if (named === null && !expectingCommand && !expectingAnswer && isFragment(command)) return { type: "ignore", text };
    if (SLEEP.test(command)) return { type: "sleep", text: command };
    // Background chatter must never approve a consequential action. The one exception is a
    // drafted message, answered within moments of Friday asking (see quickApprovalAllowed).
    const agrees = AFFIRMATIVE.test(command) || SEND_APPROVAL.test(command)
      || (words(command).length <= 6 && AGREEMENT.test(command));
    // Declining is always safe: "no, send it" or "wait" withdraws the action.
    if (needsApproval && SEND_REFUSAL.test(command) && words(command).length <= 8) return { type: "command", text: command };
    if (needsApproval && named === null && agrees) {
      if (quickApproval && isSendApproval(command)) return { type: "command", text: command };
      return { type: "confirm-needs-name", text: command };
    }
    return { type: "command", text: command };
  }

  const words = (text) => (String(text || "").toLowerCase().match(/[a-z0-9']+/g) || []);

  const pairs = (list) => list.slice(1).map((word, i) => `${list[i]} ${word}`);

  /**
   * True when a transcript is most likely the microphone hearing FRIDAY itself.
   * Word order matters: a new question often reuses the same common words.
   */
  function isEcho(heard, spoken) {
    const mine = words(heard);
    if (!mine.length) return false;
    const said = words(spoken);
    if (mine.length === 1) return said.includes(mine[0]);
    const saidPairs = new Set(pairs(said));
    const myPairs = pairs(mine);
    return myPairs.filter((p) => saidPairs.has(p)).length / myPairs.length >= 0.5;
  }

  function isSendApproval(text) {
    const said = approvalWords(text);
    return !SEND_REFUSAL.test(said) && SEND_APPROVAL.test(said);
  }

  /**
   * Whether a bare "yes" / "send it" may approve without the name: only for a drafted
   * WhatsApp message, only once Friday has finished asking, only within ten seconds of
   * that, never while she is speaking, and never when the words are her own echo.
   */
  function quickApprovalAllowed(heard, { kind = "", speaking = false, askedAt = 0, endedAt = 0, now = Date.now(), spoken = "" } = {}) {
    if (kind !== "whatsapp_send" || speaking || !askedAt || !endedAt) return false;
    if (endedAt < askedAt || now - endedAt > QUICK_APPROVAL_MS || now < endedAt) return false;
    const text = String(heard || "").trim();
    if (!isSendApproval(text)) return false;
    return !isEcho(text, spoken);
  }

  const STOP = /^(?:(?:okay|ok|no|hey|please)[\s,.!]+)*(?:(?:stop(?: it| that| talking| scrolling| typing| clicking| there| now| everything)?|cancel(?: it| that)?|halt|quiet|be quiet|shut up|enough|that's enough|wait|hold on|never ?mind)(?:[\s,.!]+|$))+(?:please|friday)?[\s,.!]*$/i;
  const isStopPhrase = (text) => STOP.test(String(text || "").trim());

  // "Stop, what's the weather?" is an interruption followed by the real request.
  const LEAD_IN = /^(?:(?:(?:okay|ok|no|hey)[\s,.!]+)*(?:stop(?: talking)?|wait(?: a (?:second|minute))?|hold on|one (?:second|moment)|excuse me|sorry|actually)(?:\s*[,.!]+\s*(?=\S)|\s+(?=(?:what|who|how|when|where|why|tell|can|could|search|is|are|do|does|i)\b)))+/i;
  function stripInterruption(text) {
    const original = String(text || "").trim();
    const rest = original.replace(LEAD_IN, "");
    return rest && rest !== original ? rest[0].toUpperCase() + rest.slice(1) : original;
  }

  const isResume = (text) =>
    /^(?:(?:okay|ok|yes|now)[\s,]+)?(?:please )?(?:continue|carry on|go on|keep going|resume|as you were saying|you were saying|finish (?:that|it|what you were saying))(?: please)?[.!? ]*$/i.test(String(text || "").trim());

  /** A sentence left hanging ("open notes and...") deserves a longer pause. */
  const isUnfinished = (text) =>
    /\b(and|or|but|so|to|the|a|an|of|in|on|for|with|then|um+|uh+|my|is|what|about)[\s,.…-]*$/i.test(String(text || "").trim());

  /** Turns a stream of reply text into sentences, so speech starts early. */
  class SentenceChunker {
    constructor(emit) {
      this.emit = emit;
      this.buffer = "";
      this.first = true;
    }

    push(piece) {
      this.buffer += piece;
      for (;;) {
        // A full stop counts only when followed by a space, so "3.5" stays whole.
        let match = /[.!?]["')\]]*\s+/g;
        let cut = -1, found;
        while ((found = match.exec(this.buffer))) {
          const end = found.index + found[0].length;
          const head = this.buffer.slice(0, end);
          if (head.trim().length >= 8 && !/\b(?:Mr|Mrs|Ms|Dr|St|Prof|[A-Z])\.\s+$/.test(head)) { cut = end; break; }
        }
        // The very first clause may go out at a comma to cut the waiting time.
        if (cut < 0 && this.first && this.buffer.length > 70) {
          const comma = this.buffer.slice(25).search(/[,;:]\s/);
          if (comma >= 0) cut = 25 + comma + 2;
        }
        if (cut < 0) return;
        this.send(this.buffer.slice(0, cut));
        this.buffer = this.buffer.slice(cut);
      }
    }

    send(text) {
      if (!text.trim()) return;
      this.first = false;
      this.emit(text.trim());
    }

    flush() {
      this.send(this.buffer);
      this.buffer = "";
      this.first = true;
    }
  }

  /**
   * Whether a phrase heard over FRIDAY's own playback is meant for her. Echo of
   * her reply is ignored; a bare "Friday", "Hey Friday", or the name within the
   * first few words ("Hold on Friday, ...") still interrupts.
   */
  function addressedOverPlayback(heard, actionType) {
    if (actionType === "name") return true;
    if (actionType === "greeting" && isAddressedToFriday(heard)) return true;
    return afterWakeWord(normalizeFridayAddress(heard)) !== null;
  }

  const api = { quickApprovalAllowed, isSendApproval, VoiceDetector, encodeWav, afterWakeWord, normalizeFridayAddress, isAddressedToFriday, addressedOverPlayback, interpret, rms, isEcho, isStopPhrase, isUnfinished, stripInterruption, isResume, SentenceChunker };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.FridayVAD = api;
})(this);
