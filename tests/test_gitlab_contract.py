"""Contract tests verifying GitLabClient against realistic GitLab API v4 JSON payloads."""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests

from gitlab_watcher.exceptions import (
    GitLabAPIError,
    GitLabAuthenticationError,
    GitLabForbiddenError,
    GitLabNotFoundError,
    GitLabRateLimitError,
)
from gitlab_watcher.gitlab_client import GitLabClient


pytestmark = pytest.mark.contract

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "gitlab_api_v4"


def _load_fixture(name: str) -> object:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def _make_response(status_code: int, payload: object, headers: dict[str, str] | None = None) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status_code
    resp._content = json.dumps(payload).encode("utf-8")
    resp.headers["Content-Type"] = "application/json"
    if headers:
        for k, v in headers.items():
            resp.headers[k] = v
    return resp


@pytest.fixture
def client() -> GitLabClient:
    return GitLabClient(url="https://git.example.com", token="contract-test-token")


class TestGitLabAPIv4Contracts:
    """Verify GitLabClient accurately parses real-world GitLab v4 responses and error schemas."""

    @patch("requests.Session.request")
    def test_issues_pagination_and_null_description_contract(
        self, mock_request: Mock, client: GitLabClient
    ) -> None:
        """Verify multi-page GitLab v4 /issues payloads including null description and extra fields."""
        mock_request.side_effect = [
            _make_response(200, _load_fixture("issues_page1.json"), headers={"X-Next-Page": "2"}),
            _make_response(200, _load_fixture("issues_page2.json"), headers={"X-Next-Page": ""}),
        ]

        issues = client.get_issues(42, assignee_username="watcher-bot")

        assert len(issues) == 2
        assert issues[0].iid == 14
        assert issues[0].title == "Fix token refresh race condition"
        assert issues[0].labels == ["bug", "agent:Senior Software Engineer"]
        assert issues[1].iid == 15
        assert issues[1].description == ""
        assert issues[1].labels == []

    @patch("requests.Session.request")
    def test_merge_requests_contract_handles_null_author(
        self, mock_request: Mock, client: GitLabClient
    ) -> None:
        """Verify /merge_requests contract handles both active authors and null (deleted) authors."""
        mock_request.return_value = _make_response(200, _load_fixture("merge_requests.json"))

        mrs = client.get_merge_requests(42)

        assert len(mrs) == 2
        assert mrs[0].iid == 23
        assert mrs[0].author == "watcher-bot"
        assert mrs[0].source_branch == "14-fix-token-refresh"
        assert mrs[0].labels == ["Review", "bug"]
        assert mrs[1].iid == 24
        assert mrs[1].author == ""

    @patch("requests.Session.request")
    def test_notes_contract_handles_diff_system_and_ghost_notes(
        self, mock_request: Mock, client: GitLabClient
    ) -> None:
        """Verify /notes contract parses DiffNote, system notes, and null-author ghost notes."""
        mock_request.return_value = _make_response(200, _load_fixture("notes.json"))

        notes = client.get_notes(42, 23)

        assert len(notes) == 3
        assert notes[0].id == 88001
        assert notes[0].author_username == "alice"
        assert notes[0].system is False
        assert notes[0].discussion_id == "a1b2c3d4e5f60718293a4b5c6d7e8f90"
        assert notes[0].noteable_type == "MergeRequest"
        assert notes[0].noteable_iid == 23

        assert notes[1].system is True
        assert notes[1].discussion_id == ""

        assert notes[2].author_username == "ghost"
        assert notes[2].system is False

    @patch("requests.Session.request")
    def test_award_emojis_contract_extracts_names(
        self, mock_request: Mock, client: GitLabClient
    ) -> None:
        """Verify /award_emoji contract extracts emoji names from full GitLab v4 award objects."""
        mock_request.return_value = _make_response(200, _load_fixture("award_emojis.json"))

        emojis = client.get_note_emojis(42, 23, 88001)

        assert emojis == ["eyes", "white_check_mark"]

    @patch("requests.Session.request")
    def test_members_all_contract_case_insensitive_lookup(
        self, mock_request: Mock, client: GitLabClient
    ) -> None:
        """Verify /members/all contract matches usernames case-insensitively and returns access_level."""
        mock_request.return_value = _make_response(200, _load_fixture("members_all.json"))

        assert client.get_project_member_access_level(42, "alice") == 40
        assert client.get_project_member_access_level(42, "bob-external") == 10
        assert client.get_project_member_access_level(42, "nonexistent") is None

    @pytest.mark.parametrize(
        "status_code,payload,headers,expected_exc",
        [
            (401, {"message": "401 Unauthorized"}, None, GitLabAuthenticationError),
            (403, {"message": "403 Forbidden"}, None, GitLabForbiddenError),
            (404, {"message": "404 Project Not Found"}, None, GitLabNotFoundError),
            (409, {"message": ["Another open merge request already exists"]}, None, GitLabAPIError),
            (429, {"message": "Too many requests"}, {"Retry-After": "42"}, GitLabRateLimitError),
            (500, {"message": "500 Internal Server Error"}, None, GitLabAPIError),
        ],
    )
    @patch("requests.Session.request")
    def test_gitlab_error_response_contracts(
        self,
        mock_request: Mock,
        client: GitLabClient,
        status_code: int,
        payload: dict,
        headers: dict[str, str] | None,
        expected_exc: type[Exception],
    ) -> None:
        """Verify standard GitLab v4 HTTP error schemas map to the expected typed exceptions."""
        mock_request.return_value = _make_response(status_code, payload, headers=headers)

        with pytest.raises(expected_exc) as exc_info:
            client.get_issues(42)

        if expected_exc is GitLabRateLimitError:
            assert exc_info.value.retry_after == 42
        elif expected_exc is GitLabAPIError:
            assert exc_info.value.status_code == status_code

