"""B11：ima 卷元信息「来源」展示口径回归。"""


def test_display_source_shortens_local_file_path():
    from core.md_design import display_source

    raw = (
        "file:///C:/Users/Colorful/WPS%20Cloud/WPSDrive/394438877/"
        "WPS%E4%BA%91%E7%9B%98/%E5%BA%94%E7%94%A8/2021-04/"
        "%E8%B4%B9%E7%94%A8%E6%98%8E%E7%BB%86%E8%A1%A8.xlsx"
    )
    shown = display_source(raw)
    assert len(shown) < 100
    assert "费用明细表.xlsx" in shown
    assert "file://" not in shown
    assert raw.startswith("file:///")   # 库里的原值没被改


def test_display_source_keeps_remote_links():
    from core.md_design import display_source

    url = "https://mp.weixin.qq.com/s/abc?a=1&b=2"
    assert display_source(url) == url


def test_clean_body_strips_nested_bold_markers():
    """WPS 日期占位 `****-**-**` 剥一遍会剩 `**--**`，必须剥到稳定。"""
    from core.entry_format import clean_body

    assert "**" not in clean_body("格式：****-**-**；")
    assert clean_body("格式：****-**-**；") == "格式：--；"


def test_meta_table_uses_compact_source():
    from core.md_design import display_source, meta_table

    raw = "file:///C:/Users/Colorful/WPS%20Cloud/a/b/%E6%8A%A5%E8%A1%A8.xlsx"
    table = "\n".join(meta_table([("来源", display_source(raw))]))
    assert len(table) < 120
    assert "报表.xlsx" in table
