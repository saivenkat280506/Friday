"""WhatsApp: saved contacts, drafts, and sending only after a spoken yes.

whatsapp_message() (the tool the model may call) only ever drafts. The one place
that presses Return in WhatsApp is send_prepared(), which the voice brain calls
after the user approved that exact draft through security.approval, and which
first checks that WhatsApp is in front, the intended chat is open and the box
holds exactly the approved words. Any doubt leaves the draft for the user.
"""
from __future__ import annotations

import difflib
import json
import logging
import re
import os
import subprocess
import time
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from agent.web import news_region
from config.settings import settings

logger = logging.getLogger(__name__)

_CONTACT = re.compile(r"^[^\W\d_][\w .'-]{0,59}$")
_COUNTRY_CODES = {"IN": "91", "US": "1", "CA": "1", "GB": "44", "AU": "61", "AE": "971", "SG": "65"}

# The name arrives as an argument and is never pasted into the script.
_FIND_CONTACTS = """
function run(argv) {
  const people = Application('Contacts').people.whose({name: {_contains: argv[0]}})();
  return JSON.stringify(people.slice(0, 8).map(p => ({
    name: p.name(), phones: p.phones().map(n => ({label: n.label() || '', value: n.value()}))
  })));
}
"""


def international_number(raw: str, region: Optional[str] = None) -> Optional[str]:
    """Digits with a country code, as WhatsApp requires, or None if unsure."""
    text = re.sub(r"[^\d+]", "", raw or "")
    if text.startswith("+"):
        number = text[1:]
    elif text.startswith("00"):
        number = text[2:]
    else:
        local = text.lstrip("0")
        code = _COUNTRY_CODES.get(region or phone_region())
        if len(local) == 10 and code:
            number = code + local
        elif len(local) >= 11:
            number = local
        else:
            return None
    return number if number.isdigit() and 8 <= len(number) <= 15 else None


_ZONE_REGIONS = {"Asia/Kolkata": "IN", "Asia/Calcutta": "IN", "Asia/Dubai": "AE", "Asia/Singapore": "SG",
                 "Europe/London": "GB", "Australia/Sydney": "AU", "Australia/Melbourne": "AU"}


