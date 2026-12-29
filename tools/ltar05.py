#!/usr/bin/env python3
"""LTAR v3 (.arch05) reader/writer for Middle-earth: Shadow of Mordor.

Verified against gamefiles/ref/mordorformats/MordorFormats/LTAR/*.cs and
gamefiles/recon/Src__waldo_1.bms (QuickBMS).

CLI:
  python3 tools/ltar05.py info    ARCHIVE [--json]
  python3 tools/ltar05.py list    ARCHIVE [--json]
  python3 tools/ltar05.py find    ARCHIVE PATTERN [--json]
  python3 tools/ltar05.py extract ARCHIVE OUTDIR [--filter SUBSTR]
  python3 tools/ltar05.py replace IN OUT --set TARGET=FILE [--set ...]
                                  [--recompress-all] [--json]

TARGET in --set is a full archive path (e.g. globalbundles/globalresources_en.embb)
or a unique basename (e.g. globalresources_en.embb); '/' and '\\' both work.
IN and OUT may be the same path (written via temp file + rename).

Format (little-endian LTAR, version 3):
  0x00 char[4] "LTAR" ("RATL" = big-endian; read supported)
  0x04 i32 version = 3
  0x08 i32 paths_size
  0x0c i32 folder_count
  0x10 i32 file_count
  0x14 i32 unk14 = 1
  0x18 24 zero bytes
  0x30 path table, paths_size bytes; names are NUL-terminated, each padded to
       4 bytes; name offsets are relative to 0x30
  file entries, file_count * 32 bytes:
       i32 name_offset, i64 offset, i64 compressed_size, i64 size, i32 flags
  folder entries, folder_count * 16 bytes:
       i32 name_offset, i32 child_index, i32 next_sibling_index, i32 file_count
  file data at entry offsets; each file is a sequence of chunks:
       i32 compressed_chunk_size, i32 chunk_size
       zlib stream if compressed < chunk_size, else raw chunk bytes
       padded to 4 bytes relative to file start (writer uses 0x58)
       max chunk_size = 65536; flags observed = 9
"""
from __future__ import annotations

import argparse
import json
import os
import struct
import sys
import tempfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path

MAGIC_LE = b"LTAR"
MAGIC_BE = b"RATL"
HEADER_SIZE = 48
PATHS_OFFSET = 48
FILE_ENTRY_SIZE = 32
FOLDER_ENTRY_SIZE = 16
MAX_CHUNK = 65536
CHUNK_PAD = 0x58
SUPPORTED_VERSION = 3


class LtarError(ValueError):
    """Malformed archive or invalid operation."""


@dataclass
class LtarFileEntry:
    name: str
    name_offset: int
    offset: int
    compressed_size: int
    size: int
    flags: int
    raw: bytes | None = None
    data: bytes | None = None
    folder: str = ""
    index: int = 0

    @property
    def path(self) -> str:
        return f"{self.folder}\\{self.name}" if self.folder else self.name


@dataclass
class LtarFolderEntry:
    name: str
    name_offset: int
    child_index: int
    next_sibling_index: int
    file_count: int


@dataclass
class LtarArchive:
    version: int = SUPPORTED_VERSION
    big_endian: bool = False
    unk14: int = 1
    reserved24: bytes = b"\x00" * 24
    path_table: bytes = b""
    files: list[LtarFileEntry] = field(default_factory=list)
    folders: list[LtarFolderEntry] = field(default_factory=list)

    @property
    def endian(self) -> str:
        return ">" if self.big_endian else "<"


# ---------------------------------------------------------------------------
# chunk stream codec
# ---------------------------------------------------------------------------


