"""Real Git integration tests for GitOps against local bare repositories."""

import subprocess
from pathlib import Path

import pytest

from gitlab_watcher.git_ops import GitOps


pytestmark = pytest.mark.integration


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run a real git command for test fixture setup."""
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def git_repo_pair(tmp_path: Path) -> tuple[Path, Path]:
    """Create a real bare remote repo and a cloned local working repo on 'master'."""
    bare = tmp_path / "remote.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "master")

    local = tmp_path / "local"
    _git(tmp_path, "clone", str(bare), str(local))
    _git(local, "config", "user.email", "test@example.com")
    _git(local, "config", "user.name", "Test User")
    _git(local, "config", "commit.gpgsign", "false")

    (local / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    _git(local, "add", "README.md")
    _git(local, "commit", "-m", "Initial commit")
    _git(local, "push", "-u", "origin", "master")

    return bare, local


class TestGitOpsIntegration:
    """Integration tests exercising GitOps with real git binaries and repositories."""

    def test_branch_commit_push_and_unpushed_detection(
        self, git_repo_pair: tuple[Path, Path]
    ) -> None:
        """Verify full branch creation, commit, unpushed detection, push, and cleanup flow."""
        _, local = git_repo_pair
        git = GitOps(local)

        # Verify initial repository state
        assert git.get_current_branch() == "master"
        initial_sha = git.get_current_commit()
        assert len(initial_sha) == 40
        assert git.get_remote_url() is not None
        assert git.has_uncommitted_changes() is False
        assert git.has_unpushed_work("master") is False

        # Create and switch to a new feature branch
        ok, err = git.checkout("42-add-feature", create=True)
        assert ok is True, f"checkout failed: {err}"
        assert git.get_current_branch() == "42-add-feature"
        assert git.branch_exists("42-add-feature") is True
        assert git.branch_exists("does-not-exist") is False
        # Flag-like names and "--" must never be interpreted as git rev-parse options
        assert git.branch_exists("--abbrev-ref") is False
        assert git.branch_exists("--") is False

        # Calling checkout again on the same branch is a clean no-op
        ok_again, err_again = git.checkout("42-add-feature", create=True)
        assert ok_again is True
        assert err_again == ""

        # Modify a file -> uncommitted changes detected
        (local / "feature.txt").write_text("new feature\n", encoding="utf-8")
        assert git.has_uncommitted_changes() is True

        # Stage and commit -> clean working tree, unpushed commits detected
        assert git.add("feature.txt") is True
        assert git.commit("Add feature file") is True
        assert git.has_uncommitted_changes() is False
        assert git.get_current_commit() != initial_sha
        assert git.has_unpushed_work("master") is True
        assert git.has_unpushed_commits("42-add-feature") is True

        # Push with upstream -> no longer unpushed
        assert git.push("origin", "42-add-feature", set_upstream=True, retries=0) is True
        assert git.has_unpushed_commits("42-add-feature") is False
        assert git.has_unpushed_to_remote() is False

        # Another local commit -> detected by both has_unpushed_to_remote and has_unpushed_commits
        (local / "feature.txt").write_text("new feature v2\n", encoding="utf-8")
        assert git.add(".") is True
        assert git.commit("Update feature file") is True
        assert git.has_unpushed_to_remote() is True
        assert git.has_unpushed_commits("42-add-feature") is True

    def test_fetch_pull_and_force_delete_branch(
        self, git_repo_pair: tuple[Path, Path], tmp_path: Path
    ) -> None:
        """Verify fetch/pull syncs commits from a second clone and delete_branch removes branches."""
        bare, local = git_repo_pair
        git = GitOps(local)

        # Create an unmerged local branch and switch back to master
        ok, err = git.checkout("99-temp-branch", create=True)
        assert ok is True, f"checkout failed: {err}"
        (local / "temp.txt").write_text("temp\n", encoding="utf-8")
        assert git.add("temp.txt") is True
        assert git.commit("Temp commit") is True

        ok_master, err_master = git.checkout("master")
        assert ok_master is True, f"checkout master failed: {err_master}"

        # Safe delete (-d) refuses unmerged branch; force delete (-D) succeeds
        assert git.delete_branch("99-temp-branch", force=False) is False
        assert git.branch_exists("99-temp-branch") is True
        assert git.delete_branch("99-temp-branch", force=True) is True
        assert git.branch_exists("99-temp-branch") is False

        # Push a new commit from a second clone to simulate a merged MR on remote
        peer = tmp_path / "peer"
        _git(tmp_path, "clone", str(bare), str(peer))
        _git(peer, "config", "user.email", "peer@example.com")
        _git(peer, "config", "user.name", "Peer User")
        _git(peer, "config", "commit.gpgsign", "false")
        (peer / "merged.txt").write_text("from remote\n", encoding="utf-8")
        _git(peer, "add", "merged.txt")
        _git(peer, "commit", "-m", "Merged commit on remote")
        _git(peer, "push", "origin", "master")

        # Fetch and pull in local repo -> receives merged.txt
        assert git.fetch("origin") is True
        assert git.pull("origin", "master") is True
        assert (local / "merged.txt").read_text(encoding="utf-8") == "from remote\n"

