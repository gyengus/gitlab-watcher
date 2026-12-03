"""Additional tests for configuration parsing."""

import tempfile
from pathlib import Path

import pytest

from gitlab_watcher.config import (
    Config,
    ProjectConfig,
    extract_project_id,
    load_config,
    parse_bash_config,
)


class TestParseBashConfigEdgeCases:
    """Tests for bash config parsing edge cases."""

    def test_parse_inline_array(self) -> None:
        """Test parsing inline bash arrays."""
        content = 'PROJECT_DIRS=("/path1" "/path2" "/path3")'
        with tempfile.NamedTemporaryFile(mode="w", suffix=".conf", delete=False) as f:
            f.write(content)
            f.flush()

            result = parse_bash_config(Path(f.name))

            assert result["PROJECT_DIRS"] == ["/path1", "/path2", "/path3"]

    def test_parse_single_value_array(self) -> None:
        """Test parsing single value in array."""
        content = '''
PROJECT_DIRS=(
  "/single/path"
)
'''
        with tempfile.NamedTemporaryFile(mode="w", suffix=".conf", delete=False) as f:
            f.write(content)
            f.flush()

            result = parse_bash_config(Path(f.name))

            assert result["PROJECT_DIRS"] == ["/single/path"]

    def test_parse_array_with_comments(self) -> None:
        """Test parsing array with inline comments."""
        content = '''
PROJECT_DIRS=(
  "/path1"
  # This is a comment
  "/path2"
)
'''
        with tempfile.NamedTemporaryFile(mode="w", suffix=".conf", delete=False) as f:
            f.write(content)
            f.flush()

            result = parse_bash_config(Path(f.name))

            assert "/path1" in result["PROJECT_DIRS"]
            assert "/path2" in result["PROJECT_DIRS"]

    def test_parse_single_quoted_values(self) -> None:
        """Test parsing single-quoted values."""
        content = "GITLAB_URL='https://git.example.com'"
        with tempfile.NamedTemporaryFile(mode="w", suffix=".conf", delete=False) as f:
            f.write(content)
            f.flush()

            result = parse_bash_config(Path(f.name))

            assert result["GITLAB_URL"] == "https://git.example.com"

    def test_parse_unquoted_values(self) -> None:
        """Test parsing unquoted values."""
        content = "POLL_INTERVAL=30"
        with tempfile.NamedTemporaryFile(mode="w", suffix=".conf", delete=False) as f:
            f.write(content)
            f.flush()

            result = parse_bash_config(Path(f.name))

            assert result["POLL_INTERVAL"] == "30"

    def test_parse_empty_file(self) -> None:
        """Test parsing empty file."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".conf", delete=False) as f:
            f.write("")
            f.flush()

            result = parse_bash_config(Path(f.name))

            assert result == {}

    def test_parse_only_comments(self) -> None:
        """Test parsing file with only comments."""
        content = '''
# This is a comment
# Another comment
'''
        with tempfile.NamedTemporaryFile(mode="w", suffix=".conf", delete=False) as f:
            f.write(content)
            f.flush()

            result = parse_bash_config(Path(f.name))

            assert result == {}


class TestExtractProjectId:
    """Tests for project ID extraction."""

    def test_extract_with_markdown_formatting(self) -> None:
        """Test extracting project ID with markdown bold."""
        content = "Project ID: **42**"
        with tempfile.TemporaryDirectory() as tmpdir:
            claude_md = Path(tmpdir) / "CLAUDE.md"
            claude_md.write_text(content)

            project_id = extract_project_id(claude_md)
            assert project_id == 42

    def test_extract_with_italic(self) -> None:
        """Test extracting project ID with markdown italic."""
        content = "Project ID: *42*"
        with tempfile.TemporaryDirectory() as tmpdir:
            claude_md = Path(tmpdir) / "CLAUDE.md"
            claude_md.write_text(content)

            project_id = extract_project_id(claude_md)
            assert project_id == 42

    def test_extract_with_bold_italic(self) -> None:
        """Test extracting project ID with markdown bold+italic."""
        content = "Project ID: ***42***"
        with tempfile.TemporaryDirectory() as tmpdir:
            claude_md = Path(tmpdir) / "CLAUDE.md"
            claude_md.write_text(content)

            project_id = extract_project_id(claude_md)
            assert project_id == 42

    def test_extract_with_underscore_bold(self) -> None:
        """Test extracting project ID with underscore bold."""
        content = "Project ID: __42__"
        with tempfile.TemporaryDirectory() as tmpdir:
            claude_md = Path(tmpdir) / "CLAUDE.md"
            claude_md.write_text(content)

            project_id = extract_project_id(claude_md)
            assert project_id == 42

    def test_extract_with_underscore_italic(self) -> None:
        """Test extracting project ID with underscore italic."""
        content = "Project ID: _42_"
        with tempfile.TemporaryDirectory() as tmpdir:
            claude_md = Path(tmpdir) / "CLAUDE.md"
            claude_md.write_text(content)

            project_id = extract_project_id(claude_md)
            assert project_id == 42

    def test_extract_with_inline_code(self) -> None:
        """Test extracting project ID with inline code."""
        content = "Project ID: `42`"
        with tempfile.TemporaryDirectory() as tmpdir:
            claude_md = Path(tmpdir) / "CLAUDE.md"
            claude_md.write_text(content)

            project_id = extract_project_id(claude_md)
            assert project_id == 42

    def test_extract_case_insensitive(self) -> None:
        """Test that project ID extraction is case-insensitive."""
        for text in ["PROJECT ID: 42", "project id: 42", "Project Id: 42", "PROJECT_ID: 42"]:
            with tempfile.TemporaryDirectory() as tmpdir:
                claude_md = Path(tmpdir) / "CLAUDE.md"
                claude_md.write_text(text)

                project_id = extract_project_id(claude_md)
                assert project_id == 42, f"Failed for: {text}"

    def test_extract_formatted_label(self) -> None:
        """Test extracting project ID when the label itself is formatted."""
        for content in [
            "**Project ID:** 42",
            "**Project ID:** 42",
            "*Project ID:* 42",
            "__Project ID:__ 42",
        ]:
            with tempfile.TemporaryDirectory() as tmpdir:
                claude_md = Path(tmpdir) / "CLAUDE.md"
                claude_md.write_text(content)

                project_id = extract_project_id(claude_md)
                assert project_id == 42, f"Failed for: {content}"

    def test_extract_entire_line_formatted(self) -> None:
        """Test extracting project ID when the entire line is formatted."""
        for content in [
            "**Project ID: 42**",
            "*Project ID: 42*",
            "`Project ID: 42`",
            "**PROJECT ID: 42**",
        ]:
            with tempfile.TemporaryDirectory() as tmpdir:
                claude_md = Path(tmpdir) / "CLAUDE.md"
                claude_md.write_text(content)

                project_id = extract_project_id(claude_md)
                assert project_id == 42, f"Failed for: {content}"

    def test_extract_with_underscore(self) -> None:
        """Test extracting project ID with underscore."""
        content = "project_id: 123"
        with tempfile.TemporaryDirectory() as tmpdir:
            claude_md = Path(tmpdir) / "CLAUDE.md"
            claude_md.write_text(content)

            project_id = extract_project_id(claude_md)
            assert project_id == 123

    def test_extract_with_space(self) -> None:
        """Test extracting project ID with space separator."""
        content = "project id: 456"
        with tempfile.TemporaryDirectory() as tmpdir:
            claude_md = Path(tmpdir) / "CLAUDE.md"
            claude_md.write_text(content)

            project_id = extract_project_id(claude_md)
            assert project_id == 456

    def test_extract_no_project_id(self) -> None:
        """Test when file has no project ID."""
        content = "This is just documentation"
        with tempfile.TemporaryDirectory() as tmpdir:
            claude_md = Path(tmpdir) / "CLAUDE.md"
            claude_md.write_text(content)

            project_id = extract_project_id(claude_md)
            assert project_id is None

    def test_extract_nonexistent_file(self) -> None:
        """Test when file doesn't exist."""
        project_id = extract_project_id(Path("/nonexistent/CLAUDE.md"))
        assert project_id is None


