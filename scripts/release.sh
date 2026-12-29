#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
#
# Make a LegendsOnLinux release from the main branch:
#
#   scripts/release.sh
#
# It asks for the version number, then asks before each step:
#   1. set the version and commit it          5. push main
#   2. build the .rpm, .deb, AppImage, Flatpak  6. create and push the tag
#   3. install-test them in clean containers  7. upload a draft GitHub release
#   4. write the checksums and release notes  8. publish it
#
# Nothing leaves this computer before step 5, and nobody but the repository's
# maintainers sees the release before step 8. Answering "no" stops the script
# (or skips the step, where the question says so). Run it again with the same
# version to continue; packages already built from the same commit are kept.
#
# Needs: git, gh (signed in), python3, appstreamcli, and what the
# scripts/build-*.sh scripts need. Packages go to dist/<version>/.
set -euo pipefail

src=$(cd "$(dirname "$0")/.." && pwd)
cd "$src"
repo=mdx0111/LegendsOnLinux
branch=main
config=legends_on_linux/config.py
metainfo=data/io.github.mdx0111.LegendsOnLinux.metainfo.xml
version_files=("$config" pyproject.toml "$metainfo")

say() { printf '\n\033[1m:: %s\033[0m\n' "$*"; }
die() { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }
confirm() {  # question; only an explicit yes counts
    local answer
    read -r -p "$1 [y/N] " answer || { echo; return 1; }
    [[ "$answer" =~ ^([yY]|[yY][eE][sS])$ ]]
}
stop() { echo "Stopped. ${1:-Run scripts/release.sh again to continue.}"; exit 0; }

