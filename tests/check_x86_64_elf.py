#!/usr/bin/env python3
"""Check the freestanding x86_64 kernel ELF before packaging it in an ISO."""

import argparse
import struct
from pathlib import Path


ELF_HEADER = struct.Struct("<16sHHIQQQIHHHHHH")
PROGRAM_HEADER = struct.Struct("<IIQQQQQQ")
PT_LOAD = 1
PF_X = 1
PF_W = 2
PF_R = 4


def check_kernel(path):
    image = path.read_bytes()
    if len(image) < ELF_HEADER.size:
        raise ValueError("ELF header is truncated")
    header = ELF_HEADER.unpack_from(image)
    ident = header[0]
    if ident[:7] != b"\x7fELF\x02\x01\x01":
        raise ValueError("expected little-endian ELF64")
    if header[1] != 2 or header[2] != 62 or header[3] != 1:
        raise ValueError("expected an x86_64 executable")

    entry, phoff, ehsize, phentsize, phnum = (
        header[4], header[5], header[8], header[9], header[10]
    )
    if (ehsize != ELF_HEADER.size or phentsize != PROGRAM_HEADER.size or
            phnum == 0 or phoff > len(image) or
            phnum > (len(image) - phoff) // phentsize):
        raise ValueError("invalid program-header bounds")

    loads = []
    entry_is_executable = False
    for index in range(phnum):
        fields = PROGRAM_HEADER.unpack_from(image, phoff + index * phentsize)
        kind, flags, offset, vaddr, paddr, filesz, memsz, align = fields
        if kind != PT_LOAD:
            continue
        if (memsz == 0 or filesz > memsz or offset > len(image) or
                filesz > len(image) - offset or vaddr != paddr or
                align != 4096 or (vaddr - offset) % align != 0 or
                not (flags & PF_R) or (flags & PF_W and flags & PF_X)):
            raise ValueError("invalid or writable/executable load segment {}".format(index))
        loads.append((vaddr, vaddr + memsz))
        if flags & PF_X and vaddr <= entry < vaddr + memsz:
            entry_is_executable = True

    if not loads or not entry_is_executable:
        raise ValueError("missing load segments or executable entry point")
    loads.sort()
    if any(previous[1] > current[0]
           for previous, current in zip(loads, loads[1:])):
        raise ValueError("overlapping load segments")
    print("x86_64 ELF load segments valid; no writable/executable segment")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("kernel", type=Path)
    args = parser.parse_args()
    try:
        check_kernel(args.kernel)
    except (OSError, ValueError) as error:
        parser.exit(1, "x86_64 ELF check failed: {}\n".format(error))
