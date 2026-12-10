/*
 * Internal to libseqemu.so: what its two layers share. libseqemu.c is the
 * file layer under alsa-lib (the emulated /dev/snd/seq); libseqemu_guard.c
 * is the layer above it (alsa-lib's sequencer handle). Hidden, so the
 * process the library is preloaded into never sees these names.
 */
#ifndef LIBSEQEMU_H
#define LIBSEQEMU_H

#define SEQEMU_INTERNAL __attribute__((visibility("hidden")))

/* One line on stderr, prefixed "libseqemu: ", written with a single write() where possible. Keeps errno. */
SEQEMU_INTERNAL void say(const char *fmt, ...) __attribute__((format(printf, 1, 2)));

/*
 * The next definition of name after this library (dlsym(RTLD_NEXT)), which
 * the library's own definition of name stands in front of. owner names its
 * library in the message ("the C library's", "alsa-lib's"); a missing
 * symbol aborts the process, since the library cannot work without it.
 */
SEQEMU_INTERNAL void *resolve(const char *owner, const char *name);

#endif
