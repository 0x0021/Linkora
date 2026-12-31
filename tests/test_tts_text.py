"""TTS 文本清洗与切段测试。"""
from __future__ import annotations

from src.tts.text import clean_text_for_tts, split_text_for_tts


def test_cleans_markdown_symbols_links_and_emoji():
    raw = (
        "# 标题\n"
        "**加粗** 和 *斜体* 还有 ~~删除线~~，"
        "详见 [操作手册](https://example.com/doc?a=1) 与 https://example.com/x 。\n"
        "> 引用一句\n"
        "- 第一项\n"
        "1. 第二项\n"
        "---\n"
        "完成 🎉✅"
    )
    out = clean_text_for_tts(raw)
    for ch in ("#", "*", "~~", "http", "](", "🎉", "✅", ">", "---"):
        assert ch not in out, f"残留符号 {ch!r}: {out!r}"
    assert "标题" in out
    assert "操作手册" in out  # 链接保留文字，去掉 URL
    assert "完成" in out
    assert "第一项" in out


def test_code_block_replaced_with_hint():
    raw = "先看这段：\n```python\nprint(1)\n```\n后面继续说明。"
    out = clean_text_for_tts(raw)
    assert "print(1)" not in out
    assert "代码我发文字给你" in out
    assert "先看这段" in out and "后面继续说明" in out


def test_code_only_returns_empty_to_skip_voice():
    assert clean_text_for_tts("```bash\nls -la\n```") == ""
    assert clean_text_for_tts("```\n只代码\n```\n```\n再来一段\n```") == ""
    assert clean_text_for_tts("🎉🎉🎉") == ""
    assert clean_text_for_tts("") == ""


def test_table_removed_and_hinted():
    raw = "结论如下：\n| 名称 | 数值 |\n| --- | --- |\n| CPU | 90% |\n| 内存 | 50% |\n谢谢。"
    out = clean_text_for_tts(raw)
    assert "|" not in out
    assert "名称" not in out
    assert "表格内容我发文字给你" in out
    assert "90%" not in out
    assert "结论如下" in out


def test_numbers_units_readable():
    out = clean_text_for_tts("CPU 占用 90%，温度 65℃，API 已恢复。")
    assert "百分之90" in out
    assert "65摄氏度" in out
    assert "API" not in out  # 英文缩写按字母中文化读出，避免模型 OOV 跳过
    assert "诶批爱" in out
    assert "2026年" in clean_text_for_tts("2026年12月31日到期")


def test_english_words_spelled_by_letter():
    out = clean_text_for_tts("请打开 VPN 后访问 Linkora")
    assert "维批恩" in out  # VPN → V P N
    assert "Linkora" not in out and "艾勒爱恩" in out


def test_inline_code_and_image_handling():
    raw = "执行 `重启服务` 后查看 ![截图](./a.png) 的结果。"
    out = clean_text_for_tts(raw)
    assert "`" not in out
    assert "a.png" not in out
    assert "重启服务" in out
    assert "的结果" in out


def test_split_short_text_single_segment():
    assert split_text_for_tts("你好，世界。") == ["你好，世界。"]


def test_split_empty():
    assert split_text_for_tts("") == []
    assert split_text_for_tts("   \n ") == []


def test_split_long_text_respects_limit_and_order():
    text = "".join(f"这是第{i}句说明，内容用于测试超长切分逻辑。" for i in range(40))
    # 句子之间没有句号，按逗号断；总长 > 600
    segments = split_text_for_tts(text, 100)
    assert len(segments) > 6
    assert all(len(s) <= 100 for s in segments)
    assert "".join(segments) == text  # 无内容丢失、顺序不变


def test_split_prefers_sentence_boundaries():
    sentences = ["第一句很短。", "第二句也很短！", "第三句稍微长一点点，但仍然不长？"] * 3
    text = "".join(sentences)
    segments = split_text_for_tts(text, 40)
    for seg in segments:
        assert len(seg) <= 40
        # 段尾应是句末标点（除非是最后一段或硬切场景）
        assert seg[-1] in "。！？" or seg == segments[-1]
    assert "".join(segments) == text


def test_split_invalid_limit_falls_back_to_default():
    text = "短句。" * 200
    segments = split_text_for_tts(text, 0)
    assert all(len(s) <= 250 for s in segments)
    assert "".join(segments) == text


def test_spell_english_false_keeps_english_for_bilingual_engine():
    out = clean_text_for_tts("请打开 VPN 后访问 Linkora", spell_english=False)
    assert "VPN" in out and "Linkora" in out
    assert "维批恩" not in out


def test_parentheses_become_pause_and_duplicate_commas_collapsed():
    out = clean_text_for_tts("知识库里没有（只有通用指引）。")
    assert "（" not in out and "）" not in out
    assert "，" in out
    assert "，。" not in out and "，，" not in out


def test_split_adds_sentence_end_for_unpunctuated_lines():
    segs = split_text_for_tts("打印机在东侧\n报修电话 1234\n先重启再试")
    assert segs == ["打印机在东侧。报修电话 1234。先重启再试。"]


def test_split_keeps_line_ending_colon():
    segs = split_text_for_tts("清单如下：\n第一项。\n第二项。")
    assert segs == ["清单如下：第一项。第二项。"]