# Undo an uncommitted version change, whatever ends the script.
bumping=false
cleanup() {
    if $bumping; then
        git restore --staged --worktree -- "${version_files[@]}"
        echo "The version change was undone."
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

[[ $# -eq 0 ]] || { sed -n '4,20s/^# \{0,1\}//p' "$0"; exit 2; }

# ---------------------------------------------------------------- checks

say "Checking the repository"
for tool in git gh python3 appstreamcli rpmbuild flatpak sha256sum; do
    command -v "$tool" >/dev/null || die "$tool is missing"
done
gh auth status --hostname github.com >/dev/null 2>&1 || die "gh is not signed in (gh auth login)"
[[ "$(git branch --show-current)" == "$branch" ]] || die "releases are made from $branch; switch to it first"
[[ -z "$(git status --porcelain)" ]] || { git status --short; die "commit or stash these changes first"; }

git fetch --quiet origin "+refs/heads/$branch:refs/remotes/origin/$branch"
behind=$(git rev-list --count "HEAD..origin/$branch")
ahead=$(git rev-list --count "origin/$branch..HEAD")
if ((behind && ahead)); then
    die "$branch and origin/$branch have diverged; reconcile them first"
elif ((behind)); then
    git log --oneline "HEAD..origin/$branch"
    confirm "$branch is $behind commit(s) behind GitHub. Update it?" || stop
    git merge --quiet --ff-only "origin/$branch"
elif ((ahead)); then
    git log --oneline "origin/$branch..HEAD"
    confirm "These $ahead commit(s) are not on GitHub yet. Include them in the release?" || stop
fi

# ---------------------------------------------------------------- version

current=$(grep -m1 '^VERSION = ' "$config" | cut -d'"' -f2)
echo "Current version: $current"
read -r -p "Version to release: " version || { echo; stop; }
version=${version#v}
[[ "$version" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] \
    || die "not a version number like 0.1.8: '$version'"
if [[ "$version" != "$current" ]] \
        && [[ "$(printf '%s\n' "$current" "$version" | sort -V | tail -1)" != "$version" ]]; then
    die "$version is older than the current version, $current"
fi
tag=v$version

# Drafts are only found by listing: they have no public tag page yet.
release_state() {  # prints none, draft or published
    gh release list -R "$repo" -L 1000 --json tagName,isDraft \
        -q "[.[] | select(.tagName == \"$tag\") | if .isDraft then \"draft\" else \"published\" end][0] // \"none\""
}
remote_tag_commit() {  # the commit the tag on GitHub points to, or nothing
    git ls-remote origin "refs/tags/$tag" "refs/tags/$tag^{}" | tail -1 | cut -f1
}
state=$(release_state)
[[ "$state" != published ]] || die "$tag is already published"
remote_commit=$(remote_tag_commit)
local_commit=$(git rev-parse --quiet --verify "refs/tags/$tag^{commit}" || true)
for commit in "$remote_commit" "$local_commit"; do
    if [[ -n "$commit" ]] && [[ "$version" != "$current" || "$commit" != "$(git rev-parse HEAD)" ]]; then
        die "the tag $tag already exists on another commit (${commit:0:7})"
    fi
done

# ---------------------------------------------------------------- 1. commit

if [[ "$version" == "$current" ]]; then
    say "1. The version is already $version"
    git log -1 --format='Releasing commit %h: %s'
    confirm "Continue with this commit?" || stop
else
    say "1. Set the version to $version"
    echo "Commits since $current:"
    if git rev-parse --quiet --verify "refs/tags/v$current" >/dev/null; then
        git log --no-merges --format='  %h %s' "v$current..HEAD"
    else
        echo "  (no local tag v$current; try: git fetch --tags)"
    fi
    echo "Describe the release in one paragraph, for software centers (one line):"
    read -r summary || { echo; stop; }
    [[ -n "${summary//[[:space:]]/}" ]] || die "the description is empty"

    bumping=true
    python3 - "$version" "$(date -u +%F)" "$summary" "${version_files[@]}" <<'PY'
import re
import sys
from pathlib import Path
from xml.sax.saxutils import escape

version, date, summary, config, pyproject, metainfo = sys.argv[1:]
entry = (f'  <releases>\n    <release version="{version}" date="{date}">\n      <description>\n'
         f'        <p>{escape(summary.strip())}</p>\n      </description>\n    </release>\n')
for name, pattern, new in (
    (config, r'^VERSION = "[^"]*"$', f'VERSION = "{version}"'),
    (pyproject, r'^version = "[^"]*"$', f'version = "{version}"'),
    (metainfo, r'^  <releases>\n', entry),
):
    path = Path(name)
    text, count = re.subn(pattern, lambda _: new, path.read_text(encoding="utf-8"), flags=re.M)
    if count != 1:
        sys.exit(f"error: expected one version line in {name}, found {count}")
    path.write_text(text, encoding="utf-8")
PY
    appstreamcli validate --no-net "$metainfo"
    git --no-pager diff -- "${version_files[@]}"
    confirm "Commit this as \"Version $version\"?" || stop "Nothing was committed."
    git commit --quiet -m "Version $version" -- "${version_files[@]}"
    bumping=false
    git log -1 --format='Committed %h: %s'
fi
head=$(git rev-parse HEAD)

# ---------------------------------------------------------------- 2. packages

out=$src/dist/$version
mkdir -p "$out"
rpm_glob="$out/legends-on-linux-$version-1.*.noarch.rpm"
srpm_glob="$out/legends-on-linux-$version-1.*.src.rpm"
deb=$out/legends-on-linux_$version-1_amd64.deb
appimage=$out/LegendsOnLinux-$version-x86_64.AppImage
flatpak=$out/LegendsOnLinux-$version-x86_64.flatpak

unchanged() {  # the checkout must still be the commit being released
    [[ "$(git rev-parse HEAD)" == "$head" && -z "$(git status --porcelain)" ]] \
        || die "the checkout changed while the script was running; start again"
}

build() {  # label script file-pattern... [-- build options...]
    local label=$1 script=$2 stamp=$out/.built-$2 patterns=() pattern
    shift 2
    while (($#)) && [[ "$1" != -- ]]; do patterns+=("$1"); shift; done
    if (($#)); then shift; fi
    echo
    local complete=true
    for pattern in "${patterns[@]}"; do
        compgen -G "$pattern" >/dev/null || complete=false
    done
    if $complete && [[ "$(cat "$stamp" 2>/dev/null)" == "$head" ]]; then
        confirm "The $label is already built from this commit. Build it again? (no keeps it)" || return 0
    else
        confirm "Build the $label?" || stop
    fi
    unchanged
    rm -f "$stamp"
    for pattern in "${patterns[@]}"; do
        compgen -G "$pattern" | while IFS= read -r file; do rm -f -- "$file"; done || true
    done
    OUTDIR=$out DEB_REVISION=1 RPM_RELEASE=1 "scripts/$script" "$@" </dev/null
    for pattern in "${patterns[@]}"; do
        [[ $(compgen -G "$pattern" | wc -l) -eq 1 ]] || die "$script did not make $(basename "$pattern")"
    done
    unchanged
    echo "$head" > "$stamp"
}

say "2. Build the packages into dist/$version/"
build "RPM" build-rpm.sh "$rpm_glob" "$srpm_glob" -- --head
build "Debian package" build-deb.sh "$deb" -- --head
build "AppImage" build-appimage.sh "$appimage" "$appimage.zsync" -- --head
build "Flatpak" build-flatpak.sh "$flatpak"

rpm=$(compgen -G "$rpm_glob")
srpm=$(compgen -G "$srpm_glob")
packages=("$deb" "$rpm" "$srpm" "$appimage" "$appimage.zsync" "$flatpak")

# ---------------------------------------------------------------- 3. tests

say "3. Install-test the .deb and AppImage in clean containers"
if ! command -v podman >/dev/null && ! command -v docker >/dev/null; then
    confirm "This needs podman or docker. Continue without the tests?" || stop
elif confirm "Run the tests? (no skips them)"; then
    log=$out/.test.log
    passed=true
    OUTDIR=$out tests/packaging/run.sh </dev/null 2>&1 | tee "$log" || passed=false
    # The container checks report some problems without failing.
    if grep -qE '^error|exited early' "$log" \
            || grep '^unresolved:' "$log" | grep -qv '^unresolved: none$'; then
        passed=false
    fi
    if $passed; then
        confirm "The tests passed. Continue?" || stop
    else
        confirm "THE TESTS FAILED (see above). Continue anyway?" || stop
    fi
fi

# ---------------------------------------------------------------- 4. notes

say "4. Checksums and release notes"
notes=$out/RELEASE_NOTES.md
if [[ ! -e "$notes" ]]; then
    summary=$(python3 - "$metainfo" "$version" <<'PY'
import sys
import xml.etree.ElementTree as ET
for release in ET.parse(sys.argv[1]).iter("release"):
    if release.get("version") == sys.argv[2]:
        print(" ".join(" ".join(release.itertext()).split()))
PY
)
    cat > "$notes" <<NOTES
LegendsOnLinux $version: $summary

### Install

| Your system | File | How |
|---|---|---|
| Any distribution | \`$(basename "$appimage")\` | \`chmod +x\` it and run it |
| Any distribution | \`$(basename "$flatpak")\` | \`flatpak install --user ./$(basename "$flatpak")\` |
| Debian, Ubuntu, Linux Mint | \`$(basename "$deb")\` | \`sudo apt install ./$(basename "$deb")\` |
| Fedora | \`$(basename "$rpm")\` | \`sudo dnf install ./$(basename "$rpm")\` |

You need to own **Minecraft Legends for Windows**; the launcher downloads it from Microsoft with your account. All formats share one data folder, so upgrading keeps your sign-ins, game and saves.

### Changes
- TODO

### Tested
- TODO
NOTES
fi
editor=$(git var GIT_EDITOR)
if confirm "Edit the release notes now? (no keeps them as they are)"; then
    sh -c "$editor \"\$1\"" editor "$notes"
fi
while grep -q 'TODO' "$notes"; do
    confirm "The release notes still contain TODO. Edit them again?" || stop
    sh -c "$editor \"\$1\"" editor "$notes"
done
[[ -s "$notes" ]] || die "the release notes are empty: $notes"
echo; cat "$notes"; echo
names=()
for file in "${packages[@]}"; do names+=("$(basename "$file")"); done
(cd "$out" && sha256sum -- "${names[@]}" | tee SHA256SUMS)
echo
confirm "Use these release notes and checksums?" || stop

# ---------------------------------------------------------------- 5. push

say "5. Push $branch to GitHub"
unchanged
git fetch --quiet origin "+refs/heads/$branch:refs/remotes/origin/$branch"
if [[ "$(git rev-parse "origin/$branch")" == "$head" ]]; then
    echo "Already pushed."
else
    git merge-base --is-ancestor "origin/$branch" "$head" \
        || die "origin/$branch has new commits, so these packages are out of date"
    git log --oneline "origin/$branch..$head"
    confirm "Push these commits to $repo?" || stop
    git push origin "$head:refs/heads/$branch"
fi

# ---------------------------------------------------------------- 6. tag

say "6. Tag ${head:0:7} as $tag"
remote_commit=$(remote_tag_commit)
if [[ "$remote_commit" == "$head" ]]; then
    echo "Already tagged on GitHub."
elif [[ -n "$remote_commit" ]]; then
    die "$tag now exists on GitHub on another commit"
else
    confirm "Create the tag $tag and push it?" || stop
    git rev-parse --quiet --verify "refs/tags/$tag" >/dev/null \
        || git tag -a "$tag" -m "LegendsOnLinux $version" "$head"
    git push origin "refs/tags/$tag"
fi

# ---------------------------------------------------------------- 7. upload

say "7. Upload a draft release"
assets=("${packages[@]}" "$out/SHA256SUMS")
ls -lh -- "${assets[@]}"
state=$(release_state)
case $state in
    published) die "$tag was published in the meantime" ;;
    draft)
        confirm "A draft of $tag exists. Replace its notes and files with these?" || stop
        gh release edit "$tag" -R "$repo" --title "LegendsOnLinux $version" --notes-file "$notes"
        gh release upload "$tag" -R "$repo" --clobber -- "${assets[@]}"
        ;;
    none)
        confirm "Upload these files to a draft release on $repo?" || stop
        gh release create "$tag" -R "$repo" --draft --verify-tag \
            --title "LegendsOnLinux $version" --notes-file "$notes" -- "${assets[@]}"
        ;;
    *) die "could not read the state of $tag on GitHub" ;;
esac
uploaded=$(gh release view "$tag" -R "$repo" --json assets -q '.assets[].name' | sort)
expected=$(for file in "${assets[@]}"; do basename "$file"; done | sort)
[[ "$uploaded" == "$expected" ]] \
    || die "the draft's files are not the expected ones; check it on GitHub:"$'\n'"$uploaded"

# ---------------------------------------------------------------- 8. publish

say "8. Publish"
gh release view "$tag" -R "$repo" --json url -q '"Draft: " + .url'
confirm "Publish LegendsOnLinux $version for everyone, as the latest release?" \
    || stop "The draft stays on GitHub. Run scripts/release.sh again to publish it."
gh release edit "$tag" -R "$repo" --draft=false --latest
say "Published https://github.com/$repo/releases/tag/$tag"
