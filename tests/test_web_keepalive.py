"""Web 服务 keep-alive 超时回归测试。

uvicorn 默认 ``timeout_keep_alive=5`` 秒，与前端 5 秒轮询（``/api/dashboard/stream-data``
等）周期首尾相接：浏览器恰好复用刚被服务端关闭的空闲连接，Safari 报「网络连接已中断」
/ ``TypeError: Load failed``，请求直接丢失。``run_web`` 必须显式把该超时拉大到
远高于轮询间隔。
"""
from __future__ import annotations

import web.api as web_api


def test_run_web_keepalive_exceeds_poll_interval(monkeypatch):
    captured: dict = {}

    def fake_run(app, **kwargs):
        captured["app"] = app
        captured.update(kwargs)

    monkeypatch.setattr("uvicorn.run", fake_run)
    monkeypatch.setattr("src.config_backup.maybe_backup", lambda: None)

    web_api.run_web(port=8321, host="127.0.0.1")

    assert captured["port"] == 8321
    # 远大于 5s 轮询间隔，避免连接关闭与复用撞在同一秒
    assert captured["timeout_keep_alive"] >= 30