def phone_region() -> str:
    """Where a number said without a country code is from.

    macOS keeps a region chosen apart from the language as "@rg=inzzzz" in the
    locale (en_US@rg=inzzzz is US English in India), which wins; then the locale;
    then the time zone.
    """
    try:
        value = subprocess.run(["/usr/bin/defaults", "read", "-g", "AppleLocale"],
                               capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        value = ""
    override = re.search(r"@rg=([a-z]{2})", value)
    if override:
        return override.group(1).upper()
    try:
        zone = os.path.realpath("/etc/localtime").split("zoneinfo/")[-1]
    except OSError:
        zone = ""
    if zone in _ZONE_REGIONS:
        return _ZONE_REGIONS[zone]
    match = re.search(r"_([A-Z]{2})", value)
    return match.group(1) if match else news_region()


def has_country_code(raw: str) -> bool:
    text = re.sub(r"[^\d+]", "", raw or "")
    return text.startswith(("+", "00")) or len(text.lstrip("0")) >= 11


def saved_contacts() -> Dict[str, str]:
    """data/contacts.json, for example {"Kartik": "+91 98765 43210"}."""
    try:
        data = json.loads((settings.data_dir / "contacts.json").read_text(encoding="utf-8"))
        return {str(key): str(value) for key, value in data.items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError) as exc:
        logger.warning("Ignoring unreadable contacts.json: %s", type(exc).__name__)
        return {}


def _entries(names: List[str], book: Dict[str, str]) -> List[Dict[str, Any]]:
    return [{"name": n, "phones": [{"label": "mobile", "value": book[n]}]} for n in names]


def _saved_contacts(name: str) -> List[Dict[str, Any]]:
    book = saved_contacts()
    return _entries([key for key in book if name.lower() in key.lower()], book)


def _spelling(name: str) -> str:
    """Fold the usual ways one name gets written: Karthik/Kartik, Shaliny/Shalini."""
    text = name.lower()
    for old, new in (("th", "t"), ("ee", "i"), ("oo", "u"), ("y", "i"), ("w", "v")):
        text = text.replace(old, new)
    return re.sub(r"(.)\1+", r"\1", text)


def _similar_saved_contacts(name: str) -> List[Dict[str, Any]]:
    """Saved names spelled a little differently from what was heard (Kartik, Karthik)."""
    book = saved_contacts()
    alike = [key for key in book
             if _spelling(name) == _spelling(key.split()[0])
             or difflib.SequenceMatcher(None, name.lower(), key.lower().split()[0]).ratio() >= 0.84]
    return _entries(alike, book)


def _address_book(name: str) -> Optional[List[Dict[str, Any]]]:
    """Matches from the Mac's Contacts app, or None if it could not be asked."""
    try:
        res = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", _FIND_CONTACTS, name],
                             capture_output=True, text=True, timeout=25, check=False)
        return json.loads(res.stdout) if res.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def choose_contact(name: str, people: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Narrow the matches: an exact name beats a first name, which beats a partial one."""
    wanted = name.lower()
    reachable = [p for p in people if p.get("phones")]
    for rule in (lambda n: n == wanted, lambda n: n.split()[:1] == [wanted], lambda n: True):
        found = [p for p in reachable if rule(p["name"].lower().strip())]
        if found:
            return list({p["name"]: p for p in found}.values())
    return []


def _open(target: str) -> bool:
    res = subprocess.run(["/usr/bin/open", target], capture_output=True, timeout=15, check=False)
    return res.returncode == 0


def _copy(text: str) -> bool:
    res = subprocess.run(["/usr/bin/pbcopy"], input=text.encode("utf-8"), timeout=5, check=False)
    return res.returncode == 0


def whatsapp_message(contact: str, message: str) -> Dict[str, Any]:
    """Open WhatsApp with a message written out, ready for the user to send."""
    name, text = " ".join(contact.split()), message.strip()
    if (number := phone_from(name)):
        # A number said aloud: no contact lookup needed.
        try:
            if _open(f"whatsapp://send?phone={number}&text={quote(text)}"):
                return {"success": True, "sent": False, "contact": f"+{number}", "number": number,
                        "assumed_code": not has_country_code(spoken_digits(name)),
                        "message": f"I have written “{text}” to +{number} in WhatsApp."}
        except (OSError, subprocess.SubprocessError):
            pass
        return {"success": False, "error": "I could not open WhatsApp."}
    if not _CONTACT.match(name):
        return {"success": False, "error": "I did not catch a contact name."}
    if not text:
        return {"success": False, "error": "What should the message say?"}
    people = _saved_contacts(name)
    lookup_failed = False
    if not people:
        found = _address_book(name)
        lookup_failed = found is None
        people = found or []
        # A saved near-spelling beats a loose partial match, never an exact one.
        exact = any(p["name"].lower().split()[:1] == [name.lower().split()[0]] for p in people)
        if not exact:
            people = _similar_saved_contacts(name) or people
    matches = choose_contact(name, people)
    if len(matches) > 1:
        names = ", ".join(p["name"] for p in matches[:4])
        return {"success": False, "error": f"I found several people: {names}. Please say the full name."}
    try:
        if matches:
            person = matches[0]
            phones = sorted(person["phones"], key=lambda p: not re.search(r"mobile|iphone|whatsapp", p["label"], re.I))
            number = international_number(phones[0]["value"])
            assumed = not has_country_code(phones[0]["value"])
            if number and _open(f"whatsapp://send?phone={number}&text={quote(text)}"):
                shown = person["name"].title() if person["name"].islower() else person["name"]
                return {"success": True, "sent": False, "contact": shown, "number": number, "assumed_code": assumed,
                        "message": f"I have written “{text}” to {shown} in WhatsApp. "
                                   "Check it and press Return to send."}
        # No usable number: hand over with the text on the clipboard.
        if not (_copy(text) and _open("whatsapp://")):
            return {"success": False, "error": "I could not open WhatsApp."}
    except (OSError, subprocess.SubprocessError):
        return {"success": False, "error": "I could not open WhatsApp."}
    reason = ("I am not allowed to read your contacts yet" if lookup_failed
              else f"I found no usable number for {name}")
    return {"success": True, "sent": False,
            "message": f"{reason}. WhatsApp is open and your message is copied: "
                       "choose the chat, paste it and send."}


# --- Saved contacts ------------------------------------------------------------

_DIGIT_WORDS = {"zero": "0", "oh": "0", "o": "0", "one": "1", "two": "2", "three": "3", "four": "4",
                "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9"}


def spoken_digits(text: str) -> str:
    """"nine eight double seven ..." or "98765 43210" as plain digits (and a leading +)."""
    out, repeat = [], 1
    for word in re.findall(r"\+|\d+|[a-z]+", text.lower()):
        if word in ("double", "triple"):
            repeat = 2 if word == "double" else 3
            continue
        if word.isdigit():
            out.append(word[0] * (repeat - 1) + word)
        elif word in _DIGIT_WORDS:
            out.append(_DIGIT_WORDS[word] * repeat)
        elif word == "+" or word == "plus":
            out.append("+")
        repeat = 1
    return "".join(out)


def phone_from(text: str) -> Optional[str]:
    """International digits if the text is nothing but a phone number."""
    if not re.fullmatch(r"[\d\s+()-]{8,20}|(?:(?:\+|plus|double|triple|zero|oh|one|two|three|four|five|six|"
                        r"seven|eight|nine|\d+)[\s,-]*){8,20}", text.strip(), re.I):
        return None
    return international_number(spoken_digits(text))


def _contacts_path():
    return settings.data_dir / "contacts.json"


def save_contact(name: str, number: str) -> Dict[str, Any]:
    """Keep a name and number in data/contacts.json, replacing an older number for that name."""
    clean = " ".join(name.split()).strip(" .,'’")
    clean = clean[0].upper() + clean[1:] if clean else clean
    if not _CONTACT.match(clean):
        return {"success": False, "error": "I did not catch the name to save."}
    digits = international_number(spoken_digits(number))
    if not digits:
        return {"success": False, "error": "That number did not sound complete. Please say it with the country code."}
    book = saved_contacts()
    replaced = [key for key in book if key.lower() == clean.lower()]
    for key in replaced:
        book.pop(key)
    book[clean] = f"+{digits}"
    path = _contacts_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(book, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    code = next((c for c in sorted(set(_COUNTRY_CODES.values()), key=len, reverse=True)
                 if digits.startswith(c) and len(digits) - len(c) >= 8), "")
    rest = digits[len(code):]
    spoken = (f"{code}, " if code else "") + " ".join(rest[i:i + 5] for i in range(0, len(rest), 5))
    verb = "Updated" if replaced else "Saved"
    return {"success": True, "contact": clean, "number": f"+{digits}",
            "message": f"{verb} {clean}'s number as plus {spoken}."}


def forget_contact(name: str) -> Dict[str, Any]:
    book = saved_contacts()
    gone = [key for key in book if key.lower() == " ".join(name.split()).lower()]
    if not gone:
        return {"success": False, "error": f"I have no saved number for {name}."}
    for key in gone:
        book.pop(key)
    path = _contacts_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(book, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return {"success": True, "message": f"I have removed {gone[0]}'s number."}


def find_contact(name: str) -> Dict[str, Any]:
    """Look a person up (saved contacts first, then the Mac's Contacts) without opening anything."""
    people = _saved_contacts(name) or _similar_saved_contacts(name)
    if not people:
        people = _address_book(name) or []
    matches = choose_contact(name, people)
    if not matches:
        return {"success": False, "error": f"I have no number for {name}. You can say: save {name}'s number as, "
                                           "and then the number."}
    found = [{"name": p["name"], "number": p["phones"][0]["value"]} for p in matches[:4]]
    if len(found) == 1:
        return {"success": True, "contacts": found,
                "message": f"{found[0]['name']}: {found[0]['number']}."}
    return {"success": True, "contacts": found,
            "message": "I found " + ", ".join(f"{c['name']}" for c in found) + ". Which one?"}


# --- Sending after approval ------------------------------------------------------

_SEND_TOOL = "whatsapp_send"


def _squash(text: str) -> str:
    return " ".join(text.split())


def _whatsapp_window() -> Optional[Dict[str, Any]]:
    """WhatsApp's window, only if WhatsApp is the app in front."""
    from tools import hands
    state = hands._helper("windows")
    window = next((w for w in state["windows"] if hands._clean_app(w["app"]).lower() == "whatsapp"), None)
    return window if window and state.get("front_pid") == window["pid"] else None


def _field(pid: int, text: str) -> Dict[str, Any]:
    from tools import hands
    return hands._helper("field_matches", pid=pid, text=text)


def _compose_box(field: Dict[str, Any]) -> bool:
    """A message box: a text area or field, not a password or the chat-list search box."""
    return (not field.get("secure") and not field.get("search")
            and field.get("role") in ("AXTextArea", "AXTextField"))


_HEADER_BAND = 110      # points below the window's top edge where a chat's title sits


def _header(window: Dict[str, Any], field: Dict[str, Any]) -> Optional[str]:
    """The open chat's title: the topmost text over the message box's column, in the window's
    top band. Message bubbles sit lower and are never read. None if it cannot be told."""
    from tools import hands
    items = hands._helper("elements", pid=window["pid"])["elements"]
    left = field.get("x", 0) - field.get("w", 0) / 2
    right = field.get("x", 0) + field.get("w", 0) / 2
    top = window.get("y", 0)
    band = [i for i in items if i.get("role") == "AXStaticText" and i.get("label", "").strip()
            and left - 5 <= i.get("x", -1) <= right + 5 and top <= i.get("y", -1) <= top + _HEADER_BAND
            and i.get("y", 1e9) < field.get("y", 0)]
    if not band or not field.get("w"):
        return None
    band.sort(key=lambda i: i["y"])
    return " ".join(band[0]["label"].split())


def _chat_shows(window: Dict[str, Any], field: Dict[str, Any], contact: str, number: str) -> bool:
    """The chat title is exactly the contact's full name, or exactly this phone number."""
    title = _header(window, field)
    if not title:
        return False
    wanted = " ".join(contact.split()).lower()
    if not wanted.lstrip("+").replace(" ", "").isdigit() and title.lower() == wanted:
        return True
    if re.fullmatch(r"[+\d\s()-]{8,24}", title):
        shown, digits = re.sub(r"\D", "", title), re.sub(r"\D", "", number)
        return bool(digits) and shown == digits
    return False


def prepare_send(contact: str, number: str, text: str, attempts: int = 12) -> Dict[str, Any]:
    """After the draft link opened: make sure the box holds exactly `text`, replacing anything else."""
    from tools import hands
    try:
        hands._require_permission()
        window = None
        for _ in range(attempts):        # WhatsApp may take a moment to come forward
            window = _whatsapp_window()
            if window:
                break
            time.sleep(0.25)
        if not window:
            return {"ready": False, "reason": "WhatsApp did not come to the front."}
        field = _field(window["pid"], text)
        if not _compose_box(field):
            return {"ready": False, "reason": "The message box is not selected."}
        # The chat is identified before anything is typed, so another chat's text is never touched.
        if not _chat_shows(window, field, contact, number):
            return {"ready": False, "reason": f"I could not confirm the open chat is {contact}."}
        if not field.get("matches"):
            # Something else was already in this chat's box: replace it with the intended words.
            hands._act("key", keys="cmd+a", pid=window["pid"])
            hands._act("type", text=_squash(text), pid=window["pid"])
            field = _field(window["pid"], text)
            if not field.get("matches"):
                return {"ready": False, "reason": "The message box does not hold the right words."}
        return {"ready": True}
    except hands.HandsError as exc:
        return {"ready": False, "reason": str(exc)}


def send_prepared(contact: str, number: str, text: str) -> Dict[str, Any]:
    """Press Return in WhatsApp. Only for a draft the user has just approved; checks everything first."""
    from tools import hands
    try:
        window = _whatsapp_window()
        if not window:
            return {"success": False, "sent": False, "error": "WhatsApp is no longer in front, so I did not send it."}
        field = _field(window["pid"], text)
        if not _compose_box(field) or not field.get("matches"):
            return {"success": False, "sent": False,
                    "error": "The message box has changed, so I did not send it. It is still there for you."}
        if not _chat_shows(window, field, contact, number):
            return {"success": False, "sent": False,
                    "error": f"I could not confirm the chat is {contact}, so I did not send it."}
        hands._act("key", keys="return", pid=window["pid"])
        time.sleep(0.4)
        after = _field(window["pid"], text)
        if after.get("empty"):
            return {"success": True, "sent": True, "message": f"Sent to {contact}."}
        return {"success": True, "sent": None,
                "message": f"I pressed send for {contact}, but could not confirm it went. Please check WhatsApp."}
    except hands.HandsError as exc:
        return {"success": False, "sent": None, "error": f"I could not finish sending: {exc}"}
