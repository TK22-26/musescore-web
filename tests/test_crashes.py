"""Unit tests for tests/crashes.py: python3 -m unittest discover -s tests -p 'test_*.py'."""

from __future__ import annotations

import contextlib
import io
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import crashes  # noqa: E402

CONTAINER_ID = "0123456789ab" + "c" * 52
DOCKER_CGROUP = f"0::/system.slice/docker-{CONTAINER_ID}.scope"
EM_X86_64, EM_AARCH64 = 62, 183
# the program counter's byte in a 64-bit Linux elf_prstatus (struct elf_prstatus, 112 bytes before
# pr_reg): x86-64 rip is register 16 of user_regs_struct, aarch64 pc comes after regs[31] and sp
PC_AT = {EM_X86_64: 240, EM_AARCH64: 368}
PAGE = 0x1000
EXE = "/opt/app/bin/app"
LIB = "/usr/lib/libthing.so.1"
EXE_ID = "aa" * 20
LIB_ID = "bb" * 20
UPSTREAM = "https://example.org/issues/1"
EXE_BASE = 0x5555_0000_0000
LIB_BASE = 0x7F00_0000_0000


def note(name: bytes, note_type: int, desc: bytes, align: int = 4) -> bytes:
    name += b"\0"

    def pad(data: bytes) -> bytes:
        return data + b"\0" * (-len(data) % align)
    return struct.pack("<III", len(name), len(desc), note_type) + pad(name) + pad(desc)


def elf(e_type: int, machine: int, segments: list[tuple[int, int, int, int, bytes]], *, xnum: bool = False) -> bytes:
    """A little-endian 64-bit ELF file. segments: (type, offset, vaddr, filesz, data at offset)."""
    phoff = 64
    shoff = phoff + 56 * len(segments)
    size = max([shoff + 64] + [offset + max(filesz, len(data)) for _, offset, _, filesz, data in segments])
    image = bytearray(size)
    ident = b"\x7fELF" + bytes([2, 1, 1]) + bytes(9)
    struct.pack_into("<16sHHIQQQIHHHHHH", image, 0, ident, e_type, machine, 1, 0, phoff,
                     shoff if xnum else 0, 0, 64, 56, 0xFFFF if xnum else len(segments), 64, 1 if xnum else 0, 0)
    for index, (p_type, offset, vaddr, filesz, data) in enumerate(segments):
        struct.pack_into("<IIQQQQQQ", image, phoff + 56 * index, p_type, 4, offset, vaddr, vaddr, filesz, filesz,
                         4 if p_type == crashes.PT_NOTE else PAGE)
        image[offset:offset + len(data)] = data
    if xnum:  # section 0 carries the real program header count in sh_info
        struct.pack_into("<I", image, shoff + 44, len(segments))
    return bytes(image)


def mapped_object(build_id: str) -> bytes:
    """Headers and a build ID in the first page; a second page loaded at 0x3000."""
    build_note = note(b"GNU", crashes.NT_GNU_BUILD_ID, bytes.fromhex(build_id))
    return elf(3, EM_X86_64, [
        (crashes.PT_LOAD, 0, 0, PAGE, b""),
        (crashes.PT_LOAD, PAGE, 0x3000, PAGE, b"\xcc" * PAGE),
        (crashes.PT_NOTE, 0x800, 0x800, len(build_note), build_note),
    ])


def core(pc: int, machine: int = EM_X86_64, *, xnum: bool = False) -> bytes:
    prstatus = bytearray(PC_AT[machine] + 8 + 64)
    struct.pack_into("<Q", prstatus, PC_AT[machine], pc)
    mappings = [(EXE_BASE, EXE_BASE + PAGE, 0, EXE), (EXE_BASE + PAGE, EXE_BASE + 2 * PAGE, 1, EXE),
                (LIB_BASE, LIB_BASE + 2 * PAGE, 0, LIB)]
    files = struct.pack("<QQ", len(mappings), PAGE)
    files += b"".join(struct.pack("<QQQ", start, end, page) for start, end, page, _ in mappings)
    files += b"".join(path.encode() + b"\0" for *_, path in mappings)
    # another thread's status after the first: the first is the thread that took the signal
    other = bytearray(prstatus)
    struct.pack_into("<Q", other, PC_AT[machine], 0xDEAD)
    notes = (note(b"CORE", crashes.NT_PRSTATUS, bytes(prstatus)) + note(b"CORE", 3, b"\0" * 136)
             + note(b"CORE", crashes.NT_FILE, files) + note(b"CORE", crashes.NT_PRSTATUS, bytes(other)))
    return elf(crashes.ET_CORE, machine, [(crashes.PT_NOTE, 0x200, 0, len(notes), notes)], xnum=xnum)


