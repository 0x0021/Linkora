"""TTS 引擎选择与体检测试（纯目录结构，不真正加载模型）。"""
from __future__ import annotations

from src.tts import sherpa_engine as se


def _make_model(root, name, model_file):
    d = root / name
    (d / "dict").mkdir(parents=True)
    for f in (model_file, "lexicon.txt", "tokens.txt"):
        (d / f).write_bytes(b"x")
    return d


def test_prefers_melo_when_both_models_present(tmp_path):
    _make_model(tmp_path, se.MELO_SUBDIR, se.MELO_MODEL_NAME)
    _make_model(tmp_path, se.MATCHA_SUBDIR, se.ACOUSTIC_MODEL_NAME)
    (tmp_path / se.VOCODER_NAME).write_bytes(b"x")
    assert se.engine_kind(tmp_path) == se.ENGINE_MELO
    assert se.engine_reads_english(tmp_path) is True
    p = se._resolve_paths(tmp_path)
    assert p["model_dir"] == tmp_path / se.MELO_SUBDIR
    assert p["acoustic_model"] == tmp_path / se.MELO_SUBDIR / se.MELO_MODEL_NAME


def test_falls_back_to_matcha_when_only_legacy_model_installed(tmp_path):
    _make_model(tmp_path, se.MATCHA_SUBDIR, se.ACOUSTIC_MODEL_NAME)
    (tmp_path / se.VOCODER_NAME).write_bytes(b"x")
    assert se.engine_kind(tmp_path) == se.ENGINE_MATCHA
    assert se.engine_reads_english(tmp_path) is False
    p = se._resolve_paths(tmp_path)
    assert p["vocoder"] == tmp_path / se.VOCODER_NAME


def test_direct_subdir_paths_are_recognized(tmp_path):
    melo = _make_model(tmp_path, se.MELO_SUBDIR, se.MELO_MODEL_NAME)
    assert se.engine_kind(melo) == se.ENGINE_MELO
    matcha = _make_model(tmp_path, se.MATCHA_SUBDIR, se.ACOUSTIC_MODEL_NAME)
    assert se.engine_kind(matcha) == se.ENGINE_MATCHA


def test_environment_reports_missing_when_empty(tmp_path):
    env = se.check_environment(tmp_path)
    assert env["ready"] is False
    assert "model" in env["missing"]


def test_environment_ready_for_melo_without_separate_vocoder(tmp_path):
    _make_model(tmp_path, se.MELO_SUBDIR, se.MELO_MODEL_NAME)
    env = se.check_environment(tmp_path)
    assert env["ready"] is True
    assert env["engine"] == se.ENGINE_MELO
    assert "vocoder" not in env["checks"]
    assert env["missing"] == []
