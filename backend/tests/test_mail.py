"""Архів розсилки: розбір листів, фрагменти й колекція `mail`."""

import asyncio
import io
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from llama_index.core.schema import MetadataMode

from src.ingestion import mail
from src.ingestion.chunker import Chunker
from src.vectorstore.mail import MailRepository

THREAD = "1771234567890"


def raw(
    body: str,
    *,
    subject: str = "[МВ] Запрошення",
    message_id: str = "abc+1@mail.gmail.com",
    sender: str = "Іван Вигадко <Ivan@Example.com>",
    content_type: str = "text/plain",
    extra: str = "",
) -> bytes:
    return (
        f"From 1771234567890@xxx Mon Mar 10 10:00:00 2025\n"
        f"X-GM-THRID: {THREAD}\n"
        f"Message-ID: <{message_id}>\n"
        f"Date: Mon, 10 Mar 2025 10:00:00 +0200\n"
        f"From: {sender}\n"
        f"Subject: {subject}\n"
        f"MIME-Version: 1.0\n"
        f"{extra}"
        f'Content-Type: {content_type}; charset="utf-8"\n'
        f"Content-Transfer-Encoding: 8bit\n\n"
        f"{body}\n"
    ).encode()


def test_mbox_splits_only_on_from_after_blank_line():
    stream = io.BytesIO(
        b"From a@b Mon\nSubject: 1\n\ntext\nFrom here on\n\n>From escaped\n\n"
        b"From c@d Tue\nSubject: 2\n\nbody\n"
    )
    messages = list(mail.iter_mbox(stream))
    assert len(messages) == 2
    assert b"From here on" in messages[0] and b"Subject: 2" in messages[1]


def test_reply_keeps_only_own_text():
    body = (
        "Так, буду!\n\n"
        "10 бер. 2025 р. о 09:00 Петро <petro@example.com>\n"
        "пише:\n"
        "> Хто йде на МВ?\n"
        "> Дедлайн завтра\n\n"
        "-- \nПетро, VP4HR\n\n"
        "--\nYou received this message because you are subscribed to the group.\n"
    )
    row = mail.parse_message(raw(body))
    assert row is not None
    assert row["text"] == "Так, буду!"


def test_message_fields_and_attachment_names():
    multipart = (
        'Content-Type: multipart/mixed; boundary="b"\n\n'
        "--b\nContent-Type: text/plain; charset=utf-8\n\nПрограма в додатку\x00\n"
        '--b\nContent-Type: application/pdf; name="Програма.pdf"\n'
        'Content-Disposition: attachment; filename="Програма.pdf"\n\nJVBERi0=\n'
        '--b\nContent-Type: image/png; name="logo.png"\n'
        'Content-Disposition: inline; filename="logo.png"\n\niVBORw0=\n'
        "--b--\n"
    )
    plain = b'Content-Type: text/plain; charset="utf-8"\nContent-Transfer-Encoding: 8bit\n\n\n'
    base = raw("")
    assert base.count(plain) == 1
    message = base.replace(plain, multipart.encode())
    row = mail.parse_message(message)
    assert row is not None
    assert row["thread_id"] == THREAD
    assert row["message_id"] == "abc+1@mail.gmail.com"
    assert row["from_email"] == "ivan@example.com"
    assert row["from_name"] == "Іван Вигадко"
    assert row["date"] == datetime(2025, 3, 10, 8, 0, tzinfo=UTC)
    # NUL Postgres не приймає; картинка — не вкладення
    assert row["text"] == "Програма в додатку"
    assert row["attachments"] == ["Програма.pdf"]


def test_html_letter_drops_gmail_quote():
    body = (
        "<div>Нове оголошення<br>Деталі нижче</div>"
        '<div class="gmail_quote"><div>старий лист</div><blockquote>цитата</blockquote></div>'
        "<style>p{color:red}</style>"
    )
    row = mail.parse_message(raw(body, content_type="text/html"))
    assert row is not None
    assert "Нове оголошення" in row["text"] and "Деталі нижче" in row["text"]
    assert "старий лист" not in row["text"] and "цитата" not in row["text"]
    assert "color" not in row["text"]


