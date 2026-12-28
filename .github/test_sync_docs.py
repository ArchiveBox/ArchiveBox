"""Exercise the real sync command against isolated Git remotes, including racing edits."""

import os
from pathlib import Path
import subprocess
import sys

SCRIPT = Path(__file__).with_name("sync-docs.py")


def test_sync(tmp_path):
    env = dict(os.environ, GIT_ALLOW_PROTOCOL="file", GIT_AUTHOR_NAME="ArchiveBox", GIT_AUTHOR_EMAIL="test@archivebox.io")
    env.pop("GH_TOKEN", None)
    env.update(GIT_COMMITTER_NAME=env["GIT_AUTHOR_NAME"], GIT_COMMITTER_EMAIL=env["GIT_AUTHOR_EMAIL"])

    def git(*args, data=None):
        return subprocess.check_output(["git", *args], input=data, cwd=tmp_path, env=env, text=True).strip()

    def push(repo, changes):
        branch = "dev" if repo == "ArchiveBox" else "master"
        parent = git("ls-remote", repo, branch).split()
        git("read-tree", parent[0] if parent else "--empty")
        for name, text in changes.items():
            if text is None:
                git("update-index", "--force-remove", name)
            else:
                blob = git("hash-object", "-w", "--stdin", data=text)
                git("update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
        commit = git("commit-tree", git("write-tree"), *(["-p", parent[0]] if parent else []), "-m", "Edit documentation")
        git("push", repo, f"{commit}:refs/heads/{branch}")
        return commit

    def sync():
        subprocess.run([sys.executable, SCRIPT], cwd=tmp_path, env=env, check=True)
        dev, wiki, docs = (git("ls-remote", name, "dev" if name == "ArchiveBox" else "master").split()[0] for name in repos)
        assert wiki == docs
        assert git("rev-parse", f"{dev}:docs") == git("rev-parse", f"{wiki}^{{tree}}")
        return dev, wiki

    git("init", "-q")
    repos = ["ArchiveBox", "ArchiveBox.wiki", "docs"]
    for repo in repos:
        git("init", "-q", "--bare", repo)
        git("config", f"url.{tmp_path}/{repo}.insteadOf", f"https://github.com/ArchiveBox/{repo}.git")
    git("remote", "add", "origin", str(tmp_path / "ArchiveBox"))
    push(
        "ArchiveBox",
        {"docs/Home.md": "ArchiveBox\n", "docs/Usage.md": "Usage\n", "docs/conf.py": "project = 'ArchiveBox'", "README.md": "ArchiveBox"},
    )
    seed = git(
        "commit-tree",
        git("rev-parse", git("ls-remote", "ArchiveBox", "dev").split()[0] + ":docs"),
        "-m",
        "Sync documentation from ArchiveBox dev initial",
    )
    for repo in repos[1:]:
        git("push", repo, f"{seed}:refs/heads/master")
    dev, wiki = sync()
    assert sync() == (dev, wiki)
    push("ArchiveBox.wiki", {"Home.md": "ArchiveBox Documentation\n", "Tailscale.md": "Tailscale", "conf.py": "project = 'wiki'"})
    push("docs", {"Usage.md": "Command Line\n"})
    push("ArchiveBox", {"docs/Docker.md": "Docker"})
    dev, wiki = sync()
    assert git("show", f"{dev}:docs/Home.md") == "ArchiveBox Documentation"
    assert git("show", f"{wiki}:Usage.md") == "Command Line"
    assert git("show", f"{wiki}:Docker.md") == "Docker"
    assert git("show", f"{dev}:docs/conf.py") == "project = 'ArchiveBox'"
    assert git("show", f"{dev}:README.md") == "ArchiveBox"
    assert sync() == (dev, wiki)
    conflict = push("ArchiveBox.wiki", {"Home.md": "Wiki edit", "Tailscale.md": None, "Linux.md": "Linux"})
    push("ArchiveBox", {"docs/Home.md": "Core edit"})
    dev, wiki = sync()
    assert git("show", f"{wiki}:Home.md") == "Core edit"
    assert git("show", f"{dev}:docs/Linux.md") == "Linux"
    assert "Tailscale.md" not in git("ls-tree", "--name-only", wiki)
    git("merge-base", "--is-ancestor", conflict, wiki)
    assert sync() == (dev, wiki)
