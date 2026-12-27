#!/usr/bin/env bash
# Publish the committed tree. Sphinx regenerates API files in the working directory.
set -euo pipefail
tree=$(git rev-parse HEAD:docs)
for repo in docs ArchiveBox.wiki; do
    git fetch -q --no-tags "https://github.com/ArchiveBox/$repo.git" "refs/heads/master:refs/remotes/$repo/master"
done

# A cancelled job can leave one push complete. Reuse that commit for both
# destinations, and never force either branch over independent edits.
tip=$(git rev-parse refs/remotes/docs/master)
wiki=$(git rev-parse refs/remotes/ArchiveBox.wiki/master)
if git merge-base --is-ancestor "$tip" "$wiki"; then
    tip=$wiki
elif ! git merge-base --is-ancestor "$wiki" "$tip"; then
    echo '::error::Docs and wiki histories diverged. Merge both master branches before publishing.'
    exit 1
fi

published=$(git rev-parse "$tip^{tree}")
if [[ $tree != "$published" ]]; then
    # Several dev pushes may have landed since the previous successful build.
    # Only advance a mirror whose content came from dev.
    if [[ $(git rev-parse --is-shallow-repository) == true ]]; then
        git fetch -q --no-tags --unshallow --filter=blob:none origin dev
    fi
    # Older commits stored docs as a submodule. Walk trees without trying to
    # fetch the linked commits from the ArchiveBox repository.
    history=$(git rev-list --first-parent --objects --filter=blob:none HEAD -- docs)
    if ! grep -Fxq "$published docs" <<< "$history"; then
        echo '::error::Merge independent wiki or docs edits into dev/docs before publishing.'
        exit 1
    fi
    tip=$(git -c user.name='github-actions[bot]' -c user.email='41898282+github-actions[bot]@users.noreply.github.com' \
        commit-tree "$tree" -p "$tip" -m "Sync documentation from ArchiveBox dev $(git rev-parse --short HEAD)")
fi

for repo in docs ArchiveBox.wiki; do
    url="https://github.com/ArchiveBox/$repo.git"
    git -c 'credential.helper=!gh auth git-credential' push "$url" "$tip:refs/heads/master"
done
for repo in docs ArchiveBox.wiki; do
    test "$(git ls-remote "https://github.com/ArchiveBox/$repo.git" refs/heads/master | cut -f1)" = "$tip"
done
echo "Both mirrors point to $tip with docs tree $tree"
