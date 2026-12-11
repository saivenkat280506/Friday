"""The user's own schedule: Calendar app events and FRIDAY's reminders, read only."""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from config.settings import settings
from storage.reminders import default_reminder_storage

# The window arrives as arguments and is never pasted into the script.
_EVENTS = """
function run(argv) {
  const from = new Date(Number(argv[0])), to = new Date(Number(argv[1])), found = [];
  const calendars = Application('Calendar').calendars();
  for (const calendar of calendars) {
    const events = calendar.events.whose({_and: [{startDate: {_greaterThan: from}}, {startDate: {_lessThan: to}}]})();
    for (const e of events) found.push({title: e.summary(), start: e.startDate().getTime()});
  }
  return JSON.stringify(found);
}
"""


def _calendar_events(start: datetime, end: datetime) -> Optional[List[Dict[str, Any]]]:
    """Events starting in the window, or None if Calendar could not be read."""
    window = [str(int(moment.timestamp() * 1000)) for moment in (start, end)]
    try:
        res = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", _EVENTS, *window],
                             capture_output=True, text=True, timeout=45, check=False)
        return sorted(json.loads(res.stdout), key=lambda e: e["start"]) if res.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _when(moment: datetime) -> str:
    return f"{moment.strftime('%A')} at {moment.strftime('%I:%M %p').lstrip('0')}"


def show_schedule(day: str = "week") -> Dict[str, Any]:
    """What is coming up today, tomorrow or in the next seven days."""
    now = datetime.now().astimezone()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start, end, label = {
        "today": (now, midnight + timedelta(days=1), "for the rest of today"),
        "tomorrow": (midnight + timedelta(days=1), midnight + timedelta(days=2), "tomorrow"),
    }.get(day, (now, midnight + timedelta(days=8), "in the next seven days"))
    title = settings.user_title
    events = _calendar_events(start, end)
    if events is None:
        parts = [f"I couldn't read your Calendar app, {title}. Allow FRIDAY to control Calendar in "
                 "System Settings, under Privacy and Security, Automation."]
    elif events:
        listed = "; ".join(f"{e['title']}, {_when(datetime.fromtimestamp(e['start'] / 1000))}" for e in events[:5])
        more = f" And {len(events) - 5} more." if len(events) > 5 else ""
        parts = [f"Your Calendar app shows {listed}.{more}"]
    else:
        parts = [f"Your Calendar app shows nothing {label}, {title}."]
    due = []
    for reminder in default_reminder_storage.list_reminders(status="pending"):
        try:
            moment = datetime.fromisoformat(str(reminder.due_time).replace("Z", "+00:00")).astimezone()
        except ValueError:
            continue
        if start <= moment < end:
            due.append(f"{reminder.reminder_text}, {_when(moment)}")
    if due:
        parts.append(f"Reminders: {'; '.join(due[:5])}.")
    return {"success": True, "message": " ".join(parts)}
