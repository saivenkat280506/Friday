"""Long-term memory: short facts about the user, kept in a local JSON file.

Each fact is linked to the names and topics it mentions ("entities"). Recall
scores facts by the words and entities they share with the question, then takes
one hop: facts that share an entity with a strong match come along too, so
"where does my sister live?" finds "My sister is Priya" and "Priya lives in Pune".

The file stays a JSON list of {"fact", "saved", ...}: older copies are read as
they are, and the original is kept once as memory.json.bak before the first
rewrite in the new shape, so nothing is ever lost to the upgrade.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from datetime import date
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set

from config.settings import settings

MAX_FACTS = 2000
MAX_FACT_CHARS = 200

_STOP = set("""a an the and or but of to in on at for from by with about as is are was were be been am i me my
mine you your yours he she it its we our they their them this that these those what which who whom whose when where
why how do does did done have has had will would can could should shall may might must not no yes so than then
there here just also very really please tell know remember remembered forget said say says friday user like
any some all one more most much many get got go going want need""".split())
# Relations worth linking by, so "my sister" connects facts that never repeat a name.
_RELATIONS = set("""mother mom mum father dad sister brother wife husband son daughter friend boss manager
colleague girlfriend boyfriend partner uncle aunt cousin grandmother grandfather grandma grandpa teacher
birthday anniversary home office job work college school car phone email city favourite favorite allergy
allergic""".split())


def _words(text: str) -> List[str]:
    return [w for w in re.findall(r"[a-z0-9']+", text.lower().replace("’", "'"))]


def _stem(word: str) -> str:
    word = re.sub(r"'s$", "", word)
    for ending in ("ing", "ed", "es", "s"):
        if len(word) > len(ending) + 3 and word.endswith(ending):
            return word[: -len(ending)]
    return word


def keywords(text: str) -> Set[str]:
    return {_stem(w) for w in _words(text) if w not in _STOP and len(w) > 1}


def entities_of(text: str) -> List[str]:
    """Names (capitalised words not opening the sentence), numbers and family words."""
    found: List[str] = []
    for index, match in enumerate(re.finditer(r"[A-Za-z][A-Za-z'’-]*|\d[\d ]{4,}\d", text)):
        word = match.group(0).replace("’", "'")
        plain = re.sub(r"'s$", "", word)
        if word[0].isdigit():
            found.append(re.sub(r"\D", "", word))
        elif plain.lower() in _RELATIONS:
            found.append(plain.lower())
        elif word[0].isupper() and plain.lower() not in _STOP and (index > 0 or plain.lower() not in _STOP):
            found.append(plain.lower())
    return list(dict.fromkeys(found))


_VAGUE = set("it that this those these them him her something everything anything last previous message messages "
             "thing things said what just".split())


def _target(keyword: str) -> str:
    """What "forget X" names, with lead-in words removed; empty if X is only a pronoun or filler."""
    text = " ".join(keyword.lower().replace("’", "'").split()).strip(" .!?,")
    text = re.sub(r"^(?:(?:that|about|the fact that|the|what i said about|everything about)\s+)+", "", text)
    meaningful = [w for w in _words(text) if w not in _STOP and w not in _VAGUE]
    return text if meaningful and len(text) >= 3 else ""


def _subject(fact: str) -> Optional[str]:
    """"My sister's name is Priya" -> "my sister's name": what a newer fact replaces."""
    match = re.match(r"^((?:my|i|the user(?:'s)?)\b[\w' ]{0,40}?)\s+(?:is|are|was)\s+\S", fact.strip(), re.I)
    if not match:
        return None
    subject = " ".join(match.group(1).lower().replace("’", "'").split())
    # "I am" style statements describe, they do not name one value.
    return subject if subject not in ("i", "my", "the user") else None


class MemoryStore:
    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        # Resolved on use, so a data folder chosen after import (tests, the app) is honoured.
        return self._path or settings.data_dir / "memory.json"

    # -- reading and writing ---------------------------------------------------
    def all(self) -> List[Dict[str, object]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            # Keep the unreadable file for the user instead of overwriting it later.
            if self.path.is_file():
                os.replace(self.path, self.path.with_suffix(".corrupt.json"))
            return []
        if not isinstance(data, list):
            return []
        facts = []
        for item in data:
            if isinstance(item, str) and item.strip():      # the oldest format: bare strings
                item = {"fact": item.strip()}
            if isinstance(item, dict) and item.get("fact"):
                facts.append(item)
        return facts

    def facts(self) -> List[str]:
        return [str(f["fact"]) for f in self.all()]

    def _save(self, facts: List[Dict[str, object]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        backup = self.path.with_suffix(".json.bak")
        if self.path.is_file() and not backup.exists():
            backup.write_bytes(self.path.read_bytes())
        for fact in facts:      # upgrade older entries in place
            fact.setdefault("id", uuid.uuid4().hex[:10])
            fact.setdefault("saved", date.today().isoformat())
            fact["entities"] = entities_of(str(fact["fact"]))
        self._write_json(self.path, facts)

    # -- changing --------------------------------------------------------------
    def add(self, fact: str, replace: bool = True) -> bool:
        """Store a fact. Returns False if it was already remembered (or, with
        replace=False, if it would contradict one already kept).

        With replace=True (an explicit "remember"/"change"), a fact about the same
        thing as an older one ("my favourite colour is green" after "...is blue")
        replaces it. Facts noticed in passing use replace=False and never do.
        """
        clean = " ".join(fact.split())[:MAX_FACT_CHARS].rstrip(".")
        if not clean:
            raise ValueError("There is nothing to remember.")
        with self._lock:
            facts = self.all()
            if any(str(f["fact"]).lower().rstrip(".") == clean.lower() for f in facts):
                return False
            subject = _subject(clean)
            if subject and not replace and any(_subject(str(f["fact"])) == subject for f in facts):
                return False
            kept = [f for f in facts if not subject or _subject(str(f["fact"])) != subject]
            kept.append({"fact": clean, "saved": date.today().isoformat()})
            self._save(kept[-MAX_FACTS:])
            self._unforget(clean)
        return True

    def replace(self, old: str, new: str) -> List[str]:
        """Swap every fact mentioning `old` for the one new fact. Returns what was replaced."""
        with self._lock:
            removed = self.forget(old) if len(old.strip()) >= 3 else []
            if removed or new:
                self.add(new)
        return removed

    def matching(self, keyword: str) -> List[str]:
        """Facts a "forget X" would remove: X as whole words, or all of X's key words."""
        needle = _target(keyword)
        if not needle:
            return []
        pattern = re.compile(rf"(?<![\w']){re.escape(needle)}(?![\w'])", re.I)
        found = [str(f["fact"]) for f in self.all() if pattern.search(str(f["fact"]))]
        if not found:
            # "Forget about my sister" when the fact reads "My sister is called Priya".
            wanted = keywords(needle)
            found = [str(f["fact"]) for f in self.all() if wanted and wanted <= keywords(str(f["fact"]))]
        return found

    def forget(self, keyword: str) -> List[str]:
        """Delete the facts matching the keyword (see matching) and return what was removed."""
        if not _target(keyword):
            raise ValueError("Tell me which fact to forget, for example: forget my sister's name.")
        with self._lock:
            removed = self.matching(keyword)
            if removed:
                self._save([f for f in self.all() if str(f["fact"]) not in removed])
                self._mark_forgotten(_target(keyword))
        return removed

    # -- forgotten topics, kept out of recalled chat ----------------------------
    @property
    def _forgotten_path(self) -> Path:
        return self.path.with_name("memory_forgotten.json")

    def forgotten(self) -> List[str]:
        try:
            data = json.loads(self._forgotten_path.read_text(encoding="utf-8"))
            return [str(x) for x in data if isinstance(x, str)]
        except (OSError, ValueError):
            return []

    def _mark_forgotten(self, needle: str) -> None:
        words = sorted(keywords(needle))
        if not words:
            return
        listed = [x for x in self.forgotten() if x != " ".join(words)] + [" ".join(words)]
        self._write_json(self._forgotten_path, listed[-200:])

    def _unforget(self, fact: str) -> None:
        listed = self.forgotten()
        has = keywords(fact)
        kept = [x for x in listed if not set(x.split()) <= has]
        if kept != listed:
            self._write_json(self._forgotten_path, kept)

    def is_forgotten(self, text: str) -> bool:
        has = keywords(text)
        return any(set(x.split()) <= has for x in self.forgotten())

    def _write_json(self, path: Path, data: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)

    def clear(self) -> int:
        """Forget everything: the facts, the backup copy and any trace of what was forgotten.

        Only the time of the wipe is kept, so chat from before it is not recalled either.
        """
        with self._lock:
            count = len(self.all())
            self._write_json(self.path, [])
            for leftover in (self.path.with_suffix(".json.bak"), self._forgotten_path,
                             self.path.with_suffix(".corrupt.json")):
                leftover.unlink(missing_ok=True)
            self._write_json(self._cleared_path, {"at": time.time()})
        return count

    @property
    def _cleared_path(self) -> Path:
        return self.path.with_name("memory_cleared.json")

    def cleared_at(self) -> float:
        try:
            return float(json.loads(self._cleared_path.read_text(encoding="utf-8")).get("at", 0))
        except (OSError, ValueError, AttributeError, TypeError):
            return 0.0

    # -- recall ------------------------------------------------------------------
    def relevant(self, query: str, limit: int = 6) -> List[str]:
        """Facts that bear on the query: direct matches first, then one hop through shared entities."""
        facts = self.all()
        if not facts:
            return []
        wanted_words = keywords(query)
        wanted_entities = set(entities_of(query)) | {w for w in wanted_words if w in _RELATIONS}
        lowered = query.lower()
        scored = []
        for position, item in enumerate(facts):
            text = str(item["fact"])
            ents = set(item.get("entities") or entities_of(text))
            # A name said in lower case ("sathish") still counts as that entity.
            named = {e for e in ents if re.search(rf"\b{re.escape(e)}\b", lowered)}
            score = 3.0 * len(named | (ents & wanted_entities)) + len(keywords(text) & wanted_words)
            scored.append((score, position, text, ents))
        direct = [s for s in scored if s[0] > 0]
        direct.sort(key=lambda s: (-s[0], -s[1]))
        chosen: List[str] = [s[2] for s in direct[:limit]]
        # One hop: facts linked to the best matches by a shared name or relation.
        linked: Set[str] = set()
        for s in direct[:3]:
            linked |= s[3]
        if linked and len(chosen) < limit:
            for score, position, text, ents in sorted(scored, key=lambda s: -s[1]):
                if text not in chosen and ents & linked:
                    chosen.append(text)
                    if len(chosen) >= limit:
                        break
        return chosen

    def core(self, limit: int = 12) -> List[str]:
        """The newest facts, always in view whatever is asked."""
        return self.facts()[-limit:]

    def known_names(self) -> List[str]:
        names: List[str] = []
        for item in self.all():
            names += re.findall(r"\b[A-Z][A-Za-z]{2,}\b", str(item["fact"]))
        return [n for n in dict.fromkeys(names) if n.lower() not in _STOP and n not in ("The", "User")]


def relevant_facts(query: str, store: Optional[MemoryStore] = None, limit: int = 6) -> List[str]:
    return (store or default_memory_store).relevant(query, limit)


def merge(*lists: Iterable[str]) -> List[str]:
    return list(dict.fromkeys(item for group in lists for item in group))


default_memory_store = MemoryStore()
