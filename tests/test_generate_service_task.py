"""Tests for windows/generate_service_task.py — #912 Windows twin.

Loaded as a standalone script via importlib (it lives under windows/, not a
package). No real Task Scheduler registration is ever attempted.
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT_PATH = _REPO_ROOT / "windows" / "generate_service_task.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("generate_service_task", _SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["generate_service_task"] = module
    spec.loader.exec_module(module)
    return module


gst = _load_module()


def test_source_never_imports_i6_core() -> None:
    tree = ast.parse(_SCRIPT_PATH.read_text(encoding="utf-8"))
    banned = {
        "gate",
        "graph",
        "mcp_hybrid_server",
        "gate_ops",
        "gate_auth",
        "gate_memory",
        "agentic",
        "sync",
        "telegram",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in banned
        if isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in banned


def test_refuses_without_confirm_and_reason(capsys) -> None:
    with patch("generate_service_task.platform.system", return_value="Windows"):
        assert gst.main(["--service", "gate"]) == 1
    err = capsys.readouterr().err
    assert "--confirm" in err
    assert "--reason" in err
    assert "ALWAYS-ON" in err


def test_refuses_empty_reason() -> None:
    with patch("generate_service_task.platform.system", return_value="Windows"):
        assert gst.main(["--service", "gate", "--confirm", "--reason", "   "]) == 1


def test_non_windows_refuses() -> None:
    with patch("generate_service_task.platform.system", return_value="Linux"):
        assert gst.main(["--service", "gate", "--confirm", "--reason", "x"]) == 3


def test_writes_xml_without_registering_or_embedding_key(tmp_path: Path, capsys) -> None:
    home = tmp_path / "home"
    home.mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"api": {"port": 8787}}), encoding="utf-8")
    with (
        patch("generate_service_task.platform.system", return_value="Windows"),
        patch("generate_service_task.Path.home", return_value=home),
        patch("utils.win_schtasks.Path.home", return_value=home),
    ):
        rc = gst.main([
            "--service",
            "gate",
            "--confirm",
            "--reason",
            "keep RAG up for lab use",
            "--config",
            str(cfg),
            "--api-key-target",
            "com.cgfixit.cyclaw.api-key",
        ])
    assert rc == 0
    xml_path = home / ".CyClaw" / "tasks" / "CyClaw-gate.xml"
    cmd_path = home / ".CyClaw" / "tasks" / "CyClaw-gate.cmd"
    assert xml_path.exists()
    text = xml_path.read_bytes().decode("utf-16")
    assert "schtasks /Create" not in text
    assert "LogonTrigger" in text
    assert "<Interval>PT1M</Interval>" in text
    cmd = cmd_path.read_text(encoding="utf-8")
    assert "gate.py" in cmd
    assert "CyClaw-CredMan-Env.ps1" in cmd
    assert "CYCLAW_API_KEY" in cmd
    assert "sk-ant-" not in cmd
    assert "xai-" not in cmd
    out = capsys.readouterr().out
    assert "schtasks /Create" in out
    assert "keep RAG up for lab use" in out
    assert "<Count>5</Count>" in text
    assert "max 5 restarts" in out



def test_write_generated_task_restart_count_is_five(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"api": {"port": 8787}}), encoding="utf-8")
    with (
        patch("generate_service_task.platform.system", return_value="Windows"),
        patch(
            "generate_service_task.win_schtasks.write_generated_task",
            return_value=(Path("x.xml"), Path("x.cmd")),
        ) as mock_write,
    ):
        gst.main([
            "--service",
            "gate",
            "--confirm",
            "--reason",
            "x",
            "--config",
            str(cfg),
        ])
    assert mock_write.called
    assert mock_write.call_args.kwargs["restart_count"] == 5
    assert mock_write.call_args.kwargs["restart_interval"] == "PT1M"
    assert mock_write.call_args.kwargs["execution_time_limit"] == "PT0S"


def test_non_numeric_api_port_exits_3(tmp_path: Path, capsys) -> None:
    home = tmp_path / "home"
    home.mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"api": {"port": "abc"}}), encoding="utf-8")
    with (
        patch("generate_service_task.platform.system", return_value="Windows"),
        patch("generate_service_task.Path.home", return_value=home),
        patch("utils.win_schtasks.Path.home", return_value=home),
    ):
        try:
            rc = gst.main([
                "--service",
                "gate",
                "--confirm",
                "--reason",
                "x",
                "--config",
                str(cfg),
            ])
        except SystemExit as exc:
            rc = exc.code
    assert rc == 3
    err = capsys.readouterr().err
    assert "api.port" in err
    assert "abc" in err
    assert not (home / ".CyClaw" / "tasks" / "CyClaw-gate.xml").exists()


def test_scalar_api_section_falls_back_to_8787(tmp_path: Path, capsys) -> None:
    home = tmp_path / "home"
    home.mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"api": "nope"}), encoding="utf-8")
    with (
        patch("generate_service_task.platform.system", return_value="Windows"),
        patch("generate_service_task.Path.home", return_value=home),
        patch("utils.win_schtasks.Path.home", return_value=home),
    ):
        rc = gst.main([
            "--service",
            "gate",
            "--confirm",
            "--reason",
            "x",
            "--config",
            str(cfg),
        ])
    assert rc == 0
    out = capsys.readouterr().out
    assert "service:        gate (port 8787)" in out


@pytest.mark.parametrize("raw_port", ["9000", True, False, None, 90.5, 0, -1, 65536])
def test_quoted_or_non_int_api_port_exits_3(tmp_path: Path, capsys, raw_port) -> None:
    # Invalid config must fail before publishing any service artifact.
    home = tmp_path / "home"
    home.mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"api": {"port": raw_port}}), encoding="utf-8")
    with (
        patch("generate_service_task.platform.system", return_value="Windows"),
        patch("generate_service_task.Path.home", return_value=home),
        patch("utils.win_schtasks.Path.home", return_value=home),
        pytest.raises(SystemExit) as exc_info,
    ):
        gst.main(["--service", "gate", "--confirm", "--reason", "x", "--config", str(cfg)])
    assert exc_info.value.code == 3
    assert repr(raw_port) in capsys.readouterr().err
    assert not (home / ".CyClaw" / "tasks" / "CyClaw-gate.xml").exists()


def test_malformed_yaml_exits_3(tmp_path: Path, capsys) -> None:
    home = tmp_path / "home"
    home.mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text("api: [unclosed\n", encoding="utf-8")
    with (
        patch("generate_service_task.platform.system", return_value="Windows"),
        patch("generate_service_task.Path.home", return_value=home),
        pytest.raises(SystemExit) as exc_info,
    ):
        gst.main(["--service", "gate", "--confirm", "--reason", "x", "--config", str(cfg)])
    assert exc_info.value.code == 3
    assert "could not read" in capsys.readouterr().err


@pytest.mark.parametrize(("throttle", "expected"), [
    ("59", None), ("2678401", None),
    ("60", "PT1M"), ("90", "PT1M30S"), ("2678400", "PT44640M"),
])
def test_throttle_stays_inside_task_scheduler_restart_range(tmp_path: Path, throttle: str, expected: str | None) -> None:
    # RestartOnFailure/Interval is PT1M..P31D in the Task Scheduler schema;
    # schtasks /Create /XML refuses anything outside it.
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"api": {"port": 8787}}), encoding="utf-8")
    with (
        patch("generate_service_task.platform.system", return_value="Windows"),
        patch(
            "generate_service_task.win_schtasks.write_generated_task",
            return_value=(Path("x.xml"), Path("x.cmd")),
        ) as mock_write,
    ):
        rc = gst.main(["--service", "gate", "--confirm", "--reason", "x",
                       "--config", str(cfg), "--throttle-sec", throttle])
    if expected is None:
        assert rc == 2
        assert not mock_write.called
    else:
        assert mock_write.call_args.kwargs["restart_interval"] == expected
