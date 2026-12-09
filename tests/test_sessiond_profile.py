"""Unit tests for the profile: what an instance starts with, and what becomes of its data at its end."""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path

import test_sessiond_support as support
from sessiond.files import sha256_file
from sessiond.profile import (LOG_RETENTION_SECONDS, Kind, Merge, Profile, ProfileError, classify, graphics_api_record,
                              merge_action, read_musescore_version)

ID = "0123456789abcdef0123456789abcdef"
OTHER = "fedcba9876543210fedcba9876543210"
UTIME_NO_FOLLOW = os.utime in os.supports_follow_symlinks
SYMLINKS = support.can_symlink()


class Classification(unittest.TestCase):
    def test_classes(self) -> None:
        expected = {
            "shortcuts.xml": Kind.CARRY, "workspaces": Kind.CARRY, "recent_files.json": Kind.CARRY,
            "extensions": Kind.CARRY, "musescorecom_cred.dat": Kind.CARRY, "keysigs": Kind.CARRY,
            "timesigs": Kind.CARRY, "locale": Kind.CARRY, "known_audio_plugins.json": Kind.CARRY,
            "new_project.mscz": Kind.RESCUE, "logs": Kind.ARCHIVE, "session": Kind.DISCARD,
            "update": Kind.DISCARD, "update_request_history.json": Kind.DISCARD, "cloud_scores": Kind.DISCARD,
            "audioFile_1.wav": Kind.DISCARD, "required_graphicsapi.dat": Kind.DISCARD,
            "plugins": Kind.UNKNOWN, "Shortcuts.xml": Kind.UNKNOWN,
            "new_project.mscz~": Kind.UNKNOWN, "something_new": Kind.UNKNOWN,
        }
        for name, kind in expected.items():
            with self.subTest(name=name):
                self.assertIs(classify(name), kind)


class MuseScoreVersion(unittest.TestCase):
    def setUp(self) -> None:
        self.path = support.temporary_directory(self) / "musescore-version"

    def test_release_version(self) -> None:
        self.path.write_bytes(b"4.7.8\n")
        self.assertEqual(read_musescore_version(self.path), "4.7.8")
        self.assertEqual(graphics_api_record("4.7.8"), b"4.7.8|software|3")

    def test_anything_else_refused(self) -> None:
        for content in (b"", b"4.7\n", b"4.7.8-beta.1\n", b"4.7.8\n\n", b" 4.7.8\n", b"4.7.8|opengl\n", b"\xff\n"):
            with self.subTest(content=content):
                self.path.write_bytes(content)
                with self.assertRaisesRegex(ProfileError, "musescore-version"):
                    read_musescore_version(self.path)
        with self.assertRaises(ValueError):
            graphics_api_record("4.7.8|opengl|3\n4.7.8")

    def test_missing_file(self) -> None:
        with self.assertRaisesRegex(ProfileError, "cannot read the installed MuseScore's version"):
            read_musescore_version(self.path)


class MergeTable(unittest.TestCase):
    """Hashes at the instance's start, in the instance at its end, in the profile at its end."""

    def test_table(self) -> None:
        a, b, c = "hash-a", "hash-b", "hash-c"
        table = [
            # unchanged in the instance: nothing, whatever the profile did
            (a, a, a, Merge.NOTHING), (a, a, b, Merge.NOTHING), (a, a, None, Merge.NOTHING),
            (None, None, None, Merge.NOTHING), (None, None, a, Merge.NOTHING),
            # changed in the instance only, or created in it
            (a, b, a, Merge.WRITE), (None, a, None, Merge.WRITE),
            # changed in both: the instance ending last wins
            (a, b, c, Merge.OVERWRITE), (None, a, b, Merge.OVERWRITE), (a, b, None, Merge.OVERWRITE),
            # the profile has the instance's version already
            (a, b, b, Merge.NOTHING), (None, a, a, Merge.NOTHING),
            # deleted in the instance
            (a, None, a, Merge.DELETE), (a, None, None, Merge.NOTHING), (a, None, b, Merge.KEEP_PROFILE),
        ]
        for seeded, instance, profile, action in table:
            with self.subTest(seeded=seeded, instance=instance, profile=profile):
                self.assertIs(merge_action(seeded, instance, profile), action)