def test_forward_keeps_forwarded_letter():
    body = (
        "Дивіться нижче\n\n"
        "---------- Forwarded message ---------\n"
        "From: BEST International <info@best.eu.org>\n"
        "Date: Fri, 7 Mar 2025\n"
        "Subject: Call for organisers\n\n"
        "We are looking for organisers of the summer course.\n"
    )
    # тему пересилання часто переписують або ставлять тег перед `Fwd:`
    for subject in ("Fwd: Call for organisers", "[FR] Fwd: Call", "Літній курс"):
        row = mail.parse_message(raw(body, subject=subject))
        assert row is not None
        assert "[Переслано]" in row["text"]
        assert "We are looking for organisers" in row["text"]
        assert "info@best.eu.org" not in row["text"]
    # у відповіді пересланий лист — цитата
    row = mail.parse_message(raw(body, subject="Re: Літній курс"))
    assert row is not None and row["text"] == "Дивіться нижче"


def test_quote_marks_without_attribution_are_a_list_outside_replies():
    body = "Умови участі:\n> Де: Клуж-Напока\n> Коли: 28 березня\n\nПодавайтесь!"
    row = mail.parse_message(raw(body, subject="[Spring RM] RM у Румунії"))
    assert row is not None
    assert (
        row["text"]
        == "Умови участі:\nДе: Клуж-Напока\nКоли: 28 березня\n\nПодавайтесь!"
    )
    for subject in ("Re: [Spring RM] RM у Румунії", "НА: [Spring RM] RM у Румунії"):
        row = mail.parse_message(raw(body, subject=subject))
        assert row is not None and row["text"] == "Умови участі:\n\nПодавайтесь!"


def test_underline_cuts_only_before_a_letter_header():
    separator = "_" * 40
    announcement = f"Набір хелперів!\n{separator}\nХто нам потрібен: пакси."
    assert mail.strip_quotes(announcement) == announcement
    reply = f"Згода.\n\n{separator}\nFrom: Петро <petro@example.com>\nSent: Monday\n\nСтарий лист"
    assert mail.strip_quotes(reply) == "Згода."


def test_forwarders_signature_keeps_the_forwarded_letter():
    body = (
        "Їдемо?\n\n-- \nОля, секретар\n\n"
        "---------- Forwarded message ---------\n"
        "From: LBG Paris <paris@best.eu.org>\n\n"
        "Motivational Weekend in Paris, fee 20 EUR.\n\n-- \nLBG Paris\n"
    )
    text = mail.strip_quotes(body, fwd=True)
    assert text == "Їдемо?\n\n[Переслано]\nMotivational Weekend in Paris, fee 20 EUR."


def test_letter_without_id_is_skipped_and_garbled_text_dropped():
    assert mail.parse_message(raw("text", message_id="")) is None
    row = mail.parse_message(raw("пїЅпїЅпїЅ пїЅпїЅ"))
    assert row is not None and mail.drop_garbled(row)
    # лист лишається першим у треді, але без тексту в індекс не піде
    assert row["text"] == "" and row["subject"] == "[МВ] Запрошення"


@pytest.mark.parametrize(
    ("subject", "text", "kept"),
    [
        ("Тема", "ï¿½ï¿½ï¿½ ï¿½ï¿½", ("Тема", "")),
        ("Re: ³���� ������", "Happy birthday!", ("", "Happy birthday!")),
        # поодинокі U+FFFD (загублений емодзі чи літера) — лист цілий
        ("Всім ��то катаєть��я на санях", "Ціна 50 грн � за день", None),
    ],
)
def test_garbled_forms(subject, text, kept):
    row = {"subject": subject, "text": text}
    assert mail.drop_garbled(row) == (kept is not None)
    assert (row["subject"], row["text"]) == (kept or (subject, text))


def test_message_url_encodes_id():
    url = mail.message_url("abc+1/2@mail.gmail.com")
    assert (
        url
        == "https://groups.google.com/d/msgid/best-lviv/abc%2B1%2F2%40mail.gmail.com"
    )


