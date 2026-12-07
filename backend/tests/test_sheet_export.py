"""Велика Google-таблиця: понад 10 МБ Drive не експортує xlsx, тоді — Sheets API."""

import asyncio

import httpx
import pytest

from src.ingestion.readers import GSHEET, READERS
from src.ingestion.sheets import sheet_text, values_xlsx


def refused(reason: str) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://drive/export")
    body = {"error": {"code": 403, "errors": [{"reason": reason}]}}
    response = httpx.Response(403, json=body, request=request)
    return httpx.HTTPStatusError("403", request=request, response=response)


class FakeDrive:
    def __init__(self, reason: str):
        self.reason, self.asked = reason, []

    async def export(self, file_id, mime):
        self.asked.append("export")
        raise refused(self.reason)

    async def sheet_values(self, file_id):
        self.asked.append("sheets")
        return [
            ("Номінації", [["Кандидат", "Посада"], ["Оля", "Президент"]]),
            ("Голоси", [["Кандидат", "За"], ["Оля", "12"]]),
        ]


def test_too_large_sheet_is_read_through_sheets_api():
    drive = FakeDrive("exportSizeLimitExceeded")
    blob = asyncio.run(READERS[GSHEET].fetch(drive, "f"))  # pyright: ignore[reportArgumentType]
    assert drive.asked == ["export", "sheets"]
    text, pages = sheet_text(blob)
    assert pages == 0
    assert "## Аркуш «Номінації»" in text and "Оля — Посада: Президент" in text
    assert "## Аркуш «Голоси»" in text


def test_owner_blocked_export_is_not_bypassed():
    drive = FakeDrive("cannotExportFile")
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(READERS[GSHEET].fetch(drive, "f"))  # pyright: ignore[reportArgumentType]
    assert drive.asked == ["export"]


def test_values_keep_text_openpyxl_would_reject_or_drop():
    blob = values_xlsx(
        [
            (
                "Відповіді: форма/1",
                [["Ім'я", "Коментар"], ["Оля", "=)"], ["Петро", "ок\x0bдалі"]],
            )
        ]
    )
    text, _ = sheet_text(blob)
    assert "«Відповіді  форма 1»" in text
    assert "Оля — Коментар: =)" in text
    assert "Петро — Коментар: ок далі" in text


def test_book_without_sheets_and_odd_titles():
    assert sheet_text(values_xlsx([])) == ("", 0)
    long = "Відповіді\x0bформи за осінній семестр 2026 року"
    text, _ = sheet_text(values_xlsx([(long, [["Ім'я", "Коментар"], ["Оля", "так"]])]))
    assert "## Аркуш «Відповіді форми за осінній семе»" in text