class ProfileWorld(unittest.TestCase):
    def setUp(self) -> None:
        self.root = support.temporary_directory(self)
        self.layout = support.make_layout(self.root)
        self.clock = support.FakeClock()
        self.rescue_dir = self.root / "scores" / "Recovered"
        self.profile = Profile(self.layout, self.clock, self.rescue_dir, "4.7.8")
        self.log = support.capture_log(self)

    def in_profile(self, relative: str, content: str) -> Path:
        path = self.layout.profile_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def in_instance(self, relative: str, content: str, instance_id: str = ID) -> Path:
        path = self.layout.user_app_data(instance_id) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def profile_text(self, relative: str) -> str | None:
        path = self.layout.profile_dir / relative
        return path.read_text() if path.exists() else None


class Seed(ProfileWorld):
    def test_carry_entries_copied_and_recorded(self) -> None:
        self.in_profile("shortcuts.xml", "keys")
        self.in_profile("workspaces/Basic.mws", "layout")
        self.in_profile("logs/old.log", "not carried")
        self.in_profile("session/session.json", "[]")
        self.profile.seed(ID)
        app_data = self.layout.user_app_data(ID)
        self.assertEqual((app_data / "shortcuts.xml").read_text(), "keys")
        self.assertEqual((app_data / "workspaces" / "Basic.mws").read_text(), "layout")
        self.assertFalse((app_data / "logs").exists())
        self.assertFalse((app_data / "session").exists())
        manifest = json.loads(self.layout.seed_manifest(ID).read_text())
        self.assertEqual(manifest, {"version": 1, "written_back": [], "files": {
            "shortcuts.xml": sha256_file(app_data / "shortcuts.xml"),
            "workspaces/Basic.mws": sha256_file(app_data / "workspaces" / "Basic.mws"),
        }})

    def test_empty_profile(self) -> None:
        self.profile.seed(ID)
        self.assertTrue(self.layout.user_app_data(ID).is_dir())
        self.assertEqual(json.loads(self.layout.seed_manifest(ID).read_text())["files"], {})

    def test_software_rendering_required_of_this_version(self) -> None:
        # a profile's own copy, from another version, is neither carried nor what the instance gets
        self.in_profile("required_graphicsapi.dat", "4.6.0|opengl|3")
        self.profile.seed(ID)
        record = self.layout.user_app_data(ID) / "required_graphicsapi.dat"
        self.assertEqual(record.read_text(), "4.7.8|software|3")
        self.assertEqual(json.loads(self.layout.seed_manifest(ID).read_text())["files"], {})
        report = self.profile.end(ID)
        self.assertEqual((report.problems, report.unknown_entries), ([], []))
        self.assertFalse(self.layout.state_dir(ID).exists())
        self.assertEqual(self.profile_text("required_graphicsapi.dat"), "4.6.0|opengl|3")

    def test_existing_state_directory_refused(self) -> None:
        self.layout.state_dir(ID).mkdir()
        with self.assertRaisesRegex(ProfileError, "cannot create its state directory"):
            self.profile.seed(ID)

    @unittest.skipUnless(SYMLINKS, "symbolic links need privileges here")
    def test_failure_leaves_nothing(self) -> None:
        self.in_profile("shortcuts.xml", "keys")
        os.symlink(self.root, self.layout.profile_dir / "workspaces")  # never followed into the instance
        with self.assertRaisesRegex(ProfileError, "symbolic link"):
            self.profile.seed(ID)
        self.assertFalse(self.layout.state_dir(ID).exists())


