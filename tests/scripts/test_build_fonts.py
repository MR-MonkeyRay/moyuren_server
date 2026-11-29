"""本地字体包字符集辅助函数的单元测试。"""

from pathlib import Path

from scripts.build_fonts import (
    extract_template_non_ascii_characters,
    gb2312_hanzi_characters,
    gb2312_level_1_characters,
)


def test_gb2312_hanzi_level_counts() -> None:
    """GB2312 辅助集合应与标准汉字数量一致。"""
    level_1 = gb2312_level_1_characters()
    all_hanzi = gb2312_hanzi_characters()

    assert len(level_1) == 3755
    assert len(all_hanzi) == 6763
    assert level_1 < all_hanzi


def test_extract_template_non_ascii_characters(tmp_path: Path) -> None:
    """模板提取应收集每个 HTML 文件中的非 ASCII 字面量。"""
    (tmp_path / "first.html").write_text("<p>摸鱼日历 · café</p>", encoding="utf-8")
    (tmp_path / "second.html").write_text("<span>温度 23° → 晴</span>", encoding="utf-8")
    (tmp_path / "ignored.txt").write_text("不应读取", encoding="utf-8")

    characters = extract_template_non_ascii_characters(tmp_path)

    assert characters == set("摸鱼日历·é温度°→晴")


def test_base_characters_cover_ipa_phonetics_and_stress_marks() -> None:
    """基础字符集必须覆盖 ECDICT 英语音标符号（如 /ˈbæləns/、/ˌɪntəˈnæʃnəl/、/θɪŋk/）。"""
    from scripts.build_fonts import base_characters

    base = base_characters()
    for ipa_sample in ("ˈbæləns", "ˌɪntəˈnæʃnəl", "θɪŋk", "ʒʊə", "ɑːɔːɜːʌ"):
        assert set(ipa_sample).issubset(base)


def test_build_charsets_covers_post_gb2312_hanzi_and_slims_title_cjk() -> None:
    """full_cjk 应覆盖 GB2312 之外的现代通用汉字，title_cjk 应精简于 level_1_cjk。"""
    from scripts.build_fonts import PROJECT_ROOT, build_charsets, gbk_hanzi_characters

    gbk = gbk_hanzi_characters()
    assert len(gbk) == 20902
    charsets = build_charsets(PROJECT_ROOT)
    assert set("镕喆淼囧啰煊琪瑶宸梓萱").issubset(charsets["full_cjk"])
    assert set("摸鱼日历立春冬至今日休市").issubset(charsets["title_cjk"])
    assert charsets["title_cjk"] < charsets["level_1_cjk"] < charsets["full_cjk"]
