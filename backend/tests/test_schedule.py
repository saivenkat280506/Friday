import pytest

from agent import router
from tools import schedule


@pytest.mark.parametrize("said,day", [
    ("Okay, can you just tell me what are the meetings being scheduled for me?", "week"),
    ("what's on my calendar today", "today"),
    ("do I have any meetings tomorrow", "tomorrow"),
    ("what meetings do I have", "week"),
])
def test_own_schedule_questions_stay_on_this_mac(said, day):
    assert router.fast_intents(router.clean_request(said), [], apps=[]) == [
        {"tool": "show_schedule", "args": {"day": day}}]


@pytest.mark.parametrize("said", [
    "when is the next Fed meeting", "what meetings does Zoom support", "open Calendar",
])
def test_other_meeting_questions_are_not_the_diary(said):
    assert router.schedule_intent(router.clean_request(said)) is None


def test_events_are_read_out(monkeypatch):
    monkeypatch.setattr(schedule, "_calendar_events", lambda a, b: [{"title": "Standup", "start": 0}])
    assert "Standup" in schedule.show_schedule()["message"]


def test_unreadable_calendar_is_admitted(monkeypatch):
    monkeypatch.setattr(schedule, "_calendar_events", lambda a, b: None)
    assert "couldn't read your Calendar" in schedule.show_schedule("today")["message"]


def test_reply_is_the_schedule_itself():
    from agent.brain import describe_result
    result = {"success": True, "result": {"success": True, "message": "Nothing today."}}
    assert describe_result("show_schedule", {}, result) == "Nothing today."


@pytest.mark.parametrize("said,tool", [
    ("What are the system status?", "get_system_status"),
    ("what's my mac's status", "get_system_status"),
    ("Can you just tell me the CPU temperature?", "cpu_temperature"),
    ("what is the temperature of my laptop", "cpu_temperature"),
])
def test_readings_of_this_mac_are_not_searched(said, tool):
    assert router.fast_intents(router.clean_request(said), [], apps=[])[0]["tool"] == tool


@pytest.mark.parametrize("said", ["what is the temperature outside", "what is the CPU temperature limit of an M3"])
def test_other_temperature_questions_are_left_alone(said):
    calls = router.fast_intents(router.clean_request(said), [], apps=[]) or []
    assert "cpu_temperature" not in [c["tool"] for c in calls]
