"""Turkish date and time text for emails."""

import json
from datetime import datetime
from functools import cache
from zoneinfo import ZoneInfo

from app.modules.notifications.service import TEMPLATE_DIR


@cache
def _calendar() -> dict[str, list[str]]:
    calendar: dict[str, list[str]] = json.loads(
        (TEMPLATE_DIR / "calendar_tr.json").read_text(encoding="utf-8")
    )
    return calendar


def format_local_time(moment: datetime, timezone: str) -> str:
    """Render a moment on the clock of `timezone`, e.g. "4 Ocak 2027 Pazartesi, 14:30"."""
    local = moment.astimezone(ZoneInfo(timezone))
    calendar = _calendar()
    month = calendar["months"][local.month - 1]
    weekday = calendar["weekdays"][local.weekday()]
    return f"{local.day} {month} {local.year} {weekday}, {local:%H:%M}"
