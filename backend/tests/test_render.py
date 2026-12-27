import json

from src.generation.render import result_text
from src.generation.tool_spec import Limits

LIMITS = Limits()
URL = "https://docs.google.com/document/d/abc/edit?usp=drivesdk&ouid=1"


def chunk(source_id, text, **extra):
    return {
        "source_id": source_id,
        "title": 'Протокол "МВ"',
        "url": URL,
        "text": text,
        **extra,
    }


def test_search_groups_fragments_and_keeps_links_verbatim():
    results = [
        chunk("a", "перший\nрядок", path="Minutes/1"),
        chunk("b", "інший"),
        chunk("a", "другий", section="Вибори"),
    ]
    text = result_text("search_knowledge_base", {}, {"results": results}, LIMITS)
    assert text.count("<document ") == 2 and text.count(URL) == 2
    assert 'title="Протокол &quot;МВ&quot;"' in text and "&amp;" not in text
    assert "перший\nрядок\n\n[…]\n\n[розділ: Вибори]\nдругий" in text
    # головне, заради чого формат: коротше за той самий результат у JSON
    assert len(text) < len(json.dumps({"results": results}, ensure_ascii=False))


def test_repeated_fragment_note_does_not_hide_document_link():
    results = [
        {"source_id": "a", "title": "A", "note": "той самий фрагмент уже є"},
        chunk("a", "новий", path="Minutes/1"),
    ]
    text = result_text("search_knowledge_base", {}, {"results": results}, LIMITS)
    assert URL in text and 'path="Minutes/1"' in text
    assert "[той самий фрагмент уже є]\n\n[…]\n\nновий" in text


def test_repeated_letter_keeps_its_place_without_text():
    repeated = {"source_id": "mail:1", "title": "МВ", "note": "той самий фрагмент"}
    text = result_text("search_mail", {}, {"page": 1, "results": [repeated]}, LIMITS)
    assert '<letter index="1" title="МВ" source_id="mail:1">' in text
    assert "[той самий фрагмент]" in text


def test_errors_notes_and_empty_search_stay_readable():
    assert (
        result_text("search_mail", {}, {"error": "недоступно"}, LIMITS)
        == '{"error": "недоступно"}'
    )
    assert (
        result_text("search_knowledge_base", {}, {"note": "вже було"}, LIMITS)
        == '{"note": "вже було"}'
    )
    assert (
        result_text("search_knowledge_base", {}, {"results": []}, LIMITS)
        == "Нічого не знайдено."
    )
