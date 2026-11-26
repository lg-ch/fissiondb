"""Build precompiled ctypes/SQLite engines into an architecture-tagged wheel."""
import os
import platform
from glob import glob
from setuptools import Extension,setup
from setuptools.command.build_ext import build_ext


class NativeBuild(build_ext):
    def get_ext_filename(self,name):
        return os.path.join(*name.split('.'))+'.so'

    def build_extensions(self):
        # Variants compile the same C source with different encoding macros.
        # Keep their object directories separate; never share cached objects.
        self.parallel = None
        super().build_extensions()

    def build_extension(self, ext):
        previous = self.build_temp
        self.build_temp = os.path.join(previous, ext.name.replace('.', '_'))
        try:
            super().build_extension(ext)
        finally:
            self.build_temp = previous


arch=['-march=armv8.2-a+dotprod+fp16'] if platform.machine() in ('aarch64','arm64') else ['-march=x86-64']
# These are standalone C engines, not CPython arithmetic implementations.
# CPython's inherited -fno-strict-overflow/-fwrapv flags otherwise disable GCC's
# FWHT vectorization even at -O3. Match the native Make build's C semantics;
# this affects no floating reassociation and is checked on the installed wheel.
flags = ['-O3', '-fstrict-overflow', '-std=c11', '-fopenmp'] + arch
links = ['-fopenmp', '-Wl,--no-undefined']
libraries = ['m', 'uring', 'roaring', 'xxhash', 'pthread', 'curl']
depends = sorted(glob('src/*.h') + glob('src/*.inc') + glob('src/cascade/*'))
extensions = [Extension('fissiondb.libfissiondb_anchor',
    sources=['src/anchor.c', 'src/anchor_live.c'], depends=depends,
    libraries=libraries, extra_compile_args=flags, extra_link_args=links)]
extensions.append(Extension('fissiondb.libfission_text_bmw',
    sources=['src/text_bmw_native.c'], libraries=['m'],
    extra_compile_args=['-O3', '-std=c11', '-fno-fast-math', '-ffp-contract=off'] + arch))
for prefix, total in ((32, 32), (64, 64), (128, 128), (256, 256),
                      (128, 512), (256, 512), (384, 512), (512, 512)):
    extensions.append(Extension(f'fissiondb.libfissiondb_cascade_{prefix}_{total}',
        sources=['src/cascade/static_cascade.c', 'src/cascade/readonly_live.c'],
        depends=depends + ['src/anchor.c'], libraries=libraries,
        define_macros=[('RC_BITS', str(prefix)), ('RC_TOTAL_BITS', str(total))],
        extra_compile_args=flags, extra_link_args=links))
setup(ext_modules=extensions, cmdclass={'build_ext': NativeBuild})
