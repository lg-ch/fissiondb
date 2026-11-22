CC ?= gcc
ARCH := $(shell uname -m)
ifeq ($(ARCH),aarch64)
ARCHFLAGS ?= -march=armv8.2-a+dotprod+fp16
else
ARCHFLAGS ?= -march=x86-64
endif
CFLAGS ?= -O3 $(ARCHFLAGS) -fPIC -Wall -Wextra -Wno-unused-parameter -std=c11 -fopenmp
LDFLAGS ?= -lm -fopenmp -luring -lroaring -lxxhash -lpthread -lcurl
CORE := src/anchor.o src/anchor_live.o

all: product
product: fissiondb-engine libfissiondb_anchor.so
fissiondb-engine: $(CORE) src/anchor_main.o
	$(CC) $(CFLAGS) -o $@ $^ $(LDFLAGS)
libfissiondb_anchor.so: $(CORE)
	$(CC) $(CFLAGS) -shared -Wl,--no-undefined -o $@ $^ $(LDFLAGS)
%.o: %.c $(wildcard src/*.h src/*.inc)
	$(CC) $(CFLAGS) -c $< -o $@
test: product
	PYTHONPATH=scripts OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 python3 -m pytest tests -q
# Optional exact BM25 kernel; uses the SQLite API of the loading connection.
SQLITE_CFLAGS ?= $(shell pkg-config --cflags sqlite3 2>/dev/null)
text-native: libfission_text_bmw.so
libfission_text_bmw.so: src/text_bmw_native.c
	$(CC) $(CFLAGS) $(SQLITE_CFLAGS) -fno-fast-math -ffp-contract=off -shared -o $@ $< -lm
clean:
	rm -f $(CORE) src/anchor_main.o fissiondb-engine libfissiondb_anchor.so libfission_text_bmw.so
.PHONY: all product text-native test clean
