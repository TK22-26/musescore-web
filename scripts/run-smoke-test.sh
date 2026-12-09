#!/usr/bin/env bash
# Runs scripts/smoke-test.sh, and once more when its first attempt failed and every crash of the
# image's processes during it was a known upstream crash (tests/known-crashes.json, the crashes
# gate). Such a crash can take down a MuseScore that a gate was waiting for, which says nothing
# about the image. With any other crash, or none, the first attempt's failure is the result.
# The first attempt's diagnostics move to OUT_DIR/attempt-1, and the second attempt records why
# it ran, as the "retry" check in its results.json.
#
# usage: run-smoke-test.sh IMAGE RECORD_JSON PLATFORM OUT_DIR
set -euo pipefail

if [[ $# -ne 4 ]]; then
    echo "usage: run-smoke-test.sh IMAGE RECORD_JSON PLATFORM OUT_DIR" >&2
    exit 2
fi
smoke="$(dirname "$(realpath "$0")")/smoke-test.sh"
readonly SMOKE="${smoke}"
readonly OUT="$4"

status=0
bash "${SMOKE}" "$@" || status=$?
(( status != 0 )) || exit 0

# the dumps of the first attempt, as tests/crashes.py lists them: the 8th field is the upstream
# report of a known crash, "-" for any other
dumps="${OUT}/crashes/dumps.tsv"
[[ -f "${dumps}" ]] || exit "${status}"
known="$(awk -F'\t' 'NF && $1 != "host" && $8 != "-" { print $8 }' "${dumps}" | sort -u | paste -sd ' ' -)"
unknown="$(awk -F'\t' 'NF && $1 != "host" && $8 == "-"' "${dumps}")"
[[ -n "${known}" && -z "${unknown}" ]] || exit "${status}"

failed="$(python3 -I - "${OUT}/results.json" <<'EOF'
import json, sys
from pathlib import Path
results = Path(sys.argv[1])
if not results.exists():
    print("before its results were written")
else:
    checks = json.loads(results.read_text(encoding="utf-8"))["checks"]
    print(", ".join(check["check"] for check in checks if check["status"] != "pass") or "with no failed gate recorded")
EOF
)"
note="attempt 1 failed (${failed}) after the known upstream crash ${known}; its diagnostics are in attempt-1/"
echo "::warning title=Smoke test run again::${note}"

parked="$(mktemp -d "${OUT%/}.attempt-1.XXXXXX")"
mv "${OUT}" "${parked}/attempt-1"
mkdir -p "${OUT}"
mv "${parked}/attempt-1" "${OUT}/attempt-1"
rmdir "${parked}"
SMOKE_EARLIER_ATTEMPT="${note}" exec bash "${SMOKE}" "$@"
