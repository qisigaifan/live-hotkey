#!/usr/bin/env python3
"""极简 PE 导入表解析器（仅用于评估 DLL 依赖，不修改文件）。"""

from __future__ import annotations

import struct
import sys


def parse(path: str) -> None:
    data = open(path, "rb").read()
    if data[:2] != b"MZ":
        print("not MZ")
        return
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe:pe + 4] != b"PE\0\0":
        print("not PE")
        return
    coff = pe + 4
    machine, nsections, _, _, _, opt_size, _ = struct.unpack_from("<HHIIIHH", data, coff)
    opt = coff + 20
    magic = struct.unpack_from("<H", data, opt)[0]
    pe32plus = magic == 0x20B
    print(f"path={path}")
    print(f"machine=0x{machine:04X} sections={nsections} optmagic=0x{magic:04X}")

    # data directory offset in optional header
    dd = opt + (0x70 if pe32plus else 0x60)
    import_rva, import_size = struct.unpack_from("<II", data, dd + 8 * 1)
    print(f"import dir rva=0x{import_rva:X} size=0x{import_size:X}")

    # sections
    sec_off = opt + opt_size
    sections = []
    for i in range(nsections):
        off = sec_off + i * 40
        name = data[off:off + 8].rstrip(b"\0").decode("ascii", "replace")
        vsize, vaddr, rawsize, rawptr = struct.unpack_from("<IIII", data, off + 8)
        sections.append((vaddr, vsize, rawptr, rawsize, name))

    def rva_to_off(rva: int) -> int | None:
        for vaddr, vsize, rawptr, rawsize, name in sections:
            size = max(vsize, rawsize)
            if vaddr <= rva < vaddr + size:
                return rawptr + (rva - vaddr)
        return None

    def read_cstr(rva: int) -> str:
        off = rva_to_off(rva)
        if off is None:
            return "?"
        end = data.find(b"\0", off)
        if end < 0:
            return "?"
        return data[off:end].decode("ascii", "replace")

    off = rva_to_off(import_rva)
    if off is None:
        print("no import table")
        return
    idx = 0
    dlls = []
    while True:
        desc = data[off + idx * 20: off + (idx + 1) * 20]
        if len(desc) < 20:
            break
        oft, ts, fc, name_rva, ft = struct.unpack("<IIIII", desc)
        if name_rva == 0:
            break
        dll = read_cstr(name_rva)
        funcs = []
        thunk_rva = oft or ft
        thunk_off = rva_to_off(thunk_rva)
        if thunk_off is not None:
            j = 0
            while True:
                if pe32plus:
                    val = struct.unpack_from("<Q", data, thunk_off + j * 8)[0]
                else:
                    val = struct.unpack_from("<I", data, thunk_off + j * 4)[0]
                if val == 0:
                    break
                ordinal_flag = (1 << 63) if pe32plus else (1 << 31)
                if val & ordinal_flag:
                    funcs.append(f"#{val & 0xFFFF}")
                else:
                    # IMAGE_IMPORT_BY_NAME at RVA val (hint 2 bytes + name)
                    funcs.append(read_cstr(val + 2))
                j += 1
                if j > 5000:
                    break
        dlls.append((dll, funcs))
        idx += 1

    print(f"imported DLLs ({len(dlls)}):")
    for dll, funcs in dlls:
        print(f"  {dll} ({len(funcs)} funcs)")
        interesting = [f for f in funcs if f.startswith(("obs_frontend", "Qt", "q"))]
        if interesting:
            print("    " + ", ".join(interesting[:60]))


if __name__ == "__main__":
    for p in sys.argv[1:]:
        parse(p)
        print("-" * 70)
