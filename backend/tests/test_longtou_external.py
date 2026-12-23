"""联动本机行情终端（同花顺/通达信）的纯逻辑单测。

真实枚举窗口 / 拉起终端不测（依赖本机装了什么），用 monkeypatch 覆盖
`find_terminal` 与 `launch_terminal`，只测分支与入参清洗。
"""

from __future__ import annotations

import pytest

from app.custom.longtou import external


@pytest.fixture(autouse=True)
def _no_window_title(monkeypatch: pytest.MonkeyPatch) -> None:
    """窗口标题读取在假 hwnd 上没有意义，统一返回空串。"""
    monkeypatch.setattr(external, "_window_title", lambda hwnd: "")


def test_strips_suffix_and_sends_six_digits(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[int, str]] = []
    monkeypatch.setattr(external, "find_terminal", lambda: (9527, "同花顺"))
    out = external.open_symbol("600814.SH", sender=lambda hwnd, code: sent.append((hwnd, code)))
    assert out["ok"] is True
    assert out["target"] == "同花顺"
    assert "已发送 600814" in out["hint"]
    assert sent == [(9527, "600814")]


def test_missing_terminal_returns_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(external, "find_terminal", lambda: None)
    monkeypatch.setattr(external, "launch_terminal", lambda: None)
    monkeypatch.setattr(external, "launch_candidates", lambda: [])
    out = external.open_symbol("300047.SZ", sender=lambda hwnd, code: None)
    assert out["ok"] is False
    assert "没检测到" in out["hint"]


def test_auto_launch_sends_code_when_window_appears(monkeypatch: pytest.MonkeyPatch) -> None:
    """没运行时先拉起；窗口出现后仍要发代码，并在提示里说明「已启动并发送」。"""
    sent: list[tuple[int, str]] = []
    monkeypatch.setattr(external, "find_terminal", lambda: None)
    monkeypatch.setattr(external, "launch_terminal", lambda: (6001, "同花顺"))
    out = external.open_symbol("000001", sender=lambda hwnd, code: sent.append((hwnd, code)))
    assert out["ok"] is True
    assert sent == [(6001, "000001")]
    assert "已启动并发送" in out["hint"]


def test_launch_disabled_does_not_send(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[int] = []
    monkeypatch.setattr(external, "find_terminal", lambda: None)
    monkeypatch.setattr(external, "launch_candidates", lambda: [])
    out = external.open_symbol(
        "000001",
        sender=lambda hwnd, code: called.append(1),
        auto_launch=False,
    )
    assert out["ok"] is False
    assert called == []


def test_launch_timeout_reports_installed_but_not_running(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(external, "find_terminal", lambda: None)
    monkeypatch.setattr(external, "launch_terminal", lambda: None)
    monkeypatch.setattr(external, "launch_candidates", lambda: [r"C:\ths\hexin.exe"])
    out = external.open_symbol("600000", sender=lambda hwnd, code: None)
    assert out["ok"] is False
    assert "hexin.exe" in out["hint"]


def test_bad_symbol_is_rejected() -> None:
    out = external.open_symbol("SZ", sender=lambda hwnd, code: None)
    assert out["ok"] is False
    assert "代码不合法" in out["hint"]


def test_sender_failure_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(external, "find_terminal", lambda: (1, "通达信"))

    def boom(hwnd: int, code: str) -> None:
        raise RuntimeError("access denied")

    out = external.open_symbol("600000", sender=boom)
    assert out["ok"] is False
    assert out["target"] == "通达信"
    assert "access denied" in out["hint"]


def test_launch_candidates_only_existing_files(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        external,
        "_LAUNCH_CANDIDATES",
        (r"C:\definitely\missing\hexin.exe", r"C:\Windows\notepad.exe"),
    )
    monkeypatch.setattr(external, "_registry_candidates", lambda: [])
    cands = external.launch_candidates()
    assert len(cands) == 1
    assert cands[0].lower().endswith("notepad.exe")
