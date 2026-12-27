#!/usr/bin/env python3
"""
Tests for archivebox tag command.
"""

import pytest

from archivebox.tests.conftest import parse_jsonl_output, run_archivebox_cmd


def test_tag_help_runs_successfully(tmp_path):
    """The tag command should be registered and expose help."""

    result = run_archivebox_cmd(["tag", "--help"])

    assert result.returncode == 0
    assert "tag" in result.stdout.lower()
    assert "list" in result.stdout


def _run_tag(data_dir, *args, stdin=None):
    return run_archivebox_cmd(["tag", *args], cwd=data_dir, stdin=stdin, default_cli_env=True)


def _tag_names(data_dir):
    result = _run_tag(data_dir, "list")
    assert result.returncode == 0, result.stderr
    # New collections already contain a tag used by the default rules.
    return sorted(record["name"] for record in parse_jsonl_output(result.stdout) if record["name"] != "depth=1")


@pytest.mark.parametrize(
    ("new_name", "message"),
    [
        ("news", 'Tag "news" already exists'),
        ("News", 'Tag "news" already exists'),
        ("   ", "Tag name is required"),
        ("", "Tag name is required"),
    ],
)
def test_tag_update_reports_unusable_name(initialized_archive, new_name, message):
    _run_tag(initialized_archive, "create", "news", "tech")
    selected = _run_tag(initialized_archive, "list", "--name=tech")

    result = _run_tag(initialized_archive, "update", f"--name={new_name}", stdin=selected.stdout)

    assert result.returncode == 1
    assert message in result.stderr
    assert "Traceback" not in result.stderr
    assert parse_jsonl_output(result.stdout) == []
    assert _tag_names(initialized_archive) == ["news", "tech"]


def test_tag_update_continues_after_conflict(initialized_archive):
    _run_tag(initialized_archive, "create", "news", "tech")
    # "tech" conflicts with "news"; "news" itself may still change its case.
    records = "".join(_run_tag(initialized_archive, "list", f"--name={name}").stdout for name in ("tech", "news"))

    result = _run_tag(initialized_archive, "update", "--name=News", stdin=records)

    assert result.returncode == 1
    assert 'Could not rename tag tech: Tag "news" already exists' in result.stderr
    assert [record["name"] for record in parse_jsonl_output(result.stdout)] == ["News"]
    assert _tag_names(initialized_archive) == ["News", "tech"]


def test_tag_update_renames_tag_and_allows_case_change(initialized_archive):
    _run_tag(initialized_archive, "create", "tech")

    for old_name, new_name in (("tech", "Tech"), ("Tech", "technology")):
        selected = _run_tag(initialized_archive, "list", f"--name={old_name}")
        result = _run_tag(initialized_archive, "update", f"--name={new_name}", stdin=selected.stdout)

        assert result.returncode == 0, result.stderr
        assert [record["name"] for record in parse_jsonl_output(result.stdout)] == [new_name]
        assert _tag_names(initialized_archive) == [new_name]


def test_tag_create_reuses_existing_tag(initialized_archive):
    first = _run_tag(initialized_archive, "create", "R&D")
    again = _run_tag(initialized_archive, "create", "r&d", "R&amp;D")

    assert again.returncode == 0, again.stderr
    existing = parse_jsonl_output(first.stdout)
    assert parse_jsonl_output(again.stdout) == existing * 2
    assert _tag_names(initialized_archive) == ["R&D"]


def test_tag_create_reports_blank_name(initialized_archive):
    result = _run_tag(initialized_archive, "create", "", "news")

    assert result.returncode == 1
    assert "Tag name is required" in result.stderr
    assert [record["name"] for record in parse_jsonl_output(result.stdout)] == ["news"]
    assert _tag_names(initialized_archive) == ["news"]