def letter(**kw):
    base = dict(
        message_id="m1@x",
        thread_id=THREAD,
        date=datetime(2025, 3, 9, 23, 30, tzinfo=UTC),  # уже 10.03 за Києвом
        from_name="Іван Вигадко",
        from_email="ivan@example.com",
        subject="[МВ] Запрошення",
        text="Запрошуємо на Motivational Weekend. " * 3,
        attachments=["Програма.pdf"],
    )
    return SimpleNamespace(**{**base, **kw})


def test_letter_nodes_embed_header_and_keep_ids_out():
    nodes = mail.letter_nodes(letter(), Chunker())
    assert len(nodes) == 1
    node = nodes[0]
    embedded = node.get_content(metadata_mode=MetadataMode.EMBED)
    for part in ("[МВ] Запрошення", "2025-03-10", "Іван Вигадко", "Програма.pdf"):
        assert part in embedded
    for part in ("m1@x", "groups.google.com", "ivan@example.com", THREAD):
        assert part not in embedded
    assert node.metadata["source_id"] == f"mail:{THREAD}"
    assert node.metadata["ts"] == int(
        datetime(2025, 3, 9, 23, 30, tzinfo=UTC).timestamp()
    )
    assert node.metadata["chunk"] == 0
    # повторний імпорт перезаписує ту саму точку
    assert mail.letter_nodes(letter(), Chunker())[0].node_id == node.node_id


class FlatEmbedding:
    async def aget_text_embedding_batch(self, texts, **_):
        return [[1.0] + [0.0] * 3071 for _ in texts]


def test_collection_keeps_and_removes_whole_letters():
    from qdrant_client import AsyncQdrantClient

    async def run():
        repo = MailRepository(AsyncQdrantClient(":memory:"), "mail", FlatEmbedding())  # pyright: ignore[reportArgumentType]
        assert await repo.indexed_ids() == set()  # колекції ще немає
        await repo.ensure_collection()
        long = letter(message_id="m2@x", text="Речення про подію. " * 400)
        nodes = mail.letter_nodes(letter(), Chunker()) + mail.letter_nodes(
            long, Chunker()
        )
        assert len(nodes) > 2
        await repo.add(nodes)
        assert await repo.indexed_ids() == {"m1@x", "m2@x"}
        await repo.remove({"m2@x"})
        assert await repo.indexed_ids() == {"m1@x"}
        count = await repo.client.count("mail")
        await repo.client.close()
        return count.count

    assert asyncio.run(run()) == 1


class FlatQueryEmbedding(FlatEmbedding):
    async def aget_query_embedding(self, query):
        return [1.0] + [0.0] * 3071


def test_search_finds_the_name_in_subject_and_author():
    """Тег події часто лише в темі, автор — лише в шапці листа."""
    from qdrant_client import AsyncQdrantClient

    async def run():
        repo = MailRepository(
            AsyncQdrantClient(":memory:"), "mail", FlatQueryEmbedding()
        )  # pyright: ignore[reportArgumentType]
        await repo.ensure_collection()
        await repo.ensure_collection()  # повторно: індекси вже є
        letters = [
            letter(message_id="tag@x", subject="[Call][CTF 2026] Червона армія"),
            letter(message_id="author@x", from_name="Ivan Petrenko"),
            letter(message_id="other@x", subject="Інше", from_name="Хтось"),
        ]
        await repo.add([n for x in letters for n in mail.letter_nodes(x, Chunker())])
        found = {}
        for term in ("CTF", "Petrenko"):
            hits = await repo.search("q", [term], None, None, 1, 1)
            found[term] = [x.payload["message_id"] for x in hits]
        await repo.client.close()
        return found

    assert asyncio.run(run()) == {"CTF": ["tag@x"], "Petrenko": ["author@x"]}


