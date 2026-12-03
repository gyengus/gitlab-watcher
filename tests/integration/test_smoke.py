"""Smoke tests verifying packaging, module imports, CLI entry points, and config parsing."""

import importlib
import os
import pkgutil
import runpy
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

import gitlab_watcher
from gitlab_watcher.config import parse_bash_config


pytestmark = pytest.mark.smoke

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = str(REPO_ROOT / "src")


def _build_env() -> dict[str, str]:
    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{SRC_DIR}:{existing_pythonpath}" if existing_pythonpath else SRC_DIR
    return env


def _run_module(*args: str) -> subprocess.CompletedProcess[str]:
    """Execute python -m gitlab_watcher with PYTHONPATH pointing to src/."""
    return subprocess.run(
        [sys.executable, "-m", "gitlab_watcher", *args],
        capture_output=True,
        text=True,
        env=_build_env(),
        timeout=15,
    )


class TestCLISmoke:
    """Fast smoke tests for package entry points, imports, and CLI invocations."""

    def test_module_help_exits_zero(self) -> None:
        """Verify `python -m gitlab_watcher --help` runs cleanly and displays usage."""
        res = _run_module("--help")
        assert res.returncode == 0
        assert "GitLab Watcher" in res.stdout or "Usage:" in res.stdout

    def test_module_subcommands_help_exits_zero(self) -> None:
        """Verify `python -m gitlab_watcher run --help` and `sync-state --help` display usage."""
        for subcmd in ("run", "sync-state"):
            res = _run_module(subcmd, "--help")
            assert res.returncode == 0
            assert "Usage:" in res.stdout

    def test_module_missing_config_exits_nonzero(self, tmp_path: Path) -> None:
        """Verify invoking the CLI with a nonexistent config fails cleanly with a non-zero exit code."""
        missing = tmp_path / "does-not-exist.conf"
        res = _run_module("--config", str(missing))
        assert res.returncode != 0
        combined = (res.stdout + res.stderr).lower()
        assert "not found" in combined or "error" in combined

    def test_module_unknown_option_exits_with_usage_error(self) -> None:
        """Verify unknown CLI flags fail fast with Click usage exit code 2."""
        res = _run_module("--definitely-not-a-valid-flag")
        assert res.returncode == 2
        assert "no such option" in res.stderr.lower()

    def test_sync_state_entrypoint_help(self) -> None:
        """Verify the gitlab_watcher.cli:sync_state entry point runs --help cleanly."""
        res = subprocess.run(
            [
                sys.executable,
                "-c",
                "from gitlab_watcher.cli import sync_state; sync_state(['--help'])",
            ],
            capture_output=True,
            text=True,
            env=_build_env(),
            timeout=15,
        )
        assert res.returncode == 0
        assert "Usage:" in res.stdout

    def test_main_module_inprocess_help(self) -> None:
        """Verify `gitlab_watcher.__main__` executes cleanly in-process for `--help`."""
        with patch.object(sys, "argv", ["gitlab-watcher", "--help"]):
            with pytest.raises(SystemExit) as exc_info:
                runpy.run_module("gitlab_watcher", run_name="__main__")
        assert exc_info.value.code == 0

    def test_pyproject_script_entrypoints_resolve_to_callables(self) -> None:
        """Verify every console script declared in pyproject.toml resolves to a callable target."""
        pyproject_path = REPO_ROOT / "pyproject.toml"
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        scripts = data.get("project", {}).get("scripts", {})
        assert "gitlab-watcher" in scripts
        assert "gitlab-watcher-sync" in scripts

        for script_name, target in scripts.items():
            module_name, attr_name = target.split(":", 1)
            mod = importlib.import_module(module_name)
            func = getattr(mod, attr_name, None)
            assert callable(func), f"Entry point {script_name} -> {target} is not callable"

            # If installed on PATH (e.g. in CI after `pip install -e .[dev]`), execute `--help`
            executable = shutil.which(script_name)
            if executable:
                res = subprocess.run(
                    [executable, "--help"],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                assert res.returncode == 0, f"{script_name} --help failed: {res.stderr}"
                assert "Usage:" in res.stdout

    def test_all_package_submodules_import_cleanly(self) -> None:
        """Verify all modules under gitlab_watcher import cleanly and __version__ is defined."""
        assert isinstance(gitlab_watcher.__version__, str)
        assert len(gitlab_watcher.__version__) > 0

        imported = []
        for module_info in pkgutil.iter_modules(gitlab_watcher.__path__, prefix="gitlab_watcher."):
            if module_info.name.endswith(".__main__"):
                continue
            importlib.import_module(module_info.name)
            imported.append(module_info.name)

        assert "gitlab_watcher.watcher" in imported
        assert "gitlab_watcher.processor" in imported
        assert "gitlab_watcher.gitlab_client" in imported

    def test_sample_config_file_parses_without_error(self) -> None:
        """Verify the repository's sample gitlab-watcher.conf parses cleanly."""
        sample_conf = REPO_ROOT / "gitlab-watcher.conf"
        if not sample_conf.exists():
            pytest.skip("Sample gitlab-watcher.conf not present")

        parsed = parse_bash_config(sample_conf)
        assert isinstance(parsed, dict)
        assert "POLL_INTERVAL" in parsed or "PROJECT_DIRS" in parsed