def decode_chunks(raw: bytes, size: int, endian: str = "<") -> bytes:
    """Decode one file's chunk stream (with 4-byte relative alignment)."""
    if size < 0:
        raise LtarError(f"negative file size {size}")
    if size == 0:
        return b""
    out = bytearray()
    pos = 0
    read = 0
    while read < size:
        if pos + 8 > len(raw):
            raise LtarError(f"truncated chunk header at {pos} (need {size} bytes, got {read})")
        csize, usize = struct.unpack_from(endian + "ii", raw, pos)
        pos += 8
        if csize < 0 or usize < 0 or csize > MAX_CHUNK or usize > MAX_CHUNK:
            raise LtarError(f"invalid chunk header csize={csize} usize={usize}")
        if pos + csize > len(raw):
            raise LtarError(f"chunk data overruns stream: pos={pos} csize={csize} len={len(raw)}")
        chunk = raw[pos : pos + csize]
        pos += csize
        if csize >= usize:
            if csize != usize:
                raise LtarError(f"raw chunk csize {csize} != usize {usize}")
            out += chunk
        else:
            try:
                dec = zlib.decompress(chunk)
            except zlib.error as exc:
                raise LtarError(f"zlib decompress failed: {exc}") from exc
            if len(dec) != usize:
                raise LtarError(f"chunk decompressed to {len(dec)} bytes, expected {usize}")
            out += dec
        pos += (-pos) % 4  # align relative to file start
        read += usize
    if len(out) != size:
        raise LtarError(f"decoded size {len(out)} != declared size {size}")
    return bytes(out)


def encode_chunks(data: bytes, endian: str = "<", level: int = 9) -> bytes:
    """Encode a payload as LTAR v3 chunks (zlib, raw fallback, 0x58 padding)."""
    out = bytearray()
    for start in range(0, len(data), MAX_CHUNK):
        chunk = data[start : start + MAX_CHUNK]
        usize = len(chunk)
        comp = zlib.compress(chunk, level)
        if len(comp) >= usize:
            csize = usize
            payload = chunk
        else:
            csize = len(comp)
            payload = comp
        out += struct.pack(endian + "ii", csize, usize)
        out += payload
        out += bytes([CHUNK_PAD]) * ((-len(out)) % 4)
    return bytes(out)


# ---------------------------------------------------------------------------
# read
# ---------------------------------------------------------------------------


def _resolve_name(path_table: bytes, off: int, what: str) -> str:
    if off < 0 or off >= len(path_table):
        raise LtarError(f"{what}: name offset {off} outside path table ({len(path_table)} bytes)")
    end = path_table.find(b"\x00", off)
    if end < 0:
        raise LtarError(f"{what}: unterminated name at {off}")
    return path_table[off:end].decode("utf-8", errors="replace")


def assign_paths(archive: LtarArchive) -> None:
    """Attach folder/full path to each file by walking the folder tree."""
    if not archive.folders:
        if archive.files:
            raise LtarError("archive has files but no folders")
        return
    cursor = 0
    visited: set[int] = set()
    order: list[int] = []

    def dfs(idx: int) -> None:
        nonlocal cursor
        if idx in visited:
            raise LtarError(f"folder cycle at index {idx}")
        if idx < 0 or idx >= len(archive.folders):
            raise LtarError(f"folder index {idx} out of range")
        visited.add(idx)
        order.append(idx)
        f = archive.folders[idx]
        if f.file_count < 0:
            raise LtarError(f"folder {idx}: negative file_count")
        if cursor + f.file_count > len(archive.files):
            raise LtarError(f"folder {idx}: file_count overruns file table")
        for e in archive.files[cursor : cursor + f.file_count]:
            e.folder = f.name
        cursor += f.file_count
        child = f.child_index
        while child != -1:
            if child < 0 or child >= len(archive.folders):
                raise LtarError(f"folder {idx}: bad child index {child}")
            dfs(child)
            child = archive.folders[child].next_sibling_index

    dfs(0)
    if cursor != len(archive.files):
        raise LtarError(
            f"folder tree accounts for {cursor} files but file_count is {len(archive.files)}"
        )
    if len(visited) != len(archive.folders):
        raise LtarError(
            f"folder tree visits {len(visited)} of {len(archive.folders)} folders"
        )
    for i, e in enumerate(archive.files):
        e.index = i


