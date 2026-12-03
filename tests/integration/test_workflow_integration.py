"""Local workflow integration tests connecting Watcher, Processor, real GitOps, StateManager, and stub AI scripts."""

import stat
import subprocess
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import gitlab_watcher.processor as proc_mod
from gitlab_watcher.config import ProjectConfig
from gitlab_watcher.discord import DiscordWebhook
from gitlab_watcher.git_ops import GitOps
from gitlab_watcher.gitlab_client import GitLabClient, Issue, MergeRequest
from gitlab_watcher.processor import Processor
from gitlab_watcher.state import StateManager
from gitlab_watcher.watcher import Watcher


pytestmark = pytest.mark.integration


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def real_project_env(tmp_path: Path) -> tuple[Path, Path, ProjectConfig, StateManager]:
    """Set up a real bare remote, cloned project repo with PROJECT.md, and real StateManager."""
    bare = tmp_path / "remote.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "master")

    repo = tmp_path / "demo-project"
    _git(tmp_path, "clone", str(bare), str(repo))
    _git(repo, "config", "user.email", "bot@example.com")
    _git(repo, "config", "user.name", "Watcher Bot")
    _git(repo, "config", "commit.gpgsign", "false")

    (repo / "PROJECT.md").write_text("Project ID: 42\n", encoding="utf-8")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Initial commit")
    _git(repo, "push", "-u", "origin", "master")

    work_dir = tmp_path / "work"
    work_dir.mkdir(mode=0o700)
    state = StateManager(work_dir)
    project = ProjectConfig(project_id=42, path=repo, name="demo-project")

    yield bare, repo, project, state
    state.stop()


def _make_stub_script(tmp_path: Path, name: str, body: str) -> Path:
    """Create a POSIX shell stub script to act as a deterministic AI tool."""
    script = tmp_path / name
    script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


