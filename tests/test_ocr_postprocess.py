"""OCR 字符级紧凑与后处理管线测试。

重点验证：无意义空格/符号/空行被压掉，结构化标记行原样保留，
业务短值不被误删，配置总开关 enabled 真正生效。
"""
from __future__ import annotations

from types import SimpleNamespace

from src.ocr_postprocess import compact_ocr_text, run_ocr_postprocess
from src.tools.parse_document import post_process_ocr_text


class TestCompactOcrText:
    def test_removes_meaningless_spaces_and_symbols(self):
        raw = "  餐票  申请  \n费用  123  元\n~~~~\n···\n>>>\n"
        assert compact_ocr_text(raw) == "餐票申请\n费用123元"

    def test_keeps_ascii_word_spacing(self):
        assert compact_ocr_text("2026-12-31 11:13\nEAI  SQL") == "2026-12-31 11:13\nEAI SQL"

    def test_removes_zero_width_and_control_chars(self):
        assert compact_ocr_text("金额\u200b：\u200b500元\x07") == "金额：500元"

    def test_dedups_punctuation_and_edge_decor(self):
        assert compact_ocr_text("注意！！！\n- 项目A -\n*完成*") == "注意！\n项目A\n完成"

    def test_dedups_blank_and_repeated_lines(self):
        raw = "申请人\n\n\n\n申请人\n王五\n   \n王五"
        assert compact_ocr_text(raw) == "申请人\n王五"

    def test_keeps_short_business_values(self):
        raw = "*申请人\n是\n*所属项目\n无\n*数量\n20"
        assert compact_ocr_text(raw) == "申请人\n是\n所属项目\n无\n数量\n20"

    def test_protects_structural_markers(self):
        raw = (
            "[图片消息](mediaId=$iwABC)\n"
            "———— 图片识别内容 ————\n"
            '<card title="图片内容">\n'
            " 联系  IT  老师  \n"
            "</card>\n"
            "———— 图片识别内容结束 ————\n"
            "<<<历史消息>>>"
        )
        out = compact_ocr_text(raw)
        assert "[图片消息](mediaId=$iwABC)" in out
        assert "———— 图片识别内容 ————" in out
        assert '<card title="图片内容">' in out
        assert "</card>" in out
        assert "———— 图片识别内容结束 ————" in out
        assert "<<<历史消息>>>" in out
        assert "联系IT老师" in out


class TestRunOcrPostprocess:
    def _cfg(self, *, enabled: bool = True, steps: dict | None = None):
        return SimpleNamespace(
            ocr_postprocess=SimpleNamespace(
                enabled=enabled,
                enabled_steps=steps or {},
                min_chars=5,
            )
        )

    def test_respects_global_disabled_switch(self, monkeypatch):
        import src.shared_state as ss
        monkeypatch.setattr(ss, "get_config", lambda: self._cfg(enabled=False))
        raw = "  餐票  申请  \n~~~"
        out, skipped = run_ocr_postprocess(raw)
        assert out == raw
        assert skipped is False

    def test_enabled_runs_compaction(self, monkeypatch):
        import src.shared_state as ss
        monkeypatch.setattr(ss, "get_config", lambda: self._cfg())
        out, skipped = run_ocr_postprocess("  餐票  申请单  \n~~~")
        assert out == "餐票申请单"
        assert skipped is False

    def test_disabled_substep_preserved(self, monkeypatch):
        import src.shared_state as ss
        monkeypatch.setattr(
            ss, "get_config",
            lambda: self._cfg(steps={"dedup_punctuation": False}),
        )
        out, _ = run_ocr_postprocess("注意！！！")
        assert out == "注意！！！"

    def test_short_text_skipped(self, monkeypatch):
        import src.shared_state as ss
        monkeypatch.setattr(ss, "get_config", lambda: self._cfg())
        _, skipped = run_ocr_postprocess("~~~")
        assert skipped is True


def test_post_process_ocr_text_uses_shared_compaction():
    raw = "返回\n 联系  IT  老师 \n备注\n请  输入\n~~~~"
    result = post_process_ocr_text(raw)
    assert "联系IT老师" in result
    assert "请输入" in result
    assert "~~~" not in result
    assert "  " not in result