def read_archive_bytes(buf: bytes, load_data: bool = True) -> LtarArchive:
    if len(buf) < HEADER_SIZE:
        raise LtarError(f"archive too short ({len(buf)} bytes)")
    magic = buf[:4]
    if magic == MAGIC_LE:
        endian = "<"
        big = False
    elif magic == MAGIC_BE:
        endian = ">"
        big = True
    else:
        raise LtarError(f"bad magic {magic!r} (expected LTAR)")
    version, paths_size, folder_count, file_count, unk14 = struct.unpack_from(endian + "5i", buf, 4)
    if version != SUPPORTED_VERSION:
        raise LtarError(f"unsupported LTAR version {version} (only v{SUPPORTED_VERSION} supported)")
    if paths_size < 0 or folder_count < 0 or file_count < 0:
        raise LtarError(
            f"negative header field: paths={paths_size} folders={folder_count} files={file_count}"
        )
    reserved = buf[0x18:0x30]
    tables_start = PATHS_OFFSET + paths_size
    files_end = tables_start + file_count * FILE_ENTRY_SIZE
    folders_end = files_end + folder_count * FOLDER_ENTRY_SIZE
    if folders_end > len(buf):
        raise LtarError(
            f"tables end {folders_end} exceeds archive size {len(buf)}"
        )
    path_table = buf[PATHS_OFFSET:tables_start]
    archive = LtarArchive(
        version=version,
        big_endian=big,
        unk14=unk14,
        reserved24=reserved,
        path_table=path_table,
    )

    pos = tables_start
    for i in range(file_count):
        name_off, offset, csize, size, flags = struct.unpack_from(endian + "iqqqi", buf, pos)
        pos += FILE_ENTRY_SIZE
        if offset < 0 or csize < 0 or size < 0:
            raise LtarError(f"file entry {i}: negative offset/size")
        if offset + csize > len(buf):
            raise LtarError(
                f"file entry {i}: offset {offset}+csize {csize} exceeds archive size {len(buf)}"
            )
        if size > 0 and csize == 0:
            raise LtarError(f"file entry {i}: size {size} but compressed_size 0")
        raw = buf[offset : offset + csize]
        data = decode_chunks(raw, size, endian) if (load_data and size > 0) else (
            b"" if (load_data and size == 0) else None
        )
        archive.files.append(
            LtarFileEntry(
                name=_resolve_name(path_table, name_off, f"file entry {i}"),
                name_offset=name_off,
                offset=offset,
                compressed_size=csize,
                size=size,
                flags=flags,
                raw=raw,
                data=data,
                index=i,
            )
        )
    for i in range(folder_count):
        name_off, child, nxt, fcount = struct.unpack_from(endian + "iiii", buf, pos)
        pos += FOLDER_ENTRY_SIZE
        archive.folders.append(
            LtarFolderEntry(
                name=_resolve_name(path_table, name_off, f"folder entry {i}"),
                name_offset=name_off,
                child_index=child,
                next_sibling_index=nxt,
                file_count=fcount,
            )
        )
    assign_paths(archive)
    return archive


def read_archive(path: str | Path, load_data: bool = True) -> LtarArchive:
    return read_archive_bytes(Path(path).read_bytes(), load_data=load_data)


# ---------------------------------------------------------------------------
# write
# ---------------------------------------------------------------------------


def write_archive_bytes(
    archive: LtarArchive, recompress_all: bool = False, level: int = 9
) -> bytes:
    endian = archive.endian
    files = archive.files
    folders = archive.folders
    paths_size = len(archive.path_table)
    data_start = (
        HEADER_SIZE + paths_size + len(files) * FILE_ENTRY_SIZE + len(folders) * FOLDER_ENTRY_SIZE
    )

    # Decide raw stream + size + offset for each file, in table order.
    streams: list[bytes] = []
    sizes: list[int] = []
    offsets: list[int] = []
    pos = data_start
    for e in files:
        if e.data is None:
            if e.raw is None:
                raise LtarError(f"file {e.name!r}: neither data nor raw stream available")
            raw = e.raw
            size = e.size
        else:
            size = len(e.data)
            reuse = (
                not recompress_all
                and e.raw is not None
                and len(e.raw) == e.compressed_size
                and size == e.size
                and e.offset >= 0
            )
            raw = e.raw if reuse else encode_chunks(e.data, endian, level)
        streams.append(raw)
        sizes.append(size)
        offsets.append(pos)
        pos += len(raw)
    total_size = pos

    out = bytearray()
    magic = MAGIC_BE if archive.big_endian else MAGIC_LE
    out += struct.pack(
        endian + "4s5i",
        magic,
        archive.version,
        paths_size,
        len(folders),
        len(files),
        archive.unk14,
    )
    reserved = archive.reserved24 if len(archive.reserved24) == 24 else b"\x00" * 24
    out += reserved
    out += archive.path_table
    for e, off, raw, size in zip(files, offsets, streams, sizes):
        out += struct.pack(endian + "iqqqi", e.name_offset, off, len(raw), size, e.flags)
    for f in folders:
        out += struct.pack(
            endian + "iiii", f.name_offset, f.child_index, f.next_sibling_index, f.file_count
        )
    for raw in streams:
        out += raw
    assert len(out) == total_size, (len(out), total_size)

    # Keep archive objects consistent for callers/reporting.
    for e, off, raw, size in zip(files, offsets, streams, sizes):
        e.offset = off
        e.compressed_size = len(raw)
        e.size = size
        e.raw = raw
    return bytes(out)


