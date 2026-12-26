import re
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

KYIV = ZoneInfo("Europe/Kyiv")

_DATE = re.compile(r"(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?")


def local_time(moment: datetime) -> str:
    return moment.astimezone(KYIV).strftime("%Y-%m-%d %H:%M")


def period_edge(value: Any, end: bool) -> datetime | None:
    """`2019`, `2019-09` чи `2019-09-15` за Києвом: початок цього періоду, а
    для `end` — перша мить після нього, щоб `date_to=2019` охоплював увесь рік."""
    text = str(value or "").strip()
    if not text:
        return None
    match = _DATE.fullmatch(text)
    try:
        if match is None:
            raise ValueError
        year, month, day = (int(x) if x else None for x in match.groups())
        if day is not None:
            first = date(year, month, day)  # type: ignore[arg-type]
            after = first + timedelta(days=1)
        elif month is not None:
            first = date(year, month, 1)
            after = date(year + month // 12, month % 12 + 1, 1)
        else:
            first, after = date(year, 1, 1), date(year + 1, 1, 1)
    except (ValueError, OverflowError):
        raise ValueError(
            f"дата «{text}» не розпізнана: потрібно 2019, 2019-09 або 2019-09-15"
        ) from None
    day_ = after if end else first
    return datetime(day_.year, day_.month, day_.day, tzinfo=KYIV)
