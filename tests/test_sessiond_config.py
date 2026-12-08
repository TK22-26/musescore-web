"""Unit tests for the session manager's configuration: every value required, every form strict."""

from __future__ import annotations

import unittest
from pathlib import Path

import test_sessiond_support  # noqa: F401 (puts the package on sys.path)
from sessiond.config import (ATTACH_TIMEOUT, DETACHED_GRACE, INSTANCE_MEMORY_MB, MAX_INSTANCES, ORIGIN, RESCUE_DIR,
                             SPARE_INSTANCES, START_TIMEOUT, STOP_TIMEOUT, ConfigError, Duration, load_config,
                             parse_duration)

VALID = {
    MAX_INSTANCES: "4",
    INSTANCE_MEMORY_MB: "1536",
    DETACHED_GRACE: "30m",
    ATTACH_TIMEOUT: "2m",
    START_TIMEOUT: "90s",
    STOP_TIMEOUT: "15s",
    SPARE_INSTANCES: "1",
    RESCUE_DIR: "/scores/Recovered",
    ORIGIN: "",
}


def problems(**changes: str | None) -> list[str]:
    environ = dict(VALID)
    for name, value in changes.items():
        if value is None:
            environ.pop(name)
        else:
            environ[name] = value
    try:
        load_config(environ)
    except ConfigError as error:
        return error.problems
    raise AssertionError(f"accepted: {environ}")


class Durations(unittest.TestCase):
    def test_units(self) -> None:
        self.assertEqual(parse_duration("45s"), Duration(45, "45s"))
        self.assertEqual(parse_duration("30m"), Duration(1800, "30m"))
        self.assertEqual(parse_duration("2h"), Duration(7200, "2h"))
        self.assertEqual(str(parse_duration("30m")), "30m")

    def test_other_forms_refused(self) -> None:
        for text in ("", "30", "0s", "05m", "1.5h", "30 m", " 30m", "30m ", "30M", "1d", "-5s", "1h30m", "m", "३०m"):
            with self.subTest(text=text):
                self.assertIsNone(parse_duration(text))


class LoadConfig(unittest.TestCase):
    def test_valid(self) -> None:
        config = load_config(VALID)
        self.assertEqual(config.max_instances, 4)
        self.assertEqual(config.instance_memory_mb, 1536)
        self.assertEqual(config.detached_grace, Duration(1800, "30m"))
        self.assertEqual(config.attach_timeout.seconds, 120)
        self.assertEqual(config.start_timeout.seconds, 90)
        self.assertEqual(config.stop_timeout.seconds, 15)
        self.assertEqual(config.spare_instances, 1)
        self.assertEqual(config.rescue_dir, Path("/scores/Recovered"))
        self.assertIsNone(config.extra_origin)

    def test_every_variable_is_required(self) -> None:
        required = [name for name in VALID if name != ORIGIN]
        found = problems(**{name: None for name in required})
        self.assertEqual(len(found), len(required))
        for name in required:
            with self.subTest(name=name):
                self.assertIn(f"{name} is not set", found)

    def test_empty_counts_as_missing(self) -> None:
        self.assertEqual(problems(**{START_TIMEOUT: ""}), [f"{START_TIMEOUT} is not set"])

    def test_whole_numbers(self) -> None:
        for name, value in ((MAX_INSTANCES, "0"), (MAX_INSTANCES, "04"), (MAX_INSTANCES, "2.0"), (MAX_INSTANCES, "+3"),
                            (MAX_INSTANCES, " 3"), (INSTANCE_MEMORY_MB, "255"), (INSTANCE_MEMORY_MB, "1e3"),
                            (SPARE_INSTANCES, "-1"), (SPARE_INSTANCES, "one")):
            with self.subTest(name=name, value=value):
                [problem] = problems(**{name: value})
                self.assertTrue(problem.startswith(f"{name} must be a whole number of at least"), problem)
                self.assertIn(repr(value), problem)

    def test_minimums_accepted(self) -> None:
        config = load_config({**VALID, MAX_INSTANCES: "1", SPARE_INSTANCES: "0", INSTANCE_MEMORY_MB: "256"})
        self.assertEqual((config.max_instances, config.spare_instances, config.instance_memory_mb), (1, 0, 256))

    def test_durations_named(self) -> None:
        for name in (DETACHED_GRACE, ATTACH_TIMEOUT, START_TIMEOUT, STOP_TIMEOUT):
            with self.subTest(name=name):
                [problem] = problems(**{name: "10"})
                self.assertTrue(problem.startswith(f"{name} must be a duration"), problem)

    def test_spares_below_the_limit(self) -> None:
        [problem] = problems(**{MAX_INSTANCES: "2", SPARE_INSTANCES: "2"})
        self.assertIn(f"{SPARE_INSTANCES} (2) must be less than {MAX_INSTANCES} (2)", problem)

    def test_spare_check_skipped_when_either_is_invalid(self) -> None:
        self.assertEqual(len(problems(**{MAX_INSTANCES: "x", SPARE_INSTANCES: "9"})), 1)

    def test_rescue_dir_absolute(self) -> None:
        for value in ("scores/Recovered", "./Recovered", "~/Recovered", "/scores/\0x"):
            with self.subTest(value=value):
                [problem] = problems(**{RESCUE_DIR: value})
                self.assertTrue(problem.startswith(f"{RESCUE_DIR} must be an absolute path"), problem)

    def test_origin_optional_and_exact(self) -> None:
        self.assertIsNone(load_config({k: v for k, v in VALID.items() if k != ORIGIN}).extra_origin)
        for value in ("https://music.example.org", "http://192.168.1.20:8443", "https://[fd00::1]:8443",
                      "https://localhost"):
            with self.subTest(value=value):
                self.assertEqual(load_config({**VALID, ORIGIN: value}).extra_origin, value)
        for value in ("music.example.org", "https://music.example.org/", "https://Music.example.org",
                      "https://music.example.org/path", "ftp://music.example.org", "https://music.example.org:0",
                      "https://music.example.org:65536", "https://*.example.org", "https://-bad.example.org"):
            with self.subTest(value=value):
                [problem] = problems(**{ORIGIN: value})
                self.assertTrue(problem.startswith(f"{ORIGIN} must be empty or an exact origin"), problem)

    def test_origin_default_port_refused(self) -> None:
        for value in ("https://music.example.org:443", "http://music.example.org:80"):
            with self.subTest(value=value):
                [problem] = problems(**{ORIGIN: value})
                self.assertIn("must leave out the default port", problem)

    def test_all_problems_reported_together(self) -> None:
        found = problems(**{MAX_INSTANCES: "0", STOP_TIMEOUT: "15", RESCUE_DIR: "x", ORIGIN: "nope"})
        self.assertEqual(len(found), 4)
        self.assertEqual(str(ConfigError(found)), "; ".join(found))


if __name__ == "__main__":
    unittest.main()