def write_archive(path: str | Path, archive: LtarArchive, **kwargs) -> None:
    data = write_archive_bytes(archive, **kwargs)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


# ---------------------------------------------------------------------------
# building new archives (fixtures)
# ---------------------------------------------------------------------------


class _Node:
    __slots__ = ("name", "files", "children")

    def __init__(self, name: str):
        self.name = name
        self.files: list[tuple[str, bytes, int]] = []
        self.children: dict[str, "_Node"] = {}


def normalize_archive_path(path: str) -> str:
    p = path.replace("/", "\\").strip("\\")
    parts = [part for part in p.split("\\") if part]
    if not parts or any(part in (".", "..") for part in parts):
        raise LtarError(f"invalid archive path {path!r}")
    return "\\".join(parts)


def build_archive(entries: list[tuple], version: int = SUPPORTED_VERSION) -> LtarArchive:
    """Build a fresh little-endian LTAR v3 archive model.

    entries: list of (path, data) or (path, data, flags); flags default 9.
    """
    if version != SUPPORTED_VERSION:
        raise LtarError("only LTAR v3 can be built")
    root = _Node("")
    seen_paths: set[str] = set()
    for ent in entries:
        if len(ent) == 2:
            path, data = ent
            flags = 9
        else:
            path, data, flags = ent
        norm = normalize_archive_path(path)
        low = norm.lower()
        if low in seen_paths:
            raise LtarError(f"duplicate archive path {norm!r}")
        seen_paths.add(low)
        parts = norm.split("\\")
        node = root
        for i in range(len(parts) - 1):
            key = parts[i].lower()
            if key not in node.children:
                child_name = "\\".join(parts[: i + 1])
                node.children[key] = _Node(child_name)
            node = node.children[key]
        node.files.append((parts[-1], bytes(data), int(flags)))

    # Path table: root name "", root files, then folders pre-order with their files.
    path_table = bytearray()
    name_offsets: dict[str, int] = {}

    def add_name(name: str) -> int:
        if name in name_offsets:
            return name_offsets[name]
        off = len(path_table)
        name_offsets[name] = off
        path_table.extend(name.encode("utf-8") + b"\x00")
        path_table.extend(b"\x00" * ((-len(path_table)) % 4))
        return off

    def write_names(node: _Node) -> None:
        add_name(node.name)
        for fname, _, _ in node.files:
            add_name(fname)
        for child in node.children.values():
            write_names(child)

    write_names(root)

    # Folders in pre-order; compute child / next-sibling links.
    folder_entries: list[LtarFolderEntry] = []

    def add_folder(node: _Node) -> int:
        idx = len(folder_entries)
        fe = LtarFolderEntry(
            name=node.name,
            name_offset=name_offsets[node.name],
            child_index=-1,
            next_sibling_index=-1,
            file_count=len(node.files),
        )
        folder_entries.append(fe)
        child_ids = [add_folder(child) for child in node.children.values()]
        if child_ids:
            fe.child_index = child_ids[0]
            for a, b in zip(child_ids, child_ids[1:]):
                folder_entries[a].next_sibling_index = b
        return idx

    add_folder(root)

    # Files in DFS folder order (root files first, then children pre-order).
    file_entries: list[LtarFileEntry] = []

    def collect_files(node: _Node) -> None:
        for fname, data, flags in node.files:
            file_entries.append(
                LtarFileEntry(
                    name=fname,
                    name_offset=name_offsets[fname],
                    offset=0,
                    compressed_size=0,
                    size=len(data),
                    flags=flags,
                    raw=None,
                    data=data,
                )
            )
        for child in node.children.values():
            collect_files(child)

    collect_files(root)

    archive = LtarArchive(
        version=version,
        big_endian=False,
        unk14=1,
        reserved24=b"\x00" * 24,
        path_table=bytes(path_table),
        files=file_entries,
        folders=folder_entries,
    )
    assign_paths(archive)
    return archive