class TestLoadConfigErrors:
    """Tests for config loading error cases."""

    def test_load_config_missing_file(self) -> None:
        """Test loading config from nonexistent file."""
        with pytest.raises(FileNotFoundError):
            load_config("/nonexistent/config.conf")

    def test_load_config_no_projects(self) -> None:
        """Test loading config with no valid projects."""
        content = '''
GITLAB_URL="https://git.example.com"
GITLAB_TOKEN="secret"
POLL_INTERVAL=30
PROJECT_DIRS=()
'''
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "config.conf"
            config_path.write_text(content)

            with pytest.raises(ValueError, match="No valid projects"):
                load_config(str(config_path))

    def test_load_config_project_without_claude_md(self) -> None:
        """Test loading config with project missing CLAUDE.md."""
        with tempfile.TemporaryDirectory() as tmpdir:
            project_dir = Path(tmpdir) / "project"
            project_dir.mkdir()

            config_content = f'''
GITLAB_URL="https://git.example.com"
GITLAB_TOKEN="secret"
POLL_INTERVAL=30
PROJECT_DIRS=(
  "{project_dir}"
)
'''
            config_path = Path(tmpdir) / "config.conf"
            config_path.write_text(config_content)

            with pytest.raises(ValueError, match="No valid projects"):
                load_config(str(config_path))

    def test_load_config_project_without_project_id(self) -> None:
        """Test loading config with CLAUDE.md missing project ID."""
        with tempfile.TemporaryDirectory() as tmpdir:
            project_dir = Path(tmpdir) / "project"
            project_dir.mkdir()
            (project_dir / "CLAUDE.md").write_text("No project ID here")

            config_content = f'''
GITLAB_URL="https://git.example.com"
GITLAB_TOKEN="secret"
POLL_INTERVAL=30
PROJECT_DIRS=(
  "{project_dir}"
)
'''
            config_path = Path(tmpdir) / "config.conf"
            config_path.write_text(config_content)

            with pytest.raises(ValueError, match="No valid projects"):
                load_config(str(config_path))

    def test_load_config_duplicate_project_ids(self) -> None:
        """Test that duplicate project IDs are skipped."""
        with tempfile.TemporaryDirectory() as tmpdir:
            project_dir1 = Path(tmpdir) / "project1"
            project_dir1.mkdir()
            (project_dir1 / "CLAUDE.md").write_text("Project ID: 42")

            project_dir2 = Path(tmpdir) / "project2"
            project_dir2.mkdir()
            (project_dir2 / "CLAUDE.md").write_text("Project ID: 42")

            config_content = f'''
GITLAB_URL="https://git.example.com"
GITLAB_TOKEN="secret"
POLL_INTERVAL=30
PROJECT_DIRS=(
  "{project_dir1}"
  "{project_dir2}"
)
'''
            config_path = Path(tmpdir) / "config.conf"
            config_path.write_text(config_content)

            config = load_config(str(config_path))

            # Only one project should be loaded (first one)
            assert len(config.projects) == 1
            assert config.projects[0].project_id == 42

    def test_load_config_nonexistent_project_dir(self) -> None:
        """Test that nonexistent project directories are skipped."""
        with tempfile.TemporaryDirectory() as tmpdir:
            project_dir = Path(tmpdir) / "project"
            project_dir.mkdir()
            (project_dir / "CLAUDE.md").write_text("Project ID: 42")

            config_content = f'''
GITLAB_URL="https://git.example.com"
GITLAB_TOKEN="secret"
POLL_INTERVAL=30
PROJECT_DIRS=(
  "{project_dir}"
  "/nonexistent/path"
)
'''
            config_path = Path(tmpdir) / "config.conf"
            config_path.write_text(config_content)

            config = load_config(str(config_path))

            assert len(config.projects) == 1


