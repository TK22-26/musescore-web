"""The core dumps tests/core-handler.sh kept, one tab-separated line each:

    WHERE  EXECUTABLE  PID  SIGNAL  TIME  FAULT  BUILD_ID  KNOWN

WHERE is "container" and the first 12 characters of the container's id when the process ran in a
Docker container, "host" when not. The dumps are in the order they were taken.

For a dump from a container, FAULT is where the thread that took the signal was: the file mapped
there and the virtual address in it ("/opt/musescore/bin/mscore4portable+0xdf8a41"), "unmapped
0x..." for an address no file is mapped at, or "unreadable: ..." with the reason. BUILD_ID is that
file's GNU build ID. The core gives the address and the mappings; the files are read under ROOT, so
run this in a container of the image the dumps came from with ROOT "/", where every file the process
had mapped is at the same path. KNOWN is the upstream report of the entry of KNOWN-CRASHES that
matches the dump, by file, build ID, address and signal. For a host dump, and where there is none,
they are "-".

usage: crashes.py CORES-DIR KNOWN-CRASHES ROOT
"""

from __future__ import annotations

import json
import re
import struct
import sys
from dataclasses import dataclass
from pathlib import Path

CONTAINER = re.compile(r"docker[-/]([0-9a-f]{64})")
FIELDS = ("pid", "signal", "time", "executable", "cgroup")

ET_CORE = 4
PT_LOAD = 1
PT_NOTE = 4
PN_XNUM = 0xFFFF
NT_PRSTATUS = 1
NT_GNU_BUILD_ID = 3
NT_FILE = 0x46494C45
# where the program counter is in a 64-bit Linux elf_prstatus, whose registers start at byte 112
PC_OFFSET = {
    62: 112 + 16 * 8,   # EM_X86_64: user_regs_struct.rip, after r15 .. orig_rax
    183: 112 + 32 * 8,  # EM_AARCH64: user_pt_regs.pc, after regs[31] and sp
}

KNOWN_FIELDS = {"summary": str, "upstream": str, "musescore": str, "platform": str, "file": str,
                "build_id": str, "signal": int, "fault": str}
BUILD_ID = re.compile(r"(?:[0-9a-f]{2}){8,64}")
ADDRESS = re.compile(r"0x[0-9a-f]+")


class Unreadable(Exception):
    """A dump, or a file it had mapped, that cannot be read as needed."""


def read_info(path: Path) -> dict[str, str]:
    fields = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        name, separator, value = line.partition("=")
        if not separator or name not in FIELDS:
            raise ValueError(f"{path}: unexpected line {line!r}")
        fields[name] = value
    missing = [name for name in FIELDS if name not in fields]
    if missing:
        raise ValueError(f"{path}: no {', '.join(missing)}")
    return fields


@dataclass(frozen=True)
class Segment:
    type: int
    offset: int
    vaddr: int
    filesz: int
    align: int


