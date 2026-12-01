"""Atlassian Document Format is flattened to readable plain text."""

from ingestion.jira_ingest import adf_to_text, text_of


def doc(*content):
    return {"type": "doc", "version": 1, "content": list(content)}


def paragraph(*content):
    return {"type": "paragraph", "content": list(content)}


def text(value):
    return {"type": "text", "text": value}


def test_paragraphs_keep_blank_lines_between_them():
    value = doc(paragraph(text("First line")), paragraph(text("Second line")))
    assert text_of(value) == "First line\n\nSecond line"


def test_inline_marks_mentions_and_links():
    value = doc(paragraph(
        text("Ask "),
        {"type": "mention", "attrs": {"text": "@Ada"}},
        text(" about "),
        {"type": "inlineCard", "attrs": {"url": "https://example.test/PROJ-1"}},
    ))
    assert text_of(value) == "Ask @Ada about https://example.test/PROJ-1"


def test_bullet_list_and_nested_item():
    value = doc({
        "type": "bulletList",
        "content": [
            {"type": "listItem", "content": [paragraph(text("one"))]},
            {"type": "listItem", "content": [
                paragraph(text("two")),
                {"type": "bulletList", "content": [
                    {"type": "listItem", "content": [paragraph(text("nested"))]},
                ]},
            ]},
        ],
    })
    assert text_of(value) == "- one\n- two\n  - nested"


def test_ordered_list_numbers_items():
    value = doc({
        "type": "orderedList",
        "content": [
            {"type": "listItem", "content": [paragraph(text("first"))]},
            {"type": "listItem", "content": [paragraph(text("second"))]},
        ],
    })
    assert text_of(value) == "1. first\n2. second"


def test_code_block_and_blockquote():
    value = doc(
        {"type": "codeBlock", "attrs": {"language": "python"},
         "content": [text("print('hi')")]},
        {"type": "blockquote", "content": [paragraph(text("quoted"))]},
    )
    assert "```python\nprint('hi')\n```" in text_of(value)
    assert "> quoted" in text_of(value)


def test_table_rows_become_pipe_separated_text():
    value = doc({
        "type": "table",
        "content": [
            {"type": "tableRow", "content": [
                {"type": "tableHeader", "content": [paragraph(text("Key"))]},
                {"type": "tableHeader", "content": [paragraph(text("Value"))]},
            ]},
            {"type": "tableRow", "content": [
                {"type": "tableCell", "content": [paragraph(text("A"))]},
                {"type": "tableCell", "content": [paragraph(text("1"))]},
            ]},
        ],
    })
    assert text_of(value) == "Key | Value\nA | 1"


def test_plain_string_from_api_v2_passes_through():
    assert text_of("  plain description  ") == "plain description"


def test_none_and_empty_content():
    assert text_of(None) is None
    assert text_of(doc()) is None
    assert adf_to_text(None) == ""
