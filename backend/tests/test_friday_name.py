"""FRIDAY is both the assistant's name and a weekday: only the name is dropped."""
import pytest

from agent import router, sending
from voice.tts import prepare_for_speech


@pytest.mark.parametrize("spoken,cleaned", [
    ("Friday, open notes", "open notes"),
    ("Hey Friday what time is it", "what time is it"),
    ("what time is it, Friday", "what time is it"),
])
def test_the_name_is_dropped(spoken, cleaned):
    assert router.clean_request(spoken).lower().rstrip("?.!") == cleaned


@pytest.mark.parametrize("spoken", [
    "remind me to call mom on Friday",
    "what is the weather this Friday",
    "book a table for next Friday",
    "Friday is my day off",
])
def test_the_weekday_is_kept(spoken):
    assert "friday" in router.clean_request(spoken).lower()


def test_approval_said_with_the_name():
    assert sending.is_yes("Friday, confirm")


def test_the_name_is_said_as_a_word_and_the_weekday_is_unchanged():
    assert prepare_for_speech("I am FRIDAY.") == "I am Friday."
    assert prepare_for_speech("F.R.I.D.A.Y. online") == "Friday online"
    assert "on Friday" in prepare_for_speech("See you on Friday.")
