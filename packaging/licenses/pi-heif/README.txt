HEIC/HEIF pictures in SizeSeekerWeb: pi-heif and the libraries it brings along
=============================================================================

SizeSeekerWeb shows HEIC/HEIF pictures with pi-heif 1.4.0, a decoder only (it cannot write HEIC/HEIF and
contains no encoder). It comes from its binary wheel for Python 3.12 on Windows:

    pi_heif-1.4.0-cp312-cp312-win_amd64.whl, 2,383,230 bytes,
    SHA-256 81cb473227b2da35bfd7c69a12764f664d91e44b0ec2547cdfe5ca6b8b52cab9 (as on PyPI)

Its files lie unchanged in the _internal folder of the program. They are separate DLLs, which SizeSeekerWeb
loads through pi-heif; each can be replaced by another build of the same library under the same file name.

    File in _internal                                   What                          Licence, text in this folder
    _pi_heif.cp312-win_amd64.pyd                        pi-heif 1.4.0                 BSD-3-Clause, LICENSE.txt
    libheif-75127e764628a95f6db9f5070bfc87cb.dll        libheif 1.23.0                LGPL v3, libheif-COPYING.txt
    libde265-0-aa0625e0aec56a9d4310a2447674dd8a.dll     libde265 1.1.1, HEVC decoder  LGPL v3, libde265-COPYING.txt
    libgcc_s_seh-1-70f48b1fbf7790872df2fde4b79a7c3b.dll GCC 16.1.0 runtime (MSYS2)    GPL v3 with the GCC Runtime
    libstdc++-6-110c9d51f08f0d1d0f38fa2f49cf7128.dll    GCC 16.1.0 runtime (MSYS2)    Library Exception 3.1,
                                                                                      gcc-COPYING3.txt and
                                                                                      gcc-COPYING.RUNTIME.txt
    libwinpthread-1-1be1ab2940d5d04137beed0ce27c7f8a.dll mingw-w64 winpthreads        MIT and BSD-3-Clause,
                                                                                      winpthreads-COPYING.txt

LICENSE.txt and LICENSES_bundled.txt come from the wheel. LICENSES_bundled.txt names older versions than the
DLLs report (libheif 1.18.1 and libde265 1.0.15 there, 1.23.0 and 1.1.1 in the DLLs); the licence is the same.
The other texts are the licence files of the sources: libheif tag v1.23.0, libde265 tag v1.1.1, GCC tag
releases/gcc-16.1.0, mingw-w64 tag v14.0.0 (winpthreads).

Source code:
    pi-heif    https://pypi.org/project/pi-heif/1.4.0/ (pi_heif-1.4.0.tar.gz), https://github.com/bigcat88/pillow_heif
    libheif    https://github.com/strukturag/libheif/tree/v1.23.0
    libde265   https://github.com/strukturag/libde265/tree/v1.1.1
    GCC        https://gcc.gnu.org/ and https://github.com/gcc-mirror/gcc/tree/releases/gcc-16.1.0
    mingw-w64  https://github.com/mingw-w64/mingw-w64
