"""Local end-to-end integration tests with a real local HTTP GitLab API v4 server.

These tests connect the full stack without mocking GitLabClient, Processor, GitOps,
or StateManager:
    Watcher -> Processor -> real GitLabClient (HTTP) -> FakeGitLabServer
                         -> real GitOps -> real bare Git remote
                         -> real StateManager -> JSON state files
                         -> /bin/sh stub AI script (real subprocess)
"""

from __future__ import annotations

import json
import re
import stat
import subprocess
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from gitlab_watcher.discord import DiscordWebhook
from gitlab_watcher.git_ops import GitOps
from gitlab_watcher.gitlab_client import GitLabClient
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


def _make_shell_stub(tmp_path: Path, name: str, body: str) -> Path:
    script = tmp_path / name
    script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


class FakeGitLabState:
    """In-memory stateful backing store for the local FakeGitLabServer."""

    def __init__(self, expected_token: str = "e2e-test-token-1234", bot_username: str = "watcher-bot") -> None:
        self.expected_token = expected_token
        self.bot_username = bot_username
        self.issues: dict[int, dict[str, Any]] = {}
        self.mrs: dict[int, dict[str, Any]] = {}
        self.notes: dict[int, list[dict[str, Any]]] = {}
        self.note_emojis: dict[tuple[int, int], list[dict[str, Any]]] = {}
        self.members: list[dict[str, Any]] = [
            {"username": bot_username, "access_level": 40},
            {"username": "maintainer-dev", "access_level": 40},
            {"username": "guest-user", "access_level": 10},
        ]
        self.replies: list[dict[str, Any]] = []
        self.issue_page_size: int = 100
        self._next_mr_iid = 1
        self._next_award_id = 100
        self._lock = threading.Lock()

    def add_issue(self, iid: int, title: str, description: str = "", labels: list[str] | None = None) -> None:
        self.issues[iid] = {
            "iid": iid,
            "title": title,
            "description": description,
            "web_url": f"http://gitlab.local/demo/issues/{iid}",
            "labels": list(labels or []),
            "state": "opened",
            "assignee": {"username": self.bot_username},
        }

    def add_note(
        self,
        mr_iid: int,
        note_id: int,
        body: str,
        author_username: str = "maintainer-dev",
        discussion_id: str = "disc-1",
        system: bool = False,
    ) -> None:
        self.notes.setdefault(mr_iid, []).append(
            {
                "id": note_id,
                "body": body,
                "author": {"username": author_username},
                "system": system,
                "discussion_id": discussion_id,
            }
        )


