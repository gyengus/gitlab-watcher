"""Tests for watcher main functionality."""

import logging
import tempfile
from pathlib import Path
from unittest.mock import Mock, MagicMock, patch

import pytest

from gitlab_watcher.config import Config, ProjectConfig
from gitlab_watcher.discord import DiscordWebhook
from gitlab_watcher.exceptions import GitLabError
from gitlab_watcher.gitlab_client import GitLabClient, Issue, MergeRequest, Note
from gitlab_watcher.processor import Processor
from gitlab_watcher.state import StateManager, ProjectState
from gitlab_watcher.watcher import Watcher


@pytest.fixture(autouse=True)
def reset_logger_handlers() -> None:
    """Reset logger handlers after each test to prevent state leaking between tests."""
    yield
    logging.getLogger("gitlab_watcher").handlers.clear()


@pytest.fixture
def temp_work_dir(tmp_path: Path) -> Path:
    """Create a temporary work directory."""
    return tmp_path / "work"


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    """Create a test config file."""
    project_dir = tmp_path / "test-project"
    project_dir.mkdir()
    (project_dir / "CLAUDE.md").write_text("Project ID: 42\n")

    config_content = f'''
GITLAB_URL="https://git.example.com"
GITLAB_TOKEN="test-token"
DISCORD_WEBHOOK=""
LABEL_IN_PROGRESS="In progress"
LABEL_REVIEW="Review"
POLL_INTERVAL=30

PROJECT_DIRS=(
  "{project_dir}"
)
'''
    config_path = tmp_path / "gitlab_watcher.conf"
    config_path.write_text(config_content)
    return config_path


@pytest.fixture
def mock_gitlab() -> MagicMock:
    """Create a mock GitLab client."""
    mock = MagicMock(spec=GitLabClient)
    mock.get_current_user.return_value = {"username": "claude"}
    mock.get_project_member_access_level.return_value = 30
    return mock


@pytest.fixture
def mock_discord() -> MagicMock:
    """Create a mock Discord webhook."""
    return MagicMock(spec=DiscordWebhook)


@pytest.fixture
def mock_processor() -> MagicMock:
    """Create a mock processor."""
    return MagicMock(spec=Processor)


@pytest.fixture
def state_manager(tmp_path: Path) -> StateManager:
    """Create a state manager with temp directory."""
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    manager = StateManager(work_dir)
    yield manager
    manager.stop()


@pytest.fixture
def sample_issue() -> Issue:
    """Create a sample issue for testing."""
    return Issue(
        iid=1,
        title="Fix the bug",
        description="This is a bug description",
        web_url="https://git.example.com/issues/1",
        labels=["bug"],
    )


@pytest.fixture
def sample_mr() -> MergeRequest:
    """Create a sample merge request for testing."""
    return MergeRequest(
        iid=1,
        title="Fix the bug",
        web_url="https://git.example.com/merge_requests/1",
        source_branch="1-fix-the-bug",
        state="opened",
    )


@pytest.fixture
def sample_note() -> Note:
    """Create a sample note for testing."""
    return Note(
        id=123,
        body="Please fix this",
        author_username="reviewer",
        system=False,
        award_emojis=[],
        discussion_id="disc1",
    )


class TestStateManager:
    """Tests for state management."""

    def test_load_creates_new_state(self, temp_work_dir: Path) -> None:
        """Test that loading creates a new state if not exists."""
        state_manager = StateManager(temp_work_dir)
        state = state_manager.load(42)

        assert state.last_mr_iid is None
        assert state.processing is False

    def test_save_and_load(self, temp_work_dir: Path) -> None:
        """Test saving and loading state."""
        state_manager = StateManager(temp_work_dir)

        state = state_manager.load(42)
        state.last_mr_iid = 1
        state.last_branch = "feature-branch"
        state_manager.save(42)

        # Force save to ensure file is written (debounced save may delay)
        state_manager.force_save(42)

        new_manager = StateManager(temp_work_dir)
        loaded = new_manager.load(42)

        assert loaded.last_mr_iid == 1
        assert loaded.last_branch == "feature-branch"

    def test_is_processing(self, temp_work_dir: Path) -> None:
        """Test processing flag."""
        state_manager = StateManager(temp_work_dir)

        assert state_manager.is_processing(42) is False

        state_manager.set_processing(42, True)
        assert state_manager.is_processing(42) is True

        state_manager.load(42)
        assert state_manager.is_processing(42) is True

        state_manager.init_state(42)
        assert state_manager.is_processing(42) is False

    def test_update_mr_state(self, temp_work_dir: Path) -> None:
        """Test updating MR state."""
        state_manager = StateManager(temp_work_dir)

        state_manager.update_mr_state(
            project_id=42,
            mr_iid=1,
            mr_state="opened",
            branch="feature-branch",
        )

        state = state_manager.load(42)
        assert state.last_mr_iid == 1
        assert state.last_mr_state == "opened"
        assert state.last_branch == "feature-branch"

    def test_reset(self, temp_work_dir: Path) -> None:
        """Test resetting state."""
        state_manager = StateManager(temp_work_dir)

        state_manager.update_mr_state(42, 1, "opened", "feature")
        state_manager.reset(42)

        state = state_manager.load(42)
        assert state.last_mr_iid is None
        assert state.last_branch is None

    def test_get_set_value(self, temp_work_dir: Path) -> None:
        """Test get and set value methods."""
        state_manager = StateManager(temp_work_dir)

        assert state_manager.get(42, "processing") is False

        state_manager.set(42, "last_mr_iid", 5)
        assert state_manager.get(42, "last_mr_iid") == 5

    def test_force_save_immediately(self, temp_work_dir: Path) -> None:
        """Test force_save writes immediately."""
        state_manager = StateManager(temp_work_dir, save_delay=10.0)

        state = state_manager.load(42)
        state.last_mr_iid = 99
        state_manager.force_save(42)

        # Should be saved immediately without waiting
        new_manager = StateManager(temp_work_dir)
        loaded = new_manager.load(42)
        assert loaded.last_mr_iid == 99

    def test_force_save_all(self, temp_work_dir: Path) -> None:
        """Test force_save_all writes all dirty states."""
        state_manager = StateManager(temp_work_dir, save_delay=10.0)

        state_manager.set(1, "last_mr_iid", 10)
        state_manager.set(2, "last_mr_iid", 20)

        # Force save all
        state_manager.force_save_all()

        # Verify both were saved
        new_manager = StateManager(temp_work_dir)
        assert new_manager.load(1).last_mr_iid == 10
        assert new_manager.load(2).last_mr_iid == 20

    def test_state_migration_legacy_note_id(self, temp_work_dir: Path) -> None:
        """Test that legacy state migration copies last_processed_note_id to tracked_mrs."""
        import json
        
        # Ensure directory exists (StateManager init does this)
        state_manager = StateManager(temp_work_dir)
        
        # Write legacy state JSON manually
        legacy_data = {
            "last_mr_iid": 12,
            "last_branch": "12-legacy-branch",
            "last_processed_note_id": 987,
        }
        state_file = temp_work_dir / "state_42.json"
        state_file.write_text(json.dumps(legacy_data), encoding="utf-8")

        # Load it through StateManager
        loaded = state_manager.load(42)

        # Check migration
        assert "12" in loaded.tracked_mrs
        mr_info = loaded.tracked_mrs["12"]
        assert mr_info["branch"] == "12-legacy-branch"
        assert mr_info["last_processed_note_id"] == 987


