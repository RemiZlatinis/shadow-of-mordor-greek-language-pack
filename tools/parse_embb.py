#!/usr/bin/env python3
"""Parse Shadow of Mordor `.embb` bundles (BNDL v4 wrapper + SKDB v9 strings).

Usage:
  python3 tools/parse_embb.py FILE [--json OUT.json] [--jsonl OUT.jsonl]
                                   [--tsv OUT.tsv] [--keys keys.tsv] [--quiet]

Formats (verified against gamefiles/recon/*.embb):
  BNDL v4 (little-endian):
    0x00 char[4] "BNDL"
    0x04 u32 version = 4
    0x08 u32 type_offset      (relative to 0x1c)
    0x0c u32 after_type_off   (relative to 0x1c; type block end)
    0x10 u32 0
    0x14 u32 0
    0x18 u32 file_count (1 in these bundles)
    0x1c path cstring (e.g. "database\\string\\english\\string.strdb")
         padded to 4 with NULs
         + type_offset: bundle type cstring ("Global", "Interface")
         padded to 4 with NULs
         + after_type_off: u32 0
         + after_type_off + 4: u32 payload_size
         + after_type_off + 8: payload
  SKDB v9 (little-endian):
    0x00 char[4] "SKDB"
    0x04 u32 version = 9
    0x08 u32 index_offset (0x1c)
    0x0c u32 index_count
    0x10 u32 index2_count (0)
    0x14 u32 string_char_count (UTF-16 code units, not bytes)
    0x18 u32 trailing_size (0)
    0x1c {u32 key_hash, u32 char_index}[index_count] sorted by key_hash
         {u32 key_hash, u32 char_index}[index2_count]
         UTF-16LE string space, string_char_count code units,
         each string NUL-terminated; char_index is in code units

Library API: parse_bndl(data) -> dict, parse_skdb(payload) -> dict,
             parse_embb(data) -> dict, load_embb(path) -> dict.
"""
from __future__ import annotations

import argparse
import json
import struct
import sys
from pathlib import Path

BNDL_MAGIC = b"BNDL"
SKDB_MAGIC = b"SKDB"
BNDL_VERSION = 4
SKDB_VERSION = 9
BNDL_FIXED = 0x1C
SKDB_FIXED = 0x1C


class FormatError(ValueError):
    """Raised when an .embb / BNDL / SKDB buffer is malformed."""


def _cstring(buf: bytes, off: int, limit: int | None = None, what: str = "string") -> tuple[str, int]:
    end_limit = len(buf) if limit is None else limit
    if off < 0 or off >= end_limit:
        raise FormatError(f"{what}: offset {off:#x} out of bounds (limit {end_limit:#x})")
    end = buf.find(b"\x00", off, end_limit)
    if end < 0:
        raise FormatError(f"{what}: unterminated at {off:#x}")
    try:
        return buf[off:end].decode("utf-8"), end
    except UnicodeDecodeError as exc:
        raise FormatError(f"{what}: invalid UTF-8 at {off:#x}: {exc}") from exc


def parse_bndl(data: bytes) -> dict:
    """Parse a BNDL v4 wrapper. Returns header fields plus raw payload bytes."""
    if len(data) < BNDL_FIXED:
        raise FormatError(f"BNDL: file too short ({len(data)} bytes)")
    magic, version, type_off, after_type, unk10, unk14, count = struct.unpack_from("<4s6I", data, 0)
    if magic != BNDL_MAGIC:
        raise FormatError(f"BNDL: bad magic {magic!r}")
    if version != BNDL_VERSION:
        raise FormatError(f"BNDL: unsupported version {version} (expected {BNDL_VERSION})")
    if count < 1:
        raise FormatError(f"BNDL: file_count={count}")
    if count != 1:
        raise FormatError(f"BNDL: multi-file bundle not supported (file_count={count})")

    path, path_end = _cstring(data, BNDL_FIXED, what="BNDL path")
    path_len = path_end + 1 - BNDL_FIXED
    if type_off < path_len:
        raise FormatError(f"BNDL: type_offset {type_off} overlaps path (len {path_len})")
    if type_off % 4:
        raise FormatError(f"BNDL: type_offset {type_off} not 4-aligned")
    type_start = BNDL_FIXED + type_off
    bundle_type, type_end = _cstring(data, type_start, what="BNDL bundle type")
    type_len = type_end + 1 - type_start
    if after_type < type_off + type_len:
        raise FormatError(f"BNDL: after_type {after_type} overlaps bundle type")
    size_off = BNDL_FIXED + after_type + 4
    payload_off = BNDL_FIXED + after_type + 8
    if payload_off > len(data) or size_off + 4 > len(data):
        raise FormatError(
            f"BNDL: header size {payload_off} exceeds file size {len(data)}"
        )
    (payload_size,) = struct.unpack_from("<I", data, size_off)
    if payload_off + payload_size > len(data):
        raise FormatError(
            f"BNDL: payload {payload_off:#x}+{payload_size} exceeds file size {len(data)}"
        )
    return {
        "magic": "BNDL",
        "version": version,
        "type_offset": type_off,
        "after_type_offset": after_type,
        "unk10": unk10,
        "unk14": unk14,
        "file_count": count,
        "path": path,
        "bundle_type": bundle_type,
        "reserved_u32": struct.unpack_from("<I", data, BNDL_FIXED + after_type)[0],
        "payload_size": payload_size,
        "payload_offset": payload_off,
        "header_size": payload_off,
        "trailing_bytes": len(data) - (payload_off + payload_size),
        "payload": data[payload_off : payload_off + payload_size],
    }


