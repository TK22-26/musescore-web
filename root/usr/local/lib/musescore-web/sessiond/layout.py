"""Where things live (design §6.2).

/run/musescore-web/                         emptied at every container start, mode 0700, owner abc
    manager.sock                            this manager's HTTP socket, for nginx
    instances/<id>/                         an instance's runtime directory, MSW_INSTANCE_DIR
        selkies.sock  state.json  xdg/  tmp/  print/
        seqemu/                             its MIDI sequencer's sockets (seqd, src/seqemu)
/config/.local/state/musescore-web/
    instances/<id>/                         an instance's state, kept across a container restart
        data/                               MuseScore's XDG_DATA_HOME
            MuseScore/MuseScore4/           MuseScore's userAppData
        seed.json                           what the instance's profile files were at its start
    logs/<id>/                              MuseScore's logs of an ended instance
/config/.local/share/MuseScore/MuseScore4/  the persistent profile, the seed and write-back target
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from pathlib import Path

INSTANCE_ID = re.compile(r"[0-9a-f]{32}")
RUNTIME_SUBDIRECTORIES = ("xdg", "tmp", "print", "seqemu")


def new_instance_id() -> str:
    """128 random bits: unguessable, and never reused, so an old URL can never reach a newer instance."""
    return secrets.token_hex(16)


def is_instance_id(text: str) -> bool:
    return INSTANCE_ID.fullmatch(text) is not None


@dataclass(frozen=True)
class Layout:
    run_root: Path  # /run/musescore-web
    home: Path      # /config

    @property
    def manager_socket(self) -> Path:
        return self.run_root / "manager.sock"

    @property
    def runtime_instances(self) -> Path:
        return self.run_root / "instances"

    def runtime_dir(self, instance_id: str) -> Path:
        return self.runtime_instances / instance_id

    def selkies_socket(self, instance_id: str) -> Path:
        return self.runtime_dir(instance_id) / "selkies.sock"

    def midi_feeder_socket(self, instance_id: str) -> Path:
        """Where the instance's seqd takes MIDI from the pages (src/seqemu/README.md)."""
        return self.runtime_dir(instance_id) / "seqemu" / "feeder.sock"

    def state_record(self, instance_id: str) -> Path:
        return self.runtime_dir(instance_id) / "state.json"

    def instance_log(self, instance_id: str) -> Path:
        """Everything the instance's launcher printed, each line prefixed "[msw <id8>] " by it."""
        return self.runtime_dir(instance_id) / "instance.log"

    @property
    def shared_fonts(self) -> Path:
        """Fonts the user adds, shared by every instance: start-musescore links each instance's
        XDG_DATA_HOME/fonts here."""
        return self.home / ".local" / "share" / "fonts"

    @property
    def state_root(self) -> Path:
        return self.home / ".local" / "state" / "musescore-web"

    @property
    def state_instances(self) -> Path:
        return self.state_root / "instances"

    @property
    def log_archives(self) -> Path:
        return self.state_root / "logs"

    def state_dir(self, instance_id: str) -> Path:
        return self.state_instances / instance_id

    def data_dir(self, instance_id: str) -> Path:
        return self.state_dir(instance_id) / "data"

    def user_app_data(self, instance_id: str) -> Path:
        return self.data_dir(instance_id) / "MuseScore" / "MuseScore4"

    def seed_manifest(self, instance_id: str) -> Path:
        return self.state_dir(instance_id) / "seed.json"

    @property
    def profile_dir(self) -> Path:
        return self.home / ".local" / "share" / "MuseScore" / "MuseScore4"
