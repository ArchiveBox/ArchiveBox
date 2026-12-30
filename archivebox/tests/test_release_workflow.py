from pathlib import Path
import json
import shlex
import os
import re
import shutil
import subprocess

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
PIP_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "pip.yml"
DOCKER_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "docker.yml"


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.parametrize(
    "dev_change",
    [None, "no_bump", "source", "project_dependency", "locked_dependency", "package_dependency", "other_tool_version"],
)
def test_stable_release_reconciles_concurrent_version_only_dev_bump(tmp_path, dev_change):
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text())
    steps = workflow["jobs"]["docker-release"]["steps"]
    sync_step = next(step for step in steps if step.get("name") == "Reconcile dev to the tested stable release")
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(origin), str(work)], check=True, capture_output=True)
    _git(work, "config", "user.name", "ArchiveBox Tests")
    _git(work, "config", "user.email", "tests@archivebox.io")
    _git(work, "switch", "-c", "dev")
    (work / "etc").mkdir()
    project_template = (REPO_ROOT / "pyproject.toml").read_text() + '\n[tool.other]\nversion = "1.0"\n'
    lock_template = (REPO_ROOT / "uv.lock").read_text()
    package_template = (REPO_ROOT / "etc/package.json").read_text()

    def write_version(version):
        project, count = re.subn(r'^version = "[^"]+"$', f'version = "{version}"', project_template, count=1, flags=re.M)
        assert count == 1
        project, count = re.subn(r'^current_version = "[^"]+"$', f'current_version = "v{version}"', project, count=1, flags=re.M)
        assert count == 1
        lock, count = re.subn(
            r'(\[\[package\]\]\nname = "archivebox"\nversion = ")[^"]+',
            lambda match: f"{match.group(1)}{version}",
            lock_template,
            count=1,
        )
        assert count == 1
        package, count = re.subn(
            r'^(  "version": ")[^"]+',
            lambda match: f"{match.group(1)}{version}",
            package_template,
            count=1,
            flags=re.M,
        )
        assert count == 1
        (work / "pyproject.toml").write_text(project)
        (work / "uv.lock").write_text(lock)
        (work / "etc/package.json").write_text(package)

    write_version("0.9.56rc41")
    (work / "source.py").write_text("tested = True\n")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "tested source")
    base = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "dev")
    _git(work, "switch", "-c", "main")
    write_version("0.9.64")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "Bump release version to 0.9.64")
    stable = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "main")
    _git(work, "switch", "dev")
    if dev_change != "no_bump":
        write_version("0.9.56rc42")
    if dev_change == "source":
        (work / "source.py").write_text("tested = False\n")
    elif dev_change == "project_dependency":
        project = work / "pyproject.toml"
        project.write_text(re.sub(r'"abx-dl==[^"]+"', '"abx-dl==999.0"', project.read_text(), count=1))
    elif dev_change == "locked_dependency":
        lock = work / "uv.lock"
        lock.write_text(re.sub(r'(name = "abx-dl"\nversion = ")[^"]+', r"\g<1>999.0", lock.read_text(), count=1))
    elif dev_change == "package_dependency":
        package = work / "etc/package.json"
        dependencies = json.loads(package.read_text())["dependencies"]
        name, value = next(iter(dependencies.items()))
        package.write_text(package.read_text().replace(f'"{name}": "{value}"', f'"{name}": "999.0"'))
    elif dev_change == "other_tool_version":
        project = work / "pyproject.toml"
        project.write_text(project.read_text().replace('[tool.other]\nversion = "1.0"', '[tool.other]\nversion = "2.0"'))
    if dev_change != "no_bump":
        _git(work, "add", ".")
        _git(work, "commit", "-m", "Bump release version to 0.9.56rc42")
    candidate = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "dev")
    _git(work, "checkout", "--detach", stable)

    env = {**os.environ, "RELEASE_SHA": stable}
    result = subprocess.run(["bash", "-c", sync_step["run"]], cwd=work, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    merged = _git(work, "ls-remote", "origin", "refs/heads/dev").split()[0]

    prepare_path = yaml.safe_load(CI_WORKFLOW.read_text())["jobs"]["prepare"]["uses"]
    prepare = yaml.safe_load((REPO_ROOT / prepare_path).read_text())
    channel_step = next(step for step in prepare["jobs"]["prepare"]["steps"] if step.get("id") == "channel")

    def stable_channel(sha, branch="dev"):
        output = tmp_path / "channel-output"
        output.write_text("")
        channel_env = {**env, "GITHUB_SHA": sha, "GITHUB_REF_NAME": branch, "GITHUB_OUTPUT": str(output)}
        result = subprocess.run(["bash", "-c", channel_step["run"]], cwd=work, env=channel_env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return output.read_text().strip()

    if dev_change == "no_bump":
        assert merged == stable
        assert stable_channel(merged) == "stable=true"
        return
    if dev_change:
        assert merged == candidate
        assert "contains changes beyond" in result.stdout
        return
    assert merged not in {candidate, stable}
    assert _git(work, "rev-list", "--parents", "-n", "1", merged).split() == [merged, stable, candidate]
    assert _git(work, "rev-parse", f"{merged}^{{tree}}") == _git(work, "rev-parse", f"{stable}^{{tree}}")
    assert _git(work, "merge-base", stable, candidate) == base
    # Reconciliation creates a new merge commit with the tested main tree. Its
    # version preparation must not immediately bump dev and undo synchronization.
    assert stable_channel(merged) == "stable=true"
    assert stable_channel(merged, branch="main") == "stable=false"

    tag_script = next(step["run"] for step in steps if step.get("id") == "docker_meta")
    start = tag_script.index("SYNC_DEV=false")
    end = tag_script.index("\n{", start)
    sync_script = tag_script[start:end] + '\nprintf "%s\\n" "$SYNC_DEV"\n'
    sync_env = {**env, "GIT_BINARY": "git", "RELEASE_BRANCH": "main"}

    def sync_dev():
        result = subprocess.run(["bash", "-e", "-c", sync_script], cwd=work, env=sync_env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip().splitlines()[-1]

    assert sync_dev() == "true"
    _git(work, "switch", "-c", "after-merge", merged)
    (work / "source.py").write_text("tested = False\n")
    _git(work, "add", "source.py")
    _git(work, "commit", "-m", "New dev source change")
    _git(work, "push", "origin", "HEAD:refs/heads/dev")
    assert sync_dev() == "false"
    assert stable_channel(_git(work, "rev-parse", "HEAD")) == "stable=false"


def test_release_uses_registered_publisher_and_authorized_tag_credentials():
    assert RELEASE_WORKFLOW.exists()
    assert not (REPO_ROOT / ".github" / "workflows" / "release-runner.yml").exists()

    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text())
    jobs = workflow["jobs"]
    python_release = jobs["python-release"]
    docker_release = jobs["docker-release"]

    assert python_release["environment"] == "pypi"
    checkout = python_release["steps"][0]
    assert checkout["with"]["token"] == "${{ secrets.RELEASE_GH_TOKEN || github.token }}"

    assert docker_release["needs"] == ["candidate", "python-release"]
    assert docker_release["env"]["DOCKER_DIGEST_RUN_ID"] == "${{ needs.candidate.outputs.digest_run_id }}"
    assert "release_ready" not in docker_release["if"]
    assert jobs["cascade"]["if"] == "needs.python-release.outputs.release_ready == 'true'"

    assert all(step.get("name") != "Verify published PyPI package installs and runs" for step in python_release["steps"])
    ci = yaml.safe_load(CI_WORKFLOW.read_text())
    prepare_path = ci["jobs"]["prepare"]["uses"]
    prepare = yaml.safe_load((REPO_ROOT / prepare_path).read_text())
    assert prepare["jobs"]["prepare"]["steps"][-1]["uses"] == "ArchiveBox/monorepo/.github/actions/prepare-release-version@main"
    for name, job in ci["jobs"].items():
        if name not in {"prepare", "required", "dev-image", "docker-validation"}:
            assert job["needs"] == "prepare"
            if name == "docker-digests":
                assert job["if"] == "needs.prepare.outputs.run_jobs == 'true' || needs.prepare.outputs.dev_image_only == 'true'"
            else:
                assert job["if"] == "needs.prepare.outputs.run_jobs == 'true'"
    early = ci["jobs"]["dev-image"]
    assert early["needs"] == "docker-digests"
    assert early["runs-on"] == "ubuntu-26.04-arm"
    assert early["if"] == "github.event_name == 'push' && github.ref_name == 'dev'"
    publish = next(step["run"] for step in early["steps"] if step.get("id") == "publish")
    assert '[[ "$(< /tmp/digests/source-ref)" == "$GITHUB_SHA" ]]' in publish
    assert '[[ "${#digests[@]}" -eq 2 ]]' in publish
    assert publish.index('git merge-base --is-ancestor "$GITHUB_SHA" origin/dev') < publish.index('--tag "$image:dev-unstable"')
    assert publish.index('git merge-base --is-ancestor "$published" "$GITHUB_SHA"') < publish.index('--tag "$image:dev-unstable"')
    assert '--tag "$image:dev"' not in publish
    assert "dev-image" in ci["jobs"]["required"]["needs"]
    gate = next(step["run"] for step in jobs["candidate"]["steps"] if step.get("id") == "verified")
    assert 'ARTIFACT_RUN_ID="$CI_RUN_ID"' in gate
    assert 'DIGEST_RUN_ID="$CI_RUN_ID"' in gate
    assert 'ARTIFACT_RUN_ID="$CANDIDATE_RUN_ID"' not in gate
    assert 'DIGEST_RUN_ID="$CANDIDATE_RUN_ID"' not in gate
    docker_workflow = yaml.safe_load(DOCKER_WORKFLOW.read_text())
    version_check = next(
        step for step in docker_workflow["jobs"]["build"]["steps"] if step.get("name") == "Validate exact built image version and commit"
    )
    assert version_check["if"] == "inputs.full_tests"
    assert "archivebox version" in version_check["run"]
    assert "Missing exact commit marker" in version_check["run"]
    pip_workflow = yaml.safe_load(PIP_WORKFLOW.read_text())
    install_script = next(
        step["run"] for step in pip_workflow["jobs"]["build"]["steps"] if step.get("name") == "Release wheel import and CLI smoke"
    )
    assert "uv pip install --no-cache" in install_script
    assert "import archivebox" in install_script
    assert "archivebox version" in install_script

    docker_meta = next(step for step in docker_release["steps"] if step.get("id") == "docker_meta")
    tag_script = docker_meta["run"]
    owner_script = next(step["run"] for step in jobs["candidate"]["steps"] if step.get("id") == "owner")
    assert '[[ "$VERSION" =~ ^[0-9]+\\.[0-9]+\\.[0-9]+$ ]]' in owner_script
    assert 'git merge-base --is-ancestor "$RELEASE_SHA" origin/main' in owner_script
    assert '[[ "$VERSION" =~ ^[0-9]+\\.[0-9]+\\.[0-9]+$ ]]' in tag_script
    assert '[[ "$TAG_TARGET" == "$RELEASE_SHA" ]]' in tag_script
    assert '$GIT_BINARY merge-base --is-ancestor "$RELEASE_SHA" origin/main' in tag_script
    assert '[[ "$MAIN_VERSION" == "$VERSION" ]]' in tag_script
    assert '$GIT_BINARY merge-base --is-ancestor "$MAIN_TARGET" "$DEV_TARGET"' in tag_script
    assert '$GIT_BINARY diff --quiet "$MAIN_TARGET" "$DEV_TARGET"' in tag_script
    assert 'echo "${DOCKERHUB_IMAGE}:dev"' in tag_script
    assert 'echo "${DOCKERHUB_IMAGE}:sha-${SHORT_SHA}"' in tag_script
    assert 'echo "${DOCKERHUB_IMAGE}:${VERSION}"' in tag_script

    docker_verify = next(step for step in docker_release["steps"] if step.get("name") == "Promote the exact tested universal image")
    verify_script = docker_verify["run"]
    assert docker_verify["env"] == {
        "DOCKERHUB_TAGS": "${{ steps.docker_meta.outputs.dockerhub_tags }}",
        "GHCR_TAGS": "${{ steps.docker_meta.outputs.ghcr_tags }}",
    }
    assert '"${DOCKERHUB_IMAGE}@sha256:${digest}"' in verify_script
    assert 'imagetools create --dry-run "${REFS[@]}"' in verify_script
    assert 'imagetools inspect --raw "${REFS[0]}"' in verify_script
    assert 'imagetools inspect --raw "$tag"' in verify_script
    assert 'sort == ["amd64", "arm64"]' in verify_script
    assert '[[ "$ACTUAL" == "$EXPECTED" ]]' in verify_script
    assert "for registry in DOCKERHUB GHCR" in verify_script
    assert 'REFS=("${!image_var}:sha-${RELEASE_SHA::12}")' in verify_script
    assert 'imagetools create "${TAG_ARGS[@]}" "${REFS[@]}"' in verify_script
    assert "dev-unstable" not in verify_script
    assert "buildx build" not in verify_script

    release_script = (REPO_ROOT / "bin" / "release.sh").read_text()
    assert "Never create GitHub Releases for automated rc builds" in release_script
    assert "--prerelease" not in release_script
    assert "repos/${SLUG}/releases?per_page=100" not in release_script
    assert 'if [[ "$IS_RC" != true ]] && $GH_BINARY release view' in release_script
    assert "subscribed user" in release_script

    logical_lines = []
    current_line = ""
    for line in release_script.splitlines():
        current_line = f"{current_line} {line.strip()}".strip()
        if current_line.endswith("\\"):
            current_line = current_line[:-1]
            continue
        logical_lines.append(current_line)
        current_line = ""
    assert not current_line

    release_commands = [shlex.split(line) for line in logical_lines if line.startswith(("$GIT_BINARY ", "$UV_BINARY ", "$GH_BINARY "))]
    create_tag = next(
        index
        for index, command in enumerate(release_commands)
        if command[:3] == ["$GIT_BINARY", "push", "origin"] and command[3] == "refs/tags/${TAG}"
    )
    publish_pypi = next(index for index, command in enumerate(release_commands) if command[:2] == ["$UV_BINARY", "publish"])
    create_release = next(index for index, command in enumerate(release_commands) if command[:3] == ["$GH_BINARY", "release", "create"])

    publish_command = release_commands[publish_pypi]
    assert "--no-cache" in publish_command
    assert publish_command[publish_command.index("--trusted-publishing") + 1] == "always"
    assert "--verify-tag" in release_commands[create_release]
    assert create_tag < publish_pypi < create_release

    publish_line = logical_lines.index(next(line for line in logical_lines if line.startswith("$UV_BINARY publish ")))
    rc_skip_line = logical_lines.index(
        next(line for line in logical_lines if "skipped GitHub Release for rc version" in line and "CI_RUN_ID" in line),
    )
    create_release_line = logical_lines.index(next(line for line in logical_lines if line.startswith("$GH_BINARY release create ")))
    upload_release_line = logical_lines.index(next(line for line in logical_lines if line.startswith("$GH_BINARY release upload ")))
    assert publish_line < rc_skip_line < create_release_line < upload_release_line


def test_dev_builds_coalesce_pushes_without_cancelling_the_running_build():
    ci = yaml.safe_load(CI_WORKFLOW.read_text())
    jobs = ci["jobs"]
    # Cancelling the caller also kills an in-flight reusable Docker workflow.
    assert "github.ref == 'refs/heads/dev'" in ci["concurrency"]["group"]
    assert "github.run_id" in ci["concurrency"]["group"]
    assert "github.event.pull_request.number" in ci["concurrency"]["group"]
    prepare = yaml.load((REPO_ROOT / jobs["prepare"]["uses"]).read_text(), Loader=yaml.BaseLoader)
    assert jobs["prepare"]["concurrency"]["cancel-in-progress"] is False
    assert prepare["on"]["workflow_call"]["outputs"]["dev_image_only"]["value"] == "${{ jobs.prepare.outputs.dev_image_only }}"
    assert prepare["jobs"]["prepare"]["outputs"]["dev_image_only"] == (
        "${{ github.event_name == 'push' && github.ref == 'refs/heads/dev' && github.run_attempt == 1 && steps.version.outputs.action == 'stale' }}"
    )
    assert "stale" not in prepare["jobs"]["prepare"]["outputs"]["run_jobs"]
    build = jobs["docker-digests"]["concurrency"]
    assert build["cancel-in-progress"] is False
    assert "github.event_name == 'push' && github.ref == 'refs/heads/dev'" in build["group"]
    assert "github.run_id" in build["group"]
    publisher = jobs["dev-image"]["concurrency"]
    assert publisher["cancel-in-progress"] is False
    assert publisher["group"] != build["group"]
    assert jobs["dev-image"]["steps"][0]["with"]["fetch-depth"] == 0
    for name in ("lint", "install-cli-platform", "tests", "python-artifacts"):
        assert jobs[name]["concurrency"]["cancel-in-progress"] is True


def test_dev_image_promotion_advances_between_pushes_but_never_moves_backwards(tmp_path):
    ci = yaml.safe_load(CI_WORKFLOW.read_text())
    publish = next(step["run"] for step in ci["jobs"]["dev-image"]["steps"] if step.get("id") == "publish")
    # Exercise the publisher's real ancestry checks with three successive
    # commits and one discarded branch. Never write to a registry in tests.
    _git(tmp_path, "init", "-b", "dev")
    _git(tmp_path, "config", "user.name", "ArchiveBox Tests")
    _git(tmp_path, "config", "user.email", "tests@archivebox.io")

    def commit(message):
        _git(tmp_path, "commit", "--allow-empty", "-m", message)
        return _git(tmp_path, "rev-parse", "HEAD")

    first = commit("Running in production")
    middle = commit("Build in progress")
    latest = commit("Next push")
    _git(tmp_path, "update-ref", "refs/remotes/origin/dev", latest)
    _git(tmp_path, "switch", "-c", "discarded", first)
    discarded = commit("Removed from dev")

    def promotes(published, candidate):
        start = publish.index("can_promote()")
        end = publish.index("\n}", start) + 2
        result = subprocess.run(
            ["bash", "-eu", "-c", publish[start:end] + '\ncan_promote "$1"', "bash", published],
            cwd=tmp_path,
            env={**os.environ, "GITHUB_SHA": candidate},
            capture_output=True,
            text=True,
        )
        assert result.returncode in (0, 1), result.stderr
        return result.returncode == 0

    assert promotes(first, middle)
    assert promotes(middle, latest)
    assert promotes(latest, latest)
    assert not promotes(latest, middle)
    assert not promotes(first, discarded)
    assert not promotes(discarded, latest)


def test_stacked_feature_prs_run_full_ci_without_publishing():
    ci = yaml.load(CI_WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    assert ci["on"]["pull_request"]["branches"] == ["dev", "main", "codex/feature-*"]
    assert ci["on"]["pull_request"]["types"] == ["opened", "synchronize", "reopened", "closed"]
    assert ci["jobs"]["prepare"]["if"] == "github.event.action != 'closed'"
    assert ci["concurrency"]["cancel-in-progress"] == "${{ github.event_name != 'workflow_dispatch' }}"
    assert ci["on"]["push"]["branches"] == ["dev", "main"]
    assert ci["jobs"]["dev-image"]["if"] == "github.event_name == 'push' && github.ref_name == 'dev'"


def test_pr_image_exports_use_release_compression_and_size_budget():
    docker = yaml.safe_load(DOCKER_WORKFLOW.read_text())
    steps = docker["jobs"]["build"]["steps"]
    pr_build = next(step for step in steps if step.get("id") == "docker_build_pr")
    release_build = next(step for step in steps if step.get("id") == "docker_build")
    assert "compression=zstd,compression-level=10,force-compression=true" in release_build["with"]["outputs"]
    outputs = pr_build["with"]["outputs"].strip().splitlines()
    assert len(outputs) == 2
    assert outputs[0].startswith("type=docker,")
    assert outputs[1].startswith("type=oci,")
    assert all(output.endswith(",compression=zstd,compression-level=10,force-compression=true") for output in outputs)
    validation = next(step for step in steps if step.get("name") == "Validate compressed image size")
    assert "$((1100 * 1024 * 1024))" in validation["run"]
    assert "if total > limit:" in validation["run"]


@pytest.mark.parametrize(("workflow", "job"), [(DOCKER_WORKFLOW, "build"), (CI_WORKFLOW, "docker-validation")], ids=["build", "validation"])
def test_docker_dependencies_use_proxy_only_on_trusted_pushes(workflow, job):
    steps = yaml.safe_load(workflow.read_text())["jobs"][job]["steps"]
    setup = next(index for index, step in enumerate(steps) if step.get("uses") == "./.github/actions/setup-docker")
    (proxy,) = [step for step in steps[:setup] if "/setup-archivebox-proxy@" in step.get("uses", "")]
    # A manual Docker build may select any source SHA, including one with
    # modified local actions. Only the repository's own release branches qualify.
    assert proxy["if"] == (
        "github.repository == 'ArchiveBox/ArchiveBox' && github.event_name == 'push' && "
        "(github.ref == 'refs/heads/dev' || github.ref == 'refs/heads/main')"
    )
    assert proxy["with"]["proxy"] == "${{ vars.ARCHIVEBOX_PROXY_TAILNET_URL }}"
    assert {"docker.io", ".docker.io", "docker.com", ".docker.com", "ghcr.io"} <= set(proxy["env"]["NO_PROXY"].split(","))


def test_dev_promotion_does_not_wait_for_its_own_deployment():
    ci = yaml.safe_load(CI_WORKFLOW.read_text())
    assert set(ci["jobs"]["required"]["needs"]) == {
        "prepare",
        "lint",
        "install-cli-platform",
        "tests",
        "codeql",
        "python-artifacts",
        "docker-digests",
        "docker-validation",
        "dev-image",
    }
    docker = yaml.load(DOCKER_WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    assert docker["on"]["workflow_call"]["inputs"]["full_tests"]["default"] == "true"
    assert ci["jobs"]["docker-digests"]["with"].get("full_tests", True) is True
    builds = ci["jobs"]["docker-digests"]
    checks = ci["jobs"]["docker-validation"]
    early = ci["jobs"]["dev-image"]
    assert checks["needs"] == early["needs"] == "docker-digests"
    assert checks["if"] == early["if"]
    assert builds["with"]["defer_validation"] == "${{ " + checks["if"] + " }}"
    matrix = docker["jobs"]["build"]["strategy"]["matrix"]["include"]
    assert {entry["platform"] for entry in matrix} == {"linux/amd64", "linux/arm64"}
    assert checks["strategy"]["matrix"]["include"] == [
        {key: entry[key] for key in ("platform", "runner", "artifact_name")} for entry in matrix
    ]
    steps = docker["jobs"]["build"]["steps"]
    names = [step.get("name") for step in steps]
    assert names.index("Validate exact built image version and commit") < names.index("Upload digest")
    inline = next(step for step in steps if step.get("uses") == "./.github/actions/validate-docker")
    assert inline["if"] == "${{ !inputs.defer_validation }}"
    assert "steps.docker_build.outputs.digest" in inline["with"]["image"]
    assert "matrix.local_tag" in inline["with"]["image"]
    download = next(step for step in checks["steps"] if step.get("uses", "").startswith("actions/download-artifact@"))
    assert download["with"]["name"] == "${{ matrix.artifact_name }}"
    digest = next(step["run"] for step in checks["steps"] if step.get("id") == "digest")
    assert '[[ "$(< /tmp/digests/source-ref)" == "$GITHUB_SHA" ]]' in digest
    assert '[[ "${#digests[@]}" -eq 1 ]]' in digest
    check = next(step for step in checks["steps"] if step.get("uses") == inline["uses"])
    assert check["with"]["image"] == "archivebox/archivebox@${{ steps.digest.outputs.digest }}"
    action = yaml.safe_load((REPO_ROOT / check["uses"] / "action.yml").read_text())
    validation = next(
        step for step in action["runs"]["steps"] if step.get("name") == "Validate Docker mounts, ports, CLI and compose concurrently"
    )
    assert validation["env"]["ARCHIVEBOX_IMAGE"] == "${{ inputs.image }}"
    assert "checks=(mounts ports cli compose)" in validation["run"]
    assert 'exit "$status"' in validation["run"]


@pytest.mark.parametrize(
    "failed_lane",
    [
        None,
        "LINT_RESULT",
        "INSTALL_CLI_PLATFORM_RESULT",
        "TESTS_RESULT",
        "CODEQL_RESULT",
        "PYTHON_ARTIFACTS_RESULT",
        "DOCKER_DIGESTS_RESULT",
        "DOCKER_VALIDATION_RESULT",
        "DEV_IMAGE_RESULT",
    ],
)
def test_required_ci_gate_rejects_each_failed_lane(failed_lane):
    ci = yaml.safe_load(CI_WORKFLOW.read_text())
    # An explicit status function overrides the implicit success() filter, so
    # failed predecessors still reach this strict shell gate. Cancellation alone
    # must suppress it, allowing the next run to acquire the concurrency group.
    assert ci["jobs"]["required"]["if"] == "${{ !cancelled() && needs.prepare.outputs.run_jobs == 'true' }}"
    gate = ci["jobs"]["required"]["steps"][0]
    env = {**os.environ, **dict.fromkeys(gate["env"], "success"), "DEV_PUSH": "true"}
    if failed_lane:
        env[failed_lane] = "failure"
    result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", gate["run"]], env=env, capture_output=True, text=True)
    assert (result.returncode == 0) is (failed_lane is None), result.stdout + result.stderr


@pytest.mark.parametrize("dev_push", ["true", "false"])
def test_deferred_docker_validation_is_required_on_dev_pushes(dev_push):
    gate = yaml.safe_load(CI_WORKFLOW.read_text())["jobs"]["required"]["steps"][0]
    env = {
        **os.environ,
        **dict.fromkeys(gate["env"], "success"),
        "DEV_PUSH": dev_push,
        "DOCKER_VALIDATION_RESULT": "skipped",
        "DEV_IMAGE_RESULT": "skipped",
    }
    result = subprocess.run(["bash", "-eo", "pipefail", "-c", gate["run"]], env=env, capture_output=True, text=True)
    assert (result.returncode == 0) is (dev_push == "false"), result.stdout + result.stderr


@pytest.mark.parametrize("requested", ["", "archivebox/tests/test_urls.py", "archivebox/tests/test_release_workflow.py"])
def test_ci_batches_preserve_inventory_runner_ownership_and_single_file_runs(tmp_path, requested):
    hosted_paths = {
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "archivebox/tests").glob("test_*.py")
        if "# ci-runner: hosted" in path.read_text().splitlines()[:5]
    }
    result = subprocess.run(
        ["uv", "run", "--no-cache", "--no-project", "python", str(REPO_ROOT / ".github/scripts/discover_test_matrix.py")],
        cwd=tmp_path,
        env={**os.environ, "TEST_FILE": requested, "LOCAL_CI_ONLINE_RUNNERS": "4"},
        capture_output=True,
        text=True,
        check=True,
    )
    matrix = json.loads(result.stdout.splitlines()[1])
    paths = [path for item in matrix for path in item["paths"]]
    expected = sorted(path.relative_to(REPO_ROOT).as_posix() for path in (REPO_ROOT / "archivebox/tests").glob("test_*.py"))
    assert sorted(paths) == expected
    assert len(paths) == len(set(paths))
    assert len(matrix) < len(paths)
    assert all(1 <= len(item["paths"]) <= 8 for item in matrix)
    assert any(item["local"] for item in matrix)
    assert not any(path in hosted_paths for item in matrix if item["local"] for path in item["paths"])
    ldap = next(item for item in matrix if item["extra"] == "ldap")
    assert ldap["paths"] == ["archivebox/tests/test_auth_ldap.py"]
    if requested:
        assert len([item for item in matrix if item["paths"] == [requested]]) == 1


def test_ci_routes_eligible_work_locally_without_changing_test_coverage(tmp_path):
    script = REPO_ROOT / ".github/scripts/discover_test_matrix.py"

    def discover(online, limit=""):
        result = subprocess.run(
            ["uv", "run", "--no-cache", "--no-project", "python", str(script)],
            cwd=tmp_path,
            env={**os.environ, "TEST_FILE": "", "LOCAL_CI_ONLINE_RUNNERS": str(online), "UGNAS_CI_MAX_JOBS": limit},
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(result.stdout.splitlines()[1])

    offline = discover(0)
    assert not any(job["local"] for job in offline)

    def job_shape(matrix):
        return [{key: value for key, value in job.items() if key != "local"} for job in matrix]

    hosted = {
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "archivebox/tests").glob("test_*.py")
        if "# ci-runner: hosted" in path.read_text().splitlines()[:5]
    }
    for online in (1, 6, 16):
        matrix = discover(online)
        assert job_shape(matrix) == job_shape(offline)
        for job in matrix:
            assert job["local"] == (not job["environment"] and hosted.isdisjoint(job["paths"]))
            # These tests start every capture plugin, even for small HTML files.
            # A second pytest worker would pay for a second browser and CLI run.
            for path in job["paths"]:
                if path.endswith("/test_server_security_browser.py") or any(
                    line.lstrip().startswith("from ")
                    and ("captured_page" in line.replace(",", " ").split() or "test_snapshot_output_stacks import save_output" in line)
                    for line in (REPO_ROOT / path).read_text().splitlines()
                ):
                    assert job["paths"] == [path]
                    assert not job["local"]
                    assert job["max_workers"] == 1
        capped = discover(online, "16")
        assert job_shape(capped) == job_shape(matrix)
        assert [job["name"] for job in capped if job["local"]] == [job["name"] for job in matrix if job["local"]][-16:]


def test_ci_discovery_handles_added_renamed_and_deleted_files_without_timing_edits(tmp_path):
    script = tmp_path / ".github/scripts/discover_test_matrix.py"
    script.parent.mkdir(parents=True)
    shutil.copy2(REPO_ROOT / ".github/scripts/discover_test_matrix.py", script)
    shutil.copy2(REPO_ROOT / ".github/test-durations.json", tmp_path / ".github/test-durations.json")
    tests = tmp_path / "archivebox/tests"
    tests.mkdir(parents=True)
    for name in ("test_core_config.py", "test_util.py"):
        shutil.copy2(REPO_ROOT / "archivebox/tests" / name, tests / name)

    def discover():
        result = subprocess.run(
            ["uv", "run", "--no-cache", "--no-project", "python", str(script)],
            cwd=tmp_path,
            env={**os.environ, "TEST_FILE": "", "LOCAL_CI_ONLINE_RUNNERS": "4"},
            capture_output=True,
            text=True,
            check=True,
        )
        matrix = json.loads(result.stdout.splitlines()[1])
        paths = [path for item in matrix for path in item["paths"]]
        assert sorted(paths) == sorted(path.relative_to(tmp_path).as_posix() for path in tests.glob("test_*.py"))
        assert len(paths) == len(set(paths))
        return matrix

    assert len(discover()) == 1
    (tests / "test_util.py").rename(tests / "test_renamed.py")
    assert len(discover()) == 2
    shutil.copy2(REPO_ROOT / "archivebox/tests/test_util.py", tests / "test_added.py")
    assert len(discover()) == 3
    (tests / "test_core_config.py").unlink()
    assert len(discover()) == 2

    source = REPO_ROOT / "archivebox/tests/test_util.py"
    (tests / "test_runner.py").write_text("# ci-runner: hosted\n" + source.read_text())
    assert next(item for item in discover() if "archivebox/tests/test_runner.py" in item["paths"])["local"] is False
    (tests / "test_runner.py").rename(tests / "test_runner_renamed.py")
    assert next(item for item in discover() if "archivebox/tests/test_runner_renamed.py" in item["paths"])["local"] is False
    (tests / "test_runner_renamed.py").unlink()
    assert all(item["local"] for item in discover())

    (tests / "test_core_config.py").write_text("# ci-workers: 1\n" + source.read_text())
    limited = next(item for item in discover() if "archivebox/tests/test_core_config.py" in item["paths"])
    assert limited["paths"] == ["archivebox/tests/test_core_config.py"]
    assert limited["max_workers"] == 1
    (tests / "test_core_config.py").rename(tests / "test_limited_renamed.py")
    renamed = next(item for item in discover() if "archivebox/tests/test_limited_renamed.py" in item["paths"])
    assert renamed["max_workers"] == 1


def test_ci_collects_runtime_logs_without_following_snapshot_symlinks(tmp_path):
    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/test-parallel.yml").read_text())
    step = next(
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if step.get("name") == "Collect failed runtime diagnostics"
    )
    home = tmp_path / "home"
    lib = tmp_path / "persistent-lib"
    logs = {
        tmp_path / "pytest/snapshot/hashes/hook.stderr.log": "original hook failure\n",
        home / ".npm/_logs/install.log": "npm download failure\n",
        lib / "cache/npm/_logs/bootstrap.log": "pnpm bootstrap failure\n",
    }
    for path, content in logs.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    (tmp_path / "pytest/loop").symlink_to("loop")
    (tmp_path / "pytest/snapshot/loop").symlink_to("..", target_is_directory=True)
    (tmp_path / "pytest/snapshot/broken.log").symlink_to("missing.log")
    (tmp_path / "pytest/snapshot/alias.log").symlink_to("hashes/hook.stderr.log")
    os.mkfifo(tmp_path / "pytest/snapshot/pipe.log")
    (tmp_path / "pytest/snapshot/not-a-log.txt").write_text("not diagnostic output")

    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(home), "RUNNER_TEMP": str(tmp_path), "ABXPKG_LIB_DIR": str(lib)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    output = tmp_path / "runtime-logs"
    saved = {str(path.relative_to(output)): path.read_text() for path in output.rglob("*.log")}
    assert saved == {
        "pytest/snapshot/hashes/hook.stderr.log": "original hook failure\n",
        "npm/install.log": "npm download failure\n",
        "managed-npm/bootstrap.log": "pnpm bootstrap failure\n",
    }
    assert not any(path.is_symlink() for path in output.rglob("*"))


@pytest.mark.parametrize(
    "runner,limit",
    [("github-hosted", 0), ("github-hosted", 1), ("self-hosted", 0), ("self-hosted", 1), ("self-hosted", 2)],
)
def test_ci_applies_declared_worker_limit_without_changing_runtime_paths(tmp_path, runner, limit):
    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/test-parallel.yml").read_text())
    step = next(
        step for job in workflow["jobs"].values() for step in job.get("steps", []) if step.get("name") == "Set job-local runtime paths"
    )
    env_file = tmp_path / "github-env"
    subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        env={
            **os.environ,
            "CI_RUNNER_ENVIRONMENT": runner,
            "CI_TEST_MAX_WORKERS": str(limit),
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_ENV": str(env_file),
        },
        check=True,
    )
    written = dict(line.split("=", 1) for line in env_file.read_text().splitlines())
    available = int(subprocess.check_output(["nproc"], text=True)) if runner == "github-hosted" else 1
    assert int(written["CI_TEST_WORKERS"]) == (min(available, limit) if limit else available)
    assert written["DATA_DIR"] == str(tmp_path / "archivebox-test-data")
    assert written["PERSONAS_DIR"] == str(tmp_path / "abx-personas")


def test_ci_measured_batches_keep_budget_and_specialized_files_independent():
    result = subprocess.run(
        ["uv", "run", "--no-cache", "--no-project", "python", str(REPO_ROOT / ".github/scripts/discover_test_matrix.py")],
        env={**os.environ, "TEST_FILE": "", "LOCAL_CI_ONLINE_RUNNERS": "4"},
        capture_output=True,
        text=True,
        check=True,
    )
    matrix = json.loads(result.stdout.splitlines()[1])
    durations = json.loads((REPO_ROOT / ".github/test-durations.json").read_text())["seconds"]
    medium_batched = []
    for item in matrix:
        paths = item["paths"]
        if len(paths) > 1:
            assert not item["environment"]
            assert item["max_workers"] == 0
            assert all(path in durations for path in paths)
            assert sum(durations[path] for path in paths) <= 180
            assert len(paths) <= 8
            medium_batched.extend(path for path in paths if 60 <= durations[path] < 180)
        for path in paths:
            headers = (REPO_ROOT / path).read_text().splitlines()[:5]
            if (
                path not in durations
                or durations[path] >= 180
                or any(line.startswith(("# ci-runner: hosted", "# ci-workers:", "# ci-environment:")) for line in headers)
                or Path(path).stem in {"test_auth_ldap", "test_postgres_backend"}
                or "test_allauth_" in path
            ):
                assert paths == [path]
    assert medium_batched, "Measured medium files should share bounded jobs, not each pay runner setup"
