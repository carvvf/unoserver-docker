"""Offline tests of the newer-release decision; no Docker or network needed.

Run from the repository root: python3 -m unittest scripts.versions.test_newer_versions
"""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from scripts.versions.newer_versions import (
    CheckError,
    describe_apk_upgrades,
    parse_apk_upgradable,
    parse_base_image,
    parse_pip_report,
    parse_unoserver_requirement,
    platform_layers,
    stale_base_platforms,
)

DOCKERFILE = """FROM eclipse-temurin:27-jre-alpine-3.24

ARG UID=worker
ARG UNOSERVER_MAJOR=3
"""


class DockerfileTest(unittest.TestCase):
    def test_base_image_is_the_first_from(self):
        self.assertEqual(parse_base_image(DOCKERFILE), "eclipse-temurin:27-jre-alpine-3.24")

    def test_base_image_ignores_a_platform_flag(self):
        self.assertEqual(parse_base_image("FROM --platform=$BUILDPLATFORM alpine:3.24 AS x\n"), "alpine:3.24")

    def test_missing_from_is_an_error(self):
        with self.assertRaises(CheckError):
            parse_base_image("ARG X=1\n")

    def test_requirement_follows_the_major(self):
        self.assertEqual(parse_unoserver_requirement(DOCKERFILE), "unoserver==3.*")

    def test_missing_major_is_an_error(self):
        with self.assertRaises(CheckError):
            parse_unoserver_requirement("FROM alpine:3.24\n")


class BaseLayersTest(unittest.TestCase):
    BASE = {"linux/amd64": ["a1", "a2"], "linux/arm64": ["b1", "b2"]}

    def test_current_base_is_not_stale(self):
        image = {"linux/amd64": ["a1", "a2", "x"], "linux/arm64": ["b1", "b2", "y"]}
        self.assertEqual(stale_base_platforms(self.BASE, image), [])

    def test_changed_base_layer_is_stale(self):
        image = {"linux/amd64": ["a1", "old", "x"], "linux/arm64": ["b1", "b2", "y"]}
        self.assertEqual(stale_base_platforms(self.BASE, image), ["linux/amd64"])

    def test_platform_missing_from_base_is_an_error(self):
        with self.assertRaises(CheckError):
            stale_base_platforms({"linux/amd64": ["a1"]}, {"linux/arm64": ["b1"]})

    def test_image_without_platforms_is_an_error(self):
        with self.assertRaises(CheckError):
            stale_base_platforms(self.BASE, {})


class RegistryReadRetryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.count = self.root / "count"
        docker = self.root / "docker"
        docker.write_text('''#!/bin/sh
count=$(cat "${COUNT_FILE}" 2>/dev/null || echo 0)
count=$((count + 1))
echo "${count}" > "${COUNT_FILE}"
if [ "${count}" -le "${FAIL_TIMES}" ]; then
  echo 'ERROR: ghcr.io/carvvf/unoserver-docker:latest: not found' >&2
  exit 1
fi
printf '%s\\n' "${IMAGE_JSON}"
''')
        docker.chmod(0o775)
        environment = patch.dict(os.environ, {
            "PATH": str(self.root) + os.pathsep + os.environ.get("PATH", ""),
            "COUNT_FILE": str(self.count),
            "FAIL_TIMES": "1",
            "IMAGE_JSON": json.dumps({"linux/amd64": {"rootfs": {"diff_ids": ["a1"]}},
                                      "linux/arm64": {"rootfs": {"diff_ids": ["b1"]}}}),
            "RETRY_DELAY": "0",
            "RETRY_ATTEMPTS": "3",
        })
        environment.start()
        self.addCleanup(environment.stop)

    def test_transient_not_found_does_not_skip_the_multi_platform_check(self):
        with redirect_stderr(io.StringIO()) as stderr:
            layers = platform_layers("ghcr.io/carvvf/unoserver-docker:latest")
        self.assertEqual(layers, {"linux/amd64": ["a1"], "linux/arm64": ["b1"]})
        self.assertEqual(self.count.read_text().strip(), "2")
        self.assertIn("attempt 1 of 3", stderr.getvalue())

    def test_base_image_metadata_reads_use_the_same_retry_policy(self):
        with redirect_stderr(io.StringIO()):
            layers = platform_layers("eclipse-temurin:27-jre-alpine-3.24")
        self.assertEqual(set(layers), {"linux/amd64", "linux/arm64"})
        self.assertEqual(self.count.read_text().strip(), "2")

    def test_single_platform_image_is_keyed_by_its_platform(self):
        # imagetools prints one configuration, not a map, for an amd64-only index.
        single = {"os": "linux", "architecture": "amd64", "rootfs": {"diff_ids": ["a1", "x"]}}
        with patch.dict(os.environ, {"FAIL_TIMES": "0", "IMAGE_JSON": json.dumps(single)}):
            layers = platform_layers("ghcr.io/carvvf/unoserver-docker:latest")
        self.assertEqual(layers, {"linux/amd64": ["a1", "x"]})

    def test_single_platform_image_is_checked_against_a_multi_platform_base(self):
        base = {"linux/amd64": ["a1"], "linux/arm64": ["b1"]}
        self.assertEqual(stale_base_platforms(base, {"linux/amd64": ["a1", "x"]}), [])
        self.assertEqual(stale_base_platforms(base, {"linux/amd64": ["old", "x"]}), ["linux/amd64"])

    def test_single_platform_configuration_without_architecture_is_rejected(self):
        broken = {"os": "linux", "rootfs": {"diff_ids": ["a1"]}}
        with (
            patch.dict(os.environ, {"FAIL_TIMES": "0", "IMAGE_JSON": json.dumps(broken)}),
            self.assertRaisesRegex(CheckError, "Unreadable image configuration"),
        ):
            platform_layers("ghcr.io/carvvf/unoserver-docker:latest")

    def test_exhausted_registry_reads_fail_instead_of_returning_layers(self):
        with patch.dict(os.environ, {"FAIL_TIMES": "99"}):
            with self.assertRaisesRegex(CheckError, "failed 3 times"):
                platform_layers("ghcr.io/carvvf/unoserver-docker:latest")
        self.assertEqual(self.count.read_text().strip(), "3")

    def test_invalid_metadata_is_not_retried_or_accepted(self):
        with patch.dict(os.environ, {"FAIL_TIMES": "0", "IMAGE_JSON": "invalid"}):
            with self.assertRaisesRegex(CheckError, "Unreadable image configuration"):
                platform_layers("ghcr.io/carvvf/unoserver-docker:latest")
        self.assertEqual(self.count.read_text().strip(), "1")


class PipReportTest(unittest.TestCase):
    def report(self, *items):
        return json.dumps({"install": [{"metadata": {"name": n, "version": v}} for n, v in items]})

    def test_resolved_version(self):
        self.assertEqual(parse_pip_report(self.report(("unoserver", "3.8"))), "3.8")

    def test_name_is_case_insensitive(self):
        self.assertEqual(parse_pip_report(self.report(("Unoserver", "3.8"))), "3.8")

    def test_no_resolution_is_an_error(self):
        with self.assertRaises(CheckError):
            parse_pip_report(self.report())

    def test_malformed_report_is_an_error(self):
        with self.assertRaises(CheckError):
            parse_pip_report("not json")


class ApkTest(unittest.TestCase):
    LINE = (
        "font-noto-2026.11.01-r0 x86_64 {font-noto} (OFL-1.1) "
        "[upgradable from: font-noto-2026.06.01-r0]"
    )

    def test_no_upgrades(self):
        self.assertEqual(parse_apk_upgradable("\n"), [])

    def test_upgrade_line(self):
        self.assertEqual(
            parse_apk_upgradable(self.LINE + "\n"),
            [("font-noto-2026.06.01-r0", "font-noto-2026.11.01-r0")],
        )

    def test_unexpected_line_is_an_error(self):
        with self.assertRaises(CheckError):
            parse_apk_upgradable("WARNING: something changed\n")

    def test_description_lists_the_first_upgrades_and_counts_the_rest(self):
        upgrades = [(f"p-{n}-r0", f"p-{n}-r1") for n in range(7)]
        text = describe_apk_upgrades(upgrades)
        self.assertTrue(text.startswith("7 Alpine package upgrades: p-0-r0 -> p-0-r1"))
        self.assertTrue(text.endswith("and 2 more"))


if __name__ == "__main__":
    unittest.main()