class WriteBack(ProfileWorld):
    def end(self, instance_id: str = ID):  # noqa: ANN201
        report = self.profile.end(instance_id)
        self.assertEqual(report.problems, [])
        return report

    def test_changed_in_instance_only(self) -> None:
        self.in_profile("shortcuts.xml", "old")
        self.profile.seed(ID)
        self.in_instance("shortcuts.xml", "new")
        self.end()
        self.assertEqual(self.profile_text("shortcuts.xml"), "new")
        self.assertFalse(self.layout.state_dir(ID).exists())
        self.assertTrue(self.log.matching("profile files: 1 written back"))

    def test_last_closed_wins(self) -> None:
        self.in_profile("shortcuts.xml", "old")
        self.profile.seed(ID)
        self.profile.seed(OTHER)
        self.in_instance("shortcuts.xml", "first", OTHER)
        self.in_instance("shortcuts.xml", "second", ID)
        self.end(OTHER)
        self.assertEqual(self.profile_text("shortcuts.xml"), "first")
        self.end(ID)
        self.assertEqual(self.profile_text("shortcuts.xml"), "second")
        self.assertTrue(self.log.matching("profile conflict: shortcuts.xml changed in the profile"))

    def test_unchanged_instance_keeps_a_newer_profile(self) -> None:
        self.in_profile("shortcuts.xml", "old")
        self.profile.seed(ID)
        self.in_profile("shortcuts.xml", "newer elsewhere")
        self.end()
        self.assertEqual(self.profile_text("shortcuts.xml"), "newer elsewhere")

    def test_deleting_the_only_file_is_written_back(self) -> None:
        self.in_profile("shortcuts.xml", "keys")
        self.profile.seed(ID)
        (self.layout.user_app_data(ID) / "shortcuts.xml").unlink()
        self.end()
        self.assertIsNone(self.profile_text("shortcuts.xml"))

    def test_vanished_data_directory_deletes_nothing(self) -> None:
        self.in_profile("shortcuts.xml", "keys")
        self.profile.seed(ID)
        for path in sorted(self.layout.data_dir(ID).rglob("*"), reverse=True):
            path.unlink() if path.is_file() else path.rmdir()
        report = self.profile.end(ID)
        self.assertTrue(report.problems)
        self.assertEqual(self.profile_text("shortcuts.xml"), "keys")

    def test_new_file_and_nested_directories(self) -> None:
        self.profile.seed(ID)
        self.in_instance("workspaces/Mine/Custom.mws", "mine")
        self.in_instance("recent_files.json", "[]")
        self.end()
        self.assertEqual(self.profile_text("workspaces/Mine/Custom.mws"), "mine")
        self.assertEqual(self.profile_text("recent_files.json"), "[]")

    def test_deletion_written_back_only_over_the_seeded_version(self) -> None:
        self.in_profile("workspaces/A.mws", "a")
        self.in_profile("workspaces/B.mws", "b")
        self.profile.seed(ID)
        (self.layout.user_app_data(ID) / "workspaces" / "A.mws").unlink()
        (self.layout.user_app_data(ID) / "workspaces" / "B.mws").unlink()
        self.in_profile("workspaces/B.mws", "b changed elsewhere")
        self.end()
        self.assertIsNone(self.profile_text("workspaces/A.mws"))
        self.assertEqual(self.profile_text("workspaces/B.mws"), "b changed elsewhere")
        self.assertTrue(self.log.matching("profile conflict: workspaces/B.mws was deleted in this instance"))

    def test_interrupted_write_back_is_not_repeated(self) -> None:
        """After a crash between writing back and deleting the copies, the copies already written
        back are deleted, never merged again: an instance that ended later may have changed them."""
        self.in_profile("shortcuts.xml", "old")
        self.profile.seed(ID)
        # the record as write-back leaves it just before deleting the copies it merged
        self.layout.seed_manifest(ID).write_text(json.dumps(
            {"version": 1, "files": {}, "written_back": ["shortcuts.xml"]}))
        self.in_instance("shortcuts.xml", "written back before the crash")
        self.in_profile("shortcuts.xml", "changed by a later instance")
        self.end()
        self.assertEqual(self.profile_text("shortcuts.xml"), "changed by a later instance")

    def test_missing_record_with_copies_is_a_problem(self) -> None:
        self.in_profile("shortcuts.xml", "old")
        self.profile.seed(ID)
        self.layout.seed_manifest(ID).unlink()
        self.in_instance("shortcuts.xml", "maybe partial")
        report = self.profile.end(ID)
        self.assertEqual(len(report.problems), 1)
        self.assertIn("the record of what it started with is missing", report.problems[0])
        self.assertEqual(self.profile_text("shortcuts.xml"), "old")
        self.assertEqual(report.kept_dir, str(self.layout.state_dir(ID)))

    def test_damaged_record_is_a_problem(self) -> None:
        self.profile.seed(ID)
        self.layout.seed_manifest(ID).write_text(json.dumps(
            {"version": 1, "files": {"../../escape": "x"}, "written_back": []}))
        report = self.profile.end(ID)
        self.assertIn("is not one this manager writes", report.problems[0])
        self.assertTrue(self.layout.state_dir(ID).exists())


