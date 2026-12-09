#!/usr/bin/env python3
"""Extract target kernel .config, all .ko required vmlinux CRCs, and metadata from an A/B OTA ROM ZIP.

Supports both local ZIP files and remote HTTP Range streaming (--from-ota or https:// URL),
fetching only the needed kernel/dlkm partitions (~120 MB) instead of the full 5+ GB ROM.
Works on Windows (via WSL2 native EROFS mount) and Linux with zero third-party Python dependencies.
"""

import argparse
import bz2
import gzip
import io
import json
import lzma
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

DEFAULT_OTA_JSON = "https://raw.githubusercontent.com/Evolution-X/OTA/cnb/builds/dodge.json"
DEFAULT_LOS_MAKEFILE = "https://raw.githubusercontent.com/LineageOS/android_kernel_oneplus_sm8750/lineage-24.0/Makefile"
USER_AGENT = "OP13-AOSP-KernelSU-SUSFS/1.0"


class RemoteRangeReader(io.RawIOBase):
    """Seekable read-only file-like object backed by HTTP 206 Range GETs with small tail/head cache."""

    def __init__(self, url: str, timeout: int = 45):
        self.orig_url = url
        self.timeout = timeout
        self.pos = 0
        self.total_bytes_fetched = 0
        self.request_count = 0
        self._cache: list[tuple[int, int, bytes]] = []  # (start, end_excl, data)

        # Resolve final URL (e.g. BunnyCDN/S3 presigned URL) and total size via a 1-byte Range GET
        req = urllib.request.Request(url, headers={"Range": "bytes=0-0", "User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            self.final_url = resp.geturl()
            cr = resp.headers.get("Content-Range", "")
            m = re.match(r"bytes\s+\d+-\d+/(\d+)", cr)
            if not m:
                raise RuntimeError(f"Server does not support HTTP Range requests (Content-Range={cr!r})")
            self.size = int(m.group(1))
            first_byte = resp.read()
            self.total_bytes_fetched += len(first_byte)
            self.request_count += 1

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            self.pos = offset
        elif whence == io.SEEK_CUR:
            self.pos += offset
        elif whence == io.SEEK_END:
            self.pos = self.size + offset
        else:
            raise ValueError(f"Invalid whence: {whence}")
        if self.pos < 0:
            self.pos = 0
        return self.pos

    def fetch_range(self, start: int, length: int) -> bytes:
        if length <= 0 or start >= self.size:
            return b""
        end = min(self.size, start + length)
        # Check cache first
        for cs, ce, cdata in self._cache:
            if cs <= start and end <= ce:
                return cdata[start - cs : end - cs]

        last_err = None
        for attempt in range(1, 4):
            try:
                req = urllib.request.Request(
                    self.final_url,
                    headers={"Range": f"bytes={start}-{end - 1}", "User-Agent": USER_AGENT},
                )
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    if resp.status not in (200, 206):
                        raise RuntimeError(f"Unexpected HTTP status {resp.status}")
                    data = resp.read()
                    if len(data) != (end - start):
                        raise RuntimeError(f"Short read: expected {end - start}, got {len(data)}")
                    self.total_bytes_fetched += len(data)
                    self.request_count += 1
                    return data
            except Exception as e:
                last_err = e
                if attempt < 3:
                    time.sleep(attempt * 2)
        raise RuntimeError(f"Range GET failed [{start}:{end}] after 3 tries: {last_err}")

    def prefetch_span(self, start: int, length: int) -> None:
        """Fetch a span once and keep it in cache (used for coalesced payload partition ops)."""
        data = self.fetch_range(start, length)
        self._cache.append((start, start + len(data), data))
        if len(self._cache) > 16:
            self._cache.pop(0)

    def clear_cache(self) -> None:
        self._cache.clear()

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = self.size - self.pos
        if size == 0 or self.pos >= self.size:
            return b""
        # For small random reads (e.g. zipfile scanning EOCD/CD), prefetch a 128 KB window around tail/pos
        if size < 65536:
            for cs, ce, cdata in self._cache:
                if cs <= self.pos and self.pos + size <= ce:
                    out = cdata[self.pos - cs : self.pos - cs + size]
                    self.pos += len(out)
                    return out
            win_start = max(0, self.pos - 4096)
            win_len = max(size + 4096, 131072)
            self.prefetch_span(win_start, win_len)
        data = self.fetch_range(self.pos, size)
        self.pos += len(data)
        return data


def read_varint(buf: bytes, i: int) -> tuple[int, int]:
    val = 0
    sh = 0
    while i < len(buf):
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << sh
        if not (b & 0x80):
            return val, i
        sh += 7
    return val, i


def parse_extent(buf: bytes) -> tuple[int, int]:
    i = 0
    start = 0
    num = 0
    while i < len(buf):
        tag, i = read_varint(buf, i)
        fn, wt = tag >> 3, tag & 7
        if wt == 0:
            v, i = read_varint(buf, i)
            if fn == 1:
                start = v
            elif fn == 2:
                num = v
        elif wt == 2:
            ln, i = read_varint(buf, i)
            i += ln
        elif wt == 1:
            i += 8
        elif wt == 5:
            i += 4
    return start, num


def parse_op(buf: bytes) -> tuple[int, int, int, list[tuple[int, int]]]:
    i = 0
    op_type = 0
    data_off = 0
    data_len = 0
    dst_extents = []
    while i < len(buf):
        tag, i = read_varint(buf, i)
        fn, wt = tag >> 3, tag & 7
        if wt == 0:
            v, i = read_varint(buf, i)
            if fn == 1:
                op_type = v
            elif fn == 2:
                data_off = v
            elif fn == 3:
                data_len = v
        elif wt == 2:
            ln, i = read_varint(buf, i)
            sub = buf[i : i + ln]
            i += ln
            if fn == 6:
                dst_extents.append(parse_extent(sub))
        elif wt == 1:
            i += 8
        elif wt == 5:
            i += 4
    return op_type, data_off, data_len, dst_extents


def merge_ranges(intervals: list[tuple[int, int]], max_gap: int = 262144, max_chunk: int = 32 * 1024 * 1024) -> list[tuple[int, int]]:
    if not intervals:
        return []
    ivs = sorted(intervals)
    merged: list[tuple[int, int]] = []
    cs, ce = ivs[0]
    for s, e in ivs[1:]:
        if s <= ce + max_gap and (max(ce, e) - cs) <= max_chunk:
            ce = max(ce, e)
        else:
            merged.append((cs, ce))
            cs, ce = s, e
    merged.append((cs, ce))
    return merged


def extract_partitions(fp, target_names: set[str], is_remote: bool = False) -> tuple[dict[str, bytes], list[str], dict[str, str]]:
    """Extract requested partition images from payload.bin inside an open file-like OTA ZIP."""
    meta: dict[str, str] = {}
    with zipfile.ZipFile(fp) as z:
        zi = z.getinfo("payload.bin")
        if zi.compress_type != 0:
            raise RuntimeError(f"payload.bin is compressed (method={zi.compress_type}); expected stored")
        for mname in ("META-INF/com/android/metadata", "payload_properties.txt"):
            if mname in z.namelist():
                raw = z.read(mname).decode("utf-8", "replace")
                for line in raw.splitlines():
                    if "=" in line:
                        k, v = line.split("=", 1)
                        meta[k.strip()] = v.strip()

    fp.seek(zi.header_offset)
    lfh = fp.read(30)
    fn_len, ex_len = struct.unpack_from("<HH", lfh, 26)
    payload_start = zi.header_offset + 30 + fn_len + ex_len
    fp.seek(payload_start)
    hdr = fp.read(24)
    magic, ver, manifest_sz, sig_sz = struct.unpack(">4sQQI", hdr)
    if magic != b"CrAU":
        raise RuntimeError(f"Invalid payload magic: {magic!r}")
    manifest = fp.read(manifest_sz)
    data_base = payload_start + 24 + manifest_sz + sig_sz

    block_size = 4096
    i = 0
    part_ops = {}
    all_parts = []
    while i < len(manifest):
        tag, i = read_varint(manifest, i)
        fn, wt = tag >> 3, tag & 7
        if wt == 0:
            v, i = read_varint(manifest, i)
            if fn == 3:
                block_size = v
        elif wt == 2:
            ln, i = read_varint(manifest, i)
            sub = manifest[i : i + ln]
            i += ln
            if fn == 13:
                j = 0
                pname = None
                ops = []
                new_size = 0
                while j < len(sub):
                    ptag, j = read_varint(sub, j)
                    pfn, pwt = ptag >> 3, ptag & 7
                    if pwt == 0:
                        _, j = read_varint(sub, j)
                    elif pwt == 2:
                        pln, j = read_varint(sub, j)
                        psub = sub[j : j + pln]
                        j += pln
                        if pfn == 1:
                            pname = psub.decode("ascii", "replace")
                        elif pfn == 7:
                            k = 0
                            while k < len(psub):
                                kt, k = read_varint(psub, k)
                                kfn, kwt = kt >> 3, kt & 7
                                if kwt == 0:
                                    kv, k = read_varint(psub, k)
                                    if kfn == 1:
                                        new_size = kv
                                elif kwt == 2:
                                    kl, k = read_varint(psub, k)
                                    k += kl
                                elif kwt == 1:
                                    k += 8
                                elif kwt == 5:
                                    k += 4
                        elif pfn == 8:
                            ops.append(parse_op(psub))
                    elif pwt == 1:
                        j += 8
                    elif pwt == 5:
                        j += 4
                if pname:
                    all_parts.append(pname)
                    if pname in target_names:
                        part_ops[pname] = (new_size, ops)
        elif wt == 1:
            i += 8
        elif wt == 5:
            i += 4

    out: dict[str, bytes] = {}
    for pname, (new_size, ops) in part_ops.items():
        buf = bytearray(new_size)
        if is_remote:
            fp.clear_cache()
            ivs = [(data_base + doff, data_base + doff + dlen) for op_type, doff, dlen, _ in ops if op_type != 6 and dlen > 0]
            spans = merge_ranges(ivs)
            for sp_s, sp_e in spans:
                fp.prefetch_span(sp_s, sp_e - sp_s)
        for op_type, doff, dlen, exts in ops:
            if op_type == 6:  # ZERO
                continue
            fp.seek(data_base + doff)
            raw = fp.read(dlen)
            if op_type == 0:  # REPLACE
                dec = raw
            elif op_type == 1:  # REPLACE_BZ
                dec = bz2.decompress(raw)
            elif op_type == 8:  # REPLACE_XZ
                dec = lzma.decompress(raw)
            elif op_type == 14:  # ZSTD
                import zstandard

                dec = zstandard.ZstdDecompressor().decompress(raw)
            else:
                raise RuntimeError(f"Unsupported payload op_type={op_type} in {pname}")
            pos = 0
            for st, num in exts:
                blen = num * block_size
                dst_off = st * block_size
                chunk = dec[pos : pos + blen]
                buf[dst_off : dst_off + len(chunk)] = chunk
                pos += blen
        out[pname] = bytes(buf)
    if is_remote:
        fp.clear_cache()
    return out, all_parts, meta


def decompress_lz4_legacy(data: bytes) -> bytes:
    if data[:4] != b"\x02\x21\x4c\x18":
        raise ValueError("Not LZ4 legacy stream")
    pos = 4
    out = bytearray()
    n = len(data)
    while pos + 4 <= n:
        bsz = struct.unpack_from("<I", data, pos)[0]
        if bsz == 0 or bsz > 8 * 1024 * 1024 or pos + 4 + bsz > n:
            break
        pos += 4
        end = pos + bsz
        while pos < end:
            tok = data[pos]
            pos += 1
            lit_len = tok >> 4
            if lit_len == 15:
                while pos < end:
                    b = data[pos]
                    pos += 1
                    lit_len += b
                    if b != 255:
                        break
            out.extend(data[pos : pos + lit_len])
            pos += lit_len
            if pos >= end:
                break
            offset = struct.unpack_from("<H", data, pos)[0]
            pos += 2
            match_len = (tok & 0x0F) + 4
            if (tok & 0x0F) == 15:
                while pos < end:
                    b = data[pos]
                    pos += 1
                    match_len += b
                    if b != 255:
                        break
            start = len(out) - offset
            for k in range(match_len):
                out.append(out[start + k])
    return bytes(out)


def parse_cpio(cpio: bytes) -> list[tuple[str, int, bytes]]:
    files = []
    pos = 0
    n = len(cpio)
    while pos + 110 <= n:
        if cpio[pos : pos + 6] not in (b"070701", b"070702"):
            break
        filesize = int(cpio[pos + 54 : pos + 62], 16)
        namesize = int(cpio[pos + 94 : pos + 102], 16)
        pos += 110
        name = cpio[pos : pos + namesize].rstrip(b"\x00").decode("utf-8", "replace")
        pos = (pos + namesize + 3) & ~3
        fdata = cpio[pos : pos + filesize]
        pos = (pos + filesize + 3) & ~3
        if name == "TRAILER!!!":
            break
        files.append((name, filesize, fdata))
    return files


def parse_elf_info(elf_bytes: bytes) -> tuple[str | None, str | None, dict[str, int] | None, set[str]]:
    if len(elf_bytes) < 64 or elf_bytes[:4] != b"\x7fELF" or elf_bytes[4] != 2:
        return None, None, None, set()
    e_shoff = struct.unpack_from("<Q", elf_bytes, 40)[0]
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", elf_bytes, 58)
    if e_shoff == 0 or e_shnum == 0 or e_shstrndx >= e_shnum:
        return None, None, None, set()
    if e_shoff + e_shnum * e_shentsize > len(elf_bytes):
        return None, None, None, set()
    shstr_off, shstr_sz = struct.unpack_from("<QQ", elf_bytes, e_shoff + e_shstrndx * e_shentsize + 24)
    shstr = elf_bytes[shstr_off : shstr_off + shstr_sz]

    versions: dict[str, int] = {}
    exports: set[str] = set()
    modname = None
    vermagic = None
    for i in range(e_shnum):
        ent = e_shoff + i * e_shentsize
        sh_name, _, _, _, sh_off, sh_size = struct.unpack_from("<IIQQQQ", elf_bytes, ent)
        end = shstr.find(b"\x00", sh_name)
        sname = shstr[sh_name:end].decode("ascii", "replace") if end != -1 else ""
        if sname == "__versions":
            sec = elf_bytes[sh_off : sh_off + sh_size]
            for off in range(0, len(sec) - 63, 64):
                crc = struct.unpack_from("<Q", sec, off)[0] & 0xFFFFFFFF
                nm = sec[off + 8 : off + 64].split(b"\x00", 1)[0].decode("ascii", "replace")
                if nm:
                    versions[nm] = crc
        elif sname == "__ksymtab_strings":
            sec = elf_bytes[sh_off : sh_off + sh_size]
            for s in sec.split(b"\x00"):
                if s:
                    exports.add(s.decode("ascii", "replace"))
        elif sname == ".modinfo":
            sec = elf_bytes[sh_off : sh_off + sh_size]
            m = re.search(rb"name=([^\x00]+)", sec)
            if m:
                modname = m.group(1).decode("ascii", "replace")
            vm = re.search(rb"vermagic=([^\x00]+)", sec)
            if vm:
                vermagic = vm.group(1).decode("ascii", "replace")
    return modname, vermagic, versions, exports


LINUX_EROFS_HELPER = r'''
import os, sys, struct, re, json, subprocess

def parse_elf_info(elf_bytes):
    if len(elf_bytes) < 64 or elf_bytes[:4] != b"\x7fELF" or elf_bytes[4] != 2:
        return None, None, None, set()
    e_shoff = struct.unpack_from("<Q", elf_bytes, 40)[0]
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", elf_bytes, 58)
    if e_shoff == 0 or e_shnum == 0 or e_shstrndx >= e_shnum:
        return None, None, None, set()
    if e_shoff + e_shnum * e_shentsize > len(elf_bytes):
        return None, None, None, set()
    shstr_off, shstr_sz = struct.unpack_from("<QQ", elf_bytes, e_shoff + e_shstrndx * e_shentsize + 24)
    shstr = elf_bytes[shstr_off : shstr_off + shstr_sz]
    versions, exports = {}, set()
    modname = vermagic = None
    for i in range(e_shnum):
        ent = e_shoff + i * e_shentsize
        sh_name, _, _, _, sh_off, sh_size = struct.unpack_from("<IIQQQQ", elf_bytes, ent)
        end = shstr.find(b"\x00", sh_name)
        sname = shstr[sh_name:end].decode("ascii", "replace") if end != -1 else ""
        if sname == "__versions":
            sec = elf_bytes[sh_off : sh_off + sh_size]
            for off in range(0, len(sec) - 63, 64):
                crc = struct.unpack_from("<Q", sec, off)[0] & 0xFFFFFFFF
                nm = sec[off + 8 : off + 64].split(b"\x00", 1)[0].decode("ascii", "replace")
                if nm:
                    versions[nm] = crc
        elif sname == "__ksymtab_strings":
            for s in elf_bytes[sh_off : sh_off + sh_size].split(b"\x00"):
                if s:
                    exports.add(s.decode("ascii", "replace"))
        elif sname == ".modinfo":
            sec = elf_bytes[sh_off : sh_off + sh_size]
            m = re.search(rb"name=([^\x00]+)", sec)
            if m:
                modname = m.group(1).decode("ascii", "replace")
            vm = re.search(rb"vermagic=([^\x00]+)", sec)
            if vm:
                vermagic = vm.group(1).decode("ascii", "replace")
    return modname, vermagic, versions, exports

work_dir = sys.argv[1]
res = {"counts": {}, "vermagics": [], "syms": {}, "consumers": {}, "ko_exports": []}
vermagics, syms, consumers, ko_exports = set(), {}, {}, set()

for pname in ["vendor_dlkm", "system_dlkm"]:
    img = os.path.join(work_dir, f"{pname}.img")
    if not os.path.isfile(img):
        continue
    mnt = f"/tmp/erofs_mnt_{os.getpid()}_{pname}"
    os.makedirs(mnt, exist_ok=True)
    r = subprocess.run(["mount", "-t", "erofs", "-o", "loop,ro", img, mnt], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        print(f"ERROR mounting {pname}: {r.stderr}", file=sys.stderr)
        sys.exit(2)
    cnt = 0
    try:
        for root, _, files in os.walk(mnt):
            for fn in files:
                if not fn.endswith(".ko"):
                    continue
                with open(os.path.join(root, fn), "rb") as f:
                    fdata = f.read()
                _, vm, vers, exps = parse_elf_info(fdata)
                if vers:
                    cnt += 1
                    if vm:
                        vermagics.add(vm)
                    ko_exports.update(exps)
                    label = f"{pname}/{fn}"
                    for k, v in vers.items():
                        syms.setdefault(k, set()).add(v)
                        consumers.setdefault(k, []).append(label)
    finally:
        subprocess.run(["umount", mnt], capture_output=True, timeout=15)
        try:
            os.rmdir(mnt)
        except OSError:
            pass
    res["counts"][pname] = cnt

res["vermagics"] = sorted(vermagics)
res["syms"] = {k: sorted(list(v)) for k, v in syms.items()}
res["consumers"] = {k: sorted(set(v))[:6] for k, v in consumers.items()}
res["ko_exports"] = sorted(ko_exports)
with open(os.path.join(work_dir, "erofs_result.json"), "w", encoding="utf-8") as f:
    json.dump(res, f)
'''


def win_to_wsl_path(p: str) -> str:
    ap = os.path.abspath(p)
    drive = ap[0].lower()
    rest = ap[2:].replace("\\", "/")
    return f"/mnt/{drive}{rest}"


def inspect_boot_kernel(boot_bytes: bytes) -> dict:
    magic, ksz, rsz, osver, hsz = struct.unpack_from("<8sIIII", boot_bytes, 0)
    if magic != b"ANDROID!":
        raise RuntimeError(f"Unexpected boot magic: {magic!r}")
    koff = ((hsz + 4095) // 4096) * 4096
    kdata = boot_bytes[koff : koff + ksz]

    vers = re.findall(rb"Linux version ([^\x00\n]{10,260})", kdata)
    linux_ver = vers[0].decode("ascii", "replace") if vers else ""

    ik_st = kdata.find(b"IKCFG_ST")
    ik_ed = kdata.find(b"IKCFG_ED")
    ikcfg_text = ""
    if ik_st != -1 and ik_ed != -1 and ik_ed > ik_st:
        ikcfg_text = gzip.decompress(kdata[ik_st + 8 : ik_ed]).decode("utf-8", "replace")

    root_hits = {}
    for kw in (b"KernelSU", b"ksu_", b"susfs", b"SUSFS", b"BakaSU", b"ReSukiSU"):
        c = len(re.findall(kw, kdata))
        if c:
            root_hits[kw.decode()] = c

    return {
        "kernel_size": ksz,
        "ramdisk_size": rsz,
        "header_size": hsz,
        "linux_version": linux_ver,
        "ikcfg_text": ikcfg_text,
        "root_hits": root_hits,
    }


def fetch_json(url: str, timeout: int = 20) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def check_lineage_sublevel(makefile_url: str = DEFAULT_LOS_MAKEFILE) -> str:
    try:
        req = urllib.request.Request(makefile_url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=15) as resp:
            txt = resp.read(512).decode("ascii", "replace")
        vals = {}
        for line in txt.splitlines():
            m = re.match(r"^(VERSION|PATCHLEVEL|SUBLEVEL)\s*=\s*(\d+)", line)
            if m:
                vals[m.group(1)] = m.group(2)
        if all(k in vals for k in ("VERSION", "PATCHLEVEL", "SUBLEVEL")):
            return f"{vals['VERSION']}.{vals['PATCHLEVEL']}.{vals['SUBLEVEL']}"
    except Exception:
        pass
    return ""


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Extract kernel .config, 100% .ko required vmlinux CRCs, and metadata from an A/B OTA ROM ZIP (local or HTTP Range)."
    )
    ap.add_argument("rom_source", nargs="?", default="", help="Local ZIP path or direct https:// URL (omit with --from-ota)")
    ap.add_argument(
        "--from-ota",
        nargs="?",
        const=DEFAULT_OTA_JSON,
        default="",
        help=f"Resolve latest ROM automatically from OTA JSON (default: {DEFAULT_OTA_JSON})",
    )
    ap.add_argument("--force-remote", action="store_true", help="Ignore local Downloads cache and force HTTP Range streaming")
    ap.add_argument("--out-config", default="", help="Output path for extracted kernel .config (default auto with --from-ota)")
    ap.add_argument("--out-crc", default="", help="Output path for compact required vmlinux CRCs JSON (default auto with --from-ota)")
    ap.add_argument(
        "--dump-imgs",
        default="",
        help="Optional dir to also dump boot, init_boot, dtbo, vbmeta, vendor_boot, recovery images",
    )
    ap.add_argument("--tmp-dir", default="", help="Optional temp dir (recommended on a drive with >200MB free)")
    ap.add_argument("--summary-json", default="", help="Optional path to write machine-readable extraction summary JSON")
    args = ap.parse_args()

    ota_info = {}
    rom_name = ""
    is_remote = False
    source = args.rom_source

    if args.from_ota:
        print(f"[0/4] Querying OTA manifest: {args.from_ota}")
        j = fetch_json(args.from_ota)
        entry = j["response"][0] if "response" in j and j["response"] else j
        ota_info = entry
        rom_name = entry["filename"]
        dl_url = entry["download"]
        exp_size = int(entry.get("size", 0))
        print(f"  Latest OTA filename : {rom_name}")
        print(f"  OTA size / sha256   : {exp_size} bytes / {entry.get('sha256', '')}")
        # Check local Downloads cache first unless --force-remote
        local_candidate = os.path.join(os.path.expanduser("~"), "Downloads", rom_name)
        if not args.force_remote and os.path.isfile(local_candidate) and (exp_size == 0 or os.path.getsize(local_candidate) == exp_size):
            print(f"  Using local cached ZIP: {local_candidate}")
            source = local_candidate
            is_remote = False
        else:
            print("  Streaming required partitions remotely via HTTP 206 Range GETs (no full 5 GB download)...")
            source = dl_url
            is_remote = True
    elif source.startswith(("http://", "https://")):
        is_remote = True
        rom_name = os.path.basename(source.split("?")[0].rstrip("/").removesuffix("/download")) or "remote_rom.zip"
    elif source:
        source = os.path.abspath(source)
        if not os.path.isfile(source):
            print(f"ERROR: ROM ZIP not found: {source}", file=sys.stderr)
            return 1
        rom_name = os.path.basename(source)
    else:
        ap.error("Provide rom_source (path or URL) or --from-ota")

    m_date = re.search(r"(\d{8})", rom_name)
    date_tag = m_date.group(1) if m_date else "latest"
    out_config = args.out_config or os.path.join("configs", f"evo_{date_tag}.config")
    out_crc = args.out_crc or os.path.join("data", f"evo_{date_tag}_required_crcs.json")

    want_parts = {"boot", "init_boot", "vendor_boot", "vendor_dlkm", "system_dlkm"}
    if args.dump_imgs:
        want_parts.update({"dtbo", "vbmeta", "recovery"})

    print(f"[1/4] Parsing payload.bin from {rom_name} ({'HTTP Range' if is_remote else 'local file'})...")
    if is_remote:
        fp = RemoteRangeReader(source)
    else:
        fp = open(source, "rb")

    try:
        parts, all_parts, meta = extract_partitions(fp, want_parts, is_remote=is_remote)
        if is_remote:
            mb = fp.total_bytes_fetched / (1024 * 1024)
            print(f"  Remote HTTP Range stats: {mb:.1f} MB fetched in {fp.request_count} requests (out of {fp.size / (1024**3):.2f} GB ZIP)")
    finally:
        fp.close()

    print(f"  Total partitions in payload: {len(all_parts)}")
    for mk in ("post-build", "post-security-patch-level", "post-sdk-level", "pre-device", "oplus-firmware-version"):
        if mk in meta:
            print(f"  metadata[{mk}] = {meta[mk]}")

    if args.dump_imgs:
        os.makedirs(args.dump_imgs, exist_ok=True)
        for pname in ("boot", "init_boot", "dtbo", "vbmeta", "vendor_boot", "recovery"):
            if pname in parts:
                dst = os.path.join(args.dump_imgs, f"{pname}.img")
                with open(dst, "wb") as f:
                    f.write(parts[pname])
                print(f"  dumped {dst} ({len(parts[pname])} bytes)")

    print("[2/4] Inspecting boot & init_boot...")
    binfo = inspect_boot_kernel(parts["boot"])
    print(f"  boot kernel_size={binfo['kernel_size']} ramdisk_size={binfo['ramdisk_size']}")
    print(f"  Linux version: {binfo['linux_version'][:140]}")
    if binfo["root_hits"]:
        print(f"  WARNING: boot already contains KSU/SUSFS markers: {binfo['root_hits']}")
    else:
        print("  boot root markers: CLEAN (0 hits)")

    cc_text = ""
    clang_rev = ""
    module_sig_force = False
    if not binfo["ikcfg_text"]:
        print("  WARNING: IKCFG not found in boot! Workflow must fall back to LineageOS defconfigs.")
    else:
        os.makedirs(os.path.dirname(os.path.abspath(out_config)), exist_ok=True)
        with open(out_config, "w", encoding="utf-8", newline="\n") as f:
            f.write(binfo["ikcfg_text"])
        cfg_lines = binfo["ikcfg_text"].splitlines()
        print(f"  Saved IKCFG ({len(cfg_lines)} lines) -> {out_config}")
        for l in cfg_lines:
            if l.startswith("CONFIG_CC_VERSION_TEXT="):
                cc_text = l.split("=", 1)[1].strip('"')
                mr = re.search(r"based on (r\d+[a-z]?)", cc_text)
                clang_rev = mr.group(1) if mr else ""
            elif l == "CONFIG_MODULE_SIG_FORCE=y":
                module_sig_force = True
            if any(pat in l for pat in ("CONFIG_CC_VERSION_TEXT=", "CONFIG_LOCALVERSION=", "CONFIG_MODVERSIONS=", "CONFIG_MODULE_SIG_FORCE", "CONFIG_PAHOLE_VERSION=")):
                print(f"    {l}")

    susp_init = []
    if "init_boot" in parts:
        ib = parts["init_boot"]
        _, _, ib_rsz, _, ib_hsz = struct.unpack_from("<8sIIII", ib, 0)
        ib_off = ((ib_hsz + 4095) // 4096) * 4096
        ib_ram = ib[ib_off : ib_off + ib_rsz]
        if ib_ram[:4] == b"\x02\x21\x4c\x18":
            ib_entries = parse_cpio(decompress_lz4_legacy(ib_ram))
            susp_init = [n for n, _, _ in ib_entries if any(k in n.lower() for k in ("ksu", "magisk", "apatch"))]
            print(f"  init_boot cpio entries: {len(ib_entries)}, suspicious filenames: {susp_init}")

    print("[3/4] Extracting all .ko __versions CRCs & __ksymtab_strings...")
    all_syms: dict[str, set[int]] = {}
    sym_modules: dict[str, list[str]] = {}
    ko_exports: set[str] = set()
    vermagics: set[str] = set()
    counts = {"vendor_boot": 0, "vendor_dlkm": 0, "system_dlkm": 0}

    vb = parts["vendor_boot"]
    _, _, page_size, _, _, vramdisk_sz = struct.unpack_from("<8sIIIII", vb, 0)
    hdr_sz = struct.unpack_from("<I", vb, 2116)[0]
    roff = ((hdr_sz + page_size - 1) // page_size) * page_size
    vram = vb[roff : roff + vramdisk_sz]
    pos = 0
    while True:
        idx = vram.find(b"\x02\x21\x4c\x18", pos)
        if idx == -1:
            break
        try:
            for n, _, fdata in parse_cpio(decompress_lz4_legacy(vram[idx:])):
                if n.endswith(".ko"):
                    _, vm, vers, exps = parse_elf_info(fdata)
                    if vers:
                        counts["vendor_boot"] += 1
                        if vm:
                            vermagics.add(vm)
                        ko_exports.update(exps)
                        label = f"vendor_boot/{os.path.basename(n)}"
                        for k, v in vers.items():
                            all_syms.setdefault(k, set()).add(v)
                            sym_modules.setdefault(k, []).append(label)
        except Exception:
            pass
        pos = idx + 4

    tmp_base = args.tmp_dir if args.tmp_dir else tempfile.mkdtemp(prefix="evo_erofs_")
    created_tmp = not bool(args.tmp_dir)
    os.makedirs(tmp_base, exist_ok=True)
    try:
        for pname in ("vendor_dlkm", "system_dlkm"):
            if pname in parts:
                with open(os.path.join(tmp_base, f"{pname}.img"), "wb") as f:
                    f.write(parts[pname])
        helper_py = os.path.join(tmp_base, "scan_erofs.py")
        with open(helper_py, "w", encoding="utf-8", newline="\n") as f:
            f.write(LINUX_EROFS_HELPER)

        if platform.system() == "Windows":
            wsl_dir = win_to_wsl_path(tmp_base)
            cmd = ["wsl.exe", "-u", "root", "--", "timeout", "90", "python3", f"{wsl_dir}/scan_erofs.py", wsl_dir]
        else:
            cmd = ["timeout", "90", "python3", helper_py, tmp_base]

        r = subprocess.run(cmd, capture_output=True, text=True, timeout=100)
        if r.returncode != 0:
            print(f"ERROR scanning EROFS partitions (rc={r.returncode}):\n{r.stderr}", file=sys.stderr)
            return 2

        wdata = json.load(open(os.path.join(tmp_base, "erofs_result.json"), encoding="utf-8"))
        for pname in ("vendor_dlkm", "system_dlkm"):
            counts[pname] = wdata["counts"].get(pname, 0)
        vermagics.update(wdata["vermagics"])
        ko_exports.update(wdata["ko_exports"])
        for k, vs in wdata["syms"].items():
            all_syms.setdefault(k, set()).update(vs)
        for k, mods in wdata["consumers"].items():
            sym_modules.setdefault(k, []).extend(mods)
    finally:
        if created_tmp:
            shutil.rmtree(tmp_base, ignore_errors=True)
        else:
            for fn in ("vendor_dlkm.img", "system_dlkm.img", "scan_erofs.py", "erofs_result.json"):
                fp_rm = os.path.join(tmp_base, fn)
                if os.path.exists(fp_rm):
                    os.remove(fp_rm)

    conflicts = {k: [f"0x{x:08x}" for x in v] for k, v in all_syms.items() if len(v) > 1}
    vmlinux_syms = {k: f"0x{next(iter(v)):08x}" for k, v in sorted(all_syms.items()) if k not in ko_exports}
    intermod_count = len(all_syms) - len(vmlinux_syms)

    sorted_vms = sorted(vermagics)
    uts_full = sorted_vms[0].split()[0] if sorted_vms else ""
    m_kver = re.match(r"^(\d+\.\d+\.\d+)(.*)$", uts_full)
    base_kver = m_kver.group(1) if m_kver else ""
    localver = m_kver.group(2) if m_kver else ""

    los_head_kver = check_lineage_sublevel()

    out_obj = {
        "source_rom": rom_name,
        "ota_sha256": ota_info.get("sha256", ""),
        "post_build": meta.get("post-build", ""),
        "base_kver": base_kver,
        "localversion": localver,
        "clang_rev": clang_rev,
        "module_sig_force": module_sig_force,
        "vermagics": sorted_vms,
        "module_counts": counts,
        "total_modules": sum(counts.values()),
        "vmlinux_required_count": len(vmlinux_syms),
        "intermodule_count": intermod_count,
        "conflicts": conflicts,
        "vmlinux_required_symbols": vmlinux_syms,
        "sample_consumers": {k: sorted(set(sym_modules[k]))[:5] for k in sorted(vmlinux_syms.keys())},
    }
    os.makedirs(os.path.dirname(os.path.abspath(out_crc)), exist_ok=True)
    with open(out_crc, "w", encoding="utf-8", newline="\n") as f:
        json.dump(out_obj, f, separators=(",", ":"))

    def safe_rel(p: str) -> str:
        try:
            return os.path.relpath(p).replace(os.sep, "/")
        except ValueError:
            return p.replace(os.sep, "/")

    summary = {
        "source_rom": rom_name,
        "date_tag": date_tag,
        "ota_sha256": ota_info.get("sha256", ""),
        "ota_download": ota_info.get("download", ""),
        "post_build": meta.get("post-build", ""),
        "post_security_patch": meta.get("post-security-patch-level", ""),
        "post_sdk_level": meta.get("post-sdk-level", ""),
        "boot_root_hits": binfo["root_hits"],
        "init_boot_suspicious": susp_init,
        "module_sig_force": module_sig_force,
        "base_kver": base_kver,
        "lineage_head_kver": los_head_kver,
        "sublevel_match": bool(base_kver and los_head_kver and base_kver == los_head_kver),
        "localversion": localver,
        "uts_release": uts_full,
        "clang_rev": clang_rev,
        "total_modules": sum(counts.values()),
        "module_counts": counts,
        "vmlinux_required_count": len(vmlinux_syms),
        "config_path": safe_rel(out_config),
        "crc_json_path": safe_rel(out_crc),
    }
    if args.summary_json:
        with open(args.summary_json, "w", encoding="utf-8", newline="\n") as f:
            json.dump(summary, f, indent=2, ensure_ascii=False)

    print("[4/4] Done!")
    print(f"  Total .ko modules     : {sum(counts.values())} {counts}")
    print(f"  Required vmlinux syms : {len(vmlinux_syms)} (inter-module: {intermod_count}, conflicts: {len(conflicts)})")
    print(f"  Target UTS_RELEASE    : {uts_full}")
    print(f"  Resolved base_kver    : {base_kver} (LineageOS lineage-24.0 HEAD: {los_head_kver or 'unknown'})")
    print(f"  Resolved localversion : {localver}")
    print(f"  Resolved Clang rev    : {clang_rev or 'unknown'}")
    print(f"  Saved CRC JSON        : {out_crc} ({os.path.getsize(out_crc)} bytes)")
    if los_head_kver and base_kver and los_head_kver != base_kver:
        print(f"  WARNING: LineageOS HEAD ({los_head_kver}) != target ROM ({base_kver})! Pin -f kernel_ref=<40-char SHA>.")
    print("\nSuggested next step:")
    print(
        f"  python scripts/verify_crc.py --symvers <built_vmlinux.symvers> "
        f"--required \"{safe_rel(out_crc)}\" --uts <utsrelease.h> --out-dir out_verify"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
