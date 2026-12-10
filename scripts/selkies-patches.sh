#!/bin/sh
# The Selkies this image runs: the release patches/selkies/source.json pins,
# with the patches beside it applied (patches/selkies/README.md).
#
#   selkies-patches.sh hash <patches-dir>
#       The patch set's identity: SHA-256 over source.json and every *.patch,
#       in name order. The build of the bundle records it, and the image build
#       refuses a bundle built from another patch set.
#   selkies-patches.sh get <patches-dir> <key> [<arch>]
#       A value of source.json: tag, commit, repository, node, toolchain.key,
#       toolchain.repository, and per architecture (uname -m) toolchain.digest
#       and release_server_sha256.
#   selkies-patches.sh tree <patches-dir> <dest>
#       Fetch the pinned commit into <dest> (which must not exist), check that
#       the pinned tag names it, and apply the patches in name order.
set -eu

die() {
    echo "selkies-patches: $*" >&2
    exit 1
}

# The patches' file names, in name order. Format-patch names: no spaces.
patch_names() {
    names="$(find "$1" -maxdepth 1 -type f -name '*.patch' -exec basename {} \; | LC_ALL=C sort)"
    [ -n "${names}" ] || die "no patches in $1"
    for name in ${names}; do
        case "${name}" in *[!A-Za-z0-9._-]*) die "patch name ${name} is not a format-patch name" ;; esac
    done
    printf '%s\n' "${names}"
}

cmd_hash() {
    dir="$1"
    [ -f "${dir}/source.json" ] || die "no source.json in ${dir}"
    names="$(patch_names "${dir}")"
    # shellcheck disable=SC2086 # the names are checked to be single words
    (cd "${dir}" && sha256sum source.json ${names}) | sha256sum | cut -c1-64
}

cmd_get() {
    dir="$1" key="$2" arch="${3:-}"
    python3 -I - "${dir}/source.json" "${key}" "${arch}" <<'EOF'
import json, re, sys
source = json.load(open(sys.argv[1]))
key, arch = sys.argv[2], sys.argv[3]
value = source
for part in key.split("."):
    if not isinstance(value, dict) or part not in value:
        sys.exit(f"selkies-patches: source.json has no {key}")
    value = value[part]
if isinstance(value, dict):
    if arch not in value:
        sys.exit(f"selkies-patches: source.json has no {key} for {arch or 'an unnamed architecture'}")
    value = value[arch]
if not isinstance(value, str) or not value or re.search(r"\s", value):
    sys.exit(f"selkies-patches: source.json {key} is not a single word: {value!r}")
print(value)
EOF
}

cmd_tree() {
    dir="$(cd "$1" && pwd)" dest="$2"
    [ ! -e "${dest}" ] || die "${dest} exists"
    repository="$(cmd_get "${dir}" repository)"
    tag="$(cmd_get "${dir}" tag)"
    commit="$(cmd_get "${dir}" commit)"
    tagged="$(git ls-remote "${repository}" "refs/tags/${tag}^{}" "refs/tags/${tag}" \
        | awk -v tag="refs/tags/${tag}" '$2 == tag "^{}" { peeled = $1 } $2 == tag { plain = $1 }
            END { print (peeled != "" ? peeled : plain) }')"
    [ "${tagged}" = "${commit}" ] || die "${repository} tag ${tag} names ${tagged:-nothing}, not ${commit}"
    git init -q "${dest}"
    git -C "${dest}" config core.autocrlf false
    git -C "${dest}" fetch -q --depth 1 "${repository}" "${commit}"
    git -C "${dest}" checkout -q --detach FETCH_HEAD
    [ "$(git -C "${dest}" rev-parse HEAD)" = "${commit}" ] || die "fetched another commit than ${commit}"
    names="$(patch_names "${dir}")"
    for name in ${names}; do
        echo "applying ${name}"
        git -C "${dest}" apply --check "${dir}/${name}" || die "${name} does not apply to ${tag}"
        git -C "${dest}" apply "${dir}/${name}"
    done
}

case "${1:-}" in
    hash) [ $# -eq 2 ] || die "usage: $0 hash <patches-dir>"; cmd_hash "$2" ;;
    get)
        case $# in 3 | 4) ;; *) die "usage: $0 get <patches-dir> <key> [<arch>]" ;; esac
        cmd_get "$2" "$3" "${4:-}"
        ;;
    tree) [ $# -eq 3 ] || die "usage: $0 tree <patches-dir> <dest>"; cmd_tree "$2" "$3" ;;
    *) die "usage: $0 hash|get|tree ..." ;;
esac
