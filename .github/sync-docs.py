"""Reconcile dev:docs, ArchiveBox.wiki and ArchiveBox/docs without touching the checkout."""

import os
from pathlib import Path
import subprocess
import tempfile

MIRRORS = ("ArchiveBox.wiki", "docs")
PREFIX = "Sync documentation from ArchiveBox dev "
AUTHOR = "github-actions[bot]"
EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


def git(*args, data=None):
    return subprocess.check_output(["git", *args], input=data).decode().rstrip("\n")


def entries(tree):
    return {p: meta for line in git("ls-tree", "-rz", tree).split("\0") if line for meta, p in [line.split("\t", 1)]}


def write_tree(files):
    git("read-tree", "--empty")
    git("update-index", "-z", "--index-info", data="".join(f"{meta}\t{p}\0" for p, meta in files.items()).encode())
    return git("write-tree")


def commit(tree, parents, message):
    return git("commit-tree", tree, *[arg for p in parents for arg in ("-p", p)], "-m", message)


def incoming(tree, tip):
    # Each mirror's most recent sync is its own merge base. This also handles
    # interrupted publication where only one remote received the previous push.
    base = git("log", "-1", "--first-parent", "--format=%H", f"--grep=^{PREFIX}", tip)
    if not base:
        raise ValueError(f"No previous sync in history of {tip}")
    if base == tip or tree == git("rev-parse", f"{tip}^{{tree}}"):
        return tree
    original = entries(base)
    remote = entries(tip)
    for path in original.keys() | remote.keys():
        if original.get(path) == remote.get(path):
            continue
        # Wiki authors can edit pages and images, never executable build
        # inputs such as conf.py, templates, symlinks or dependency lists.
        if (
            path.lower().endswith((".md", ".png", ".jpg", ".jpeg", ".webp", ".gif"))
            and not any(part.startswith(".") for part in Path(path).parts)
            and all(files[path].startswith("100644 blob ") for files in (original, remote) if path in files)
        ):
            continue
        print(f"::warning::Preserved non-page edit in {tip}: {ascii(path)}")
        if path in original:
            remote[path] = original[path]
        else:
            del remote[path]
    ours = commit(tree, [base], "Current docs")
    theirs = commit(write_tree(remote), [base], "Incoming pages")
    result = subprocess.run(["git", "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", ours, theirs], capture_output=True)
    if result.returncode not in (0, 1):
        result.check_returncode()
    merged, *conflicts = result.stdout.decode().rstrip("\0").split("\0")
    if not result.returncode:
        return merged
    # Never ship conflict markers. The original edit stays reachable through
    # the mirror commit's parents. Other pages continue to publish.
    files, current = entries(merged), entries(tree)
    for path in conflicts:
        print(f"::warning::Conflicting page {ascii(path)}: kept current version, incoming edit preserved at {tip}")
        if path in current:
            files[path] = current[path]
        else:
            files.pop(path, None)
    return write_tree(files)


def sync():
    urls = [f"https://github.com/ArchiveBox/{repo}.git" for repo in MIRRORS]
    refs = [("origin", "dev"), *((url, "master") for url in urls)]
    heads = []
    for url, branch in refs:
        git("fetch", "--no-tags", "--no-recurse-submodules", "--quiet", url, f"refs/heads/{branch}")
        heads.append(git("rev-parse", "FETCH_HEAD"))
    dev, *tips = heads
    source = tree = git("rev-parse", f"{dev}:docs")
    parents = list(dict.fromkeys(tips))
    if len(parents) == 1 and git("rev-parse", f"{parents[0]}^{{tree}}") == tree:
        print(f"Both mirrors match dev:docs {tree}")
        return True
    for tip in parents:
        tree = incoming(tree, tip)
    if tree != source:
        git("read-tree", dev)
        # Use plumbing only: the runner can have a sparse checkout without docs/.
        git("update-index", "--force-remove", "-z", "--stdin", data=git("ls-files", "-z", "docs/").encode())
        git("read-tree", "--prefix=docs/", tree)
        dev = commit(git("write-tree"), [dev], "Sync documentation from " + " and ".join(parents))
    mirror = commit(tree, parents, PREFIX + dev[:12])
    # Only fast-forward. A concurrent edit or partial push is reconciled
    # against the latest heads, never overwritten by an earlier workflow.
    for (url, branch), old, new in zip(refs, heads, [dev, mirror, mirror], strict=True):
        if old != new:
            try:
                git("-c", "credential.helper=!gh auth git-credential", "push", url, f"{new}:refs/heads/{branch}")
            except subprocess.CalledProcessError:
                # Recompute only on a real race. Authentication or network
                # errors stay visible and the scheduled sync resumes later.
                if git("ls-remote", url, f"refs/heads/{branch}").split()[0] != old:
                    return False
                raise
    print(f"Published {tree} from dev {dev} to both mirrors at {mirror}")
    return all(git("ls-remote", url, "refs/heads/master").split()[0] == mirror for url in urls)


if __name__ == "__main__":
    os.environ.update(GIT_AUTHOR_NAME=AUTHOR, GIT_COMMITTER_NAME=AUTHOR, GIT_AUTHOR_EMAIL=EMAIL, GIT_COMMITTER_EMAIL=EMAIL)
    with tempfile.TemporaryDirectory() as directory:
        os.environ["GIT_INDEX_FILE"] = f"{directory}/index"
        for attempt in range(3):
            if sync():
                break
        else:
            raise SystemExit("New edits arrived during every push. The next scheduled sync will reconcile them.")