def test_search_pages_follow_the_same_ranking_and_count_letters_with_the_name():
    from qdrant_client import AsyncQdrantClient

    async def run():
        repo = MailRepository(
            AsyncQdrantClient(":memory:"), "mail", FlatQueryEmbedding()
        )  # pyright: ignore[reportArgumentType]
        await repo.ensure_collection()
        letters = [
            letter(message_id=f"ctf{i}@x", subject=f"[CTF] Збори {i}") for i in range(3)
        ] + [letter(message_id="other@x", subject="Інше")]
        await repo.add([n for x in letters for n in mail.letter_nodes(x, Chunker())])
        pages = [
            [
                x.payload["message_id"]
                for x in await repo.search("q", ["CTF"], None, None, 2, 10, skip)
            ]
            for skip in (0, 2, 4)
        ]
        total = await repo.term_total(["CTF"], None, None)
        missing = await repo.term_total(["Немає"], None, None)
        await repo.client.close()
        return pages, total, missing

    pages, total, missing = asyncio.run(run())
    assert total == 3 and missing is None
    first, second, third = pages
    # листи з назвою — першими, сторінки не перетинаються й покривають усе
    assert len(first) == 2 and all(m.startswith("ctf") for m in first)
    assert sorted(first + second) == ["ctf0@x", "ctf1@x", "ctf2@x", "other@x"]
    assert second[-1] == "other@x" and third == []


def test_thread_text_numbers_letters_with_links():
    first = letter()
    reply = letter(
        message_id="m2@x",
        date=datetime(2025, 3, 10, 12, 0, tzinfo=UTC),
        from_name="",
        from_email="petro@example.com",
        subject="Re: [МВ] Запрошення",
        text="Буду!",
        attachments=[],
    )
    text = mail.thread_text([first, reply])
    assert text.startswith("Тред розсилки «[МВ] Запрошення», листів: 2")
    assert "── 1. 2025-03-10 01:30 · Іван Вигадко <ivan@example.com>" in text
    assert "── 2. 2025-03-10 14:00 · petro@example.com" in text
    assert mail.message_url("m2@x") in text
    assert "Тема: Re: [МВ] Запрошення" in text
    assert text.endswith("Буду!")


def point(pid, message_id, chunk, score, text):
    return SimpleNamespace(
        id=pid,
        score=score,
        payload={"message_id": message_id, "chunk": chunk, "text": text},
    )


class FakeQdrant:
    def __init__(self, plain, by_term, df=5):
        self.plain, self.by_term, self.df = plain, by_term, df
        self.filters = []

    async def query_points(self, query_filter=None, **_):
        self.filters.append(query_filter)
        must = query_filter.must if query_filter else []
        found = (
            self.by_term
            if len(must) > 1 or (must and not hasattr(must[0], "range"))
            else self.plain
        )
        return SimpleNamespace(points=found)

    async def count(self, **_):
        return SimpleNamespace(count=self.df)


class FakeEmbedding:
    async def aget_query_embedding(self, query):
        return [1.0, 0.0]


def test_search_puts_letters_with_the_name_first_and_glues_chunks():
    plain = [
        point(1, "a", 1, 0.9, "a-1"),
        point(2, "b", 0, 0.8, "b-0"),
        point(3, "a", 0, 0.7, "a-0"),
        point(4, "c", 0, 0.6, "c-0"),
    ]
    by_term = [point(5, "z", 0, 0.3, "z-0"), point(2, "b", 0, 0.8, "b-0")]
    repo = MailRepository(FakeQdrant(plain, by_term), "mail", FakeEmbedding())  # pyright: ignore[reportArgumentType]
    letters = asyncio.run(repo.search("q", ["Вигадко"], None, None, 3, 6))
    assert [x.payload["message_id"] for x in letters] == ["b", "z", "a"]
    assert letters[2].text == "a-0\n\n[…]\n\na-1"
    # місце під фрагменти закінчилось: кожен лист лише зі своїм найкращим
    letters = asyncio.run(repo.search("q", ["Вигадко"], None, None, 3, 3))
    assert [x.text for x in letters] == ["b-0", "z-0", "a-1"]


def test_search_period_filter_reaches_every_query():
    repo = MailRepository(FakeQdrant([], []), "mail", FakeEmbedding())  # pyright: ignore[reportArgumentType]
    since = datetime(2024, 12, 31, 22, 0, tzinfo=UTC)  # 2025 за Києвом
    asyncio.run(repo.search("q", ["Вигадко"], since, None, 10, 20))
    queries = [f for f in repo.client.filters if f is not None]  # pyright: ignore[reportAttributeAccessIssue]
    assert len(queries) == 2
    for flt in queries:
        assert flt.must[0].key == "ts"
        assert flt.must[0].range.gte == int(since.timestamp())