def build_archive_bytes(entries: list[tuple]) -> bytes:
    return write_archive_bytes(build_archive(entries))


# ---------------------------------------------------------------------------
# queries / replacement / extraction
# ---------------------------------------------------------------------------


def _norm_query(target: str) -> str:
    return target.replace("/", "\\").strip("\\").lower()


def find_entries(archive: LtarArchive, target: str, substring: bool = False) -> list[LtarFileEntry]:
    """Match by exact full path first, else by basename; optional substring."""
    t = _norm_query(target)
    if not substring:
        exact = [e for e in archive.files if e.path.lower() == t]
        if exact:
            return exact
    if "\\" not in t:
        base = [e for e in archive.files if e.name.lower() == t]
        if base:
            return base
    if substring:
        return [e for e in archive.files if t in e.path.lower()]
    return []


def entry_bytes(entry: LtarFileEntry, endian: str = "<") -> bytes:
    if entry.data is not None:
        return entry.data
    if entry.raw is None:
        raise LtarError(f"file {entry.path!r}: no data")
    return decode_chunks(entry.raw, entry.size, endian)


def replace_entries(
    archive: LtarArchive, specs: list[tuple[str, bytes]]
) -> list[dict]:
    """Replace entry payloads in memory. Returns a report per replacement."""
    report = []
    replaced_indices: set[int] = set()
    for target, newdata in specs:
        matches = find_entries(archive, target)
        if not matches:
            raise LtarError(f"target {target!r} not found in archive")
        if len(matches) > 1:
            paths = [e.path for e in matches]
            raise LtarError(f"target {target!r} is ambiguous: {paths}")
        e = matches[0]
        if e.index in replaced_indices:
            raise LtarError(f"target {target!r} matches {e.path!r} which was already replaced")
        replaced_indices.add(e.index)
        old = {
            "old_size": e.size,
            "old_compressed_size": e.compressed_size,
            "old_offset": e.offset,
        }
        e.data = bytes(newdata)
        e.size = len(newdata)
        e.raw = None
        report.append({"target": target, "path": e.path, **old, "new_size": len(newdata)})
    return report


