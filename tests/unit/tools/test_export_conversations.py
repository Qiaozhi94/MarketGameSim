"""export_conversations 回归测试：Claude 会话目录编码、相对路径解析、默认并集与显式 prune。

2026-12-06 复现的缺陷：仓库旧版把默认项目写死为 Windows 路径、编码 Linux 路径时丢掉开头的
``-``、不解析相对路径，且导出前先删光旧档——源会话存储找不到（或已按保留期剪枝）时，
已提交的归档被整批清空。这里锁住修复后的行为。

加载方式沿用本仓既有约定（importlib 加载 `tools/` 下的脚本），因为本仓未配置 pytest
`pythonpath`。源会话存储一律伪造在 tmp_path 下的 HOME 里，不读本机真实记录。
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[3]


def _load() -> object:
    spec = importlib.util.spec_from_file_location(
        "export_conversations", ROOT / "tools" / "export_conversations.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # 脚本内的 dataclass 解析注解时要按模块名回查 sys.modules
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ec = _load()


def _fake_claude_session(home: pathlib.Path, project: pathlib.Path, session_id: str) -> None:
    store = home / ".claude" / "projects" / ec._claude_project_dir(str(project))
    store.mkdir(parents=True, exist_ok=True)
    records = [
        {
            "type": "user",
            "timestamp": "2026-12-06T01:00:00Z",
            "message": {"content": f"问题 {session_id}"},
        },
        {
            "type": "assistant",
            "timestamp": "2026-12-06T01:00:05Z",
            "message": {"model": "m", "content": [{"type": "text", "text": "回答"}]},
        },
    ]
    (store / f"{session_id}.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records), encoding="utf-8"
    )


@pytest.fixture
def env(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, pathlib.Path]:
    home = tmp_path / "home"
    project = tmp_path / "work" / "MarketGameSim"
    out = project / "conversations"
    (out / "claude").mkdir(parents=True)
    (out / "claude" / "old-session.md").write_text("已归档的旧会话", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(project)
    return {"home": home, "project": project, "out": out}


def _run(monkeypatch: pytest.MonkeyPatch, *args: str) -> None:
    monkeypatch.setattr(sys, "argv", ["export_conversations.py", *args])
    ec.main()


def _archived(out: pathlib.Path) -> set[str]:
    return {p.name for p in (out / "claude").glob("*.md")}


def test_claude_dir_keeps_leading_dash_for_posix_and_matches_windows_layout() -> None:
    assert ec._claude_project_dir("/home/u/projects/MarketGameSim") == (
        "-home-u-projects-MarketGameSim"
    )
    assert ec._claude_project_dir("D:/Projects/market-game-sim") == "D--Projects-market-game-sim"
    assert ec._claude_project_dir("D:\\Projects\\market-game-sim") == "D--Projects-market-game-sim"


def test_relative_project_dir_is_resolved_and_sessions_exported(
    env: dict[str, pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_claude_session(env["home"], env["project"], "s1")
    _fake_claude_session(env["home"], env["project"], "s2")
    _run(monkeypatch, "--project-dir", ".", "--out", "conversations")
    assert {"s1.md", "s2.md"} <= _archived(env["out"])


@pytest.mark.parametrize("prune", [False, True])
def test_empty_source_never_wipes_existing_archive(
    env: dict[str, pathlib.Path], monkeypatch: pytest.MonkeyPatch, prune: bool
) -> None:
    _run(monkeypatch, "--project-dir", ".", *(["--prune"] if prune else []))
    assert _archived(env["out"]) == {"old-session.md"}


def test_default_union_keeps_sessions_no_longer_in_source(
    env: dict[str, pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_claude_session(env["home"], env["project"], "s1")
    _fake_claude_session(env["home"], env["project"], "s2")
    _run(monkeypatch, "--project-dir", ".")
    assert _archived(env["out"]) == {"old-session.md", "s1.md", "s2.md"}


def test_explicit_prune_removes_sessions_no_longer_in_source(
    env: dict[str, pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_claude_session(env["home"], env["project"], "s1")
    _run(monkeypatch, "--project-dir", ".", "--prune")
    assert _archived(env["out"]) == {"s1.md"}
