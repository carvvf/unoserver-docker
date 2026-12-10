#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Prints the newest aquasec/trivy image on the reviewed release line, for example
# aquasec/trivy:0.76.1. Trivy is still 0.x, so a new minor line can change flags and
# results and needs a review before TRIVY_LINE moves. Patch releases on the line carry
# backported fixes (0.76.1 ships Go 1.27.3 for CVE-2026-111943) and are taken as soon
# as they are published. CI and scan-image.sh resolve the scanner here.
TRIVY_LINE="0.77"
TRIVY_FLOOR="0.76.1"
TAGS_URL="https://hub.docker.com/v2/repositories/aquasec/trivy/tags?page_size=100&name=${TRIVY_LINE}."

fail() {
  printf '%s\n' "${1}" >&2
  exit "${2:-1}"
}

command -v curl >/dev/null 2>&1 || fail "[Trivy] curl is required to resolve the scanner image." 127
command -v python3 >/dev/null 2>&1 || fail "[Trivy] python3 is required to resolve the scanner image." 127

# Persistent catalog failures stop resolution instead of selecting an older scanner.
version="$(
  TRIVY_FETCH_SCRIPT="${SCRIPT_DIR}/fetch-tags.sh" \
  TAGS_URL="${TAGS_URL}" TRIVY_LINE="${TRIVY_LINE}" python3 -I -c '
import json, os, re, subprocess, sys

line = os.environ["TRIVY_LINE"]
pattern = re.compile(r"^" + re.escape(line) + r"\.(\d+)$")
url, patches = os.environ["TAGS_URL"], []
seen = set()
seen_tags = set()
tag_pattern = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
expected_count = None
received = 0
while url:
    if url in seen:
        sys.exit(f"[Trivy] Catalog pagination repeats {url}.")
    seen.add(url)
    response = subprocess.run(
        ["bash", os.environ["TRIVY_FETCH_SCRIPT"], url],
        stdout=subprocess.PIPE, check=False,
    )
    if response.returncode:
        sys.exit(response.returncode)
    page = json.loads(response.stdout)
    if not isinstance(page, dict):
        sys.exit(f"[Trivy] Invalid catalog object at {url}.")
    count, results, next_url = page.get("count"), page.get("results"), page.get("next")
    if (
        type(count) is not int or count < 0
        or not isinstance(results, list) or "next" not in page
        or (next_url is not None and (not isinstance(next_url, str) or not next_url))
        or any(not isinstance(tag, dict) or not isinstance(tag.get("name"), str)
               or not tag_pattern.fullmatch(tag["name"]) for tag in results)
        or (not results and next_url is not None)
    ):
        sys.exit(f"[Trivy] Invalid catalog page at {url}.")
    if expected_count is None:
        expected_count = count
    if count != expected_count:
        sys.exit("[Trivy] Catalog count changed during pagination; resolve again.")
    received += len(results)
    if received > expected_count:
        sys.exit("[Trivy] Catalog contains more tags than declared.")
    for tag in results:
        name = tag["name"]
        if name in seen_tags:
            sys.exit("[Trivy] Catalog repeats a tag; no scanner version selected.")
        seen_tags.add(name)
        if match := pattern.fullmatch(name):
            patches.append(int(match.group(1)))
    url = next_url
if received != expected_count:
    sys.exit("[Trivy] Incomplete tag catalog; no scanner version selected.")
if not patches:
    sys.exit(f"[Trivy] No aquasec/trivy:{line}.N tag found on Docker Hub.")
print(f"{line}.{max(patches)}")
'
)" || fail "[Trivy] Cannot resolve the newest aquasec/trivy ${TRIVY_LINE}.x image." 1

lowest="$(printf '%s\n%s\n' "${version}" "${TRIVY_FLOOR}" | sort -V | head -n 1)"
if [ "${version}" != "${TRIVY_FLOOR}" ] && [ "${lowest}" = "${version}" ]; then
  fail "[Trivy] Newest aquasec/trivy ${TRIVY_LINE}.x is ${version}, below the ${TRIVY_FLOOR} floor." 1
fi

printf 'aquasec/trivy:%s\n' "${version}"
