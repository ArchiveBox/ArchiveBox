from archivebox.tests.conftest import parse_jsonl_output, run_archivebox_cmd


def run_tag(initialized_archive, *args, **kwargs):
    return run_archivebox_cmd(
        ["tag", *args],
        cwd=initialized_archive,
        default_cli_env=True,
        disable_extractors=True,
        **kwargs,
    )


def test_tag_merge_by_name_updates_target_and_writes_record(initialized_archive):
    for name in ["cli-merge-first", "cli-merge-second", "cli-merge-target"]:
        result = run_tag(initialized_archive, "create", name)
        assert result.returncode == 0, result.stderr

    result = run_tag(initialized_archive, "merge", "cli-merge-first", "cli-merge-second", "--into", "cli-merge-target", "--yes")

    assert result.returncode == 0, result.stderr
    records = parse_jsonl_output(result.stdout)
    assert len(records) == 1
    assert records[0]["name"] == "cli-merge-target"
    assert records[0]["retired_count"] == 2
    assert records[0]["snapshot_count"] == 0
    assert "retired 2 tag(s)" in result.stderr

    listed = run_tag(initialized_archive, "list")
    assert listed.returncode == 0
    names = {record["name"] for record in parse_jsonl_output(listed.stdout)}
    assert "cli-merge-target" in names
    assert "cli-merge-first" not in names
    assert "cli-merge-second" not in names


def test_tag_merge_requires_yes_and_preserves_tags(initialized_archive):
    for name in ["cli-confirm-first", "cli-confirm-second"]:
        assert run_tag(initialized_archive, "create", name).returncode == 0

    result = run_tag(initialized_archive, "merge", "cli-confirm-first", "cli-confirm-second", "--into", "cli-confirm-new")

    assert result.returncode == 1
    assert "Use --yes to confirm" in result.stderr
    names = {record["name"] for record in parse_jsonl_output(run_tag(initialized_archive, "list").stdout)}
    assert {"cli-confirm-first", "cli-confirm-second"} <= names
    assert "cli-confirm-new" not in names


def test_tag_merge_single_tag_into_existing_target(initialized_archive):
    for name in ["cli-single-source", "cli-single-target"]:
        assert run_tag(initialized_archive, "create", name).returncode == 0

    result = run_tag(initialized_archive, "merge", "cli-single-source", "--into", "cli-single-target", "--yes")

    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)[0]
    assert record["name"] == "cli-single-target"
    assert record["retired_count"] == 1
    names = {entry["name"] for entry in parse_jsonl_output(run_tag(initialized_archive, "list").stdout)}
    assert "cli-single-target" in names
    assert "cli-single-source" not in names


def test_tag_merge_reports_unknown_tag(initialized_archive):
    result = run_tag(initialized_archive, "merge", "missing-tag-name", "--into", "whatever", "--yes")

    assert result.returncode == 1
    assert "Tag not found: missing-tag-name" in result.stderr


def test_tag_update_conflict_reports_error_without_traceback(initialized_archive):
    assert run_tag(initialized_archive, "create", "cli-update-old").returncode == 0
    assert run_tag(initialized_archive, "create", "cli-update-existing").returncode == 0
    listed = run_tag(initialized_archive, "list", "--name=cli-update-old")
    assert listed.returncode == 0

    result = run_tag(initialized_archive, "update", "--name", "cli-update-existing", stdin=listed.stdout)

    assert result.returncode == 1
    assert 'Tag "cli-update-existing" already exists' in result.stderr
    assert "Traceback" not in result.stderr
    names = {entry["name"] for entry in parse_jsonl_output(run_tag(initialized_archive, "list").stdout)}
    assert "cli-update-old" in names


def test_tag_merge_by_id_creates_new_target(initialized_archive):
    for name in ["cli-id-first", "cli-id-second"]:
        assert run_tag(initialized_archive, "create", name).returncode == 0
    ids = []
    for name in ["cli-id-first", "cli-id-second"]:
        listed = run_tag(initialized_archive, "list", f"--name={name}")
        assert listed.returncode == 0
        ids.append(str(parse_jsonl_output(listed.stdout)[0]["id"]))

    result = run_tag(initialized_archive, "merge", *ids, "--into", "cli-id-merged", "--yes")

    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)[0]
    assert record["name"] == "cli-id-merged"
    assert record["retired_count"] == 2
    names = {entry["name"] for entry in parse_jsonl_output(run_tag(initialized_archive, "list").stdout)}
    assert "cli-id-merged" in names
    assert "cli-id-first" not in names
    assert "cli-id-second" not in names
