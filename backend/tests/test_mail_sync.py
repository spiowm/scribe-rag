"""Синк нових листів розсилки зі скриньки бота (Gmail API)."""

import asyncio
import base64
from datetime import UTC, datetime

import httpx

from src.connectors.gmail import GmailConnector
from src.ingestion import mail_sync

GROUP = "List-Id: <best-lviv.googlegroups.com>\r\n"


def raw(message_id, *, refs="", date="Mon, 08 Dec 2026 10:00:00 +0200", head=GROUP):
    lines = [
        f"Message-ID: <{message_id}>",
        f"Date: {date}",
        "From: Петро <petro@example.com>",
        "Subject: [Call] Хелпери",
        'Content-Type: text/plain; charset="utf-8"',
        "Content-Transfer-Encoding: 8bit",
    ]
    if refs:
        lines += [f"In-Reply-To: <{refs.split()[-1]}>", f"References: {refs}"]
    return (head + "\r\n".join(lines) + "\r\n\r\nТекст листа.\r\n").encode()


def test_header_facts_reads_group_and_references_from_the_root():
    from_group, refs = mail_sync.header_facts(raw("b@x", refs="<root@x> <a@x>"))
    assert from_group
    assert refs == ["root@x", "a@x"]
    assert mail_sync.header_facts(raw("c@x", head=""))[0] is False


def test_query_asks_for_the_group_after_a_moment():
    since = datetime(2026, 12, 7, tzinfo=UTC)
    assert mail_sync.query(since) == (
        f"list:best-lviv.googlegroups.com after:{int(since.timestamp())}"
    )


def row(message_id):
    return {"message_id": message_id, "thread_id": message_id}


def test_threads_follow_known_letters_then_gmail():
    old, reply_to_old = row("old@x"), row("r1@x")
    new, reply_to_new, bare = row("n@x"), row("r2@x"), row("r3@x")
    items = [
        (old, [], "aa"),  # уже в архіві з Takeout
        (reply_to_old, ["old@x"], "aa"),
        (new, [], "ff"),
        (reply_to_new, ["n@x"], "ff"),
        (bare, [], "aa"),  # без посилань, той самий тред Gmail
    ]
    mail_sync.assign_threads(items, {"old@x": "17712"})
    assert old["thread_id"] == "17712"
    assert reply_to_old["thread_id"] == "17712"
    assert new["thread_id"] == "255" == reply_to_new["thread_id"]
    assert bare["thread_id"] == "17712"


class FakeGmail:
    def __init__(self, letters):
        self.letters = letters  # gmail id -> (raw, тред Gmail)
        self.queries = []

    async def list_ids(self, query):
        self.queries.append(query)
        return list(self.letters)

    async def get_raw(self, gmail_id):
        return self.letters[gmail_id]


class FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def test_sync_stores_group_letters_with_threads(monkeypatch):
    stored, index_calls = [], []

    async def newest_date(db):
        return datetime(2026, 12, 7, 12, tzinfo=UTC)

    async def threads_of(db, ids):
        assert {"a@x", "b@x", "old@x"} <= ids
        return {"old@x": "17712"}

    async def upsert_messages(db, rows):
        stored.extend(rows)
        return len(rows)

    async def index_letters(repo, since, until):
        index_calls.append(since)
        return {"letters": 1}

    monkeypatch.setattr(mail_sync, "async_session_maker", FakeSession)
    monkeypatch.setattr(mail_sync.mail_rows, "newest_date", newest_date)
    monkeypatch.setattr(mail_sync.mail_rows, "threads_of", threads_of)
    monkeypatch.setattr(mail_sync.mail_rows, "upsert_messages", upsert_messages)
    monkeypatch.setattr(mail_sync, "index_letters", index_letters)
    parse = mail_sync.parse_message

    def parse_or_fail(message):
        if b"bad@x" in message:
            raise LookupError("unknown encoding")
        return parse(message)

    monkeypatch.setattr(mail_sync, "parse_message", parse_or_fail)
    gmail = FakeGmail(
        {
            "g2": (
                raw("b@x", refs="<old@x>", date="Tue, 09 Dec 2026 10:00:00 +0200"),
                "aa",
            ),
            "g1": (raw("a@x"), "ff"),
            "g3": (raw("spam@x", head=""), "bb"),
            "g4": (raw("bad@x"), "cc"),
        }
    )
    stats = asyncio.run(mail_sync.sync(gmail, None, datetime.now(UTC)))

    assert stats == {
        "listed": 4,
        "stored": 2,
        "garbled": 0,
        "broken": 1,
        "foreign": 1,
        "indexed": 1,
    }
    since = datetime(2026, 12, 4, 12, tzinfo=UTC)
    assert gmail.queries == [mail_sync.query(since)]
    assert index_calls == [since - mail_sync.INDEX_BACK]
    assert [(r["message_id"], r["thread_id"]) for r in stored] == [
        ("a@x", "255"),
        ("b@x", "17712"),
    ]


