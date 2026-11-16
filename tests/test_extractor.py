from app.llm.extractor import _PageClues, _strip_fences, _supported_source
from app.llm.prompts import EXTRACTION_PROMPT


def test_strip_fences_json_block():
    assert _strip_fences('```json\n{"a": 1}\n```') == '{"a": 1}'


def test_strip_fences_plain():
    assert _strip_fences('{"a": 1}') == '{"a": 1}'


def test_strip_fences_bare_fence():
    assert _strip_fences('```\n{"a": 1}\n```') == '{"a": 1}'


def test_linked_source_clues_recognize_project_format():
    page = _PageClues()
    page.feed('<title>UNBROKEN Training Course</title>'
              '<meta property="og:description" content="Erasmus+ Training Course, Palermo, 2026">')
    assert page.title == "UNBROKEN Training Course"
    assert "2026" in page.description
    assert _supported_source("https://docs.google.com/forms/d/example/viewform")
    assert _supported_source("https://www.instagram.com/p/example/")
    assert not _supported_source("https://docs.google.com.evil.test/forms/d/example/viewform")
    assert not _supported_source("http://www.instagram.com/p/example/")
    assert not _supported_source("https://www.instagram.com:bad/p/example/")


def test_extraction_prompt_uses_public_source_clues_without_admitting_workshops():
    assert "__SOURCE_CONTEXT__" in EXTRACTION_PROMPT
    assert "#youthexchange" in EXTRACTION_PROMPT
    assert "standalone workshop" in EXTRACTION_PROMPT
