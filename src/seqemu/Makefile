# Userspace ALSA sequencer: seqd and libseqemu.so (see README.md).
#
#   make                 build $(O)/seqd and $(O)/libseqemu.so
#   make test            also build $(O)/seqemu-test (needs libasound2-dev)
#                        and run ../../tests/seqemu/run-tests.sh (needs
#                        alsa-utils)
#   make clean
#
# O selects the output directory (default: build, beside this Makefile;
# make test passes it to the test runner as an absolute path).
# The warning and language flags are fixed; EXTRA_CFLAGS and LDFLAGS are
# added after them (for example -g, or hardening flags).

SRCDIR := $(patsubst %/,%,$(dir $(abspath $(lastword $(MAKEFILE_LIST)))))
TESTDIR := $(abspath $(SRCDIR)/../../tests/seqemu)
O ?= $(SRCDIR)/build

# The sources are written and checked for gcc; make's built-in default (cc)
# is replaced, while CC=... on the command line or in the environment wins.
ifeq ($(origin CC),default)
CC := gcc
endif

SEQEMU_CFLAGS := -std=c11 -Wall -Wextra -Werror -O2 $(EXTRA_CFLAGS)

SEQD_SOURCES := $(SRCDIR)/seqd_main.c $(SRCDIR)/seqd_kernel.c $(SRCDIR)/seqd_feeder.c
SEQD_HEADERS := $(SRCDIR)/seqd.h $(SRCDIR)/seqemu_proto.h

.PHONY: all test clean

all: $(O)/seqd $(O)/libseqemu.so

$(O):
	mkdir -p $@

$(O)/seqd: $(SEQD_SOURCES) $(SEQD_HEADERS) | $(O)
	$(CC) $(SEQEMU_CFLAGS) -o $@ $(SEQD_SOURCES) $(LDFLAGS)

$(O)/libseqemu.so: $(SRCDIR)/libseqemu.c $(SRCDIR)/seqemu_proto.h | $(O)
	$(CC) $(SEQEMU_CFLAGS) -fPIC -shared -pthread -Wl,-z,defs -o $@ $(SRCDIR)/libseqemu.c $(LDFLAGS) -ldl

$(O)/seqemu-test: $(TESTDIR)/seqemu_test.c $(SRCDIR)/seqemu_proto.h | $(O)
	$(CC) $(SEQEMU_CFLAGS) -I$(SRCDIR) -o $@ $(TESTDIR)/seqemu_test.c $(LDFLAGS) -lasound

test: all $(O)/seqemu-test
	bash $(TESTDIR)/run-tests.sh $(abspath $(O))

clean:
	rm -rf $(O)
