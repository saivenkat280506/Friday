"""WhatsApp send-after-approval, contacts, long-term memory and the query processor.

Nothing here touches the real screen, WhatsApp, Contacts or Spotlight: every
outward call is replaced by a recorder. Names and numbers are invented.
"""
import asyncio
import json
import time

import pytest

from agent import brain, router
from security.approval import ActionApprovalManager
from storage.action_ledger import ActionLedger
from storage.conversation import ConversationStorage
from storage.memory import MemoryStore, entities_of
from tools import files, hands, messaging

APPS = ["Calculator", "Notes", "Spotify", "Safari", "WhatsApp"]


# --- Fakes ------------------------------------------------------------------------

class Writer:
    """A model that writes the requested message and records every prompt."""

    def __init__(self, text="Hello Testa, I am FRIDAY, an AI assistant who helps on the Mac."):
        self.text, self.calls = text, []

    async def chat_json(self, *args, **kwargs):
        return {"type": "chat"}

    async def stream_chat(self, messages, options=None, model=None):
        self.calls.append(messages)
        yield self.text


class NoTasks:
    def list_tasks(self, **kwargs):
        return []


def forbidden(**kwargs):
    raise AssertionError("the tool-using agent must not run here")


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A brain whose WhatsApp side is fully simulated."""
    drafted, sent = [], []
    monkeypatch.setattr(messaging, "saved_contacts", lambda: {"Testa": "+91 90000 00001"})
    monkeypatch.setattr(messaging, "_address_book", lambda name: pytest.fail("Contacts must not be asked"))
    monkeypatch.setattr(messaging, "_open", lambda target: drafted.append(target) or True)
    monkeypatch.setattr(messaging, "prepare_send", lambda contact, number, text: {"ready": True})
    monkeypatch.setattr(messaging, "send_prepared",
                        lambda contact, number, text: sent.append((contact, number, text))
                        or {"success": True, "sent": True, "message": f"Sent to {contact}."})
    brain._pending_send.clear()
    brain._pending_wipe.clear()
    model = Writer()
    memory = MemoryStore(tmp_path / "memory.json")
    agent = brain.Brain(client=model, registry_factory=forbidden, runtime_factory=forbidden,
                        conversations=ConversationStorage(tmp_path / "c.db"), tasks=NoTasks(),
                        approvals=ActionApprovalManager(db_path=tmp_path / "a.db"), facts=[], protocols=[],
                        system_prompt="", memory=memory, ledger=ActionLedger(db_path=tmp_path / "l.db"))
    return agent, model, drafted, sent, memory


def say(agent, text, conv="c1"):
    async def run():
        return [event async for event in agent.respond(text, conv)]
    return asyncio.run(run())


def spoken(events):
    return "".join(e["text"] for e in events if e["type"] == "delta")


# --- Understanding the request --------------------------------------------------------

def test_content_to_write_is_not_sent_literally():
    """Regression: "send your introduction" used to draft the words "Your introduction"."""
    call = router.message_intent("send your introduction to sathish on whatsapp")
    assert call == {"tool": "whatsapp_message",
                    "args": {"contact": "Sathish", "message": "your introduction", "compose": True}}
    assert router.message_intent("write a thank you note to Testa on WhatsApp")["args"]["compose"] is True
    assert router.message_intent("send Testa a summary of our plan on whatsapp")["args"]["compose"] is True


@pytest.mark.parametrize("said,message", [
    ("send hi to testa on whatsapp", "Hi"),
    ("message Testa saying your introduction is tomorrow", "Your introduction is tomorrow"),
    ("tell Testa that my exam went well on whatsapp", "My exam went well"),
])
def test_words_to_send_stay_literal(said, message):
    call = router.message_intent(said)
    assert call["args"]["message"] == message and "compose" not in call["args"]


def test_a_number_can_be_the_recipient(monkeypatch):
    opened = []
    monkeypatch.setattr(messaging, "_open", lambda target: opened.append(target) or True)
    call = router.message_intent("send hello to +91 90000 00002 on whatsapp")
    assert call["args"]["contact"] == "+91 90000 00002"
    result = messaging.whatsapp_message(**call["args"])
    assert result["number"] == "919000000002"
    assert opened == ["whatsapp://send?phone=919000000002&text=Hello"]


# --- The send flow -------------------------------------------------------------------

def test_compose_then_ask_then_send_exactly_once(world):
    agent, model, drafted, sent, _ = world
    events = say(agent, "send your introduction to testa on whatsapp")
    assert model.calls, "the message must be written by the model first"
    assert "your introduction" in model.calls[0][-1]["content"]
    text = model.text
    assert drafted == [f"whatsapp://send?phone=919000000001&text={messaging.quote(text)}"]
    assert {"type": "approval", "kind": "whatsapp_send"} in events
    asked = spoken(events)
    assert text in asked and "send it" not in asked.lower() and "yes" not in asked.lower()
    assert sent == []

    events = say(agent, "Send it")
    assert sent == [("Testa", "919000000001", text)]
    assert "Sent to Testa" in spoken(events)

    # A repeated yes can never send twice.
    say(agent, "yes")
    say(agent, "send the message")
    assert len(sent) == 1


@pytest.mark.parametrize("answer", ["yes", "yes, send it", "Okay send it now", "go ahead", "Friday, send it"])
def test_approval_phrases_send(world, answer):
    agent, _, _, sent, _ = world
    say(agent, "send hi to testa on whatsapp")
    say(agent, answer)
    assert len(sent) == 1


@pytest.mark.parametrize("answer", ["no", "cancel", "don't send it"])
def test_no_cancels(world, answer):
    agent, _, _, sent, _ = world
    say(agent, "send hi to testa on whatsapp")
    assert "not sent" in spoken(say(agent, answer))
    say(agent, "yes")
    assert sent == []


def test_anything_else_withdraws_the_pending_send(world):
    agent, _, _, sent, _ = world
    say(agent, "send hi to testa on whatsapp")
    say(agent, "send it to Rahul instead")
    say(agent, "yes")
    assert sent == []


def test_an_expired_approval_does_not_send(world, monkeypatch):
    agent, _, _, sent, _ = world
    say(agent, "send hi to testa on whatsapp")
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + brain._SEND_SECONDS + 5)
    assert "did not send" in spoken(say(agent, "yes"))
    assert sent == []


def test_unverified_draft_is_left_for_the_user(world, monkeypatch):
    agent, _, _, sent, _ = world
    monkeypatch.setattr(messaging, "prepare_send", lambda *a: {"ready": False, "reason": "WhatsApp is not in front."})
    events = say(agent, "send hi to testa on whatsapp")
    assert not any(e["type"] == "approval" for e in events)
    assert "press Return" in spoken(events)
    say(agent, "yes")
    assert sent == []


# --- On-screen checks before Return ----------------------------------------------------

class Screen:
    """Stands in for the Swift helper. Records every key and typed text."""

    def __init__(self, front=True, value="Hello", header="Testa", role="AXTextArea", search=False):
        self.front, self.value, self.header, self.role, self.search = front, value, header, role, search
        self.keys, self.typed = [], []

    def helper(self, command, **payload):
        if command == "status":
            return {"success": True, "trusted": True}
        if command == "windows":
            return {"success": True, "windows": [{"app": "WhatsApp", "pid": 7}], "front_pid": 7 if self.front else 1}
        if command == "field_matches":
            norm = " ".join(payload["text"].split())
            return {"success": True, "role": self.role, "secure": False, "search": self.search,
                    "matches": self.value == norm,
                    "empty": self.value == "", "x": 600, "y": 700, "w": 400, "h": 30}
        if command == "elements":
            return {"success": True, "elements": [
                {"role": "AXStaticText", "label": "Someone Else", "x": 150, "y": 100},   # chat list
                {"role": "AXStaticText", "label": self.header, "x": 600, "y": 60}]}     # header
        if command == "key":
            self.keys.append(payload["keys"])
            if payload["keys"] == "return":
                self.value = ""
            return {"success": True}
        if command == "type":
            self.typed.append(payload["text"])
            self.value = payload["text"]
            return {"success": True}
        raise AssertionError(command)


@pytest.fixture
def screen(monkeypatch):
    fake = Screen()
    monkeypatch.setattr(hands, "_helper", fake.helper)
    monkeypatch.setattr(hands, "_check_still_wanted", lambda: None)
    return fake


def test_return_is_pressed_only_when_everything_checks_out(screen):
    assert messaging.send_prepared("Testa", "919000000001", "Hello")["sent"] is True
    assert screen.keys == ["return"]


@pytest.mark.parametrize("change", [
    {"front": False}, {"value": "Hello plus something the user typed"}, {"header": "Someone Else"},
    {"role": "AXTextField", "value": "other"}, {"role": "AXButton"},
    {"role": "AXTextField", "search": True},          # the chat-list search box
])
def test_any_doubt_leaves_the_draft_unsent(screen, change):
    for key, value in change.items():
        setattr(screen, key, value)
    result = messaging.send_prepared("Testa", "919000000001", "Hello")
    assert result["sent"] is False and screen.keys == []


def test_a_number_in_the_header_identifies_an_unsaved_chat(screen):
    screen.header = "+91 90000 00001"
    assert messaging.send_prepared("+919000000001", "919000000001", "Hello")["sent"] is True


def test_old_text_in_the_box_is_replaced(screen):
    screen.value = "half-written old draft"
    assert messaging.prepare_send("Testa", "919000000001", "Hello")["ready"] is True
    assert screen.keys == ["cmd+a"] and screen.typed == ["Hello"]


def test_generic_return_in_whatsapp_is_still_refused(monkeypatch):
    monkeypatch.setattr(hands, "_require_permission", lambda: None)
    monkeypatch.setattr(hands, "target", lambda app="": {"app": "WhatsApp", "pid": 7})
    monkeypatch.setattr(hands, "_helper", lambda *a, **k: {"focused": {}})
    monkeypatch.setattr(hands, "_act", lambda *a, **k: pytest.fail("Return must not be pressed"))
    assert hands.press_keys("return", "WhatsApp", approved=True)["success"] is False


# --- Contacts ----------------------------------------------------------------------

@pytest.mark.parametrize("said,name,number", [
    ("save Testa's number as 90000 00003", "Testa", "90000 00003"),
    ("Testa's number is nine zero double zero zero zero zero zero zero four", "Testa",
     "nine zero double zero zero zero zero zero zero four"),
    ("save +91 90000 00005 as Ravi Kumar", "Ravi Kumar", "+91 90000 00005"),
])
def test_contact_numbers_are_understood(said, name, number):
    assert router.fast_intents(said, [], APPS) == [{"tool": "save_contact", "args": {"name": name, "number": number}}]


def test_saved_contacts_persist_and_update(private_data_dir, monkeypatch):
    monkeypatch.setattr(messaging, "news_region", lambda: "IN")
    first = messaging.save_contact("testa", "nine zero double zero zero zero zero zero zero four")
    assert first["success"] and first["number"] == "+919000000004"
    assert messaging.save_contact("Testa", "90000 00006")["message"].startswith("Updated")
    saved = json.loads((private_data_dir / "contacts.json").read_text())
    assert saved == {"Testa": "+919000000006"}
    assert messaging.saved_contacts() == {"Testa": "+919000000006"}
    assert not messaging.save_contact("Testa", "12")["success"]


def test_saved_names_lead_the_speech_vocabulary(monkeypatch):
    import bridge
    monkeypatch.setattr(bridge, "saved_contacts", lambda: {"Zorvath": "+1", "kilnara": "+2"})
    vocabulary = bridge._speech_vocabulary()
    assert "Zorvath" in vocabulary and "Kilnara" in vocabulary


# --- Memory --------------------------------------------------------------------------

def test_old_memory_file_is_read_and_backed_up(tmp_path):
    path = tmp_path / "memory.json"
    old = [{"fact": f"Old fact number {i}", "saved": "2025-01-01"} for i in range(60)]
    path.write_text(json.dumps(old))
    store = MemoryStore(path)
    assert len(store.all()) == 60
    store.add("My sister is Priya")
    assert json.loads(path.with_suffix(".json.bak").read_text()) == old
    assert len(store.all()) == 61, "nothing may be dropped (the old cap was 50)"
    assert all("entities" in f for f in json.loads(path.read_text()))


def test_newer_fact_replaces_the_one_it_contradicts(tmp_path):
    store = MemoryStore(tmp_path / "m.json")
    store.add("My favourite colour is blue")
    store.add("My favourite colour is green")
    assert store.facts() == ["My favourite colour is green"]


def test_recall_follows_one_hop_through_shared_names(tmp_path):
    store = MemoryStore(tmp_path / "m.json")
    for fact in ("My sister is Priya", "Priya lives in Pune", "I take my coffee black", "Ravi plays cricket"):
        store.add(fact)
    found = store.relevant("where does my sister live?")
    assert found[:2] == ["My sister is Priya", "Priya lives in Pune"] or set(found[:2]) == {
        "My sister is Priya", "Priya lives in Pune"}
    assert "Ravi plays cricket" not in found
    assert "priya" in entities_of("Priya lives in Pune")


def test_forget_by_meaning_and_keep_it_out_of_recalled_chat(tmp_path):
    store = MemoryStore(tmp_path / "m.json")
    store.add("My sister is called Priya")
    assert store.forget("about my sister") == ["My sister is called Priya"]
    assert store.is_forgotten("User: my sister is called Priya / You: noted")
    store.add("My sister is called Priya")       # learning it again lifts the block
    assert not store.is_forgotten("my sister is called Priya")


@pytest.mark.parametrize("said,fact", [
    ("My sister's name is Priya", "My sister's name is Priya"),
    ("by the way, I live in Hyderabad", "I live in Hyderabad"),
    ("I work at a bakery", "I work at a bakery"),
    ("I'm allergic to peanuts", "I'm allergic to peanuts"),
])
def test_facts_said_in_passing_are_kept(said, fact):
    assert router.casual_fact(said) == fact


@pytest.mark.parametrize("said", [
    "I'm tired", "I think it'll rain", "my laptop is slow today", "what is my sister's name?",
    "I am going to the gym", "my phone is ringing right now",
])
def test_passing_remarks_are_not_kept(said):
    assert router.casual_fact(said) is None


@pytest.mark.parametrize("said,call", [
    ("what do you remember about me", ("recall", {})),
    ("What do you know about me?", ("recall", {})),
    ("what do you remember about Priya", ("recall", {"topic": "Priya"})),
    ("what do you know about my sister", ("recall", {"topic": "my sister"})),
    ("forget that I like tea", ("forget", {"keyword": "I like tea"})),
    ("forget everything", ("forget_all", {})),
    ("change my favourite colour to green", ("remember", {"fact": "My favourite colour is green"})),
    ("remember that Ravi's birthday is in May", ("remember", {"fact": "Ravi's birthday is in May"})),
])
def test_memory_requests_are_instant(said, call):
    found = router.fast_intents(router.clean_request(said), [], APPS)
    assert found and (found[0]["tool"], found[0]["args"]) == call


def test_what_do_you_know_about_the_world_is_not_memory():
    assert router.fast_intents("what do you know about the Eiffel Tower", [], APPS) is None


def test_memory_conversation_end_to_end(world, monkeypatch):
    from agent import web

    async def no_web(*args, **kwargs):
        raise AssertionError("no web search here")

    monkeypatch.setattr(web, "gather", no_web)
    agent, model, _, _, memory = world
    say(agent, "My sister's name is Priya")
    assert memory.facts() == ["My sister's name is Priya"]
    for n in range(10):
        say(agent, f"tell me a fun idea number {n}")
    events = say(agent, "what is my sister's name?")
    assert any(e.get("route") == "chat" for e in events)
    assert "My sister's name is Priya" in model.calls[-1][-1]["content"]
    assert "Priya" in spoken(say(agent, "what do you remember about me"))
    say(agent, "forget my sister's name")
    assert memory.facts() == []
    assert "not saved anything" in spoken(say(agent, "what do you remember"))


def test_forget_everything_needs_a_yes(world):
    agent, _, _, _, memory = world
    memory.add("I live in Pune")
    events = say(agent, "forget everything")
    assert {"type": "approval", "kind": "memory_wipe"} in events and memory.facts()
    say(agent, "Friday, confirm")
    assert memory.facts() == []


def test_older_parts_of_the_chat_are_recalled(world, monkeypatch):
    from agent import web

    async def no_web(*args, **kwargs):
        raise AssertionError("this must be answered from the conversation, not the web")

    monkeypatch.setattr(web, "gather", no_web)
    agent, model, _, _, _ = world
    say(agent, "let's plan the Zanzibar holiday budget, about two lakh rupees")
    for n in range(8):
        say(agent, f"tell me a short story number {n}")
    say(agent, "how much was the Zanzibar holiday budget we discussed?")
    assert "Zanzibar holiday budget" in model.calls[-1][-1]["content"]
    assert "Earlier in this conversation" in model.calls[-1][-1]["content"]


# --- Query processor: what is being searched for --------------------------------------

@pytest.mark.parametrize("said,kind,subject", [
    ("search Testa", "contact", "Testa"),
    ("find Testa's number", "contact", "Testa"),
    ("search the budget pdf", "file", "budget pdf"),
    ("find report.docx", "file", "report.docx"),
    ("search for the app Spotify", "app", "Spotify"),
    ("search who won the cricket match", "question", "who won the cricket match"),
    ("search quantum computing", "topic", "quantum computing"),
    ("search Testa on the web", "topic", "Testa"),
])
def test_search_targets(said, kind, subject):
    assert router.search_target(said, ["Testa"], APPS) == {"kind": kind, "subject": subject}


# Acceptance table: utterance -> the tool or route Friday picks, without the model.
ACCEPTANCE = [
    ("send your introduction to testa on whatsapp", "whatsapp_message"),
    ("send hi to testa on whatsapp", "whatsapp_message"),
    ("save Testa's number as 90000 00003", "save_contact"),
    ("what is Testa's number", "find_contact"),
    ("search Testa", "find_contact"),
    ("find my resume", "search_files"),
    ("search the budget pdf", "search_files"),
    ("open my resume", "open_file"),
    ("search for the app Spotify", "open_application"),
    ("what do you remember about me", "recall"),
    ("forget that I like tea", "forget"),
    ("search who won the cricket match", "search"),
    ("search quantum computing", "search"),
    ("what's the weather in Pune", "weather"),
]


@pytest.mark.parametrize("said,expected", ACCEPTANCE)
def test_utterance_to_tool_table(said, expected, tmp_path, monkeypatch):
    monkeypatch.setattr(router, "installed_apps", lambda fresh=False: APPS)
    monkeypatch.setattr(messaging, "saved_contacts", lambda: {"Testa": "+919000000001"})
    chosen = []
    agent = brain.Brain(client=Writer(), registry_factory=forbidden, runtime_factory=forbidden,
                        conversations=ConversationStorage(tmp_path / "c.db"), tasks=NoTasks(), approvals=None,
                        facts=[], protocols=[], system_prompt="", memory=MemoryStore(tmp_path / "m.json"))

    def recorder(kind):
        async def handler(request, conv, said="", *args, calls=None, **kwargs):
            if kind == "instant":
                found = calls or router.fast_intents(request, [], APPS) or []
                chosen.extend(c["tool"] for c in found)
            else:
                chosen.append(kind)
            yield {"type": "route", "route": kind}
        return handler

    for kind in ("instant", "act", "chat", "search", "news", "weather", "compose", "operate"):
        setattr(agent, f"_{kind}", recorder(kind))
    say(agent, said, conv=f"t-{abs(hash(said))}")
    assert chosen[:1] == [expected]


def test_several_matching_files_are_offered_not_guessed(monkeypatch, tmp_path):
    paths = [tmp_path / "budget 2025.pdf", tmp_path / "budget draft.pdf"]
    for p in paths:
        p.write_text("x")
    opened = []
    monkeypatch.setattr(files, "search_files", lambda **k: files._last_results.__setitem__(slice(None), paths) or {
        "success": True, "count": 2, "by_contents": False,
        "files": [{"name": p.name, "folder": "Desktop"} for p in paths]})
    monkeypatch.setattr(files, "open_path", lambda p: opened.append(p) or {"success": True, "message": "Opening"})
    result = files.open_file("budget")
    assert result.get("choose") and opened == [] and "Which one" in result["message"]
    assert files.open_file("budget draft") and opened == [paths[1]]


def test_voice_is_warmed_without_playing_anything(monkeypatch):
    import sys
    import types

    import bridge

    spoken_text = []

    class FakeTTS:
        model = object()

        def stream_pcm(self, text, stop):
            spoken_text.append(text)
            yield b"\0\0"

    class FakeSTT:
        def __init__(self, model_name):
            self.model = object()

    monkeypatch.setitem(sys.modules, "voice.tts", types.SimpleNamespace(TextToSpeechEngine=FakeTTS))
    monkeypatch.setitem(sys.modules, "voice.stt", types.SimpleNamespace(SpeechToTextEngine=FakeSTT))
    monkeypatch.setattr(bridge, "_tts_engine", None)
    monkeypatch.setattr(bridge, "_stt_engine", None)
    asyncio.run(bridge._warm_voice())
    assert isinstance(bridge._tts_engine, FakeTTS) and isinstance(bridge._stt_engine, FakeSTT)
    assert spoken_text == ["Ready."]


def test_written_messages_are_cleaned_before_typing():
    assert brain._clean_written("Thanks for today!\nBest, [Name]") == "Thanks for today!"
    assert brain._clean_written("</think>Here is the message: \"Hi there\"") == "Hi there"
    assert len(brain._clean_written("word " * 200)) <= 400


def test_a_different_person_with_the_same_first_name_is_refused(screen):
    screen.header = "Ravi Shankar"
    assert messaging.send_prepared("Ravi Kumar", "919000000001", "Hello")["sent"] is False
    assert screen.keys == []


def test_text_is_never_typed_into_the_search_box(screen):
    screen.role, screen.search, screen.value = "AXTextField", True, "something"
    assert messaging.prepare_send("Testa", "919000000001", "Hello")["ready"] is False
    assert screen.keys == [] and screen.typed == []


def test_region_override_decides_the_country_code(monkeypatch):
    class Done:
        stdout = "en_US@rg=inzzzz"
    monkeypatch.setattr(messaging.subprocess, "run", lambda *a, **k: Done())
    assert messaging.phone_region() == "IN"
    assert messaging.international_number("98765 43210") == "919876543210"
    assert not messaging.has_country_code("98765 43210") and messaging.has_country_code("+1 415 555 0100")


def test_a_number_without_country_code_is_read_back(world, monkeypatch):
    agent, _, _, _, _ = world
    monkeypatch.setattr(messaging, "saved_contacts", lambda: {"Testa": "90000 00001"})
    monkeypatch.setattr(messaging, "phone_region", lambda: "IN")
    events = say(agent, "send hi to testa on whatsapp")
    assert "at plus 9 1 9 0 0 0 0 0 0 0 0 1" in spoken(events)


def test_two_approvals_racing_send_once(world):
    agent, _, _, sent, _ = world
    say(agent, "send hi to testa on whatsapp")
    held = brain._pending_send.pop("c1")

    async def both():
        first = [e async for e in agent._send_approved(held, "c1", "yes")]
        second = [e async for e in agent._send_approved(held, "c1", "yes")]
        return first, second

    _, second = asyncio.run(both())
    assert len(sent) == 1 and "did not send" in spoken(second)


def test_turns_just_out_of_view_are_still_recalled(world, monkeypatch):
    from agent import web

    async def fake_weather(city, tomorrow=False):
        return {"success": True, "text": "Sunny."}

    monkeypatch.setattr(web, "weather", fake_weather)
    agent, model, _, _, _ = world
    say(agent, "let's plan the Zanzibar holiday budget, about two lakh rupees")
    say(agent, "tell me a short story about a cat")
    say(agent, "what's the weather in Pune")
    say(agent, "what was the Zanzibar holiday budget we discussed?")
    assert "two lakh" in model.calls[-1][-1]["content"]


@pytest.mark.parametrize("said,about_chat", [
    ("what was the budget we discussed?", True), ("what did I tell you about my trip", True),
    ("what was the score earlier today", False), ("play that song again", False),
])
def test_questions_about_the_chat(said, about_chat):
    assert router.asks_about_chat(said) is about_chat


# --- Review findings (regressions) ---------------------------------------------------------

@pytest.mark.parametrize("answer", [
    "um, send it", "no, send it", "wait, send it", "never mind, send it", "actually, send it", "can you send it",
    "forget that, send it", "I want you to send it", "No. Yes.", "no, yes", "good, sure", "no, ok", "Okay. No.",
])
def test_only_a_plain_approval_sends(world, answer):
    agent, _, _, sent, _ = world
    say(agent, "send hi to testa on whatsapp")
    say(agent, answer)
    say(agent, "yes")          # the pending send is gone either way
    assert sent == []


@pytest.mark.parametrize("answer", ["no, send it", "wait, send it", "never mind, send it", "no, yes"])
def test_a_leading_refusal_cancels(world, answer):
    agent, _, _, _, _ = world
    say(agent, "send hi to testa on whatsapp")
    assert "not sent" in spoken(say(agent, answer))


@pytest.mark.parametrize("header,bubble,contact", [
    ("Someone Else", "Testa will join at 5", "Testa"),      # name only in a message bubble
    ("Testa Family", None, "Testa"),                         # a longer title is someone else
    ("Samantha", None, "Sam"),
    ("Someone Else", "call 90000 00001", "Testa"),           # number only in a bubble
])
def test_only_the_chat_title_identifies_the_chat(screen, monkeypatch, header, bubble, contact):
    screen.header, screen.value = header, "my own half draft"
    real = screen.helper

    def helper(command, **payload):
        result = real(command, **payload)
        if command == "elements" and bubble:
            result["elements"].append({"role": "AXStaticText", "label": bubble, "x": 600, "y": 300})
        return result

    monkeypatch.setattr(hands, "_helper", helper)
    assert messaging.prepare_send(contact, "919000000001", "Hello")["ready"] is False
    assert messaging.send_prepared(contact, "919000000001", "Hello")["sent"] is False
    # Another chat's draft is never touched.
    assert screen.keys == [] and screen.typed == [] and screen.value == "my own half draft"


def test_no_title_found_means_no_send(screen, monkeypatch):
    real = screen.helper
    monkeypatch.setattr(hands, "_helper", lambda c, **p: {"success": True, "elements": []} if c == "elements"
                        else real(c, **p))
    assert messaging.send_prepared("Testa", "919000000001", "Hello")["sent"] is False and screen.keys == []


def test_a_stop_during_the_checks_withdraws_the_offer(world, monkeypatch):
    agent, _, _, sent, _ = world
    monkeypatch.setattr(messaging, "prepare_send", lambda *a: hands.halt() or {"ready": True})
    events = say(agent, "send hi to testa on whatsapp")
    assert not any(e["type"] == "approval" for e in events)
    say(agent, "yes")
    assert sent == []


@pytest.mark.parametrize("phrase", ["forget about it", "forget that", "Forget about that", "forget it",
                                    "forget the last message"])
def test_vague_forget_deletes_nothing(world, phrase):
    agent, _, _, _, memory = world
    for fact in ("My city is Pune", "I like writing", "My sister is Priya", "I live in Hyderabad"):
        memory.add(fact)
    reply = spoken(say(agent, phrase))
    assert len(memory.facts()) == 4 and "which fact" in reply.lower()


def test_forget_matches_whole_words_and_asks_when_several(world):
    agent, _, _, _, memory = world
    for fact in ("I like tea", "Tealeaf is my cafe", "My tea mug is blue"):
        memory.add(fact)
    assert memory.matching("tea") == ["I like tea", "My tea mug is blue"]
    events = say(agent, "forget about tea")
    assert {"type": "approval", "kind": "memory_forget"} in events and len(memory.facts()) == 3
    say(agent, "Friday, confirm")
    assert memory.facts() == ["Tealeaf is my cafe"]


@pytest.mark.parametrize("old,said", [
    ("My sister is Priya", "my sister is a doctor"), ("My friend is Ravi", "My friend is coming over"),
    ("My dog is Bruno", "my dog is sick"), ("My boss is Anil", "my boss is annoying"),
    ("My favourite colour is blue", "my favourite colour is green"),
])
def test_remarks_in_passing_never_overwrite(world, old, said):
    agent, _, _, _, memory = world
    memory.add(old)
    say(agent, said)
    assert old in memory.facts()


def test_explicit_change_still_replaces(world):
    agent, _, _, _, memory = world
    memory.add("My favourite colour is blue")
    say(agent, "change my favourite colour to green")
    assert memory.facts() == ["My favourite colour is green"]


@pytest.mark.parametrize("said,tool", [
    ("I hate this song, skip it", "media_control"),
    ("I love this song, turn it up", "change_volume"),
    ("I prefer dark mode, turn it on", "set_dark_mode"),
])
def test_an_opinion_before_a_command_runs_the_command(said, tool):
    request = router.drop_opinion(router.clean_request(said))
    assert router.fast_intents(request, [], APPS)[0]["tool"] == tool
    assert router.casual_fact(said) is None


@pytest.mark.parametrize("said", [
    "tell me a random number", "what's a prime number", "find the serial number", "what is the emergency number",
    "what is my phone number", "remember this", "remember when we went to Goa",
])
def test_not_contacts_and_not_memories(said):
    found = router.fast_intents(router.clean_request(said), [], APPS) or []
    assert not any(c["tool"] in ("find_contact", "save_contact", "remember") for c in found)


def test_forget_everything_leaves_no_trace(world):
    agent, _, _, _, memory = world
    path = memory.path
    path.write_text(json.dumps([{"fact": "A secret about Zorvath", "saved": "2025-01-01"}]))
    memory.add("Another fact")       # makes memory.json.bak
    memory.forget("Another fact")    # makes a keyword trace
    assert path.with_suffix(".json.bak").exists()
    say(agent, "forget everything")
    say(agent, "Friday, confirm")
    leftovers = " ".join(p.read_text() for p in path.parent.iterdir() if p.name.startswith("memory"))
    assert memory.facts() == [] and "Zorvath" not in leftovers and "another" not in leftovers.lower()
    assert not path.with_suffix(".json.bak").exists()