def known_entry(**changes: object) -> dict[str, object]:
    entry: dict[str, object] = {"summary": "a diagnosed crash", "upstream": UPSTREAM, "musescore": "1.0",
                                "platform": "linux/amd64", "file": EXE, "build_id": EXE_ID, "signal": 11,
                                "fault": "0x3a41"}
    entry.update(changes)
    return entry


class Crashes(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.cores, self.root = base / "cores", base / "root"
        self.cores.mkdir()
        self.known = base / "known-crashes.json"
        self.write_known([known_entry()])
        self.install(EXE, mapped_object(EXE_ID))
        self.install(LIB, mapped_object(LIB_ID))

    def install(self, path: str, data: bytes) -> None:
        target = self.root / path.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def write_known(self, entries: list[dict[str, object]]) -> None:
        self.known.write_text(json.dumps({"crashes": entries}), encoding="utf-8")

    def dump(self, pid: int, signal: int, time: int, executable: str, cgroup: str, data: bytes | None) -> None:
        (self.cores / f"core.{pid}.info").write_bytes(
            f"pid={pid}\nsignal={signal}\ntime={time}\nexecutable={executable}\ncgroup={cgroup}\n".encode())
        if data is not None:
            (self.cores / f"core.{pid}").write_bytes(data)

    def listing(self) -> list[list[str]]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = crashes.main([str(self.cores), str(self.known), str(self.root)])
        self.assertEqual(status, 0)
        return [line.split("\t") for line in out.getvalue().splitlines()]

    def only(self) -> list[str]:
        lines = self.listing()
        self.assertEqual(len(lines), 1)
        return lines[0]

    # listing

    def test_no_dumps(self) -> None:
        self.assertEqual(self.listing(), [])

    def test_containers_and_host_in_the_order_taken(self) -> None:
        self.dump(900, 11, 1700000002, EXE, DOCKER_CGROUP, core(EXE_BASE + PAGE + 0xA41))
        self.dump(1000, 6, 1700000001, "/opt/google/chrome/chrome", "0::/user.slice/user-1001.slice", None)
        self.dump(95, 11, 1700000002, "/usr/bin/python3", f"0::/docker/{CONTAINER_ID}", core(LIB_BASE + 0x10))
        self.assertEqual([line[:5] for line in self.listing()], [
            ["host", "/opt/google/chrome/chrome", "1000", "6", "1700000001"],
            ["container 0123456789ab", "/usr/bin/python3", "95", "11", "1700000002"],
            ["container 0123456789ab", EXE, "900", "11", "1700000002"],
        ])

    def test_a_host_dump_is_not_read(self) -> None:
        # its files are the host's, not the image's
        self.dump(1000, 11, 1700000001, "/usr/bin/thing", "0::/user.slice/user-1001.slice", b"not read")
        self.assertEqual(self.only()[5:], ["-", "-", "-"])

    def test_a_dump_still_being_written_is_not_listed(self) -> None:
        # the handler renames the .info.tmp to .info only when the dump is complete
        (self.cores / "core.7.info.tmp").write_bytes(b"pid=7\n")
        self.assertEqual(self.listing(), [])

    def test_malformed_record_is_refused(self) -> None:
        (self.cores / "core.7.info").write_bytes(b"pid=7\nsignal=11\n")
        with self.assertRaisesRegex(ValueError, "no time, executable, cgroup"):
            self.listing()
        (self.cores / "core.7.info").write_bytes(b"pid=7\nnot a field\n")
        with self.assertRaisesRegex(ValueError, "unexpected line"):
            self.listing()

    # where the fault is, and whether it is known

    def test_a_known_crash_is_matched(self) -> None:
        # page 1 of the executable is loaded at 0x3000: its byte 0xa41 is at 0x3a41
        self.dump(900, 11, 1700000000, EXE, DOCKER_CGROUP, core(EXE_BASE + PAGE + 0xA41))
        self.assertEqual(self.only()[5:], [f"{EXE}+0x3a41", EXE_ID, UPSTREAM])

    def test_the_thread_that_took_the_signal_counts(self) -> None:
        # a second NT_PRSTATUS at 0xdead follows; the first one is the faulting thread
        self.dump(900, 11, 1700000000, EXE, DOCKER_CGROUP, core(EXE_BASE + PAGE + 0xA41))
        self.assertEqual(self.only()[5], f"{EXE}+0x3a41")

    def test_aarch64_program_counter(self) -> None:
        self.dump(900, 11, 1700000000, EXE, DOCKER_CGROUP, core(EXE_BASE + PAGE + 0xA41, EM_AARCH64))
        self.assertEqual(self.only()[5:], [f"{EXE}+0x3a41", EXE_ID, UPSTREAM])

    def test_many_program_headers(self) -> None:
        # past 0xfffe program headers, e_phnum is PN_XNUM and section 0 holds the count
        self.dump(900, 11, 1700000000, EXE, DOCKER_CGROUP, core(EXE_BASE + PAGE + 0xA41, xnum=True))
        self.assertEqual(self.only()[5:], [f"{EXE}+0x3a41", EXE_ID, UPSTREAM])

    def test_another_address_is_unknown(self) -> None:
        self.dump(900, 11, 1700000000, EXE, DOCKER_CGROUP, core(EXE_BASE + PAGE + 0xA45))
        self.assertEqual(self.only()[5:], [f"{EXE}+0x3a45", EXE_ID, "-"])

    def test_another_build_is_unknown(self) -> None:
        # a new MuseScore build: the same address in it is another instruction
        self.install(EXE, mapped_object("cc" * 20))
        self.dump(900, 11, 1700000000, EXE, DOCKER_CGROUP, core(EXE_BASE + PAGE + 0xA41))
        self.assertEqual(self.only()[5:], [f"{EXE}+0x3a41", "cc" * 20, "-"])

    def test_another_signal_is_unknown(self) -> None:
        self.dump(900, 6, 1700000000, EXE, DOCKER_CGROUP, core(EXE_BASE + PAGE + 0xA41))
        self.assertEqual(self.only()[7], "-")

    def test_a_fault_in_a_library(self) -> None:
        self.dump(900, 11, 1700000000, EXE, DOCKER_CGROUP, core(LIB_BASE + 0x10))
        self.assertEqual(self.only()[5:], [f"{LIB}+0x10", LIB_ID, "-"])

    def test_an_unmapped_address(self) -> None:
        self.dump(900, 11, 1700000000, EXE, DOCKER_CGROUP, core(0x1234))
        self.assertEqual(self.only()[5:], ["unmapped 0x1234", "-", "-"])

    def test_unreadable_dumps_are_listed_as_unknown(self) -> None:
        self.dump(900, 11, 1700000000, EXE, DOCKER_CGROUP, b"\x7fELF\x02\x01")
        self.dump(901, 11, 1700000001, EXE, DOCKER_CGROUP, None)
        self.dump(902, 11, 1700000002, EXE, DOCKER_CGROUP, mapped_object(EXE_ID))
        (self.root / EXE.lstrip("/")).unlink()
        self.dump(903, 11, 1700000003, EXE, DOCKER_CGROUP, core(EXE_BASE + PAGE + 0xA41))
        lines = self.listing()
        self.assertEqual([line[6:] for line in lines], [["-", "-"]] * 4)
        self.assertRegex(lines[0][5], r"^unreadable: .*core\.900: not an ELF file$")
        self.assertRegex(lines[1][5], r"^unreadable: .*core\.901: No such file or directory$")
        self.assertRegex(lines[2][5], r"^unreadable: .*core\.902: not a core dump$")
        self.assertRegex(lines[3][5], r"^unreadable: .*app: No such file or directory$")

    # the known crashes

    def test_the_repository_list_is_valid(self) -> None:
        listed = crashes.read_known(Path(__file__).resolve().parent / "known-crashes.json")
        self.assertTrue(all(entry.upstream.startswith("https://") for entry in listed))

    def test_malformed_known_crashes_are_refused(self) -> None:
        for entry, message in [
            (known_entry(extra="x"), "exactly the fields"),
            ({key: value for key, value in known_entry().items() if key != "platform"}, "exactly the fields"),
            (known_entry(upstream="http://example.org/1"), "https URL"),
            (known_entry(file="opt/app"), "absolute path"),
            (known_entry(build_id="AA" * 20), "build_id"),
            (known_entry(fault="3a41"), "fault"),
            (known_entry(signal=0), "signal"),
            (known_entry(signal="11"), "signal must be a non-empty int"),
            (known_entry(summary=" "), "summary must be a non-empty str"),
        ]:
            with self.subTest(message=message, entry=entry):
                self.write_known([entry])
                with self.assertRaisesRegex(ValueError, message):
                    self.listing()
        self.known.write_text('{"crashes": [], "other": 1}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "only a \"crashes\" list"):
            self.listing()


if __name__ == "__main__":
    unittest.main()
