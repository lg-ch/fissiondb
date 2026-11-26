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
CASCADE_VARIANTS := 32_32 64_64 128_128 256_256 128_512 256_512 384_512 512_512
CASCADE_LIBS := $(addprefix libfissiondb_cascade_,$(addsuffix .so,$(CASCADE_VARIANTS)))
product: fissiondb-engine libfissiondb_anchor.so libfission_text_bmw.so $(CASCADE_LIBS)
fissiondb-engine: $(CORE) src/anchor_main.o
	$(CC) $(CFLAGS) -o $@ $^ $(LDFLAGS)
libfissiondb_anchor.so: $(CORE)
	$(CC) $(CFLAGS) -shared -Wl,--no-undefined -o $@ $^ $(LDFLAGS)
libfissiondb_cascade_%.so: $(wildcard src/cascade/*.c src/cascade/*.inc src/*.h src/*.inc) src/anchor.c
	$(CC) $(CFLAGS) -DRC_BITS=$(word 1,$(subst _, ,$*)) -DRC_TOTAL_BITS=$(word 2,$(subst _, ,$*)) -shared -Wl,--no-undefined -o $@ src/cascade/static_cascade.c src/cascade/readonly_live.c $(LDFLAGS)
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
	rm -f $(CORE) src/anchor_main.o fissiondb-engine libfissiondb_anchor.so libfission_text_bmw.so $(CASCADE_LIBS)
.PHONY: all product text-native test clean
