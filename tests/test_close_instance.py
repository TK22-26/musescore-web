"""close_instance.musescore_processes against a stand-in /proc."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "root/usr/local/lib/musescore-web"))
from close_instance import MUSESCORE_EXECUTABLE, CloseError, musescore_processes  # noqa: E402

ID = "0123456789abcdef0123456789abcdef"
OTHER = "fedcba9876543210fedcba9876543210"


class MuseScoreProcesses(unittest.TestCase):
    def setUp(self) -> None:
        self.proc = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.proc)
        try:
            os.symlink(MUSESCORE_EXECUTABLE, self.proc / "probe")
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"symbolic links unavailable here: {error}")

    def process(self, pid: int, *, comm: str, exe: str | None, env: dict[str, str] | None) -> None:
        entry = self.proc / str(pid)
        entry.mkdir()
        (entry / "comm").write_text(f"{comm}\n")
        if exe is not None:
            os.symlink(exe, entry / "exe")
        if env is not None:
            (entry / "environ").write_bytes(b"".join(f"{k}={v}".encode() + b"\0" for k, v in env.items()))

    def session(self, instance_id: str) -> dict[str, str]:
        return {"MSW_INSTANCE_ID": instance_id, "DISPLAY": ":3",
                "XAUTHORITY": f"/run/musescore-web/instances/{instance_id}/xdg/Xauthority"}

    def test_found_by_executable_not_by_name(self) -> None:
        # MuseScore names its main thread, and with it the process, "main"
        self.process(438, comm="main", exe=MUSESCORE_EXECUTABLE, env=self.session(ID))
        [found] = musescore_processes(ID, self.proc)
        self.assertEqual((found.pid, found.display), (438, ":3"))

    def test_other_programs_and_instances_left_out(self) -> None:
        self.process(10, comm="mscore4portable", exe="/usr/bin/bash", env=self.session(ID))
        self.process(11, comm="main", exe=MUSESCORE_EXECUTABLE, env=self.session(OTHER))
        self.process(12, comm="main", exe=MUSESCORE_EXECUTABLE, env={"DISPLAY": ":1"})
        self.process(13, comm="main", exe=None, env=self.session(ID))  # gone, a zombie, or not ours
        (self.proc / "self").mkdir()
        self.assertEqual(musescore_processes(ID, self.proc), [])

    def test_session_environment_required(self) -> None:
        self.process(438, comm="main", exe=MUSESCORE_EXECUTABLE, env={"MSW_INSTANCE_ID": ID, "DISPLAY": ":3"})
        with self.assertRaisesRegex(CloseError, "has no DISPLAY or XAUTHORITY"):
            musescore_processes(ID, self.proc)


if __name__ == "__main__":
    unittest.main()