class TestWorkflowIntegration:
    """End-to-end local workflow tests using real git, real state files, and real subprocesses."""

    def test_issue_processing_comment_followup_and_post_merge_cleanup(
        self, real_project_env: tuple[Path, Path, ProjectConfig, StateManager], tmp_path: Path
    ) -> None:
        """Verify complete issue -> MR -> review comment -> post-merge cleanup lifecycle on real git."""
        bare, repo, project, state = real_project_env

        # Stub AI script: edits app.py, commits locally (leaving push to Processor safety net), prints /done
        stub = _make_stub_script(
            tmp_path,
            "stub_ai.sh",
            """set -e
printf '# updated by stub\\n' >> app.py
git add app.py
git commit -m "Apply AI update"
echo "Completed changes successfully /done"
""",
        )

        mock_gitlab = MagicMock(spec=GitLabClient)
        mock_gitlab.create_merge_request.return_value = MergeRequest(
            iid=10,
            title="Fix value",
            web_url="https://git.example.com/demo/merge_requests/10",
            source_branch="5-fix-value",
            state="opened",
        )
        mock_gitlab.create_note_award_emoji.return_value = True
        mock_discord = MagicMock(spec=DiscordWebhook)

        processor = Processor(
            gitlab=mock_gitlab,
            discord=mock_discord,
            state=state,
            gitlab_username="watcher-bot",
            label_in_progress="In progress",
            label_review="Review",
            ai_tool_mode="custom",
            ai_tool_custom_command=f"/bin/sh {stub} {{prompt}}",
            default_branch="master",
        )

        # 1. Process issue -> creates branch, runs stub AI, pushes to bare remote, creates MR
        issue = Issue(
            iid=5,
            title="Fix value",
            description="Update app.py",
            web_url="https://git.example.com/demo/issues/5",
            labels=[],
        )
        state.init_state(project.project_id)
        assert processor.process_issue(project, issue) is True

        # Verify branch was pushed to bare remote and tracked in state
        remote_branches = _git(bare, "branch", "--list").stdout
        assert "5-fix-value" in remote_branches
        loaded_state = state.load(project.project_id)
        assert "10" in loaded_state.tracked_mrs
        assert loaded_state.processing is False

        # 2. Process review comment on the MR -> runs stub AI again and pushes commit
        mr = MergeRequest(
            iid=10,
            title="Fix value",
            web_url="https://git.example.com/demo/merge_requests/10",
            source_branch="5-fix-value",
            state="opened",
        )
        assert processor.process_comment(project, mr, note_id=77, comment="Please add another line") is True
        assert (repo / "app.py").read_text(encoding="utf-8").count("# updated by stub") == 2

        # 3. Post-merge cleanup -> switches to master, deletes feature branch, clears MR from state
        processor.cleanup_after_merge(
            project=project,
            branch="5-fix-value",
            mr_title=mr.title,
            mr_url=mr.web_url,
            mr_iid=mr.iid,
        )
        git = GitOps(repo)
        assert git.get_current_branch() == "master"
        assert git.branch_exists("5-fix-value") is False
        assert "10" not in state.load(project.project_id).tracked_mrs

    def test_real_subprocess_timeout_terminates_process_group(
        self, real_project_env: tuple[Path, Path, ProjectConfig, StateManager], tmp_path: Path
    ) -> None:
        """Verify real subprocess timeout cleanly kills the AI process group using real threading."""
        _, repo, _, state = real_project_env

        stub = _make_stub_script(
            tmp_path,
            "slow_ai.sh",
            """echo "starting slow work"
sleep 30
""",
        )

        processor = Processor(
            gitlab=MagicMock(spec=GitLabClient),
            discord=MagicMock(spec=DiscordWebhook),
            state=state,
            gitlab_username="watcher-bot",
            label_in_progress="In progress",
            label_review="Review",
            ai_tool_mode="custom",
            ai_tool_custom_command=f"/bin/sh {stub} {{prompt}}",
            ai_tool_timeout=1,
        )

        # Use real threading.Thread so the reader thread does not block the timeout loop
        original_thread_cls = proc_mod._thread_cls
        proc_mod._thread_cls = threading.Thread
        try:
            ok, output = processor._run_ai_tool("test timeout", repo)
        finally:
            proc_mod._thread_cls = original_thread_cls

        assert ok is False
        assert "timed out after 1s" in output

    def test_instance_lock_prevents_concurrent_watcher_and_crash_recovery_resets_state(
        self, real_project_env: tuple[Path, Path, ProjectConfig, StateManager], tmp_path: Path
    ) -> None:
        """Verify real fcntl lock blocks a second Watcher instance and init_state recovers from crash."""
        _, repo, project, state = real_project_env
        work_dir = state.work_dir

        # Simulate a crashed run that left processing=True on disk
        state.add_tracked_mr(project.project_id, 21, "21-branch", created_by_watcher=True)
        state.set_processing(project.project_id, True)
        state.force_save_all()

        # New StateManager reading from the same work_dir recovers processing flag while keeping tracked_mrs
        recovered_state = StateManager(work_dir)
        try:
            recovered_state.init_state(project.project_id)
            loaded = recovered_state.load(project.project_id)
            assert loaded.processing is False
            assert "21" in loaded.tracked_mrs
        finally:
            recovered_state.stop()

        # Real fcntl instance locking between two Watchers on the same work_dir
        log_file = tmp_path / "watcher.log"
        cfg = tmp_path / "watcher.conf"
        cfg.write_text(
            f'GITLAB_URL="https://git.example.com"\n'
            f'GITLAB_TOKEN="valid-integration-token"\n'
            f'LOG_FILE="{log_file}"\n'
            f'PROJECT_DIRS=("{repo}")\n',
            encoding="utf-8",
        )
        mock_gitlab = MagicMock(spec=GitLabClient)
        mock_gitlab.get_current_user.return_value = {"username": "watcher-bot"}

        w1 = Watcher(
            config_path=str(cfg),
            work_dir=work_dir,
            disable_lock=False,
            gitlab=mock_gitlab,
            discord=MagicMock(spec=DiscordWebhook),
            processor=MagicMock(spec=Processor),
        )
        try:
            with pytest.raises(SystemExit) as exc_info:
                Watcher(
                    config_path=str(cfg),
                    work_dir=work_dir,
                    disable_lock=False,
                    gitlab=mock_gitlab,
                    discord=MagicMock(spec=DiscordWebhook),
                    processor=MagicMock(spec=Processor),
                )
            assert exc_info.value.code == 1
        finally:
            w1.stop()

        # Once w1 releases the lock, a new Watcher can acquire it cleanly
        w2 = Watcher(
            config_path=str(cfg),
            work_dir=work_dir,
            disable_lock=False,
            gitlab=mock_gitlab,
            discord=MagicMock(spec=DiscordWebhook),
            processor=MagicMock(spec=Processor),
        )
        w2.stop()
