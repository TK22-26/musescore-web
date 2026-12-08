#!/usr/bin/env python3
"""Validate files MuseScore exported from a fixture score.

Checks that each export is a structurally valid file of its type and that the
advanced notation in the fixture survived the round trip: every pitched note,
tuplets, grace notes, cross-staff notes, dynamics, hairpins, slurs, ties,
articulations and ornaments. Exits non-zero with a reason on the first failure.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import zipfile
from collections import defaultdict
from pathlib import Path
from xml.etree import ElementTree

# Notation elements whose presence in the fixture must be preserved in MusicXML export.
FEATURE_TAGS = ("time-modification", "grace", "fermata", "trill-mark", "dynamics", "wedge",
                "slur", "accent", "staccato", "tied", "chord")


class ValidationError(Exception):
    pass


def musicxml_facts(path: Path) -> dict:
    root = ElementTree.parse(path).getroot()
    if root.tag != "score-partwise":
        raise ValidationError(f"{path.name}: root element is <{root.tag}>, expected <score-partwise>")
    notes = list(root.iter("note"))
    pitched = [n for n in notes if n.find("pitch") is not None]
    tie_stops = [n for n in pitched if any(t.get("type") == "stop" for t in n.findall("tie"))]
    staves_by_voice: dict[str, set[str]] = defaultdict(set)
    for part in root.iter("part"):
        for note in part.iter("note"):
            voice = note.findtext("voice", "1")
            staves_by_voice[f"{part.get('id')}:{voice}"].add(note.findtext("staff", "1"))
    return {
        "pitched": len(pitched),
        "sounding_onsets": len(pitched) - len(tie_stops),
        "staves": max((int(s.text) for s in root.iter("staves") if s.text and s.text.isdigit()), default=1),
        "cross_staff_voices": sorted(v for v, staves in staves_by_voice.items() if len(staves) > 1),
        "voices": len(staves_by_voice),
        "features": sorted(tag for tag in FEATURE_TAGS if root.find(f".//{tag}") is not None),
    }


def check_musicxml(fixture: dict, path: Path) -> dict:
    exported = musicxml_facts(path)
    if exported["pitched"] != fixture["pitched"]:
        raise ValidationError(f"{path.name}: {exported['pitched']} pitched notes, fixture has {fixture['pitched']}")
    if exported["staves"] < fixture["staves"]:
        raise ValidationError(f"{path.name}: {exported['staves']} staves, fixture has {fixture['staves']}")
    if fixture["cross_staff_voices"] and not exported["cross_staff_voices"]:
        raise ValidationError(f"{path.name}: cross-staff notes were lost")
    if exported["voices"] < fixture["voices"]:
        raise ValidationError(f"{path.name}: {exported['voices']} voices, fixture has {fixture['voices']}")
    missing = sorted(set(fixture["features"]) - set(exported["features"]))
    if missing:
        raise ValidationError(f"{path.name}: notation lost in export: {', '.join(missing)}")
    return exported


def check_pdf(path: Path) -> dict:
    data = path.read_bytes()
    if not data.startswith(b"%PDF-"):
        raise ValidationError(f"{path.name}: missing %PDF- header")
    if b"%%EOF" not in data[-1024:]:
        raise ValidationError(f"{path.name}: missing %%EOF trailer")
    pages = len(re.findall(rb"/Type\s*/Page(?![a-z])", data))
    if pages < 1:
        raise ValidationError(f"{path.name}: no page objects")
    if len(data) < 2048:
        raise ValidationError(f"{path.name}: implausibly small ({len(data)} bytes)")
    return {"bytes": len(data), "pages": pages}


def read_varlen(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    for _ in range(4):
        byte = data[pos]
        pos += 1
        value = (value << 7) | (byte & 0x7F)
        if not byte & 0x80:
            return value, pos
    raise ValidationError("MIDI variable-length quantity is too long")


def check_midi(path: Path, minimum_note_ons: int) -> dict:
    data = path.read_bytes()
    if data[:4] != b"MThd" or int.from_bytes(data[4:8], "big") != 6:
        raise ValidationError(f"{path.name}: missing MThd header")
    fmt, ntrks = int.from_bytes(data[8:10], "big"), int.from_bytes(data[10:12], "big")
    if fmt not in (0, 1) or ntrks < 1:
        raise ValidationError(f"{path.name}: unexpected format {fmt} with {ntrks} tracks")
    pos, tracks, note_ons = 14, 0, 0
    while pos < len(data):
        if data[pos:pos + 4] != b"MTrk":
            raise ValidationError(f"{path.name}: expected MTrk chunk at byte {pos}")
        length = int.from_bytes(data[pos + 4:pos + 8], "big")
        end = pos + 8 + length
        pos += 8
        status = 0
        while pos < end:
            _, pos = read_varlen(data, pos)
            if data[pos] & 0x80:
                status = data[pos]
                pos += 1
            if status == 0xFF:
                pos += 1
                length, pos = read_varlen(data, pos)
                pos += length
            elif status in (0xF0, 0xF7):
                length, pos = read_varlen(data, pos)
                pos += length
            else:
                kind = status & 0xF0
                size = 1 if kind in (0xC0, 0xD0) else 2
                if kind == 0x90 and data[pos + 1] > 0:
                    note_ons += 1
                pos += size
        if pos != end:
            raise ValidationError(f"{path.name}: track chunk length mismatch")
        tracks += 1
    if tracks != ntrks:
        raise ValidationError(f"{path.name}: header declares {ntrks} tracks, found {tracks}")
    if note_ons < minimum_note_ons:
        raise ValidationError(f"{path.name}: {note_ons} note-on events, expected at least {minimum_note_ons}")
    return {"tracks": tracks, "note_ons": note_ons}


def check_mscz(path: Path) -> dict:
    if not zipfile.is_zipfile(path):
        raise ValidationError(f"{path.name}: not a zip container")
    with zipfile.ZipFile(path) as archive:
        broken = archive.testzip()
        if broken:
            raise ValidationError(f"{path.name}: corrupt member {broken}")
        scores = [n for n in archive.namelist() if n.endswith(".mscx")]
        if not scores:
            raise ValidationError(f"{path.name}: no .mscx score inside")
        root = ElementTree.fromstring(archive.read(scores[0]))
    if root.tag != "museScore":
        raise ValidationError(f"{path.name}: score root is <{root.tag}>")
    return {"score": scores[0], "version": root.get("version")}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--pdf", type=Path, action="append", default=[])
    parser.add_argument("--midi", type=Path)
    parser.add_argument("--musicxml", type=Path)
    parser.add_argument("--mscz", type=Path)
    args = parser.parse_args()

    fixture = musicxml_facts(args.fixture)
    results: dict = {"fixture": {"file": args.fixture.name, **fixture}}
    for pdf in args.pdf:
        results[pdf.name] = check_pdf(pdf)
    if args.midi:
        results[args.midi.name] = check_midi(args.midi, fixture["sounding_onsets"])
    if args.musicxml:
        results[args.musicxml.name] = check_musicxml(fixture, args.musicxml)
    if args.mscz:
        results[args.mscz.name] = check_mscz(args.mscz)
    print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValidationError, ElementTree.ParseError, OSError) as error:
        print(f"validate_exports: FAIL: {error}", file=sys.stderr)
        sys.exit(1)
