"""Тижневий звіт: упізнавання людини в тексті, списки, розклад і межі доступу."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from src import digest
from src.repository import access

NOW = datetime(2026, 12, 21, 9, tzinfo=UTC)  # понеділок, 11:00 за Києвом


def member(first, last, **extra):
    return {"first_name": first, "last_name": last, "state": "Active", **extra}


@pytest.mark.parametrize(
    ("last_name", "forms"),
    [
        ("Вигаданський", ["вигаданського", "вигаданським", "вигаданська"]),
        ("Вигаданська", ["вигаданської", "вигаданську"]),
        ("Вигадка", ["вигадки", "вигадці", "вигадкою"]),
        ("Зразченко", ["зразченка", "зразченком"]),
        ("Зразковець", ["зразковця", "зразковцем"]),
        ("Приклад", ["прикладу", "прикладом"]),
        ("Чудій", ["чудія", "чудієм"]),
        ("Д'якончук", ["дякончука"]),
        ("Перша-Другова", ["другової"]),
    ],
)
def test_surname_is_found_in_other_cases(last_name, forms):
    assert set(forms) <= digest.surname_forms(last_name)


def test_surname_must_be_capitalized_and_whole_word():
    who = member("Тарас", "Соболь")
    person = digest.Person(who, [who])
    assert person.find("дякую Соболю за залу") == 6
    assert person.find("хутро соболя") is None
    assert person.find("Соболєвський теж був") is None


def test_namesake_needs_the_first_name_nearby():
    who = member("Тарас", "Зразченко")
    person = digest.Person(who, [who, member("Ольга", "Зразченко")])
    assert person.find("Ольга Зразченко веде збори") is None
    assert person.find("питай Зразченка") is None
    assert person.find("питай Зразченка Тараса") == 6


def test_surname_equal_to_a_first_name_needs_the_first_name():
    who = member("Тарас", "Лев")
    person = digest.Person(who, [who, member("Лев", "Приклад")])
    assert person.find("Лев Приклад прийшов") is None
    assert person.find("Тарас Лев прийшов") == 6


def test_nick_is_found_in_lowercase():
    who = member("Тарас", "Приклад", telegram_username="Fake_Nick")
    assert digest.Person(who, [who]).find("пиши @fake_nick") == 6


def test_list_of_members_is_not_a_mention():
    people = [f"{chr(0x410 + i)}зразченко" for i in range(digest.CROWD + 1)]
    forms = [digest.surname_forms(name) for name in people]
    assert digest.crowded(", ".join(people), forms)
    assert not digest.crowded(", ".join(people[1:]), forms)


def test_snippet_drops_markup_and_cut_tags():
    text = '<div style="x">**Тарас**\n\nПриклад</div> веде'
    assert digest.snippet(text, text.index("Приклад")) == "Тарас / Приклад веде"


def test_slot_is_monday_morning_in_kyiv():
    slot = digest.last_slot(NOW)
    assert slot.astimezone(UTC) == datetime(2026, 12, 21, 8, tzinfo=UTC)
    before = digest.last_slot(NOW - timedelta(hours=2))
    assert before.astimezone(UTC) == datetime(2026, 12, 14, 8, tzinfo=UTC)


def test_nothing_is_due_long_after_the_slot():
    # Без запиту до бази: пізніше вікна звіт чекає наступного тижня.
    assert asyncio.run(digest.next_due(None, NOW + digest.SEND_WINDOW)) is None


def document(title, text, scope, url="https://docs.google.com/document/d/x"):
    return SimpleNamespace(title=title, text=text, scope=scope, url=url)


@pytest.fixture
def report(monkeypatch):
    """`build` на вигаданих листах і документах; повертає, чим його кликали."""
    who = member(
        "Тарас",
        "Приклад",
        email="taras@example.com",
        current_positions=["CR Responsible of BEST::CTF 2027"],
    )
    calls = {}

    async def caller(_db, _mongo, _user):
        return calls.get("member", who), ["general", "ctf"]

    async def letters(_db, _since, _until):
        def letter(subject, text, sender):
            return SimpleNamespace(
                subject=subject, text=text, from_email=sender, message_id=subject
            )

        return [
            (letter("Збори", "Чекаємо всіх", "a@example.com"), 0),
            (letter("Команда", "Вітаємо: Тарас Приклад", "a@example.com"), 3),
            (letter("Мій лист", "Тарас Приклад", "Taras@example.com"), 0),
        ]

    async def docs(_db, scopes, _since, _until):
        calls["scopes"] = scopes
        sheet = "https://docs.google.com/spreadsheets/d/y"
        return [
            document("Мінетси", "Тарас Приклад робить сайт", "general"),
            document("Правила", "Без імен", "general"),
            document("Форма", "Тарас Приклад", "ctf", url=sheet),
        ]

    async def execute(_stmt):
        return SimpleNamespace(tuples=lambda: [("ctf", "BEST Lviv - CTF")])

    async def directory():
        return [who]

    monkeypatch.setattr(access, "caller", caller)
    monkeypatch.setattr(digest.mail, "first_letters", letters)
    monkeypatch.setattr(digest, "new_documents", docs)

    def run(**overrides):
        calls.update(overrides)
        db = SimpleNamespace(execute=execute)
        mongo = SimpleNamespace(directory=directory)
        return asyncio.run(digest.build(db, mongo, None, NOW)), calls

    return run


def test_report_searches_only_allowed_scopes(report):
    _, calls = report()
    assert calls["scopes"] == ["general", "ctf"]


def test_report_marks_letters_and_skips_tables_and_own_letters(report):
    data, _ = report()
    assert [(x["subject"], x["mentioned"]) for x in data["letters"]] == [
        ("Команда", True),
        ("Мій лист", False),
        ("Збори", False),
    ]
    assert data["more_letters"] == 0
    assert [m["title"] for m in data["mentions"]] == ["Мінетси"]


def test_drive_of_the_current_position_goes_first(report):
    data, _ = report()
    assert [(d["name"], d["count"]) for d in data["drives"]] == [
        ("CTF", 1),
        ("Загальне", 2),
    ]


def test_no_report_for_someone_outside_the_directory(report):
    data, _ = report(member=None)
    assert data is None