def extract_archive(archive: LtarArchive, outdir: Path, filt: str | None = None) -> list[Path]:
    outdir = outdir.resolve()
    written = []
    endian = archive.endian
    for e in archive.files:
        if filt and filt.lower() not in e.path.lower():
            continue
        rel_parts = [p for p in e.path.replace("\\", "/").split("/") if p]
        if not rel_parts or any(p in (".", "..") for p in rel_parts) or ":" in rel_parts[0]:
            raise LtarError(f"unsafe entry path {e.path!r}")
        dest = outdir.joinpath(*rel_parts)
        resolved = dest.resolve()
        if os.path.commonpath([str(outdir), str(resolved)]) != str(outdir):
            raise LtarError(f"entry path escapes output dir: {e.path!r}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(entry_bytes(e, endian))
        written.append(dest)
    return written


def archive_info(archive: LtarArchive) -> dict:
    return {
        "version": archive.version,
        "big_endian": archive.big_endian,
        "unk14": archive.unk14,
        "paths_bytes": len(archive.path_table),
        "file_count": len(archive.files),
        "folder_count": len(archive.folders),
        "total_file_size": sum(e.size for e in archive.files),
        "total_compressed_size": sum(e.compressed_size for e in archive.files),
    }


def entry_info(entry: LtarFileEntry) -> dict:
    return {
        "path": entry.path,
        "folder": entry.folder,
        "name": entry.name,
        "size": entry.size,
        "compressed_size": entry.compressed_size,
        "offset": entry.offset,
        "flags": entry.flags,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _cmd_info(args) -> int:
    a = read_archive(args.archive, load_data=False)
    info = archive_info(a)
    if args.json:
        print(json.dumps(info, indent=2))
    else:
        print(
            f"archive: {args.archive} version={info['version']} "
            f"files={info['file_count']} folders={info['folder_count']} "
            f"paths_bytes={info['paths_bytes']} "
            f"uncompressed={info['total_file_size']} compressed={info['total_compressed_size']}"
        )
    return 0


def _cmd_list(args) -> int:
    a = read_archive(args.archive, load_data=False)
    rows = [entry_info(e) for e in a.files]
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        for r in rows:
            print(
                f"{r['path']}\t{r['size']}\t{r['compressed_size']}\t{r['offset']}\t{r['flags']}"
            )
    return 0


def _cmd_find(args) -> int:
    a = read_archive(args.archive, load_data=False)
    matches = find_entries(a, args.pattern, substring=True)
    rows = [entry_info(e) for e in matches]
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        for r in rows:
            print(f"{r['path']}\t{r['size']}\t{r['compressed_size']}")
    return 0 if matches else 1


def _cmd_extract(args) -> int:
    a = read_archive(args.archive, load_data=True)
    written = extract_archive(a, Path(args.outdir), args.filter)
    print(json.dumps({"archive": args.archive, "extracted": len(written), "outdir": args.outdir}))
    return 0


def _cmd_replace(args) -> int:
    specs: list[tuple[str, bytes]] = []
    for item in args.set:
        if "=" not in item:
            raise LtarError(f"--set expects TARGET=FILE, got {item!r}")
        target, fpath = item.split("=", 1)
        specs.append((target, Path(fpath).read_bytes()))
    if not specs:
        raise LtarError("at least one --set TARGET=FILE is required")
    src = Path(args.input)
    dst = Path(args.output)
    archive = read_archive(src, load_data=False)
    old_raw = {e.index: e.raw for e in archive.files}
    old_meta = {e.index: (e.path, e.size, e.compressed_size, e.flags) for e in archive.files}
    report = replace_entries(archive, specs)
    data = write_archive_bytes(archive, recompress_all=args.recompress_all)

    # Verify by re-reading the bytes we are about to write.
    check = read_archive_bytes(data, load_data=False)
    for entry in check.files:
        meta = old_meta[entry.index]
        if meta[0] != entry.path or meta[3] != entry.flags:
            raise LtarError(f"verification failed: entry {entry.index} metadata changed")
        if entry.raw == old_raw[entry.index]:
            if entry.size != meta[1] or entry.compressed_size != meta[2]:
                raise LtarError(f"verification failed: untouched entry {entry.path!r} changed")
    replaced_paths = {r["path"] for r in report}
    for r, (_, want) in zip(report, specs):
        m = [e for e in check.files if e.path == r["path"]]
        assert len(m) == 1
        got = decode_chunks(m[0].raw, m[0].size, check.endian)
        if got != want:
            raise LtarError(f"verification failed: replaced entry {r['path']!r} mismatch")
        r["new_compressed_size"] = m[0].compressed_size
        r["new_offset"] = m[0].offset
    for entry in check.files:
        if entry.path in replaced_paths:
            continue
        if not args.recompress_all:
            if entry.raw != old_raw[entry.index]:
                raise LtarError(
                    f"verification failed: untouched entry {entry.path!r} raw stream changed"
                )
        else:
            old_size = old_meta[entry.index][1]
            a = decode_chunks(old_raw[entry.index], old_size, "<")
            b = decode_chunks(entry.raw, entry.size, check.endian)
            if a != b:
                raise LtarError(
                    f"verification failed: untouched entry {entry.path!r} data changed"
                )

    _write_atomic(dst, data)
    out = {
        "input": str(src),
        "output": str(dst),
        "output_bytes": len(data),
        "replaced": report,
    }
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        for r in report:
            print(
                f"replaced {r['path']}: {r['old_size']} -> {r['new_size']} bytes "
                f"(compressed {r['old_compressed_size']} -> {r['new_compressed_size']})"
            )
        print(f"wrote {dst} ({len(data)} bytes)")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="LTAR v3 (.arch05) reader/writer")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("info", help="print archive header summary")
    sp.add_argument("archive")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_info)

    sp = sub.add_parser("list", help="list file entries")
    sp.add_argument("archive")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_list)

    sp = sub.add_parser("find", help="find entries by path substring/basename")
    sp.add_argument("archive")
    sp.add_argument("pattern")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_find)

    sp = sub.add_parser("extract", help="extract entries to a directory")
    sp.add_argument("archive")
    sp.add_argument("outdir")
    sp.add_argument("--filter", help="only paths containing this substring")
    sp.set_defaults(func=_cmd_extract)

    sp = sub.add_parser("replace", help="replace entry payloads and write a new archive")
    sp.add_argument("input")
    sp.add_argument("output")
    sp.add_argument("--set", action="append", default=[], metavar="TARGET=FILE")
    sp.add_argument("--recompress-all", action="store_true")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_replace)
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (OSError, LtarError, zlib.error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
