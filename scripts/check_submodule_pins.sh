#!/bin/bash
#
# Fail if a commit pinned by this repository's submodules isn't on any branch
# or tag of the submodule's repository (#760).
#
# web_backend and web_frontend track the openrvdas branches of
# fastapi-template and vite-react-template. Those branches now take each
# template release in by merging it (#868), so pinned commits stay on them;
# this check is the safety net in case one is ever rewritten. They used to be
# rebased and force-moved, which left commits that OpenRVDAS releases pinned
# on no branch or tag. GitHub serves such a commit by SHA for a while, but
# once it's garbage-collected a fresh clone of that release fails at
# `git submodule update`. This happened to the backend commits pinned by
# v2.7.0 and several release candidates.
#
# RELEASING.md tags each pinned commit as openrvdas-<version> in its
# submodule's repository before the release is tagged. With a tag name as the
# second argument, this also checks that each submodule repository has that
# tag, on exactly the pinned commit.
#
# Usage:
#   scripts/check_submodule_pins.sh [commit [tag]]
#
#   commit  the OpenRVDAS commit whose pins to check (default HEAD)
#   tag     a tag each submodule repository must have on the pinned commit,
#           e.g. openrvdas-v2.8.0
#
# Needs network access to clone the submodule repositories (blobless, so it's
# quick); no credentials.

set -u

commit=${1:-HEAD}
required_tag=${2:-}

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

if ! git show "$commit:.gitmodules" > "$tmp/gitmodules" 2>/dev/null; then
    echo "No .gitmodules at $commit; nothing to check."
    exit 0
fi

status=0
while read -r key path; do
    name=${key#submodule.}
    name=${name%.path}
    url=$(git config -f "$tmp/gitmodules" "submodule.$name.url")
    pin=$(git ls-tree "$commit" "$path" | awk '$2 == "commit" {print $3}')
    if [ -z "$pin" ]; then
        echo "FAIL $path: no submodule commit recorded at $commit"
        status=1
        continue
    fi

    # A bare clone fetches every branch and tag, and only the commits they
    # reach: if the pinned commit came with it, some branch or tag has it.
    clone="$tmp/$name.git"
    if ! git clone --quiet --bare --filter=blob:none "$url" "$clone" 2>"$tmp/clone.err"; then
        echo "FAIL $path: couldn't clone $url"
        sed 's/^/     /' "$tmp/clone.err"
        status=1
        continue
    fi
    if ! git -C "$clone" cat-file -e "$pin^{commit}" 2>/dev/null; then
        echo "FAIL $path: ${pin:0:10} is on no branch or tag of $url"
        status=1
        continue
    fi
    refs=$(git -C "$clone" for-each-ref --contains "$pin" --format='%(refname:short)' \
               refs/heads refs/tags | head -5 | tr '\n' ' ')
    echo "ok   $path: ${pin:0:10} is on ${refs% }"

    if [ -n "$required_tag" ]; then
        tagged=$(git -C "$clone" rev-parse -q --verify "refs/tags/$required_tag^{commit}")
        if [ -z "$tagged" ]; then
            echo "FAIL $path: $url has no tag $required_tag"
            status=1
        elif [ "$tagged" != "$pin" ]; then
            echo "FAIL $path: $required_tag is on ${tagged:0:10}, not the pinned ${pin:0:10}"
            status=1
        else
            echo "ok   $path: $required_tag is on the pinned commit"
        fi
    fi
done < <(git config -f "$tmp/gitmodules" --get-regexp '^submodule\..*\.path$')

exit $status