class Elf:
    """The headers and notes of a little-endian 64-bit ELF file, read as far as they are needed."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            with path.open("rb") as file:
                self._data = file.read(64)
                self._read_headers(file)
        except OSError as error:
            raise Unreadable(f"{path}: {error.strerror or error}") from error
        except struct.error as error:
            raise Unreadable(f"{path}: truncated ELF headers") from error

    def _read_headers(self, file) -> None:
        ident = self._data
        if len(ident) < 64 or ident[:4] != b"\x7fELF":
            raise Unreadable(f"{self.path}: not an ELF file")
        if ident[4] != 2 or ident[5] != 1:
            raise Unreadable(f"{self.path}: not a little-endian 64-bit ELF file")
        self.type, self.machine = struct.unpack_from("<HH", ident, 16)
        phoff, shoff = struct.unpack_from("<QQ", ident, 32)
        phentsize, phnum = struct.unpack_from("<HH", ident, 54)
        if phnum == PN_XNUM:  # too many for the header: the count is in section 0's sh_info
            file.seek(shoff + 44)
            (phnum,) = struct.unpack("<I", file.read(4))
        file.seek(phoff)
        table = file.read(phentsize * phnum)
        self.segments = []
        for index in range(phnum):
            p_type, _flags, offset, vaddr, _paddr, filesz, _memsz, align = struct.unpack_from(
                "<IIQQQQQQ", table, index * phentsize)
            self.segments.append(Segment(p_type, offset, vaddr, filesz, align))
        self._notes = []
        for segment in self.segments:
            if segment.type != PT_NOTE:
                continue
            file.seek(segment.offset)
            data = file.read(segment.filesz)
            if len(data) != segment.filesz:
                raise Unreadable(f"{self.path}: a note segment is cut short")
            self._notes.extend(self._parse_notes(data, 8 if segment.align == 8 else 4))

    @staticmethod
    def _parse_notes(data: bytes, align: int) -> list[tuple[bytes, int, bytes]]:
        notes, at = [], 0
        while at + 12 <= len(data):
            namesz, descsz, note_type = struct.unpack_from("<III", data, at)
            at += 12
            name = data[at:at + namesz].rstrip(b"\0")
            at += -(-namesz // align) * align
            notes.append((name, note_type, data[at:at + descsz]))
            at += -(-descsz // align) * align
        return notes

    def note(self, name: bytes, note_type: int) -> bytes | None:
        """The first note of this name and type."""
        return next((desc for n, t, desc in self._notes if n == name and t == note_type), None)

    def vaddr_of(self, file_offset: int) -> int:
        """The virtual address that a loadable segment maps this file offset to."""
        for segment in self.segments:
            if segment.type == PT_LOAD and segment.offset <= file_offset < segment.offset + segment.filesz:
                return file_offset - segment.offset + segment.vaddr
        raise Unreadable(f"{self.path}: file offset {file_offset:#x} is in no loadable segment")


@dataclass(frozen=True)
class Fault:
    path: str | None    # the file mapped at the address; None when none is
    address: int        # the virtual address in that file, or the process's address when unmapped
    build_id: str | None

    def __str__(self) -> str:
        return f"{self.path}+{self.address:#x}" if self.path is not None else f"unmapped {self.address:#x}"


def mapped_files(core: Elf) -> list[tuple[int, int, int, str]]:
    """NT_FILE: (start, end, file offset, path) of every file mapping of the process."""
    desc = core.note(b"CORE", NT_FILE)
    if desc is None:
        raise Unreadable("the dump has no NT_FILE note")
    count, page_size = struct.unpack_from("<QQ", desc, 0)
    names = desc[16 + count * 24:].split(b"\0")
    if len(names) < count:
        raise Unreadable("the dump's NT_FILE note is cut short")
    mappings = []
    for index in range(count):
        start, end, page = struct.unpack_from("<QQQ", desc, 16 + index * 24)
        mappings.append((start, end, page * page_size, names[index].decode("utf-8", "replace")))
    return mappings


def locate_fault(core_path: Path, root: Path) -> Fault:
    core = Elf(core_path)
    if core.type != ET_CORE:
        raise Unreadable(f"{core_path}: not a core dump")
    pc_at = PC_OFFSET.get(core.machine)
    if pc_at is None:
        raise Unreadable(f"{core_path}: no program counter layout for machine {core.machine}")
    # the kernel writes the thread that took the signal first
    prstatus = core.note(b"CORE", NT_PRSTATUS)
    if prstatus is None or len(prstatus) < pc_at + 8:
        raise Unreadable(f"{core_path}: no complete NT_PRSTATUS note")
    (pc,) = struct.unpack_from("<Q", prstatus, pc_at)
    for start, end, file_offset, path in mapped_files(core):
        if start <= pc < end:
            mapped = Elf(root / path.lstrip("/"))
            build_id = mapped.note(b"GNU", NT_GNU_BUILD_ID)
            return Fault(path, mapped.vaddr_of(file_offset + pc - start), build_id.hex() if build_id else None)
    return Fault(None, pc, None)


@dataclass(frozen=True)
class Known:
    upstream: str
    file: str
    build_id: str
    signal: int
    fault: int

    def matches(self, fault: Fault, signal: int) -> bool:
        return ((fault.path, fault.build_id, fault.address, signal)
                == (self.file, self.build_id, self.fault, self.signal))


def read_known(path: Path) -> list[Known]:
    """KNOWN-CRASHES: {"crashes": [entry, ...]}, every entry with exactly KNOWN_FIELDS."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or set(data) != {"crashes"} or not isinstance(data["crashes"], list):
        raise ValueError(f"{path}: expected an object with only a \"crashes\" list")
    known = []
    for index, entry in enumerate(data["crashes"]):
        where = f"{path}: crashes[{index}]"
        if not isinstance(entry, dict) or set(entry) != set(KNOWN_FIELDS):
            raise ValueError(f"{where}: expected exactly the fields {', '.join(KNOWN_FIELDS)}")
        for name, kind in KNOWN_FIELDS.items():
            if type(entry[name]) is not kind or (kind is str and not entry[name].strip()):
                raise ValueError(f"{where}: {name} must be a non-empty {kind.__name__}")
        if not entry["upstream"].startswith("https://"):
            raise ValueError(f"{where}: upstream must be the https URL of the upstream report")
        if not entry["file"].startswith("/"):
            raise ValueError(f"{where}: file must be an absolute path in the image")
        if not BUILD_ID.fullmatch(entry["build_id"]):
            raise ValueError(f"{where}: build_id must be lower-case hexadecimal")
        if not ADDRESS.fullmatch(entry["fault"]):
            raise ValueError(f"{where}: fault must be a lower-case hexadecimal address such as 0xdf8a41")
        if not 1 <= entry["signal"] <= 64:
            raise ValueError(f"{where}: signal must be a signal number")
        known.append(Known(entry["upstream"], entry["file"], entry["build_id"], entry["signal"],
                           int(entry["fault"], 16)))
    return known


def one_line(text: str) -> str:
    return " ".join(text.split())


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    cores, known, root = Path(argv[0]), read_known(Path(argv[1])), Path(argv[2])
    dumps = [read_info(path) for path in cores.glob("core.*.info")]
    for dump in sorted(dumps, key=lambda fields: (int(fields["time"]), int(fields["pid"]))):
        match = CONTAINER.search(dump["cgroup"])
        fault_text = build_id = upstream = "-"
        if match:
            try:
                fault = locate_fault(cores / f"core.{dump['pid']}", root)
            except Unreadable as error:
                fault_text = one_line(f"unreadable: {error}")
            else:
                fault_text, build_id = one_line(str(fault)), fault.build_id or "-"
                upstream = next((entry.upstream for entry in known if entry.matches(fault, int(dump["signal"]))), "-")
        where = f"container {match.group(1)[:12]}" if match else "host"
        print("\t".join((where, dump["executable"], dump["pid"], dump["signal"], dump["time"],
                         fault_text, build_id, upstream)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