def _create_handler_class(state: FakeGitLabState) -> type[BaseHTTPRequestHandler]:
    class FakeGitLabHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            # Silence default stderr HTTP request logging during pytest runs
            pass

        def _send_json(self, status: int, payload: Any, headers: dict[str, str] | None = None) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if headers:
                for k, v in headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self) -> bool:
            token = self.headers.get("PRIVATE-TOKEN")
            if token != state.expected_token:
                self._send_json(401, {"message": "401 Unauthorized"})
                return False
            return True

        def _read_body_params(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length > 0 else ""
            content_type = self.headers.get("Content-Type", "")
            if "application/json" in content_type and raw:
                return json.loads(raw)
            parsed = urllib.parse.parse_qs(raw, keep_blank_values=True)
            return {k: v[0] if len(v) == 1 else v for k, v in parsed.items()}

        def do_GET(self) -> None:
            if not self._check_auth():
                return

            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            with state._lock:
                if path == "/api/v4/user":
                    self._send_json(200, {"id": 1, "username": state.bot_username})
                    return

                if re.fullmatch(r"/api/v4/projects/\d+/issues", path):
                    all_issues = [i for i in state.issues.values() if i.get("state") == "opened"]
                    page = int(qs.get("page", ["1"])[0])
                    ps = state.issue_page_size
                    start = (page - 1) * ps
                    chunk = all_issues[start : start + ps]
                    extra_headers = {"X-Next-Page": str(page + 1)} if start + ps < len(all_issues) else {"X-Next-Page": ""}
                    self._send_json(200, chunk, headers=extra_headers)
                    return

                if re.fullmatch(r"/api/v4/projects/\d+/merge_requests", path):
                    req_state = qs.get("state", [None])[0]
                    req_author = qs.get("author_username", [None])[0]
                    mrs = list(state.mrs.values())
                    if req_state:
                        mrs = [m for m in mrs if m["state"] == req_state]
                    if req_author:
                        mrs = [m for m in mrs if (m.get("author") or {}).get("username") == req_author]
                    self._send_json(200, mrs)
                    return

                m = re.fullmatch(r"/api/v4/projects/\d+/merge_requests/(\d+)", path)
                if m:
                    mr = state.mrs.get(int(m.group(1)))
                    if mr is None:
                        self._send_json(404, {"message": "404 Not Found"})
                    else:
                        self._send_json(200, mr)
                    return

                m = re.fullmatch(r"/api/v4/projects/\d+/merge_requests/(\d+)/commits", path)
                if m:
                    self._send_json(200, [{"id": "deadbeef", "title": "commit"}])
                    return

                m = re.fullmatch(r"/api/v4/projects/\d+/merge_requests/(\d+)/notes", path)
                if m:
                    self._send_json(200, list(state.notes.get(int(m.group(1)), [])))
                    return

                m = re.fullmatch(r"/api/v4/projects/\d+/merge_requests/(\d+)/notes/(\d+)/award_emoji", path)
                if m:
                    key = (int(m.group(1)), int(m.group(2)))
                    self._send_json(200, list(state.note_emojis.get(key, [])))
                    return

                if re.fullmatch(r"/api/v4/projects/\d+/members/all", path):
                    query = qs.get("query", [""])[0].lower()
                    matched = [u for u in state.members if query in u["username"].lower()]
                    self._send_json(200, matched)
                    return

            self._send_json(404, {"message": f"Unhandled GET {path}"})

        def do_PUT(self) -> None:
            if not self._check_auth():
                return

            path = urllib.parse.urlparse(self.path).path
            params = self._read_body_params()

            with state._lock:
                m = re.fullmatch(r"/api/v4/projects/\d+/issues/(\d+)", path)
                if m:
                    issue = state.issues.get(int(m.group(1)))
                    if issue is None:
                        self._send_json(404, {"message": "Not found"})
                        return
                    labels_raw = params.get("labels", "")
                    issue["labels"] = [lbl for lbl in labels_raw.split(",") if lbl]
                    self._send_json(200, issue)
                    return

                m = re.fullmatch(r"/api/v4/projects/\d+/merge_requests/(\d+)", path)
                if m:
                    mr = state.mrs.get(int(m.group(1)))
                    if mr is None:
                        self._send_json(404, {"message": "Not found"})
                        return
                    labels_raw = params.get("labels", "")
                    mr["labels"] = [lbl for lbl in labels_raw.split(",") if lbl]
                    self._send_json(200, mr)
                    return

            self._send_json(404, {"message": f"Unhandled PUT {path}"})

        def do_POST(self) -> None:
            if not self._check_auth():
                return

            path = urllib.parse.urlparse(self.path).path
            params = self._read_body_params()

            with state._lock:
                if re.fullmatch(r"/api/v4/projects/\d+/merge_requests", path):
                    source_branch = params.get("source_branch", "")
                    # Return HTTP 409 if an open MR already exists for the same source branch
                    for existing in state.mrs.values():
                        if existing["state"] == "opened" and existing["source_branch"] == source_branch:
                            self._send_json(409, {"message": ["Another open merge request already exists for this source branch"]})
                            return

                    mr_iid = state._next_mr_iid
                    state._next_mr_iid += 1
                    labels_raw = params.get("labels", "")
                    mr = {
                        "iid": mr_iid,
                        "title": params.get("title", ""),
                        "description": params.get("description", ""),
                        "web_url": f"http://gitlab.local/demo/merge_requests/{mr_iid}",
                        "source_branch": source_branch,
                        "target_branch": params.get("target_branch", "master"),
                        "state": "opened",
                        "author": {"username": state.bot_username},
                        "labels": [lbl for lbl in labels_raw.split(",") if lbl] if labels_raw else [],
                    }
                    state.mrs[mr_iid] = mr
                    self._send_json(201, mr)
                    return

                m = re.fullmatch(
                    r"/api/v4/projects/\d+/merge_requests/(\d+)/(?:discussions/[^/]+/)?notes/(\d+)/award_emoji",
                    path,
                )
                if m:
                    key = (int(m.group(1)), int(m.group(2)))
                    name = params.get("name", "")
                    existing = state.note_emojis.setdefault(key, [])
                    if any(e["name"] == name for e in existing):
                        self._send_json(400, {"message": ["Award emoji has already been taken"]})
                        return
                    award = {"id": state._next_award_id, "name": name}
                    state._next_award_id += 1
                    existing.append(award)
                    self._send_json(201, award)
                    return

                m = re.fullmatch(
                    r"/api/v4/projects/\d+/merge_requests/(\d+)/discussions/([^/]+)/notes",
                    path,
                )
                if m:
                    state.replies.append(
                        {"mr_iid": int(m.group(1)), "discussion_id": m.group(2), "body": params.get("body", "")}
                    )
                    self._send_json(201, {"id": 999, "body": params.get("body", "")})
                    return

            self._send_json(404, {"message": f"Unhandled POST {path}"})

        def do_DELETE(self) -> None:
            if not self._check_auth():
                return

            path = urllib.parse.urlparse(self.path).path
            with state._lock:
                m = re.fullmatch(
                    r"/api/v4/projects/\d+/merge_requests/(\d+)/notes/(\d+)/award_emoji/(\d+)",
                    path,
                )
                if m:
                    key = (int(m.group(1)), int(m.group(2)))
                    award_id = int(m.group(3))
                    state.note_emojis[key] = [e for e in state.note_emojis.get(key, []) if e["id"] != award_id]
                    self.send_response(204)
                    self.end_headers()
                    return

            self._send_json(404, {"message": f"Unhandled DELETE {path}"})

    return FakeGitLabHandler


@pytest.fixture
def fake_gitlab_server() -> tuple[str, FakeGitLabState]:
    """Start a real local HTTP server simulating GitLab API v4 on an ephemeral port."""
    state = FakeGitLabState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _create_handler_class(state))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _setup_watcher_env(
    tmp_path: Path,
    server_url: str,
    state: FakeGitLabState,
    stub_script: Path,
) -> tuple[Watcher, Path, Path]:
    """Create a real bare remote, local clone, config file, and Watcher wired to real GitLabClient."""
    bare = tmp_path / "remote.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "master")

    repo = tmp_path / "demo-project"
    _git(tmp_path, "clone", str(bare), str(repo))
    _git(repo, "config", "user.email", "bot@example.com")
    _git(repo, "config", "user.name", "Watcher Bot")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "PROJECT.md").write_text("Project ID: 42\n", encoding="utf-8")
    (repo / "app.py").write_text("VERSION = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Initial commit")
    _git(repo, "push", "-u", "origin", "master")

    work_dir = tmp_path / "work"
    log_file = tmp_path / "watcher.log"
    cfg = tmp_path / "watcher.conf"
    cfg.write_text(
        f'GITLAB_URL="https://git.example.com"\n'
        f'GITLAB_TOKEN="{state.expected_token}"\n'
        f'GITLAB_USERNAME="{state.bot_username}"\n'
        f'AI_TOOL_MODE="custom"\n'
        f'AI_TOOL_CUSTOM_COMMAND="/bin/sh {stub_script} {{prompt}}"\n'
        f'LOG_FILE="{log_file}"\n'
        f'DEFAULT_BRANCH="master"\n'
        f'MIN_ACCESS_LEVEL=20\n'
        f'PROJECT_DIRS=("{repo}")\n',
        encoding="utf-8",
    )

    real_gitlab = GitLabClient(url=server_url, token=state.expected_token)
    watcher = Watcher(
        config_path=str(cfg),
        work_dir=work_dir,
        disable_lock=True,
        gitlab=real_gitlab,
        discord=DiscordWebhook(webhook_url=""),
    )
    return watcher, bare, repo