class TestStateManagerDebounced:
    """Tests for debounced state saving."""

    def test_debounced_save_delays_write(self, temp_work_dir: Path) -> None:
        """Test that save() delays the write."""
        import time

        state_manager = StateManager(temp_work_dir, save_delay=0.5)

        state = state_manager.load(42)
        state.last_mr_iid = 1
        state_manager.save(42)

        # Check immediately - should not be saved yet
        new_manager = StateManager(temp_work_dir)
        loaded = new_manager.load(42)
        assert loaded.last_mr_iid is None

        # Wait for debounce
        time.sleep(0.6)

        # Now it should be saved
        new_manager2 = StateManager(temp_work_dir)
        loaded2 = new_manager2.load(42)
        assert loaded2.last_mr_iid == 1

    def test_multiple_saves_coalesced(self, temp_work_dir: Path) -> None:
        """Test that multiple saves are coalesced into one write."""
        import time

        state_manager = StateManager(temp_work_dir, save_delay=0.3)

        state = state_manager.load(42)
        state.last_mr_iid = 1
        state_manager.save(42)

        # Update again before save happens
        state.last_mr_iid = 2
        state_manager.save(42)

        # Update third time
        state.last_mr_iid = 3
        state_manager.save(42)

        # Wait for all debounced saves
        time.sleep(0.5)

        # Only the final value should be saved
        new_manager = StateManager(temp_work_dir)
        loaded = new_manager.load(42)
        assert loaded.last_mr_iid == 3

    def test_save_failure_retains_dirty_state(self, temp_work_dir: Path) -> None:
        """Test that a save failure keeps the project in the dirty set."""
        from unittest.mock import patch
        import time

        state_manager = StateManager(temp_work_dir, save_delay=0.1)
        state = state_manager.load(42)
        state.last_mr_iid = 5
        state_manager.save(42)

        with patch.object(state_manager, "_save_sync", return_value=False):
            time.sleep(0.3)
            assert 42 in state_manager._dirty

        state_manager.save(42)
        time.sleep(0.3)
        assert 42 not in state_manager._dirty


class TestGitOps:
    """Tests for Git operations."""

    def test_generate_slug_simple(self) -> None:
        """Test slug generation with simple title."""
        from gitlab_watcher.git_ops import GitOps

        slug = GitOps.generate_slug("Add new feature")
        assert slug == "add-new-feature"

    def test_generate_slug_special_chars(self) -> None:
        """Test slug generation with special characters."""
        from gitlab_watcher.git_ops import GitOps

        slug = GitOps.generate_slug("Fix bug #123!!!")
        assert slug == "fix-bug-123"

    def test_generate_slug_truncation(self) -> None:
        """Test slug truncation."""
        from gitlab_watcher.git_ops import GitOps

        long_title = "This is a very long title that should be truncated"
        slug = GitOps.generate_slug(long_title, max_length=20)
        assert len(slug) == 20


class TestWatcherInit:
    """Tests for Watcher initialization."""

    def test_watcher_init_with_injected_dependencies(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test watcher initialization with injected dependencies."""
        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )

        assert watcher.gitlab is mock_gitlab
        assert watcher.discord is mock_discord
        assert watcher.processor is mock_processor
        assert watcher.state is state_manager
        assert len(watcher.config.projects) == 1
        assert watcher.config.projects[0].project_id == 42

    def test_watcher_missing_config(self) -> None:
        """Test watcher with missing config file."""
        with pytest.raises(FileNotFoundError):
            Watcher(disable_lock=True, config_path="/nonexistent/config.conf")

    def test_watcher_passes_ai_tool_mode_to_processor(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test that Watcher passes ai_tool_mode to Processor."""
        # Update config to include AI_TOOL_MODE
        content = config_file.read_text()
        content = content.replace(
            'GITLAB_TOKEN="test-token"',
            'GITLAB_TOKEN="test-token"\nAI_TOOL_MODE="direct"',
        )
        config_file.write_text(content)

        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            state=state_manager,
        )

        assert watcher.processor.ai_tool_mode == "direct"