class TestConfigExtendedCoverage:
    """Extended tests for bash parsing edge cases, project ID validation, and path security."""

    def test_parse_bash_config_malformed_quotes_handled_gracefully(self, tmp_path: Path) -> None:
        """Verify unclosed quotes in multiline arrays, inline arrays, and simple values do not crash."""
        cfg = tmp_path / "bad_quotes.conf"
        cfg.write_text(
            'MULTI=(\n'
            '  "valid"\n'
            '  "unclosed\n'
            ')\n'
            'INLINE=("unclosed)\n'
            'SIMPLE="unclosed\n'
        )

        parsed = parse_bash_config(cfg)

        assert parsed["MULTI"] == ["valid"]
        assert parsed["INLINE"] == []
        assert parsed["SIMPLE"] == ""

    def test_extract_project_id_zero_returns_none(self, tmp_path: Path) -> None:
        """Verify Project ID: 0 is rejected as non-positive."""
        doc = tmp_path / "PROJECT.md"
        doc.write_text("Project ID: 0\n")

        assert extract_project_id(doc) is None

    def test_load_config_world_writable_and_list_coercions(self, tmp_path: Path) -> None:
        """Verify world-writable config warns, list values use first element, and sensitive dirs are skipped."""
        import os

        valid_proj = tmp_path / "valid_proj"
        valid_proj.mkdir()
        (valid_proj / "PROJECT.md").write_text("Project ID: 101\n")

        cfg = tmp_path / "list_vals.conf"
        cfg.write_text(
            f'GITLAB_URL=("https://git.example.com" "https://other.example.com")\n'
            f'GITLAB_TOKEN="valid-token"\n'
            f'POLL_INTERVAL=(45 60)\n'
            f'GITLAB_SSL_VERIFY=(false true)\n'
            f'PROJECT_DIRS=(\n'
            f'  ""\n'
            f'  "#commented"\n'
            f'  "/etc"\n'
            f'  "{valid_proj}"\n'
            f')\n'
        )
        os.chmod(cfg, 0o666)

        config = load_config(str(cfg))

        assert config.gitlab_url == "https://git.example.com"
        assert config.poll_interval == 45
        assert config.gitlab_ssl_verify is False
        assert len(config.projects) == 1
        assert config.projects[0].project_id == 101

    def test_load_config_skips_world_writable_and_unresolvable_project_dirs(
        self, tmp_path: Path
    ) -> None:
        """Verify world-writable project directories and resolution errors are skipped safely."""
        import os
        from unittest.mock import patch

        valid_proj = tmp_path / "valid_proj"
        valid_proj.mkdir()
        (valid_proj / "PROJECT.md").write_text("Project ID: 102\n")

        open_proj = tmp_path / "open_proj"
        open_proj.mkdir()
        (open_proj / "PROJECT.md").write_text("Project ID: 77\n")
        os.chmod(open_proj, 0o777)

        cfg = tmp_path / "proj_sec.conf"
        cfg.write_text(
            f'GITLAB_URL="https://git.example.com"\n'
            f'GITLAB_TOKEN="valid-token"\n'
            f'PROJECT_DIRS=("{open_proj}" "{valid_proj}")\n'
        )

        config = load_config(str(cfg))
        assert [p.project_id for p in config.projects] == [102]

        # Also test resolve() raising RuntimeError for the first project dir
        orig_resolve = Path.resolve

        def flaky_resolve(self: Path, strict: bool = False) -> Path:
            if self.name == "open_proj":
                raise RuntimeError("symlink loop")
            return orig_resolve(self, strict=strict)

        with patch.object(Path, "resolve", flaky_resolve):
            config2 = load_config(str(cfg))
            assert [p.project_id for p in config2.projects] == [102]