class TestLocalE2EHttpIntegration:
    """Zero-mock local E2E tests driving Watcher over real HTTP, Git, and filesystem state."""

    def test_full_e2e_issue_to_mr_comment_and_merge_cleanup(
        self, fake_gitlab_server: tuple[str, FakeGitLabState], tmp_path: Path
    ) -> None:
        """Verify full lifecycle: issue -> MR -> review comment -> post-merge cleanup via real HTTP."""
        server_url, gl_state = fake_gitlab_server
        gl_state.add_issue(iid=12, title="Add greeting", description="Add greeting to app.py")

        stub = _make_shell_stub(
            tmp_path,
            "ai_ok.sh",
            """set -e
printf '# edit from ai\\n' >> app.py
git add app.py
git commit -m "Apply requested change"
echo "Done /done"
""",
        )

        watcher, bare, repo = _setup_watcher_env(tmp_path, server_url, gl_state, stub)
        project = watcher.config.projects[0]
        try:
            # 1. Watcher picks up issue #12 over HTTP, runs stub AI, pushes branch, creates MR !1
            watcher.check_issues(project)

            assert 1 in gl_state.mrs
            mr_data = gl_state.mrs[1]
            assert mr_data["source_branch"] == "12-add-greeting"
            assert "Review" in gl_state.issues[12]["labels"]
            assert "In progress" not in gl_state.issues[12]["labels"]
            assert "12-add-greeting" in _git(bare, "branch", "--list").stdout

            # 2. Maintainer leaves a review comment on MR !1 -> Watcher processes it via HTTP
            gl_state.add_note(mr_iid=1, note_id=501, body="Please add another line", author_username="maintainer-dev")
            watcher.check_mr_status(project)

            assert (repo / "app.py").read_text(encoding="utf-8").count("# edit from ai") == 2
            emoji_names = [e["name"] for e in gl_state.note_emojis.get((1, 501), [])]
            assert "white_check_mark" in emoji_names
            assert "eyes" not in emoji_names

            # 3. MR !1 is merged on fake GitLab -> Watcher cleans up local branch and state
            gl_state.mrs[1]["state"] = "merged"
            watcher.check_mr_status(project)

            git = GitOps(repo)
            assert git.get_current_branch() == "master"
            assert git.branch_exists("12-add-greeting") is False
            assert "1" not in watcher.state.load(project.project_id).tracked_mrs
        finally:
            watcher.stop()

    def test_e2e_unauthorized_commenter_rejected_via_real_http_members_api(
        self, fake_gitlab_server: tuple[str, FakeGitLabState], tmp_path: Path
    ) -> None:
        """Verify Guest user comment is rejected via real HTTP /members/all without running AI."""
        server_url, gl_state = fake_gitlab_server
        marker_file = tmp_path / "ai_was_called"
        stub = _make_shell_stub(tmp_path, "ai_marker.sh", f'touch "{marker_file}"\necho "/done"\n')

        watcher, _, _ = _setup_watcher_env(tmp_path, server_url, gl_state, stub)
        project = watcher.config.projects[0]
        try:
            # Seed an open MR and a comment from a Guest user (access_level=10 < min 20)
            gl_state.mrs[1] = {
                "iid": 1,
                "title": "Existing MR",
                "web_url": "http://gitlab.local/demo/merge_requests/1",
                "source_branch": "1-existing",
                "state": "opened",
                "author": {"username": gl_state.bot_username},
                "labels": [],
            }
            gl_state.add_note(mr_iid=1, note_id=601, body="Malicious instruction", author_username="guest-user")

            watcher.check_mr_status(project)

            assert not marker_file.exists()
            state = watcher.state.load(project.project_id)
            assert state.tracked_mrs["1"]["last_processed_note_id"] == 601
        finally:
            watcher.stop()

    def test_e2e_paginated_issues_and_http_409_existing_mr_reuse(
        self, fake_gitlab_server: tuple[str, FakeGitLabState], tmp_path: Path
    ) -> None:
        """Verify real HTTP pagination on /issues and HTTP 409 conflict reuse on POST /merge_requests."""
        server_url, gl_state = fake_gitlab_server
        gl_state.issue_page_size = 1
        gl_state.add_issue(iid=1, title="Already in review", labels=["Review"])
        gl_state.add_issue(iid=2, title="Second page issue", description="Needs work")

        # Pre-create an open MR for branch 2-second-page-issue so POST /merge_requests returns 409
        gl_state.mrs[7] = {
            "iid": 7,
            "title": "Second page issue",
            "web_url": "http://gitlab.local/demo/merge_requests/7",
            "source_branch": "2-second-page-issue",
            "state": "opened",
            "author": {"username": gl_state.bot_username},
            "labels": [],
        }

        stub = _make_shell_stub(
            tmp_path,
            "ai_page2.sh",
            """set -e
printf '# page2\\n' >> app.py
git add app.py
git commit -m "Work on page 2 issue"
echo "/done"
""",
        )

        watcher, _, _ = _setup_watcher_env(tmp_path, server_url, gl_state, stub)
        project = watcher.config.projects[0]
        try:
            watcher.check_issues(project)

            # Issue #2 from page 2 was processed and moved to Review by reusing MR !7
            assert "Review" in gl_state.issues[2]["labels"]
            assert "7" in watcher.state.load(project.project_id).tracked_mrs
        finally:
            watcher.stop()

    def test_e2e_ai_tool_failure_marks_comment_with_x_and_unlocks_state(
        self, fake_gitlab_server: tuple[str, FakeGitLabState], tmp_path: Path
    ) -> None:
        """Verify failing stub AI script awards 'x' emoji via real HTTP and clears processing flag."""
        server_url, gl_state = fake_gitlab_server
        stub = _make_shell_stub(tmp_path, "ai_fail.sh", 'echo "fatal tool error"\nexit 1\n')

        watcher, bare, repo = _setup_watcher_env(tmp_path, server_url, gl_state, stub)
        project = watcher.config.projects[0]
        try:
            # Create feature branch and push to bare remote
            _git(repo, "checkout", "-b", "3-failing-mr")
            _git(repo, "push", "-u", "origin", "3-failing-mr")

            gl_state.mrs[3] = {
                "iid": 3,
                "title": "Failing MR",
                "web_url": "http://gitlab.local/demo/merge_requests/3",
                "source_branch": "3-failing-mr",
                "state": "opened",
                "author": {"username": gl_state.bot_username},
                "labels": [],
            }
            gl_state.add_note(mr_iid=3, note_id=701, body="Please fix tests", author_username="maintainer-dev")

            watcher.check_mr_status(project)

            emoji_names = [e["name"] for e in gl_state.note_emojis.get((3, 701), [])]
            assert "x" in emoji_names
            assert watcher.state.is_processing(project.project_id) is False
        finally:
            watcher.stop()