class EndRoutine(ProfileWorld):
    @unittest.skipUnless(UTIME_NO_FOLLOW, "os.utime cannot leave symbolic links alone here")
    def test_rescue_archive_discard(self) -> None:
        self.profile.seed(ID)
        self.in_instance("new_project.mscz", "unsaved")
        self.in_instance("logs/MuseScore_261208_120000.log", "log")
        self.in_instance("session/session.json", "[]")
        self.in_instance("update_request_history.json", "{}")
        self.in_instance("audioFile_42.wav", "pcm")
        self.in_instance("cloud_scores/1/x.mscz", "cloud")
        report = self.profile.end(ID)
        self.assertEqual(report.problems, [])
        self.assertEqual(report.unknown_entries, [])
        [rescued] = report.rescued
        local = self.clock.now().astimezone()
        self.assertEqual(Path(rescued), self.rescue_dir / f"{local:%Y-%m-%d %H%M} unsaved new score ({ID[:8]}).mscz")
        self.assertEqual(Path(rescued).read_text(), "unsaved")
        archived = self.layout.log_archives / ID
        self.assertEqual((archived / "MuseScore_261208_120000.log").read_text(), "log")
        self.assertEqual(archived.stat().st_mtime, self.clock.now().timestamp())
        self.assertFalse(self.layout.state_dir(ID).exists())

    def test_rescue_failure_keeps_the_data(self) -> None:
        self.profile.seed(ID)
        self.in_instance("new_project.mscz", "unsaved")
        self.rescue_dir.parent.mkdir(parents=True)
        self.rescue_dir.write_text("a file where the rescue folder should be")
        report = self.profile.end(ID)
        self.assertEqual(report.rescued, [])
        self.assertEqual(len(report.problems), 1)
        self.assertIn("its unsaved new score was not rescued", report.problems[0])
        self.assertEqual(report.kept_dir, str(self.layout.state_dir(ID)))
        self.assertEqual((self.layout.user_app_data(ID) / "new_project.mscz").read_text(), "unsaved")

    def test_rescue_never_overwrites(self) -> None:
        self.profile.seed(ID)
        self.in_instance("new_project.mscz", "unsaved")
        local = self.clock.now().astimezone()
        self.rescue_dir.mkdir(parents=True)
        existing = self.rescue_dir / f"{local:%Y-%m-%d %H%M} unsaved new score ({ID[:8]}).mscz"
        existing.write_text("rescued before")
        report = self.profile.end(ID)
        self.assertEqual(existing.read_text(), "rescued before")
        self.assertTrue(report.problems)
        self.assertTrue((self.layout.user_app_data(ID) / "new_project.mscz").exists())

    def test_unknown_entries_kept_and_reported(self) -> None:
        self.profile.seed(ID)
        self.in_instance("plugins/thing.qml", "new in a later MuseScore")
        (self.layout.data_dir(ID) / "recently-used.xbel").write_text("")
        (self.layout.data_dir(ID) / "MuseScore" / "Other").mkdir()
        report = self.profile.end(ID)
        self.assertEqual(report.unknown_entries, ["MuseScore/Other", "recently-used.xbel", "MuseScore/MuseScore4/plugins"])
        self.assertEqual(report.problems, [])
        self.assertEqual(report.kept_dir, str(self.layout.state_dir(ID)))
        self.assertTrue((self.layout.user_app_data(ID) / "plugins" / "thing.qml").exists())
        self.assertTrue(self.log.matching("unknown entries in its MuseScore data"))

    @unittest.skipUnless(SYMLINKS, "symbolic links need privileges here")
    def test_shared_fonts_link_is_known_and_never_followed(self) -> None:
        """start-musescore links data/fonts to the shared fonts: the link goes with the state
        directory, the fonts stay."""
        self.layout.shared_fonts.mkdir(parents=True)
        (self.layout.shared_fonts / "Bravura.otf").write_text("font")
        self.profile.seed(ID)
        os.symlink(self.layout.shared_fonts, self.layout.data_dir(ID) / "fonts", target_is_directory=True)
        report = self.profile.end(ID)
        self.assertEqual(report.unknown_entries, [])
        self.assertFalse(self.layout.state_dir(ID).exists())
        self.assertEqual((self.layout.shared_fonts / "Bravura.otf").read_text(), "font")

    @unittest.skipUnless(SYMLINKS, "symbolic links need privileges here")
    def test_links_in_discarded_entries_are_never_followed(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep")
        self.profile.seed(ID)
        session = self.layout.user_app_data(ID) / "session"
        session.mkdir()
        os.symlink(outside, session / "link", target_is_directory=True)
        os.symlink(outside, self.layout.user_app_data(ID) / "cloud_scores", target_is_directory=True)
        report = self.profile.end(ID)
        self.assertEqual((report.problems, report.kept_dir), ([], None))
        self.assertEqual((outside / "keep.txt").read_text(), "keep")

    @unittest.skipUnless(SYMLINKS, "symbolic links need privileges here")
    def test_other_fonts_link_is_unknown(self) -> None:
        self.profile.seed(ID)
        os.symlink(self.root, self.layout.data_dir(ID) / "fonts")
        self.assertEqual(self.profile.end(ID).unknown_entries, ["fonts"])

    def test_no_state_directory(self) -> None:
        report = self.profile.end(ID)
        self.assertEqual((report.rescued, report.unknown_entries, report.problems, report.kept_dir), ([], [], [], None))

    def test_second_end_finds_nothing_to_do(self) -> None:
        self.in_profile("shortcuts.xml", "old")
        self.profile.seed(ID)
        self.in_instance("shortcuts.xml", "new")
        self.in_instance("new_project.mscz", "unsaved")
        self.assertEqual(len(self.profile.end(ID).rescued), 1)
        self.assertEqual(self.profile.end(ID).rescued, [])
        self.assertEqual(self.profile_text("shortcuts.xml"), "new")


class Housekeeping(ProfileWorld):
    def test_leftover_ids(self) -> None:
        for name in (OTHER, ID, "not-an-instance"):
            (self.layout.state_instances / name).mkdir()
        self.assertEqual(self.profile.leftover_ids(), [ID, OTHER])
        self.assertTrue(self.log.matching("unexpected entry"))

    def test_prune_log_archives(self) -> None:
        now = self.clock.now().timestamp()
        for name, age in ((ID, LOG_RETENTION_SECONDS + 60), (OTHER, LOG_RETENTION_SECONDS - 60)):
            directory = self.layout.log_archives / name
            directory.mkdir()
            (directory / "MuseScore.log").write_text("")
            os.utime(directory, (now - age, now - age))
        (self.layout.log_archives / "notes.txt").write_text("")
        self.profile.prune_log_archives()
        self.assertFalse((self.layout.log_archives / ID).exists())
        self.assertTrue((self.layout.log_archives / OTHER).exists())
        self.assertTrue((self.layout.log_archives / "notes.txt").exists())


if __name__ == "__main__":
    unittest.main()
