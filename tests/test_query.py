"""Offline tests for zotero_mcp.query — 只测纯函数，不碰网络/Zotero。

实时检索路径由 zotero_mcp.client 负责（backend 回退已有实现），这里守住的是
输出格式与过滤逻辑：年份/作者抽取、顶层文献过滤、citekey 回填、行压缩。
"""

from __future__ import annotations

from zotero_mcp.query import (
    _bib_citekeys,
    _citekeys_for,
    _clip,
    _first_author,
    _is_paper,
    _pairs,
    _row,
    _year,
)


def _data(**kw) -> dict:
    base = {"itemType": "journalArticle", "title": "T", "date": "2011-03"}
    base.update(kw)
    return base


def test_year_extracted_from_various_date_shapes() -> None:
    assert _year({"date": "2008-09"}) == "2008"
    assert _year({"date": "09/2020"}) == "2020"
    assert _year({"date": "2017"}) == "2017"
    assert _year({"date": "n.d."}) == "????"
    assert _year({}) == "????"


def test_first_author_prefers_last_name_then_single_field_name() -> None:
    assert _first_author({"creators": [{"lastName": "Kuhn", "firstName": "L."}]}) == "Kuhn"
    assert _first_author({"creators": [{"name": "ISO 690"}]}) == "ISO 690"
    assert _first_author({"creators": []}) == "?"
    assert _first_author({}) == "?"


def test_clip_collapses_whitespace_and_truncates() -> None:
    assert _clip("  a\n b\tc  ", 10) == "a b c"
    assert _clip("abcdefghij", 5) == "abcd…"
    assert _clip("", 5) == ""


def test_row_is_single_line_with_key_year_author_title() -> None:
    row = _row("ABCD1234", _data(creators=[{"lastName": "Lautensack"}]))
    assert row.startswith("ABCD1234 2011 Lautensack")
    assert "\n" not in row


def test_is_paper_rejects_children_attachments_and_notes() -> None:
    assert _is_paper(_data())
    assert not _is_paper(_data(parentItem="PARENT01"))  # 附件/子条目
    assert not _is_paper(_data(itemType="attachment", parentItem=None))
    assert not _is_paper(_data(itemType="note"))
    assert not _is_paper(_data(itemType="annotation"))
    assert not _is_paper(_data(deleted=1))


def test_pairs_normalizes_dataclass_and_raw_dict() -> None:
    class FakeItem:
        key = "K1"
        data = {"title": "A"}

    assert _pairs([FakeItem()]) == [("K1", {"title": "A"})]
    assert _pairs([{"key": "K2", "data": {"title": "B"}}]) == [("K2", {"title": "B"})]


SAMPLE_BIB = """@article{lautensack_random_2008,
  title = {Random laguerre tessellations},
  author = {Lautensack, Claudia},
  year = {2008},
}

@book{kim_some_book_2020,
  title = {Some Other Book},
  author = {Kim, A.},
  year = {2020},
}
"""


def test_bib_citekeys_and_lookup_survive_case_and_punctuation(tmp_path, monkeypatch) -> None:
    """用固定样张，不依赖真实库内容（真实 .bib 会随 BBT 重算而变）。"""
    import zotero_mcp.query as mod

    bib = tmp_path / "sample.bib"
    bib.write_text(SAMPLE_BIB, encoding="utf-8")
    monkeypatch.setattr(mod, "BIB_PATH", bib)

    table = _bib_citekeys()
    assert table == {
        "randomlaguerretessellations": "lautensack_random_2008",
        "someotherbook": "kim_some_book_2020",
    }


def test_citekeys_prefer_live_bbt_then_fall_back_to_bib(tmp_path, monkeypatch) -> None:
    """BBT 端点可用时用它的权威 key；查不到的条目回退 .bib 标题匹配。"""
    import zotero_mcp.query as mod

    bib = tmp_path / "sample.bib"
    bib.write_text(SAMPLE_BIB, encoding="utf-8")
    monkeypatch.setattr(mod, "BIB_PATH", bib)

    pairs = [
        ("KEY00001", {"title": "Random {Laguerre} tessellations"}),  # 仅 .bib 有
        ("KEY00002", {"title": "Brand New Paper"}),  # 仅 BBT 有
        ("KEY00003", {"title": "库里没有的标题 zzz"}),  # 都没有
    ]
    monkeypatch.setattr(mod, "_live_citekeys", lambda keys: {"KEY00002": "someone_brand_2024"})
    got = _citekeys_for(pairs)
    assert got["KEY00001"] == "lautensack_random_2008"
    assert got["KEY00002"] == "someone_brand_2024"
    assert "KEY00003" not in got

    # BBT 全挂时纯回退，不抛异常
    monkeypatch.setattr(mod, "_live_citekeys", lambda keys: {})
    assert _citekeys_for(pairs)["KEY00001"] == "lautensack_random_2008"