def parse_skdb(payload: bytes) -> dict:
    """Parse an SKDB v9 string table (the raw payload inside the BNDL wrapper)."""
    if len(payload) < SKDB_FIXED:
        raise FormatError(f"SKDB: payload too short ({len(payload)} bytes)")
    magic, version, index_off, index_count, index2_count, str_chars, trailing = struct.unpack_from(
        "<4s6I", payload, 0
    )
    if magic != SKDB_MAGIC:
        raise FormatError(f"SKDB: bad magic {magic!r}")
    if version != SKDB_VERSION:
        raise FormatError(f"SKDB: unsupported version {version} (expected {SKDB_VERSION})")
    if index_off < SKDB_FIXED:
        raise FormatError(f"SKDB: index_offset {index_off} overlaps header")
    idx1_end = index_off + index_count * 8
    idx2_end = idx1_end + index2_count * 8
    str_bytes = str_chars * 2
    str_base = idx2_end
    trailing_off = str_base + str_bytes
    total_expected = trailing_off + trailing
    if total_expected > len(payload):
        raise FormatError(
            f"SKDB: declared size {total_expected} exceeds payload size {len(payload)}"
        )

    def read_index(off: int, n: int) -> list[tuple[int, int]]:
        out = []
        for i in range(n):
            out.append(struct.unpack_from("<II", payload, off + i * 8))
        return out

    raw_index = read_index(index_off, index_count)
    raw_index2 = read_index(idx1_end, index2_count) if index2_count else []
    raw_strings = payload[str_base:trailing_off]

    def string_bounds(ci: int) -> tuple[int, int]:
        if ci >= str_chars:
            raise FormatError(f"SKDB: char_index {ci} out of bounds ({str_chars} chars)")
        off = ci * 2
        end = off
        while end + 2 <= len(raw_strings):
            if raw_strings[end] == 0 and raw_strings[end + 1] == 0:
                return off, end
            end += 2
        raise FormatError(f"SKDB: unterminated string at char_index {ci}")

    cache: dict[int, str] = {}
    bad_utf16 = 0
    entries: list[dict] = []
    for key_hash, ci in raw_index:
        if ci not in cache:
            off, end = string_bounds(ci)
            chunk = raw_strings[off:end]
            try:
                text = chunk.decode("utf-16le")
            except UnicodeDecodeError:
                text = chunk.decode("utf-16le", errors="replace")
                bad_utf16 += 1
            cache[ci] = text
        entries.append(
            {
                "key_hash": key_hash,
                "key_hash_hex": f"{key_hash:08x}",
                "char_index": ci,
                "text": cache[ci],
            }
        )

    duplicates = sum(1 for a, b in zip(raw_index, raw_index[1:]) if a[0] == b[0])
    sorted_flag = all(a[0] <= b[0] for a, b in zip(raw_index, raw_index[1:]))
    extra_bytes = len(payload) - total_expected
    return {
        "magic": "SKDB",
        "version": version,
        "index_offset": index_off,
        "index_count": index_count,
        "index2_count": index2_count,
        "string_char_count": str_chars,
        "trailing_size": trailing,
        "index2": [
            {"key_hash": h, "key_hash_hex": f"{h:08x}", "char_index": ci} for h, ci in raw_index2
        ],
        "entries": entries,
        "sorted": sorted_flag,
        "duplicate_hashes": duplicates,
        "unique_char_indices": len(cache),
        "empty_texts": sum(1 for e in entries if e["text"] == ""),
        "bad_utf16": bad_utf16,
        "extra_bytes": extra_bytes,
        "computed_size": total_expected,
    }