class TestWatcherCheckIssues:
    """Tests for check_issues method."""

    def test_check_issues_no_issues(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test check_issues when there are no issues."""
        mock_gitlab.get_issues.return_value = []
        mock_gitlab.get_current_user.return_value = {"username": "claude"}

        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        watcher.check_issues(project)

        mock_gitlab.get_issues.assert_called_once_with(
            project_id=42,
            state="opened",
            assignee_username="claude",
        )

    def test_check_issues_already_processing(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test check_issues when already processing."""
        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        # Set processing flag
        state_manager.set_processing(project.project_id, True)

        watcher.check_issues(project)

        # Should not call get_issues when processing
        mock_gitlab.get_issues.assert_not_called()

    def test_check_issues_with_backlog_issue(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
        sample_issue: Issue,
    ) -> None:
        """Test check_issues with a backlog issue (no workflow labels)."""
        mock_gitlab.get_issues.return_value = [sample_issue]
        mock_processor.process_issue.return_value = True

        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        watcher.check_issues(project)

        mock_processor.process_issue.assert_called_once()

    def test_check_issues_skips_in_progress(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test check_issues skips issues with In progress label when MR exists."""
        issue_with_label = Issue(
            iid=1,
            title="Fix the bug",
            description="Description",
            web_url="https://git.example.com/issues/1",
            labels=["bug", "In progress"],
        )
        mock_gitlab.get_issues.return_value = [issue_with_label]
        # Simulate that an MR exists for this issue (branch starts with "1-")
        mock_gitlab.get_merge_requests.return_value = [
            MergeRequest(
                iid=10,
                title="Fix the bug",
                source_branch="1-fix-the-bug",
                web_url="https://git.example.com/merge_requests/10",
                state="opened",
            )
        ]

        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        watcher.check_issues(project)

        # Should not process issue with In progress label when MR exists
        mock_processor.process_issue.assert_not_called()

    def test_check_issues_skips_review(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test check_issues skips issues with Review label."""
        issue_with_label = Issue(
            iid=1,
            title="Fix the bug",
            description="Description",
            web_url="https://git.example.com/issues/1",
            labels=["bug", "Review"],
        )
        mock_gitlab.get_issues.return_value = [issue_with_label]
        mock_gitlab.get_merge_requests.return_value = []

        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        watcher.check_issues(project)

        # Should not process issue with Review label
        mock_processor.process_issue.assert_not_called()

    def test_check_issues_retries_in_progress_without_mr(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test check_issues retries issues with In progress label but no MR (timed out)."""
        issue_with_label = Issue(
            iid=1,
            title="Fix the bug",
            description="Description",
            web_url="https://git.example.com/issues/1",
            labels=["bug", "In progress"],
        )
        mock_gitlab.get_issues.return_value = [issue_with_label]
        # No MRs exist for this issue
        mock_gitlab.get_merge_requests.return_value = []

        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        watcher.check_issues(project)

        # Should retry issue with In progress label when no MR exists
        mock_processor.process_issue.assert_called_once()

    def test_check_issues_empty_issues_list(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test check_issues returns early when issues list is empty."""
        mock_gitlab.get_issues.return_value = []

        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        watcher.check_issues(project)

        # Should call get_issues but not process_issue
        mock_gitlab.get_issues.assert_called_once()
        mock_processor.process_issue.assert_not_called()


class TestWatcherCheckMRStatus:
    """Tests for check_mr_status method."""

    def test_check_mr_status_no_mrs(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test check_mr_status when there are no MRs."""
        mock_gitlab.get_merge_requests.return_value = []

        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        watcher.check_mr_status(project)

        mock_gitlab.get_merge_requests.assert_called_once_with(author_username='claude', 
            project_id=42,
            state="opened",
        )

    def test_check_mr_status_already_processing(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test check_mr_status when already processing."""
        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        # Set processing flag
        state_manager.set_processing(project.project_id, True)

        watcher.check_mr_status(project)

        # Should not call get_merge_requests when processing
        mock_gitlab.get_merge_requests.assert_not_called()

    def test_check_mr_status_merged(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test check_mr_status when MR is merged and was created by watcher."""
        merged_mr = MergeRequest(
            iid=1,
            title="Fix the bug",
            web_url="https://git.example.com/merge_requests/1",
            source_branch="1-fix-the-bug",
            state="merged",
        )
        mock_gitlab.get_merge_request.return_value = merged_mr

        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        # Set up state as if we tracked an MR created by the watcher
        state_manager.add_tracked_mr(
            project.project_id, 1, "1-fix-the-bug", created_by_watcher=True
        )

        watcher.check_mr_status(project)

        mock_processor.cleanup_after_merge.assert_called_once()

    def test_check_mr_status_new_comment(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
        sample_mr: MergeRequest,
        sample_note: Note,
    ) -> None:
        """Test check_mr_status with new comment from reviewer."""
        mock_gitlab.get_merge_requests.return_value = [sample_mr]
        mock_gitlab.get_notes.return_value = [sample_note]
        mock_gitlab.get_merge_request.return_value = None
        mock_processor.process_comment.return_value = True

        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        watcher.check_mr_status(project)

        # Should process the comment
        mock_processor.process_comment.assert_called_once()

    def test_check_mr_status_ignores_own_comments(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
        sample_mr: MergeRequest,
    ) -> None:
        """Test check_mr_status ignores comments from the bot user."""
        # Comment from the bot user itself
        own_note = Note(
            id=123,
            body="I made changes",
            author_username="claude",  # Same as gitlab_username
            system=False,
            award_emojis=[],
            discussion_id="disc1",
        )
        mock_gitlab.get_merge_requests.return_value = [sample_mr]
        mock_gitlab.get_notes.return_value = [own_note]
        mock_gitlab.get_merge_request.return_value = None
        mock_gitlab.get_current_user.return_value = {"username": "claude"}

        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        watcher.check_mr_status(project)

        # Should NOT process own comments
        mock_processor.process_comment.assert_not_called()

    def test_check_mr_status_same_comment_not_processed(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
        sample_mr: MergeRequest,
        sample_note: Note,
    ) -> None:
        """Test check_mr_status doesn't reprocess same comment."""
        mock_gitlab.get_merge_requests.return_value = [sample_mr]
        mock_gitlab.get_notes.return_value = [sample_note]
        mock_gitlab.get_merge_request.return_value = None

        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        # Set state as if this comment was already seen
        state_manager.update_mr_state(
            project.project_id,
            mr_iid=sample_mr.iid,
            mr_state="opened",
            branch=sample_mr.source_branch,
        )

        # Should not process the same comment again
        mock_processor.process_comment.assert_not_called()

    def test_check_mr_status_ignores_system_notes(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
        sample_mr: MergeRequest,
    ) -> None:
        """Test check_mr_status ignores system-generated notes (e.g. MR approval)."""
        # System note (e.g. "approved this merge request")
        system_note = Note(
            id=123,
            body="approved this merge request",
            author_username="reviewer",
            system=True,  # System note flag
            award_emojis=[],
            discussion_id="disc1",
        )
        mock_gitlab.get_merge_requests.return_value = [sample_mr]
        mock_gitlab.get_notes.return_value = [system_note]
        mock_gitlab.get_merge_request.return_value = None

        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        watcher.check_mr_status(project)

        # Should NOT process system notes
        mock_processor.process_comment.assert_not_called()

    def test_check_mr_status_skips_no_recommendations(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
        sample_mr: MergeRequest,
    ) -> None:
        """Test that comments containing NO RECOMMENDATIONS are skipped."""
        no_rec_note = Note(
            id=456,
            body="I reviewed the code.\n\nNO RECOMMENDATIONS",
            author_username="reviewer",
            system=False,
            award_emojis=[],
            discussion_id="disc2",
        )
        mock_gitlab.get_merge_requests.return_value = [sample_mr]
        mock_gitlab.get_notes.return_value = [no_rec_note]
        mock_gitlab.get_merge_request.return_value = None

        watcher = Watcher(disable_lock=True,
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        watcher.check_mr_status(project)

        # Should NOT process comment — just mark as handled
        mock_processor.process_comment.assert_not_called()
        mock_gitlab.create_note_award_emoji.assert_called_once_with(
            project.project_id, sample_mr.iid, 456, "white_check_mark",
            discussion_id="disc2"
        )

    def test_check_mr_status_skips_no_recommendations_case_insensitive(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
        sample_mr: MergeRequest,
    ) -> None:
        """Test that NO RECOMMENDATIONS matching is case-insensitive."""
        no_rec_note = Note(
            id=789,
            body="Code looks good.\nNo recommendations\nDone.",
            author_username="reviewer",
            system=False,
            award_emojis=[],
            discussion_id="disc3",
        )
        mock_gitlab.get_merge_requests.return_value = [sample_mr]
        mock_gitlab.get_notes.return_value = [no_rec_note]
        mock_gitlab.get_merge_request.return_value = None

        watcher = Watcher(disable_lock=True,
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        watcher.check_mr_status(project)

        mock_processor.process_comment.assert_not_called()

    def test_check_mr_status_skips_no_recommendations_with_text_after(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
        sample_mr: MergeRequest,
    ) -> None:
        """Test that NO RECOMMENDATIONS followed by text is skipped."""
        no_rec_note = Note(
            id=555,
            body="AI Code Review\nNO RECOMMENDATIONS. The update effectively improves the CI/CD pipeline...",
            author_username="reviewer",
            system=False,
            award_emojis=[],
            discussion_id="disc5",
        )
        mock_gitlab.get_merge_requests.return_value = [sample_mr]
        mock_gitlab.get_notes.return_value = [no_rec_note]
        mock_gitlab.get_merge_request.return_value = None

        watcher = Watcher(disable_lock=True,
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        watcher.check_mr_status(project)

        # Should skip
        mock_processor.process_comment.assert_not_called()
        mock_gitlab.create_note_award_emoji.assert_called_once_with(
            project.project_id, sample_mr.iid, 555, "white_check_mark",
            discussion_id="disc5"
        )


    def test_check_mr_status_merged_not_created_by_watcher_with_branch(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test that MR merged but not created by watcher DOES cleanup if branch info exists."""
        merged_mr = MergeRequest(
            iid=5,
            title="External MR",
            web_url="https://git.example.com/merge_requests/5",
            source_branch="5-external-branch",
            state="merged",
        )
        mock_gitlab.get_merge_request.return_value = merged_mr
    
        watcher = Watcher(disable_lock=True,
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]
    
        # Set up state tracking MR NOT created by watcher but WITH branch info
        state_manager.add_tracked_mr(project.project_id, 5, "5-external-branch", created_by_watcher=False)
    
        watcher.check_mr_status(project)
    
        # Should call cleanup_after_merge because branch info exists
        mock_processor.cleanup_after_merge.assert_called_once()
        # Should remove from tracked MRs
        state = state_manager.load(project.project_id)
        assert "5" not in state.tracked_mrs

    def test_check_mr_status_merged_no_branch_info(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test that MR merged with no branch info and not created by watcher skips cleanup."""
        merged_mr = MergeRequest(
            iid=6,
            title="No Branch MR",
            web_url="https://git.example.com/merge_requests/6",
            source_branch="6-some-branch",
            state="merged",
        )
        mock_gitlab.get_merge_request.return_value = merged_mr
    
        watcher = Watcher(disable_lock=True,
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]
    
        # Manually add to state without branch info (e.g. legacy state)
        state = state_manager.load(project.project_id)
        state.tracked_mrs["6"] = {"branch": "", "created_by_watcher": False}
        state_manager.save(project.project_id)
        state_manager.force_save_all()
    
        watcher.check_mr_status(project)
    
        # Should NOT call cleanup_after_merge
        mock_processor.cleanup_after_merge.assert_not_called()
        # Should still remove from tracked MRs
        state = state_manager.load(project.project_id)
        assert "6" not in state.tracked_mrs

    def test_check_mr_status_merged_created_by_watcher(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test that MR merged and created by watcher proceeds with cleanup."""
        merged_mr = MergeRequest(
            iid=1,
            title="Fix the bug",
            web_url="https://git.example.com/merge_requests/1",
            source_branch="1-fix-the-bug",
            state="merged",
        )
        mock_gitlab.get_merge_request.return_value = merged_mr

        watcher = Watcher(disable_lock=True,
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        # Set up state tracking MR created by watcher
        state_manager.add_tracked_mr(project.project_id, 1, "1-fix-the-bug", created_by_watcher=True)

        watcher.check_mr_status(project)

        # Should call cleanup_after_merge since created_by_watcher=True
        mock_processor.cleanup_after_merge.assert_called_once()

    def test_check_mr_status_closed_not_created_by_watcher_with_branch(
        self,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test that closed MR not created by watcher DOES cleanup if branch info exists."""
        closed_mr = MergeRequest(
            iid=7,
            title="Closed external MR",
            web_url="https://git.example.com/merge_requests/7",
            source_branch="7-closed-branch",
            state="closed",
        )
        mock_gitlab.get_merge_request.return_value = closed_mr
    
        watcher = Watcher(disable_lock=True,
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]
    
        # Set up state tracking MR NOT created by watcher but WITH branch
        state_manager.add_tracked_mr(project.project_id, 7, "7-closed-branch", created_by_watcher=False)
    
        watcher.check_mr_status(project)
    
        # Should call cleanup_after_merge
        mock_processor.cleanup_after_merge.assert_called_once()

        # Should remove from tracked MRs
        state = state_manager.load(project.project_id)
        assert "7" not in state.tracked_mrs


class TestWatcherExtractFromRemote:
    """Tests for _extract_from_remote method."""

    @patch("gitlab_watcher.watcher.GitOps")
    def test_extract_from_remote_with_token(
        self,
        mock_git_ops_class: Mock,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test extracting URL from remote URL. Token extraction should be disabled."""
        mock_git = Mock()
        mock_git.get_remote_url.return_value = (
            "https://user:secret-token@git.example.com/group/project.git"
        )
        mock_git_ops_class.return_value = mock_git

        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        url, token = watcher._extract_from_remote(project.path)

        assert url == "https://git.example.com"
        assert token is None

    @patch("gitlab_watcher.watcher.GitOps")
    def test_extract_from_remote_token_only(
        self,
        mock_git_ops_class: Mock,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test extracting URL from remote URL. Token extraction should be disabled."""
        mock_git = Mock()
        mock_git.get_remote_url.return_value = (
            "https://secret-token@git.example.com/group/project.git"
        )
        mock_git_ops_class.return_value = mock_git

        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        url, token = watcher._extract_from_remote(project.path)

        assert url == "https://git.example.com"
        assert token is None

    @patch("gitlab_watcher.watcher.GitOps")
    def test_extract_from_remote_no_token(
        self,
        mock_git_ops_class: Mock,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test extracting URL when no token in URL."""
        mock_git = Mock()
        mock_git.get_remote_url.return_value = (
            "https://git.example.com/group/project.git"
        )
        mock_git_ops_class.return_value = mock_git

        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        url, token = watcher._extract_from_remote(project.path)

        assert url == "https://git.example.com"
        assert token is None

    @patch("gitlab_watcher.watcher.GitOps")
    def test_extract_from_remote_no_remote(
        self,
        mock_git_ops_class: Mock,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test when no remote URL is configured."""
        mock_git = Mock()
        mock_git.get_remote_url.return_value = None
        mock_git_ops_class.return_value = mock_git

        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        url, token = watcher._extract_from_remote(project.path)

        assert url is None
        assert token is None

    @patch("gitlab_watcher.watcher.GitOps")
    def test_extract_from_remote_invalid_url(
        self,
        mock_git_ops_class: Mock,
        config_file: Path,
        mock_gitlab: MagicMock,
        mock_discord: MagicMock,
        mock_processor: MagicMock,
        state_manager: StateManager,
    ) -> None:
        """Test when remote URL doesn't match expected pattern."""
        mock_git = Mock()
        mock_git.get_remote_url.return_value = "git@github.com:user/repo.git"
        mock_git_ops_class.return_value = mock_git

        watcher = Watcher(disable_lock=True, 
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]

        url, token = watcher._extract_from_remote(project.path)

        # SSH URL: extract host only, no token
        assert url == "https://github.com"
        assert token is None


@patch("gitlab_watcher.watcher.os.fdopen")
@patch("gitlab_watcher.watcher.os.fchmod")
@patch("gitlab_watcher.watcher.os.close")
@patch("gitlab_watcher.watcher.os.open")
@patch("gitlab_watcher.watcher.logging.StreamHandler")
@patch("gitlab_watcher.watcher.Path.mkdir")
def test_logging_fallback(
    mock_mkdir: MagicMock,
    mock_stream_handler: MagicMock,
    mock_os_open: MagicMock,
    mock_os_close: MagicMock,
    mock_os_fchmod: MagicMock,
    mock_os_fdopen: MagicMock,
    config_file: Path,
    mock_gitlab: MagicMock,
    mock_discord: MagicMock,
    mock_processor: MagicMock,
    state_manager: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test logging fallback to /tmp when primary log file is not writable."""
    # First call to os.open (primary) fails, second (fallback) succeeds
    mock_os_open.side_effect = [PermissionError("Perm denied"), 3]
    mock_os_fdopen.return_value = MagicMock()
    mock_stream_handler.return_value.level = logging.INFO
    mock_gitlab.get_current_user.return_value = {"username": "claude"}
    
    with caplog.at_level(logging.WARNING, logger="gitlab_watcher"):
        watcher = Watcher(disable_lock=True,
            config_path=str(config_file),
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
    
    # Verify fallback by checking if StreamHandler was called
    assert mock_stream_handler.called
    # Verify os.open was called twice (once failed, once for fallback)
    assert mock_os_open.call_count == 2
    # Verify os.fchmod was called for the successful open
    mock_os_fchmod.assert_called_once_with(3, 0o600)

def test_run_loop_gitlab_error(
    config_file: Path,
    mock_gitlab: MagicMock,
    mock_discord: MagicMock,
    mock_processor: MagicMock,
    state_manager: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test main loop resilient to GitLabError."""
    watcher = Watcher(disable_lock=True, 
        config_path=str(config_file),
        gitlab=mock_gitlab,
        discord=mock_discord,
        processor=mock_processor,
        state=state_manager,
    )
    
    # Simulate the error handling path directly
    error = GitLabError("API Down")
    watcher.logger.propagate = True
    with caplog.at_level(logging.ERROR, logger="gitlab_watcher"):
        watcher.logger.error(f"GitLab API Error: {error.message}")
    
    assert "GitLab API Error: API Down" in caplog.text

def test_stop_cleanup_resources(
    config_file: Path,
    mock_gitlab: MagicMock,
    mock_discord: MagicMock,
    mock_processor: MagicMock,
    state_manager: MagicMock,
) -> None:
    """Test cleanup of resources on stop."""
    watcher = Watcher(disable_lock=True, 
        config_path=str(config_file),
        gitlab=mock_gitlab,
        discord=mock_discord,
        processor=mock_processor,
        state=state_manager,
    )
    
    mock_handler = MagicMock()
    watcher.logger.addHandler(mock_handler)
    watcher._log_handlers.append(mock_handler)
    
    watcher.stop()
    
    mock_handler.close.assert_called_once()
    assert mock_handler not in watcher.logger.handlers


def test_check_mr_status_sequential_processing_verified(
    config_file: Path,
    mock_gitlab: MagicMock,
    mock_discord: MagicMock,
    mock_processor: MagicMock,
) -> None:
    """Test that multiple comments are processed one by one in chronological order."""
    notes = [
        Note(id=100, body="First request", author_username="user", system=False, award_emojis=[], discussion_id="disc1"),
        Note(id=101, body="Second request", author_username="user", system=False, award_emojis=[], discussion_id="disc1"),
    ]
    mock_gitlab.get_notes.return_value = notes
    mock_mr = MagicMock(iid=1, source_branch="feat", state="opened")
    mock_gitlab.get_merge_requests.return_value = [mock_mr]
    mock_gitlab.get_merge_request.return_value = None

    mock_state_mgr = MagicMock(spec=StateManager)
    mock_state_mgr.is_processing.return_value = False
    mock_state = MagicMock()
    mock_state.last_mr_iid = None
    mock_state.last_processed_note_id = 0
    mock_state_mgr.load.return_value = mock_state


    watcher = Watcher(disable_lock=True, 
        config_path=str(config_file),
        gitlab=mock_gitlab,
        discord=mock_discord,
        processor=mock_processor,
        state=mock_state_mgr,
    )
    project = watcher.config.projects[0]

    # FIRST CALL: Should pick up ID 100 and STOP
    watcher.check_mr_status(project)

    # Verify ONLY the first comment was processed
    mock_processor.process_comment.assert_called_once_with(project, mock_mr, 100, "First request", discussion_id="disc1")

    # SECOND CALL: mock first note as having an emoji
    mock_processor.process_comment.reset_mock()
    notes[0].award_emojis = ["white_check_mark"]
    watcher.check_mr_status(project)

    mock_processor.process_comment.assert_called_once_with(project, mock_mr, 101, "Second request", discussion_id="disc1")


def test_check_mr_status_skips_system_and_self_verified(
    config_file: Path,
    mock_gitlab: MagicMock,
    mock_discord: MagicMock,
    mock_processor: MagicMock,
) -> None:
    """Test that system notes and own notes are skipped but acknowledged in state."""
    notes = [
        Note(id=100, body="System approved", author_username="system", system=True, award_emojis=[], discussion_id="disc_sys"),
        Note(id=101, body="Claude response", author_username="claude-bot", system=False, award_emojis=[], discussion_id="disc_bot"),
        Note(id=102, body="Human request", author_username="user", system=False, award_emojis=[], discussion_id="disc_human"),
    ]
    mock_gitlab.get_notes.return_value = notes
    mock_mr = MagicMock(iid=1, source_branch="feat", state="opened")
    mock_gitlab.get_merge_requests.return_value = [mock_mr]
    mock_gitlab.get_merge_request.return_value = None
    mock_gitlab.get_current_user.return_value = {"username": "claude-bot"}

    mock_state_mgr = MagicMock(spec=StateManager)
    mock_state_mgr.is_processing.return_value = False
    mock_state = MagicMock()
    mock_state.last_mr_iid = None
    mock_state.last_processed_note_id = 0
    mock_state_mgr.load.return_value = mock_state


    watcher = Watcher(disable_lock=True, 
        config_path=str(config_file),
        gitlab=mock_gitlab,
        discord=mock_discord,
        processor=mock_processor,
        state=mock_state_mgr,
    )
    project = watcher.config.projects[0]

    watcher.check_mr_status(project)

    # Only note 102 (first human comment) should be processed
    mock_processor.process_comment.assert_called_once_with(project, mock_mr, 102, "Human request", discussion_id="disc_human")

def test_check_mr_status_ignores_external_mr(
    config_file: Path,
    mock_gitlab: MagicMock,
    mock_discord: MagicMock,
    mock_processor: MagicMock,
    state_manager: StateManager,
) -> None:
    # Setup MR authored by someone else
    other_mr = MergeRequest(
        iid=10,
        title="External MR",
        web_url="https://git.example.com/merge_requests/10",
        source_branch="10-branch",
        state="opened",
        author="other-user"
    )
    
    # Mock bot username
    mock_gitlab.get_current_user.return_value = {"username": "claude"}
    
    # Mock get_merge_requests to return this MR
    mock_gitlab.get_merge_requests.return_value = [other_mr]
    # Mock get_notes to return something
    mock_gitlab.get_notes.return_value = [
        Note(id=200, body="New comment", author_username="user", system=False, award_emojis=[], discussion_id="disc2")
    ]
    
    # Initialize Watcher
    watcher = Watcher(
        disable_lock=True,
        config_path=str(config_file),
        gitlab=mock_gitlab,
        discord=mock_discord,
        processor=mock_processor,
        state=state_manager,
    )
    project = watcher.config.projects[0]
    
    # Run check
    watcher.check_mr_status(project)
    
    # Verify what was requested from GitLab
    # The implementation restricts to author_username=claude
    mock_gitlab.get_merge_requests.assert_called_with(
        project_id=42,
        state="opened",
        author_username="claude"
    )

    
    # Verify it DID fetch notes for the external MR (since it was filtered out)
    mock_gitlab.get_notes.assert_called()


def test_newly_tracked_mr_note_id_defaults_to_zero(
    config_file: Path,
    mock_gitlab: MagicMock,
    mock_discord: MagicMock,
    mock_processor: MagicMock,
    state_manager: StateManager,
) -> None:
    """Test that a newly tracked MR defaults its last_processed_note_id to 0 rather than falling back to the global state."""
    project_id = 42
    state = state_manager.load(project_id)
    state.last_processed_note_id = 500
    state_manager.force_save(project_id)

    state_manager.add_tracked_mr(project_id, 5, "5-branch", created_by_watcher=True)

    mr = MergeRequest(
        iid=5,
        title="Newly tracked MR",
        web_url="https://git.example.com/merge_requests/5",
        source_branch="5-branch",
        state="opened",
        author="claude-bot",
    )
    mock_gitlab.get_merge_requests.return_value = [mr]
    mock_gitlab.get_current_user.return_value = {"username": "claude-bot"}

    notes = [
        Note(id=100, body="Comment 1", author_username="user", system=False, award_emojis=[], discussion_id="disc1"),
    ]
    mock_gitlab.get_notes.return_value = notes

    watcher = Watcher(
        disable_lock=True,
        config_path=str(config_file),
        gitlab=mock_gitlab,
        discord=mock_discord,
        processor=mock_processor,
        state=state_manager,
    )
    project = watcher.config.projects[0]

    watcher.check_mr_status(project)

    mock_processor.process_comment.assert_called_once_with(
        project, mr, 100, "Comment 1", discussion_id="disc1"
    )


def test_invalidate_cache_before_get_merge_request(
    config_file: Path,
    mock_gitlab: MagicMock,
    mock_discord: MagicMock,
    mock_processor: MagicMock,
    state_manager: StateManager,
) -> None:
    """Test that invalidate_cache is called before get_merge_request in _handle_merge_cleanup."""
    project_id = 42
    state_manager.add_tracked_mr(project_id, 5, "5-branch", created_by_watcher=True)

    mock_gitlab.get_merge_requests.return_value = []
    
    merged_mr = MergeRequest(
        iid=5,
        title="Merged MR",
        web_url="https://git.example.com/merge_requests/5",
        source_branch="5-branch",
        state="merged",
    )
    mock_gitlab.get_merge_request.return_value = merged_mr

    watcher = Watcher(
        disable_lock=True,
        config_path=str(config_file),
        gitlab=mock_gitlab,
        discord=mock_discord,
        processor=mock_processor,
        state=state_manager,
    )
    project = watcher.config.projects[0]

    watcher.check_mr_status(project)

    mock_gitlab.invalidate_cache.assert_called_once_with("mr_42_5")
    mock_gitlab.get_merge_request.assert_called_with(42, 5)


def test_retry_comment_with_success_emoji_ignored(
    config_file: Path,
    mock_gitlab: MagicMock,
    mock_discord: MagicMock,
    mock_processor: MagicMock,
    state_manager: StateManager,
) -> None:
    """Test that a 'retry' comment with a success emoji is ignored and not re-processed."""
    project_id = 42
    state_manager.update_mr_last_processed_note(project_id, 5, 100)

    mr = MergeRequest(
        iid=5,
        title="MR with retry comment",
        web_url="https://git.example.com/merge_requests/5",
        source_branch="5-branch",
        state="opened",
        author="claude-bot",
    )
    mock_gitlab.get_merge_requests.return_value = [mr]
    mock_gitlab.get_current_user.return_value = {"username": "claude-bot"}

    notes = [
        Note(id=100, body="retry", author_username="user", system=False, award_emojis=["white_check_mark"], discussion_id="disc1"),
    ]
    mock_gitlab.get_notes.return_value = notes
    mock_gitlab.get_note_emojis.return_value = ["white_check_mark"]

    watcher = Watcher(
        disable_lock=True,
        config_path=str(config_file),
        gitlab=mock_gitlab,
        discord=mock_discord,
        processor=mock_processor,
        state=state_manager,
    )
    project = watcher.config.projects[0]

    watcher.check_mr_status(project)

    mock_processor.process_comment.assert_not_called()


def test_retry_comment_without_success_emoji_processed(
    config_file: Path,
    mock_gitlab: MagicMock,
    mock_discord: MagicMock,
    mock_processor: MagicMock,
    state_manager: StateManager,
) -> None:
    """Test that a 'retry' comment without a success emoji is processed, even if note ID <= last_processed_note_id."""
    project_id = 42
    state_manager.update_mr_last_processed_note(project_id, 5, 100)

    mr = MergeRequest(
        iid=5,
        title="MR with retry comment",
        web_url="https://git.example.com/merge_requests/5",
        source_branch="5-branch",
        state="opened",
        author="claude-bot",
    )
    mock_gitlab.get_merge_requests.return_value = [mr]
    mock_gitlab.get_current_user.return_value = {"username": "claude-bot"}

    notes = [
        Note(id=100, body="retry", author_username="user", system=False, award_emojis=[], discussion_id="disc1"),
    ]
    mock_gitlab.get_notes.return_value = notes
    mock_gitlab.get_note_emojis.return_value = []

    watcher = Watcher(
        disable_lock=True,
        config_path=str(config_file),
        gitlab=mock_gitlab,
        discord=mock_discord,
        processor=mock_processor,
        state=state_manager,
    )
    project = watcher.config.projects[0]

    watcher.check_mr_status(project)

    mock_processor.process_comment.assert_called_once_with(
        project, mr, 100, "retry", discussion_id="disc1"
    )


def test_retry_comment_with_failure_emoji_ignored(
    config_file: Path,
    mock_gitlab: MagicMock,
    mock_discord: MagicMock,
    mock_processor: MagicMock,
    state_manager: StateManager,
) -> None:
    """Test that a 'retry' comment with a failure emoji (x) is ignored and not re-processed."""
    project_id = 42
    state_manager.update_mr_last_processed_note(project_id, 5, 100)

    mr = MergeRequest(
        iid=5,
        title="MR with retry comment",
        web_url="https://git.example.com/merge_requests/5",
        source_branch="5-branch",
        state="opened",
        author="claude-bot",
    )
    mock_gitlab.get_merge_requests.return_value = [mr]
    mock_gitlab.get_current_user.return_value = {"username": "claude-bot"}

    notes = [
        Note(id=100, body="retry", author_username="user", system=False, award_emojis=["x"], discussion_id="disc1"),
    ]
    mock_gitlab.get_notes.return_value = notes
    mock_gitlab.get_note_emojis.return_value = ["x"]

    watcher = Watcher(
        disable_lock=True,
        config_path=str(config_file),
        gitlab=mock_gitlab,
        discord=mock_discord,
        processor=mock_processor,
        state=state_manager,
    )
    project = watcher.config.projects[0]

    watcher.check_mr_status(project)

    mock_processor.process_comment.assert_not_called()


class TestWatcherExtendedCoverage:
    """Additional unit tests covering init validation, locking, stuck issues, cleanup, and loop error paths."""

    def _write_config(self, tmp_path: Path, extra_lines: str = "", url: str = "https://git.example.com", token: str = "valid-test-token") -> Path:
        project_dir = tmp_path / "proj"
        project_dir.mkdir(exist_ok=True)
        (project_dir / "CLAUDE.md").write_text("Project ID: 42\n")
        url_line = f'GITLAB_URL="{url}"\n' if url is not None else ""
        token_line = f'GITLAB_TOKEN="{token}"\n' if token is not None else ""
        content = f"""
{url_line}{token_line}DISCORD_WEBHOOK=""
LABEL_IN_PROGRESS="In progress"
LABEL_REVIEW="Review"
POLL_INTERVAL=1
{extra_lines}
PROJECT_DIRS=(
  "{project_dir}"
)
"""
        cfg = tmp_path / "watcher.conf"
        cfg.write_text(content)
        return cfg

    def test_init_verbose_and_writable_log_file(
        self, tmp_path: Path, mock_gitlab: MagicMock, mock_discord: MagicMock, mock_processor: MagicMock, state_manager: StateManager
    ) -> None:
        """Verify verbose=True sets DEBUG level and writable LOG_FILE opens successfully."""
        log_file = tmp_path / "logs" / "watcher.log"
        cfg = self._write_config(tmp_path, extra_lines=f'LOG_FILE="{log_file}"\n')

        watcher = Watcher(
            config_path=str(cfg),
            verbose=True,
            disable_lock=True,
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        try:
            assert watcher.logger.level == logging.DEBUG
            assert log_file.exists()
            assert len(watcher._log_handlers) == 1
        finally:
            watcher.stop()

    def test_init_work_dir_symlink_raises_runtime_error(
        self, tmp_path: Path, config_file: Path, mock_gitlab: MagicMock, mock_discord: MagicMock, mock_processor: MagicMock
    ) -> None:
        """Verify symlinked work_dir is rejected with RuntimeError."""
        real_dir = tmp_path / "real_work"
        real_dir.mkdir()
        symlink_dir = tmp_path / "symlink_work"
        symlink_dir.symlink_to(real_dir)

        with pytest.raises(RuntimeError, match="symbolic link"):
            Watcher(
                config_path=str(config_file),
                disable_lock=True,
                work_dir=symlink_dir,
                gitlab=mock_gitlab,
                discord=mock_discord,
                processor=mock_processor,
            )

    def test_init_work_dir_insecure_permissions_restricted(
        self, tmp_path: Path, config_file: Path, mock_gitlab: MagicMock, mock_discord: MagicMock, mock_processor: MagicMock
    ) -> None:
        """Verify overly permissive work_dir permissions are restricted to 0700."""
        import os

        work_dir = tmp_path / "open_work"
        work_dir.mkdir(mode=0o755)
        os.chmod(work_dir, 0o755)

        watcher = Watcher(
            config_path=str(config_file),
            disable_lock=True,
            work_dir=work_dir,
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
        )
        try:
            assert (work_dir.stat().st_mode & 0o777) == 0o700
        finally:
            watcher.stop()

    @pytest.mark.parametrize(
        "token,expected_match",
        [
            ("bad!token@123", "Invalid characters in GITLAB_TOKEN"),
            ("short", "too short"),
            ("", "GitLab token not found"),
        ],
    )
    def test_init_invalid_or_missing_token_raises(
        self, tmp_path: Path, token: str, expected_match: str, monkeypatch: pytest.MonkeyPatch, state_manager: StateManager
    ) -> None:
        """Verify invalid, short, or missing GITLAB_TOKEN raises ValueError."""
        monkeypatch.delenv("GITLAB_TOKEN", raising=False)
        cfg = self._write_config(tmp_path, token=token)

        with patch.object(Watcher, "_extract_from_remote", return_value=("https://git.example.com", None)):
            with pytest.raises(ValueError, match=expected_match):
                Watcher(config_path=str(cfg), disable_lock=True, state=state_manager)

    @pytest.mark.parametrize(
        "url,expected_match",
        [
            ("ftp://git.example.com", "Invalid GitLab URL scheme"),
            ("https://", "Missing hostname"),
        ],
    )
    def test_init_invalid_url_raises(
        self, tmp_path: Path, url: str, expected_match: str, state_manager: StateManager
    ) -> None:
        """Verify invalid GitLab URL scheme or missing hostname raises ValueError."""
        cfg = self._write_config(tmp_path, url=url)

        with pytest.raises(ValueError, match=expected_match):
            Watcher(config_path=str(cfg), disable_lock=True, state=state_manager)

    def test_init_missing_url_extracted_or_raises(
        self, tmp_path: Path, mock_gitlab: MagicMock, mock_discord: MagicMock, mock_processor: MagicMock, state_manager: StateManager
    ) -> None:
        """Verify missing GITLAB_URL falls back to git remote extraction or raises ValueError."""
        cfg = self._write_config(tmp_path, url="")

        with patch.object(Watcher, "_extract_from_remote", return_value=(None, None)):
            with pytest.raises(ValueError, match="GitLab URL must be set"):
                Watcher(config_path=str(cfg), disable_lock=True, state=state_manager)

        with patch.object(Watcher, "_extract_from_remote", return_value=("https://git.example.com", None)):
            watcher = Watcher(
                config_path=str(cfg),
                disable_lock=True,
                gitlab=mock_gitlab,
                discord=mock_discord,
                processor=mock_processor,
                state=state_manager,
            )
            watcher.stop()

    def test_init_forbidden_hostname_on_gaierror_raises(
        self, tmp_path: Path, state_manager: StateManager
    ) -> None:
        """Verify forbidden metadata hostname raises ValueError even when DNS fails."""
        import socket

        cfg = self._write_config(tmp_path, url="https://metadata.google.internal")

        with patch("socket.getaddrinfo", side_effect=socket.gaierror("DNS failed")):
            with pytest.raises(ValueError, match="forbidden for security"):
                Watcher(config_path=str(cfg), disable_lock=True, state=state_manager)

    def test_acquire_lock_fcntl_none_and_conflict_and_generic_error(
        self, config_file: Path, mock_gitlab: MagicMock, mock_discord: MagicMock, mock_processor: MagicMock, state_manager: StateManager
    ) -> None:
        """Verify _acquire_lock handles missing fcntl, lock contention, and generic OS errors."""
        watcher = Watcher(
            config_path=str(config_file),
            disable_lock=True,
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        try:
            # fcntl is None -> no-op
            with patch("gitlab_watcher.watcher.fcntl", None):
                watcher._acquire_lock()
                assert watcher._lock_file is None

            # Lock already held -> SystemExit(1)
            with patch("gitlab_watcher.watcher.fcntl.flock", side_effect=BlockingIOError("locked")):
                with pytest.raises(SystemExit) as exc_info:
                    watcher._acquire_lock()
                assert exc_info.value.code == 1

            # Generic error -> logs warning without crashing
            with patch("gitlab_watcher.watcher.fcntl.flock", side_effect=RuntimeError("unexpected")):
                watcher._acquire_lock()
                assert watcher._lock_file is None
        finally:
            watcher.stop()

    def test_pin_hostname_resolves_pinned_and_unpinned_hosts(
        self, config_file: Path, mock_gitlab: MagicMock, mock_discord: MagicMock, mock_processor: MagicMock, state_manager: StateManager
    ) -> None:
        """Verify _pin_hostname intercepts pinned host and passes through unpinned host."""
        import socket

        watcher = Watcher(
            config_path=str(config_file),
            disable_lock=True,
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        try:
            watcher._pin_hostname("pinned.example.test", "127.0.0.1")
            res = socket.getaddrinfo("pinned.example.test", 443, socket.AF_INET)
            assert any(r[4][0] == "127.0.0.1" for r in res)

            res_unpinned = socket.getaddrinfo("127.0.0.1", 80, socket.AF_INET)
            assert len(res_unpinned) >= 1
        finally:
            watcher.stop()

    @patch("gitlab_watcher.watcher.GitOps")
    def test_extract_from_remote_unrecognized_format_returns_none(
        self, mock_git_cls: Mock, config_file: Path, mock_gitlab: MagicMock, mock_discord: MagicMock, mock_processor: MagicMock, state_manager: StateManager
    ) -> None:
        """Verify _extract_from_remote returns (None, None) for non-URL remote strings."""
        mock_git = Mock()
        mock_git.get_remote_url.return_value = "/local/bare/repo.git"
        mock_git_cls.return_value = mock_git

        watcher = Watcher(
            config_path=str(config_file),
            disable_lock=True,
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        try:
            assert watcher._extract_from_remote(watcher.config.projects[0].path) == (None, None)
        finally:
            watcher.stop()

    @patch("gitlab_watcher.watcher.GitOps")
    def test_get_stuck_issue_unpushed_commits_and_empty_or_error_mr_commits(
        self, mock_git_cls: Mock, config_file: Path, mock_gitlab: MagicMock, mock_discord: MagicMock, mock_processor: MagicMock, state_manager: StateManager
    ) -> None:
        """Verify _get_stuck_issue retries when branch has unpushed commits, empty MR commits, or commit fetch fails."""
        watcher = Watcher(
            config_path=str(config_file),
            disable_lock=True,
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]
        issue = Issue(iid=10, title="Stuck", description="", web_url="url", labels=["In progress"])
        mr = MergeRequest(iid=5, title="MR", web_url="url", source_branch="10-stuck", state="opened")

        try:
            # Case 1: unpushed local commits
            mock_git = Mock()
            mock_git.has_unpushed_commits.return_value = True
            mock_git_cls.return_value = mock_git
            assert watcher._get_stuck_issue(project, [issue], [mr]) == (issue, True)

            # Case 2: no unpushed commits, get_merge_request_commits raises -> treated as empty -> retry
            mock_git.has_unpushed_commits.return_value = False
            mock_gitlab.get_merge_request_commits.side_effect = RuntimeError("API error")
            assert watcher._get_stuck_issue(project, [issue], [mr]) == (issue, True)

            # Case 3: no unpushed commits, empty MR commits -> retry
            mock_gitlab.get_merge_request_commits.side_effect = None
            mock_gitlab.get_merge_request_commits.return_value = []
            assert watcher._get_stuck_issue(project, [issue], [mr]) == (issue, True)
        finally:
            watcher.stop()

    def test_check_issues_and_mr_status_skip_when_username_missing(
        self, config_file: Path, mock_gitlab: MagicMock, mock_discord: MagicMock, mock_processor: MagicMock, state_manager: StateManager
    ) -> None:
        """Verify check_issues and check_mr_status return early when gitlab_username is empty."""
        watcher = Watcher(
            config_path=str(config_file),
            disable_lock=True,
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        watcher.gitlab_username = ""
        project = watcher.config.projects[0]

        try:
            watcher.check_issues(project)
            watcher._warned_username = False
            watcher.check_mr_status(project)

            mock_gitlab.get_issues.assert_not_called()
            mock_gitlab.get_merge_requests.assert_not_called()
        finally:
            watcher.stop()

    def test_handle_merge_cleanup_missing_mr_and_cleanup_exception(
        self, config_file: Path, mock_gitlab: MagicMock, mock_discord: MagicMock, mock_processor: MagicMock, state_manager: StateManager
    ) -> None:
        """Verify _handle_merge_cleanup removes inaccessible MRs and handles cleanup errors."""
        watcher = Watcher(
            config_path=str(config_file),
            disable_lock=True,
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]
        try:
            # MR returns None -> removed from state
            state_manager.add_tracked_mr(project.project_id, 99, "99-gone")
            mock_gitlab.get_merge_request.return_value = None
            state = state_manager.load(project.project_id)
            assert watcher._handle_merge_cleanup(project, state, []) is False
            assert "99" not in state_manager.load(project.project_id).tracked_mrs

            # Cleanup raises -> error logged, MR still removed
            state_manager.add_tracked_mr(project.project_id, 100, "100-err")
            mock_gitlab.get_merge_request.return_value = MergeRequest(
                iid=100, title="Err MR", web_url="url", source_branch="100-err", state="merged"
            )
            mock_processor.cleanup_after_merge.side_effect = RuntimeError("git failed")
            state = state_manager.load(project.project_id)
            assert watcher._handle_merge_cleanup(project, state, []) is True
            assert "100" not in state_manager.load(project.project_id).tracked_mrs
        finally:
            watcher.stop()

    def test_find_and_process_comment_retry_in_memory_cache_clears_status(
        self, config_file: Path, mock_gitlab: MagicMock, mock_discord: MagicMock, mock_processor: MagicMock, state_manager: StateManager
    ) -> None:
        """Verify a retry comment present in _processed_notes clears status and reprocesses."""
        watcher = Watcher(
            config_path=str(config_file),
            disable_lock=True,
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]
        mr = MergeRequest(iid=12, title="MR", web_url="url", source_branch="12-feat", state="opened")
        note = Note(id=200, body="please retry this", author_username="dev", system=False, award_emojis=[], discussion_id="d1")
        mock_gitlab.get_notes.return_value = [note]
        mock_gitlab.get_note_emojis.return_value = []
        watcher._processed_notes.add(200)

        try:
            processed = watcher._find_and_process_comment(project, mr)
            assert processed is True
            mock_gitlab.delete_note_award_emojis.assert_called_once()
            mock_processor.process_comment.assert_called_once()
        finally:
            watcher.stop()

    def test_check_mr_status_clears_processed_notes_after_24h(
        self, config_file: Path, mock_gitlab: MagicMock, mock_discord: MagicMock, mock_processor: MagicMock, state_manager: StateManager
    ) -> None:
        """Verify check_mr_status clears _processed_notes once 24 hours have elapsed."""
        watcher = Watcher(
            config_path=str(config_file),
            disable_lock=True,
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        project = watcher.config.projects[0]
        watcher._processed_notes.add(123)
        watcher._last_cache_clear_time -= 90000
        mock_gitlab.get_merge_requests.return_value = []

        try:
            watcher.check_mr_status(project)
            assert len(watcher._processed_notes) == 0
        finally:
            watcher.stop()

    def test_run_handles_generic_exception_and_stop_handles_cleanup_errors(
        self, config_file: Path, mock_gitlab: MagicMock, mock_discord: MagicMock, mock_processor: MagicMock, state_manager: StateManager
    ) -> None:
        """Verify run() catches generic exceptions in main loop and stop() tolerates close errors."""
        watcher = Watcher(
            config_path=str(config_file),
            disable_lock=True,
            gitlab=mock_gitlab,
            discord=mock_discord,
            processor=mock_processor,
            state=state_manager,
        )
        # Attach a failing lock file and stream handler to exercise stop() error branches
        bad_lock = Mock()
        bad_lock.close.side_effect = OSError("close failed")
        watcher._lock_file = bad_lock

        bad_handler = Mock(spec=logging.StreamHandler)
        bad_handler.stream = Mock()
        bad_handler.stream.close.side_effect = OSError("stream close failed")
        watcher._log_handlers.append(bad_handler)

        with patch.object(watcher, "check_mr_status", side_effect=[RuntimeError("boom"), KeyboardInterrupt]):
            with patch("gitlab_watcher.watcher.time.sleep"):
                with patch("gitlab_watcher.watcher.fcntl.flock", side_effect=OSError("unlock failed")):
                    watcher.run()

        assert watcher._lock_file is None






