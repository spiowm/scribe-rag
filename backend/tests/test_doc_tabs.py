"""Google Doc з вкладками: назва вкладки доходить до тексту й до кожного фрагмента."""

import asyncio

from llama_index.core.schema import MetadataMode

from src.ingestion.chunker import Chunker, split_tabs
from src.ingestion.doc_tabs import tab_count, tabs_markdown
from src.ingestion.readers import GDOC, READERS, TAB_FIELDS
from src.ingestion.schemas import ChunkMetadata


def run(text: str, **style) -> dict:
    return {"textRun": {"content": text, "textStyle": style}}


def para(*elements, style="NORMAL_TEXT", bullet=None) -> dict:
    p = {"elements": list(elements), "paragraphStyle": {"namedStyleType": style}}
    if bullet:
        p["bullet"] = bullet
    return {"paragraph": p}


def cell(text: str) -> dict:
    return {"content": [para(run(text + "\n"))]}


LISTS = {
    "kix.dash": {"listProperties": {"nestingLevels": [{"glyphSymbol": "-"}] * 2}},
    "kix.num": {"listProperties": {"nestingLevels": [{"glyphType": "DECIMAL"}]}},
}


def tab(title: str, content: list[dict], children=()) -> dict:
    return {
        "tabProperties": {"title": title},
        "documentTab": {"body": {"content": content}, "lists": LISTS},
        "childTabs": list(children),
    }


DOC = {
    "title": "1. Координатори 24.06.2026",
    "tabs": [
        tab(
            "Grants",
            [
                {"sectionBreak": {}},
                para(run("Що зроблено?\n"), style="HEADING_3"),
                para(
                    run("Допрацьована "),
                    run("таблиця грантів", link={"url": "https://x.test/t"}),
                    run(".\n"),
                    bullet={"listId": "kix.dash"},
                ),
                para(
                    run("міжнародні донори\n"),
                    bullet={"listId": "kix.dash", "nestingLevel": 1},
                ),
                para(run("\n")),
                para(run("Кроки:\vспершу EPAM\n")),
                para(run("Написати SoftServe\n"), bullet={"listId": "kix.num"}),
                para(run("Звʼязатися з ГУРТ\n"), bullet={"listId": "kix.num"}),
                para(
                    run("Відповідальна "),
                    {
                        "person": {
                            "personProperties": {"name": "Віка", "email": "v@x.test"}
                        }
                    },
                    run(", дедлайн "),
                    {
                        "dateElement": {
                            "dateElementProperties": {"displayText": "24 черв. 2026"}
                        }
                    },
                    run("\n"),
                ),
            ],
            children=[tab("Архів", [para(run("\n"))])],
        ),
        tab(
            "Wiki",
            [
                {
                    "table": {
                        "tableRows": [
                            {"tableCells": [cell("Стаття"), cell("Стан")]},
                            {"tableCells": [cell("CE | BTW"), cell("оновлено")]},
                        ]
                    }
                },
                para(
                    {
                        "richLink": {
                            "richLinkProperties": {
                                "title": "Інфобук",
                                "uri": "https://x.test/i",
                            }
                        }
                    },
                    run("\n"),
                ),
            ],
        ),
    ],
}

EXPECTED = """# Вкладка «Grants»

### Що зроблено?
- Допрацьована [таблиця грантів](https://x.test/t).
  - міжнародні донори

Кроки:
спершу EPAM
1. Написати SoftServe
2. Звʼязатися з ГУРТ
Відповідальна Віка, дедлайн 24 черв. 2026

# Вкладка «Grants › Архів»

# Вкладка «Wiki»

| Стаття | Стан |
| --- | --- |
| CE \\| BTW | оновлено |

[Інфобук](https://x.test/i)"""


def test_tabs_markdown_keeps_titles_and_structure():
    assert tab_count(DOC["tabs"]) == 3
    assert tabs_markdown(DOC) == EXPECTED


class FakeDocs:
    def __init__(self, document: dict):
        self.doc, self.asked = document, []

    async def document(self, file_id, fields=None):
        self.asked.append(("document", fields))
        if fields:
            return {
                "tabs": [
                    {"tabProperties": t["tabProperties"]} for t in self.doc["tabs"]
                ]
            }
        return self.doc

    async def export(self, file_id, mime):
        self.asked.append(("export", mime))
        return "# Звіт\nтекст".encode()


def test_reader_takes_tabbed_doc_from_docs_api():
    drive = FakeDocs(DOC)
    blob = asyncio.run(READERS[GDOC].fetch(drive, "f"))  # pyright: ignore[reportArgumentType]
    assert drive.asked == [("document", TAB_FIELDS), ("document", None)]
    assert READERS[GDOC].extract(blob) == (EXPECTED, 0)


def test_reader_exports_single_tab_doc_as_before():
    drive = FakeDocs({"tabs": [tab("Вкладка 1", [])]})
    blob = asyncio.run(READERS[GDOC].fetch(drive, "f"))  # pyright: ignore[reportArgumentType]
    assert drive.asked == [("document", TAB_FIELDS), ("export", "text/markdown")]
    assert blob == "# Звіт\nтекст".encode()


def meta(path: str) -> ChunkMetadata:
    return ChunkMetadata(
        source="gdrive",
        source_id="doc",
        title="1. Координатори 24.06.2026",
        url="https://example.com",
        last_edited="2026-06-26T07:54:59Z",
        path=path,
        scope="drive",
    )


FILLER = "Зроблено ще одну річ для осередку, щоб вкладка вийшла довгою. "


def test_each_tab_chunked_apart_with_its_title():
    text = tabs_markdown(DOC) + "\n\n# Вкладка «Alumni»\n\n" + FILLER * 120
    nodes = Chunker().chunk(text, meta("Boards/24EVER Board/Звітності"))
    assert [n.metadata["section"] for n in nodes][:2] == ["Grants", "Wiki"]
    assert {n.metadata["section"] for n in nodes[2:]} == {"Alumni"}
    assert len(nodes) > 3  # довга вкладка ріжеться далі, і назва в кожному шматку
    for node in nodes:
        assert node.text.count("# Вкладка «") <= 1
        assert f"section: {node.metadata['section']}" in node.get_content(
            metadata_mode=MetadataMode.EMBED
        )
    # порожня дочірня вкладка фрагмента не дає
    assert "Grants › Архів" not in {n.metadata["section"] for n in nodes}


def test_text_without_tabs_is_one_part():
    assert split_tabs("# Звіт\n\nтекст") == [(None, "# Звіт\n\nтекст")]


def test_minutes_section_follows_tab():
    text = (
        "# Вкладка «Збори 12.03»\n\n## Звітність VP4PR\n\n**Олена Зразок:** усе зроблено.\n\n"
        "# Вкладка «Збори 19.03»\n\n## Вибори секретаря\n\n**Петро Приклад:** промова."
    )
    nodes = Chunker().chunk(text, meta("Documents/2. Minutes/24. XXIV"))
    assert [n.metadata["section"] for n in nodes] == [
        "Збори 12.03 › Звітність VP4PR",
        "Збори 19.03 › Вибори секретаря",
    ]
