# Test fixtures

All scores are original material written for this repository and dedicated to the public domain
([CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/)). They contain no copyrighted music.

| File | Purpose |
| --- | --- |
| `simple.musicxml` | Eight notes on one staff: a quick sanity check of import and every export format |
| `advanced.musicxml` | A dense two-staff piano score that exercises the engraving and export paths a virtuoso score needs: key and time changes, triplets, quintuplets and sextuplets, grace notes, ties, slurs, trills, fermatas, accents, staccato, hairpins, several voices, and a cross-staff voice |
| `avsync.musicxml` | 64 bars of one staccato xylophone note on each downbeat, at exactly one bar per second, every bar on a system of its own: the A/V sync gate (`tests/browser/av-sync.mjs`) times each note against the playback cursor reaching its system |
| `midi-input.musicxml` | Two empty 4/4 bars for a piano: the browser MIDI gate (`tests/browser/midi-check.mjs`) plays C4, E4, G4 and C5 into the first bar in note input mode and checks the saved score has exactly those quarter notes |

`tests/validate_exports.py` compares MuseScore's exports against these sources: pitched-note counts,
MIDI note-ons against sounding onsets, notation features that must survive a MusicXML round trip and a
save/reopen of the native `.mscz`, plus structural checks of the PDF, MIDI and `.mscz` files.