def parse_embb(data: bytes) -> dict:
    """Parse BNDL wrapper and, when payload is SKDB, the string table too."""
    bndl = parse_bndl(data)
    result = {
        "file_bytes": len(data),
        "bndl": {k: v for k, v in bndl.items() if k != "payload"},
    }
    payload = bndl["payload"]
    if payload[:4] == SKDB_MAGIC:
        result["kind"] = "skdb"
        result["skdb"] = parse_skdb(payload)
    else:
        result["kind"] = "raw"
        result["payload_magic"] = payload[:4].decode("latin-1")
    return result


def load_embb(path: str | Path) -> dict:
    return parse_embb(Path(path).read_bytes())


def _escape_tsv(text: str) -> str:
    out = []
    for ch in text:
        if ch == "\\":
            out.append("\\\\")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ord(ch) < 0x20:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return "".join(out)


def summarize(doc: dict, path: str | None = None) -> str:
    b = doc["bndl"]
    lines = []
    if path:
        lines.append(f"file: {path} ({doc['file_bytes']} bytes)")
    lines.append(
        f"bndl: version={b['version']} type={b['bundle_type']!r} path={b['path']!r} "
        f"count={b['file_count']} header={b['header_size']} "
        f"payload_offset={b['payload_offset']} payload_size={b['payload_size']} "
        f"trailing={b['trailing_bytes']}"
    )
    if doc["kind"] == "skdb":
        s = doc["skdb"]
        lines.append(
            f"skdb: version={s['version']} index_offset={s['index_offset']} "
            f"index_count={s['index_count']} index2_count={s['index2_count']} "
            f"string_char_count={s['string_char_count']} trailing_size={s['trailing_size']}"
        )
        lines.append(
            f"entries: {s['index_count']} sorted={s['sorted']} "
            f"duplicate_hashes={s['duplicate_hashes']} "
            f"unique_char_indices={s['unique_char_indices']} "
            f"empty_texts={s['empty_texts']} bad_utf16={s['bad_utf16']} "
            f"size_ok={s['computed_size'] == b['payload_size']}"
        )
    else:
        lines.append(f"payload: magic={doc['payload_magic']!r} (not SKDB)")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Parse .embb (BNDL v4 + SKDB v9) bundles")
    p.add_argument("file", help="input .embb file")
    p.add_argument("--json", metavar="OUT", help="write full parse tree as JSON")
    p.add_argument("--jsonl", metavar="OUT", help="write SKDB entries as JSONL")
    p.add_argument("--tsv", metavar="OUT", help="write SKDB entries as TSV (hash, char_index, escaped text)")
    p.add_argument("--keys", metavar="KEYS_TSV", help="verify SKDB hash set against keys.tsv (hash<TAB>tid)")
    p.add_argument("--quiet", action="store_true", help="suppress summary output")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    path = Path(args.file)
    try:
        data = path.read_bytes()
        doc = parse_embb(data)
    except (OSError, FormatError) as exc:
        print(f"error: {path}: {exc}", file=sys.stderr)
        return 1

    if not args.quiet:
        print(summarize(doc, str(path)))

    skdb = doc.get("skdb")
    if args.json:
        Path(args.json).write_text(
            json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    if args.jsonl:
        if skdb is None:
            print("error: --jsonl requires an SKDB payload", file=sys.stderr)
            return 1
        with Path(args.jsonl).open("w", encoding="utf-8") as f:
            for e in skdb["entries"]:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
    if args.tsv:
        if skdb is None:
            print("error: --tsv requires an SKDB payload", file=sys.stderr)
            return 1
        with Path(args.tsv).open("w", encoding="utf-8", newline="\n") as f:
            for e in skdb["entries"]:
                f.write(f"{e['key_hash_hex']}\t{e['char_index']}\t{_escape_tsv(e['text'])}\n")
    if args.keys:
        if skdb is None:
            print("error: --keys requires an SKDB payload", file=sys.stderr)
            return 1
        key_hashes = set()
        for line in Path(args.keys).read_text(encoding="utf-8").splitlines():
            if line.strip():
                key_hashes.add(int(line.split("\t")[0], 16))
        ours = {e["key_hash"] for e in skdb["entries"]}
        missing = key_hashes - ours
        extra = ours - key_hashes
        print(
            f"keys check: keys={len(key_hashes)} embb={len(ours)} "
            f"missing={len(missing)} extra={len(extra)}"
        )
        if missing or extra or skdb["duplicate_hashes"] or not skdb["sorted"]:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
