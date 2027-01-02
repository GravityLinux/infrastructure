#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Extract Stage 2 (boot.bin) and recovery kernel/initramfs from a KIWI OS ZIP.

Writes boot.bin, boot.bin.gz, recovery-vmlinuz, recovery-initramfs.img, and
matching .sha256 files into --out (typically <serve>/boot) with zero external
dependencies (reads ext4 boot.img directly in Python).
"""
import argparse
import gzip
import hashlib
from pathlib import Path
import shutil
import struct
import tempfile
import zipfile


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_sha256(path: Path) -> str:
    digest = sha256_file(path)
    (path.parent / f"{path.name}.sha256").write_text(f"{digest}  {path.name}\n")
    return digest


def extract_from_ext4(img_path: Path, out_dir: Path) -> tuple[str, str]:
    with img_path.open("rb") as f:
        f.seek(1024)
        sb = f.read(1024)
        magic = struct.unpack_from("<H", sb, 0x38)[0]
        if magic != 0xEF53:
            raise ValueError(f"boot.img is not an ext4 filesystem (magic={hex(magic)})")
        inodes_per_group = struct.unpack_from("<I", sb, 0x28)[0]
        log_block_size = struct.unpack_from("<I", sb, 0x18)[0]
        block_size = 1024 << log_block_size
        inode_size = struct.unpack_from("<H", sb, 0x58)[0]
        desc_size = struct.unpack_from("<H", sb, 0xFE)[0] or 32
        feature_incompat = struct.unpack_from("<I", sb, 0x60)[0]
        is_64bit = bool(feature_incompat & 0x80)
        gdt_offset = block_size if block_size > 1024 else 2048

        def read_inode(ino: int) -> bytes:
            grp = (ino - 1) // inodes_per_group
            idx = (ino - 1) % inodes_per_group
            f.seek(gdt_offset + grp * desc_size)
            gd = f.read(desc_size)
            itable = struct.unpack_from("<I", gd, 8)[0]
            if is_64bit and desc_size >= 64:
                itable |= struct.unpack_from("<I", gd, 40)[0] << 32
            f.seek(itable * block_size + idx * inode_size)
            return f.read(inode_size)

        def inode_size_bytes(ino_buf: bytes) -> int:
            lo = struct.unpack_from("<I", ino_buf, 4)[0]
            hi = struct.unpack_from("<I", ino_buf, 0x6C)[0]
            return lo | (hi << 32)

        def iter_extents(node_buf: bytes):
            eh_magic, eh_entries, _eh_max, eh_depth = struct.unpack_from("<HHHH", node_buf, 0)
            if eh_magic != 0xF30A:
                raise ValueError(f"Unsupported ext4 extent header magic: {hex(eh_magic)}")
            if eh_depth == 0:
                for i in range(eh_entries):
                    ee_block, ee_len, ee_start_hi, ee_start_lo = struct.unpack_from("<IHHI", node_buf, 12 + i * 12)
                    uninit = ee_len > 32768
                    length = ee_len - 32768 if uninit else ee_len
                    phys = ee_start_lo | (ee_start_hi << 32)
                    yield (ee_block, length, phys, uninit)
            else:
                for i in range(eh_entries):
                    _ei_block, ei_leaf_lo, ei_leaf_hi = struct.unpack_from("<IIH", node_buf, 12 + i * 12)
                    leaf = ei_leaf_lo | (ei_leaf_hi << 32)
                    f.seek(leaf * block_size)
                    yield from iter_extents(f.read(block_size))

        def read_file_to(ino: int, dst_path: Path) -> None:
            ino_buf = read_inode(ino)
            size = inode_size_bytes(ino_buf)
            flags = struct.unpack_from("<I", ino_buf, 0x20)[0]
            if not (flags & 0x80000):
                raise ValueError(f"Inode {ino} does not use ext4 extents")
            extents = sorted(iter_extents(ino_buf[0x28:0x28 + 60]), key=lambda e: e[0])
            written = 0
            with dst_path.open("wb") as out:
                cur_block = 0
                for ee_block, length, phys, uninit in extents:
                    if ee_block > cur_block:
                        hole = min((ee_block - cur_block) * block_size, size - written)
                        out.write(b"\x00" * hole)
                        written += hole
                        cur_block = ee_block
                    to_copy = min(length * block_size, size - written)
                    if uninit:
                        out.write(b"\x00" * to_copy)
                    else:
                        f.seek(phys * block_size)
                        rem = to_copy
                        while rem > 0:
                            chunk = f.read(min(rem, 1024 * 1024))
                            if not chunk:
                                raise EOFError("Unexpected EOF reading boot.img")
                            out.write(chunk)
                            rem -= len(chunk)
                    written += to_copy
                    cur_block += length
                    if written >= size:
                        break
                if written < size:
                    out.write(b"\x00" * (size - written))

        root_ino = read_inode(2)
        root_size = inode_size_bytes(root_ino)
        dir_data = bytearray()
        for _ee_block, length, phys, _uninit in sorted(iter_extents(root_ino[0x28:0x28 + 60])):
            f.seek(phys * block_size)
            dir_data.extend(f.read(length * block_size))
        dir_bytes = bytes(dir_data[:root_size])

        entries: dict[str, int] = {}
        pos = 0
        while pos + 8 <= len(dir_bytes):
            e_ino, rec_len, name_len, _ftype = struct.unpack_from("<IHBB", dir_bytes, pos)
            if rec_len == 0:
                break
            if e_ino != 0:
                name = dir_bytes[pos + 8:pos + 8 + name_len].decode("utf-8", "replace")
                entries[name] = e_ino
            pos += rec_len

        vmlinuz_names = sorted(n for n in entries if n.startswith("vmlinuz-") and "rescue" not in n)
        initramfs_names = sorted(n for n in entries if n.startswith("initramfs-") and "rescue" not in n and n.endswith(".img"))
        if len(vmlinuz_names) != 1:
            raise ValueError(f"Expected 1 vmlinuz in boot.img, found {vmlinuz_names}")
        if len(initramfs_names) != 1:
            raise ValueError(f"Expected 1 initramfs in boot.img, found {initramfs_names}")

        read_file_to(entries[vmlinuz_names[0]], out_dir / "recovery-vmlinuz")
        read_file_to(entries[initramfs_names[0]], out_dir / "recovery-initramfs.img")
        return vmlinuz_names[0], initramfs_names[0]


def extract(zip_path: Path, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        boot_bin = out_dir / "boot.bin"
        with zf.open("esp/graviton/boot.bin") as src, boot_bin.open("wb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
        write_sha256(boot_bin)

        boot_gz = out_dir / "boot.bin.gz"
        with boot_bin.open("rb") as src, boot_gz.open("wb") as raw_dst:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw_dst, mtime=0, compresslevel=9) as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
        write_sha256(boot_gz)

        with tempfile.TemporaryDirectory() as td:
            boot_img = Path(td) / "boot.img"
            with zf.open("boot.img") as src, boot_img.open("wb") as dst:
                shutil.copyfileobj(src, dst, 4 * 1024 * 1024)
            vmlinuz_name, initramfs_name = extract_from_ext4(boot_img, out_dir)

    write_sha256(out_dir / "recovery-vmlinuz")
    write_sha256(out_dir / "recovery-initramfs.img")
    print(f"Extracted esp/graviton/boot.bin, {vmlinuz_name}, and {initramfs_name} -> {out_dir}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zip", type=Path, required=True, help="KIWI release ZIP (e.g. serve/os/gravity-44-kde-*.zip)")
    parser.add_argument("--out", type=Path, required=True, help="Output boot directory (e.g. serve/boot)")
    args = parser.parse_args()
    extract(args.zip, args.out)


if __name__ == "__main__":
    main()