def test_gmail_connector_pages_and_decodes_raw():
    letter = raw("a@x")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer token"
        if request.url.path.endswith("/messages"):
            page = request.url.params.get("pageToken")
            if page is None:
                return httpx.Response(
                    200, json={"messages": [{"id": "1"}], "nextPageToken": "p2"}
                )
            return httpx.Response(200, json={"messages": [{"id": "2"}]})
        assert request.url.params["format"] == "raw"
        encoded = base64.urlsafe_b64encode(letter).decode()
        return httpx.Response(200, json={"raw": encoded, "threadId": "ff"})

    async def run():
        gmail = GmailConnector(
            {"client_id": "c", "client_secret": "s", "refresh_token": "r"}
        )
        # дійсний без оновлення: інакше тест пішов би по токен у мережу
        gmail._creds.token, gmail._creds.expiry = "token", None
        gmail._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        ids = await gmail.list_ids("list:x")
        got = await gmail.get_raw("1")
        await gmail.close()
        return ids, got

    ids, got = asyncio.run(run())
    assert ids == ["1", "2"]
    assert got == (letter, "ff")


def test_problems_flag_errors_and_long_silence_only_when_enabled():
    now = datetime(2026, 12, 20, tzinfo=UTC)
    fresh = {"enabled": True, "newest": "2026-12-12T12:00:00+00:00", "last_result": {}}
    assert mail_sync.problems(fresh, now) == {}
    stale = {**fresh, "newest": "2026-12-01T12:00:00+00:00"}
    assert "від 01.12" in mail_sync.problems(stale, now)["Синк розсилки"]
    failed = {**fresh, "last_result": {"error": "RefreshError('invalid_grant')"}}
    assert mail_sync.problems(failed, now) == {
        "Синк розсилки": "RefreshError('invalid_grant')"
    }
    assert mail_sync.problems({**stale, "enabled": False}, now) == {}


def test_state_joins_last_run_settings_and_newest_letter(monkeypatch):
    class Row:
        value = {
            "last_finished": "2026-12-12T12:05:00+00:00",
            "last_result": {"listed": 3},
        }

    class Db:
        async def get(self, model, key):
            assert key == mail_sync.KEY
            return Row()

    async def newest(db):
        return datetime(2026, 12, 12, 12, tzinfo=UTC)

    monkeypatch.setattr(mail_sync.mail_rows, "newest_date", newest)
    monkeypatch.setattr(mail_sync.settings, "GMAIL_TOKEN_JSON", "token")
    monkeypatch.setattr(mail_sync.settings, "MAIL_SYNC_MINUTES", 60)
    state = asyncio.run(mail_sync.get_state(Db()))
    assert state == {
        "last_finished": "2026-12-12T12:05:00+00:00",
        "last_result": {"listed": 3},
        "enabled": True,
        "minutes": 60,
        "newest": "2026-12-12T12:00:00+00:00",
    }


def test_blank_sync_interval_from_coolify_is_the_default(monkeypatch):
    from src.config import Settings

    monkeypatch.setenv("MAIL_SYNC_MINUTES", "")
    assert Settings().MAIL_SYNC_MINUTES == 60  # pyright: ignore[reportCallIssue]
    monkeypatch.setenv("MAIL_SYNC_MINUTES", "15")
    assert Settings().MAIL_SYNC_MINUTES == 15  # pyright: ignore[reportCallIssue]
