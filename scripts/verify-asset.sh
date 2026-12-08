#!/usr/bin/env bash
# Validate a downloaded MuseScore AppImage before anything executes it.
#
# usage: verify-asset.sh FILE EXPECTED_SHA256 EXPECTED_SIZE EXPECTED_ARCH
#   EXPECTED_ARCH is the AppImage architecture string: x86_64 or aarch64
#
# Fails closed: any missing, malformed or mismatched property is an error.
set -euo pipefail

die() {
    echo "verify-asset: $*" >&2
    exit 1
}

[[ $# -eq 4 ]] || die "usage: verify-asset.sh FILE EXPECTED_SHA256 EXPECTED_SIZE EXPECTED_ARCH"

file="$1"
expected_sha256="$2"
expected_size="$3"
expected_arch="$4"

[[ "${expected_sha256}" =~ ^[0-9a-f]{64}$ ]] || die "expected sha256 is not 64 lowercase hex characters"
[[ "${expected_size}" =~ ^[1-9][0-9]*$ ]] || die "expected size is not a positive integer"
case "${expected_arch}" in
    x86_64)
        elf_machine="3e00"
        file_arch="x86-64"
        ;;
    aarch64)
        elf_machine="b700"
        file_arch="ARM aarch64"
        ;;
    *)
        die "unsupported architecture '${expected_arch}'"
        ;;
esac
[[ -f "${file}" ]] || die "${file} does not exist"

actual_size="$(stat -c %s "${file}")"
[[ "${actual_size}" == "${expected_size}" ]] \
    || die "size mismatch: got ${actual_size} bytes, expected ${expected_size}"

actual_sha256="$(sha256sum "${file}" | cut -d' ' -f1)"
[[ "${actual_sha256}" == "${expected_sha256}" ]] \
    || die "sha256 mismatch: got ${actual_sha256}, expected ${expected_sha256}"

# ELF magic (7f 45 4c 46), 64-bit (02), little endian (01)
elf_ident="$(od -An -tx1 -N6 "${file}" | tr -d ' \n')"
[[ "${elf_ident}" == "7f454c460201" ]] || die "not a 64-bit little-endian ELF file (ident ${elf_ident})"

# AppImage type 2 magic: 'A' 'I' 0x02 at offset 8
appimage_magic="$(od -An -tx1 -j8 -N3 "${file}" | tr -d ' \n')"
[[ "${appimage_magic}" == "414902" ]] || die "not a type 2 AppImage (magic ${appimage_magic})"

# ELF e_machine at offset 18 (little endian)
machine="$(od -An -tx1 -j18 -N2 "${file}" | tr -d ' \n')"
[[ "${machine}" == "${elf_machine}" ]] \
    || die "ELF machine ${machine} does not match ${expected_arch} (${elf_machine})"

description="$(file -b "${file}")"
[[ "${description}" == *"${file_arch}"* ]] \
    || die "file(1) reports '${description}', expected ${file_arch}"

echo "verify-asset: OK ${file} ${actual_size} bytes sha256=${actual_sha256} arch=${expected_arch}"
