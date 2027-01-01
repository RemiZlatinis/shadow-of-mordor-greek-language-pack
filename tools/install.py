#!/usr/bin/env python3
"""Greek localization installer for Middle-earth: Shadow of Mordor (GOTY, Steam).

Works on Linux / Steam (including CachyOS / Arch) with Python 3 stdlib only.
No root needed.  Never modifies a stock game file without a verified backup.

Install modes
-------------
overlay (default, recommended)
    Creates ``<game>/el_overlay/`` containing only the two replacement bundles
    (``globalbundles/globalresources_en.embb`` and
    ``interface/bundles/gfx/font_latin.embb``) and appends ``..\\el_overlay`` to
    ``<game>/x64/default.archcfg`` (CRLF preserved, last line = highest
    precedence).  Stock archives are not touched.  Restore puts the original
    ``default.archcfg`` bytes back and removes the overlay files.

archive (optional fallback)
    Finds ``globalresources_en.embb`` / ``font_latin.embb`` (+ their
    ``.bndlxml05`` manifests) inside ``*.arch05`` archives and in loose
    ``game/`` files, backs them up, and patches them in place.

Commands: install (default), --check, --restore, --dry-run.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import struct
import sys
import zlib
from datetime import datetime, timezone
from pathlib import Path

VERSION = "0.3.3"
TOOL_NAME = "shadow-of-mordor-greek"

# Never leave __pycache__/*.pyc inside the package folder or the game folder.
sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
BASE_DIR = SCRIPT_DIR.parent

BACKUP_DIRNAME = "_greek_mod_backup"
OVERLAY_DIRNAME = "el_overlay"
OVERLAY_LINE = b"..\\el_overlay"
_MARKER_LINES = {b"..\\el_overlay", b"../el_overlay"}
ARCHCFG_REL = "x64/default.archcfg"
APP_ID = "241930"

# Language styles selectable at install time.  The game's English string slot is
# replaced by either the complete Greek bundle or a mixed bundle where only
# labelled dialogue/subtitle entries are Greek and all other strings stay English.
STYLES = {
    "full": {
        "label": "Full Greek (UI, menus, items, dialogue and subtitles)",
        "strings": "globalresources_en.embb",
        "manifest": "globalresources_en.bndlxml05",
    },
    "subtitles": {
        "label": "Subtitles & dialogue only (UI, menus, items stay English)",
        "strings": "globalresources_en.subtitles.embb",
        "manifest": "globalresources_en.subtitles.bndlxml05",
    },
}
DEFAULT_STYLE = "full"
STYLE_ALIASES = {"subs": "subtitles", "sub": "subtitles", "dialog": "subtitles", "dialogue": "subtitles"}

# payload name -> (group, description)
PAYLOAD_FILES = {
    "globalresources_en.embb": ("strings", "Greek string database bundle (full)"),
    "globalresources_en.bndlxml05": ("strings", "string bundle asset manifest (full)"),
    "globalresources_en.subtitles.embb": ("strings", "subtitles & dialogue string database bundle (mixed)"),
    "globalresources_en.subtitles.bndlxml05": ("strings", "string bundle asset manifest (subtitles & dialogue)"),
    "font_latin.embb": ("font", "Greek-capable font bundle"),
    "font_latin.bndlxml05": ("font", "font bundle asset manifest"),
}
FONT_REQUIRED = ["font_latin.embb"]
FONT_MANIFEST = "font_latin.bndlxml05"


def style_required(style: str) -> list[str]:
    """Payloads required for an overlay install of the given style."""
    spec = STYLES[style]
    return [spec["strings"], *FONT_REQUIRED]


def archive_required_for(style: str) -> list[str]:
    """Payloads replaced by an archive-mode install of the given style."""
    spec = STYLES[style]
    return [spec["strings"], spec["manifest"], *FONT_REQUIRED, FONT_MANIFEST]


def overlay_files_for(style: str) -> dict[str, str]:
    """Overlay relative path -> payload name for the given style."""
    return {
        "el_overlay/globalbundles/globalresources_en.embb": STYLES[style]["strings"],
        "el_overlay/interface/bundles/gfx/font_latin.embb": "font_latin.embb",
    }


def archive_payload_map(style: str) -> dict[str, str]:
    """Archive/loose logical asset filename -> payload name for the given style."""
    spec = STYLES[style]
    return {
        "globalresources_en.embb": spec["strings"],
        "globalresources_en.bndlxml05": spec["manifest"],
        "font_latin.embb": "font_latin.embb",
        "font_latin.bndlxml05": "font_latin.bndlxml05",
    }


def loose_files_for(style: str) -> dict[str, str]:
    """Loose game files (relative to game root) -> payload name for archive mode."""
    spec = STYLES[style]
    return {
        "game/globalbundles/globalresources_en.embb": spec["strings"],
        "game/globalbundles/globalresources_en.bndlxml05": spec["manifest"],
        "game/interface/bundles/gfx/font_latin.embb": "font_latin.embb",
        "game/interface/bundles/gfx/font_latin.bndlxml05": FONT_MANIFEST,
    }

LTAR_HEADER_SIZE = 48
LTAR_MAX_CHUNK = 65536
LTAR_PAD = 0x58


class InstallerError(Exception):
    """Fatal, user-facing error."""


# ---------------------------------------------------------------------------
# small utilities
# ---------------------------------------------------------------------------


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def short(sha: str | None) -> str:
    return (sha or "")[:12]


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def atomic_write_bytes(path: Path, data: bytes, like: Path | None = None) -> None:
    """Write bytes to path atomically (temp file in same dir + os.replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.greekmod.tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    if like is not None and like.exists():
        try:
            os.chmod(tmp, like.stat().st_mode & 0o7777)
        except OSError:
            pass
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def copy_file_atomic(src: Path, dst: Path, expect_sha: str | None = None) -> str:
    """Copy src -> dst atomically, return sha256 of bytes written."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.greekmod.tmp")
    h = hashlib.sha256()
    with open(src, "rb") as fi, open(tmp, "wb") as fo:
        for block in iter(lambda: fi.read(1024 * 1024), b""):
            h.update(block)
            fo.write(block)
        fo.flush()
        os.fsync(fo.fileno())
    digest = h.hexdigest()
    if expect_sha is not None and digest != expect_sha:
        tmp.unlink(missing_ok=True)
        raise InstallerError(f"hash mismatch while backing up {src} (copy is corrupt)")
    if src.exists():
        try:
            os.chmod(tmp, src.stat().st_mode & 0o7777)
        except OSError:
            pass
    os.replace(tmp, dst)
    _fsync_dir(dst.parent)
    return digest


def human_size(n: int) -> str:
    x = float(n)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if x < 1024 or unit == "GiB":
            return f"{x:.1f} {unit}" if unit != "B" else f"{int(x)} B"
        x /= 1024
    return f"{n} B"


# ---------------------------------------------------------------------------
# payload discovery + validation
# ---------------------------------------------------------------------------


class Payloads:
    def __init__(self, paths: dict[str, Path], checked_sums: bool, label: str):
        self.paths = paths
        self.checked_sums = checked_sums
        self.label = label
        self.sha: dict[str, str] = {}
        self.size: dict[str, int] = {}
        self.warnings: list[str] = []

    def path(self, name: str) -> Path:
        return self.paths[name]

    def read(self, name: str) -> bytes:
        return self.paths[name].read_bytes()


def resolve_payloads(payload_dir_arg: str | None, required: list[str]) -> Payloads:
    """Locate payload files and verify their integrity."""
    tries: list[tuple[str, dict[str, Path], Path | None]] = []
    if payload_dir_arg:
        d = Path(payload_dir_arg).expanduser()
        if not d.is_dir():
            raise InstallerError(f"--payload-dir {d} does not exist or is not a directory")
        tries.append((str(d), {n: d / n for n in PAYLOAD_FILES}, d / "SHA256SUMS"))
    pkg_payload = BASE_DIR / "payload"
    if pkg_payload.is_dir():
        tries.append((str(pkg_payload), {n: pkg_payload / n for n in PAYLOAD_FILES}, pkg_payload / "SHA256SUMS"))
    dev_dirs = {"strings": BASE_DIR / "build" / "strings", "font": BASE_DIR / "build" / "font"}
    dev_paths = {}
    for name, (group, _) in PAYLOAD_FILES.items():
        dev_paths[name] = dev_dirs[group] / name
    tries.append((str(BASE_DIR / "build"), dev_paths, None))

    missing_report = []
    for label, paths, sums in tries:
        missing = [n for n in required if not paths[n].is_file()]
        if missing:
            missing_report.append(f"  {label}: missing {', '.join(missing)}")
            continue
        return _load_payloads(paths, sums, label, required)
    raise InstallerError(
        "payload files not found. Looked in:\n"
        + "\n".join(missing_report)
        + "\nPass --payload-dir DIR (folder with the .embb/.bndlxml05 files)."
    )


def _load_payloads(paths: dict[str, Path], sums_path: Path | None, label: str, required: list[str]) -> Payloads:
    p = Payloads({n: paths[n] for n in PAYLOAD_FILES}, False, label)
    if sums_path is not None and sums_path.is_file():
        listed: dict[str, str] = {}
        for line in sums_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) != 2 or len(parts[0]) != 64:
                raise InstallerError(f"malformed line in {sums_path}: {line!r}")
            name = parts[1].lstrip("*")
            if name.startswith("./"):
                name = name[2:]
            listed[name] = parts[0].lower()
        for name in PAYLOAD_FILES:
            if name not in listed:
                raise InstallerError(f"{sums_path} does not list {name}")
            digest = sha256_file(paths[name])
            if digest != listed[name]:
                raise InstallerError(
                    f"payload checksum mismatch for {name} in {label}: got {digest}, SHA256SUMS says {listed[name]}"
                )
        p.checked_sums = True
    for name in PAYLOAD_FILES:
        if paths[name].is_file():
            p.sha[name] = sha256_file(paths[name])
            p.size[name] = paths[name].stat().st_size
    _validate_payload_contents(p, required)
    return p


def _bndl_layout(data: bytes) -> tuple[int, int, int, int]:
    """Parse BNDL v4 header. Returns (type_off, ptr_off, payload_off, payload_size)."""
    if len(data) < 0x20 or data[:4] != b"BNDL":
        raise ValueError("not a BNDL bundle")
    ver, type_off, ptr_off, _r1, _r2, count = struct.unpack_from("<6I", data, 4)
    if ver != 4:
        raise ValueError(f"unsupported BNDL version {ver} (expected 4)")
    if count != 1:
        raise ValueError(f"expected 1 embedded file, found {count}")
    section_base = 0x1C
    size_pos = section_base + ptr_off + 4 * count
    if size_pos + 4 > len(data):
        raise ValueError("truncated BNDL header")
    (payload_size,) = struct.unpack_from("<I", data, size_pos)
    payload_off = size_pos + 4
    if payload_off + payload_size != len(data):
        raise ValueError(
            f"payload size field ({payload_size}) + header ({payload_off}) != file length ({len(data)})"
        )
    return type_off, ptr_off, payload_off, payload_size


def _validate_payload_contents(p: Payloads, required: list[str]) -> None:
    info: dict[str, int] = {}
    string_bundles = (
        ("globalresources_en.embb", "globalresources_en.bndlxml05"),
        ("globalresources_en.subtitles.embb", "globalresources_en.subtitles.bndlxml05"),
    )
    for bundle_name, xml_name in string_bundles:
        if bundle_name not in required or not p.path(bundle_name).is_file():
            continue
        data = p.read(bundle_name)
        try:
            _t, _p, off, psize = _bndl_layout(data)
        except ValueError as e:
            raise InstallerError(f"payload {bundle_name} is invalid: {e}")
        if data[off : off + 4] != b"SKDB":
            raise InstallerError(f"payload {bundle_name}: embedded data is not SKDB (bad string bundle)")
        info[bundle_name] = psize
        greek = _count_greek_in_skdb(data[off:])
        if greek == 0:
            p.warnings.append(f"{bundle_name} contains no Greek characters (English/test build?)")
        if xml_name in required and p.path(xml_name).is_file():
            text = p.read(xml_name).decode("utf-8", "replace")
            if "<ResourceBundle>" not in text or "<BundleAsset>" not in text:
                raise InstallerError(f"payload {xml_name} does not look like a bndlxml05 manifest")
            sizes = [int(x) for x in re.findall(r"<Size>\s*(\d+)\s*</Size>", text)]
            if not sizes:
                raise InstallerError(f"payload {xml_name} has no <Size> field")
            if psize not in sizes:
                raise InstallerError(
                    f"payload {xml_name}: <Size> {sizes} does not match embedded payload size {psize} of {bundle_name}"
                )
    if p.path("font_latin.embb").is_file() and "font_latin.embb" in required:
        data = p.read("font_latin.embb")
        try:
            _t, _p, off, psize = _bndl_layout(data)
        except ValueError as e:
            raise InstallerError(f"payload font_latin.embb is invalid: {e}")
        if data[off : off + 4] != b"GFX\x08":
            raise InstallerError("payload font_latin.embb: embedded data does not start with GFX\\x08")
        (gfx_size,) = struct.unpack_from("<I", data, off + 4)
        if off + gfx_size != len(data):
            raise InstallerError(
                f"payload font_latin.embb: GFX size field ({gfx_size}) + header ({off}) != file length ({len(data)})"
            )
        info["font_latin.embb"] = psize
    if "font_latin.bndlxml05" in required and p.path("font_latin.bndlxml05").is_file():
        text = p.read("font_latin.bndlxml05").decode("utf-8", "replace")
        if "<ResourceBundle>" not in text or "<BundleAsset>" not in text:
            raise InstallerError("payload font_latin.bndlxml05 does not look like a bndlxml05 manifest")
        sizes = [int(x) for x in re.findall(r"<Size>\s*(\d+)\s*</Size>", text)]
        if not sizes:
            raise InstallerError("payload font_latin.bndlxml05 has no <Size> field")
        if "font_latin.embb" in info and info["font_latin.embb"] not in sizes:
            raise InstallerError(
                f"payload font_latin.bndlxml05: <Size> {sizes} does not match embedded payload size {info['font_latin.embb']} of font_latin.embb"
            )


def _count_greek_in_skdb(skdb: bytes) -> int:
    """Count strings in an SKDB blob that contain at least one Greek letter."""
    try:
        if skdb[:4] != b"SKDB":
            return 0
        ver, _idx_off, _idx_count, idx2, char_count, _trail = struct.unpack_from("<6I", skdb, 4)
        if ver != 9:
            return 0
        start = 0x1C + (_idx_count + idx2) * 8
        strings = skdb[start : start + char_count * 2]
        text = strings.decode("utf-16le", "replace")
    except Exception:
        return 0
    return sum(1 for s in text.split("\x00") if any("\u0370" <= ch <= "\u03ff" or "\u1f00" <= ch <= "\u1fff" for ch in s))


# ---------------------------------------------------------------------------
# game directory discovery
# ---------------------------------------------------------------------------


def _has_arch05(d: Path) -> bool:
    try:
        return any(d.glob("*.arch05"))
    except OSError:
        return False


def looks_like_som(p: Path, strict: bool = False) -> bool:
    """True if p looks like a Shadow of Mordor game folder.

    strict=True only accepts real layout markers (x64/default.archcfg,
    x64/ShadowOfMordor.exe, ShadowOfMordor.exe); a stray *.arch05 alone is not
    enough (used when scanning parent/Steam folders).  Explicit --game-dir
    also accepts a folder with *.arch05 or ShadowOfMordor.exe.
    """
    if not p.is_dir():
        return False
    if (p / "x64" / "default.archcfg").is_file() or (p / "x64" / "ShadowOfMordor.exe").is_file():
        return True
    if (p / "ShadowOfMordor.exe").is_file():
        return True
    if not strict and _has_arch05(p):
        return True
    return False


def normalize_game_dir(p: Path, explicit: bool) -> Path:
    p = p.expanduser()
    if not p.exists():
        raise InstallerError(f"game directory does not exist: {p}")
    p = p.resolve()
    if not p.is_dir():
        raise InstallerError(f"game directory is not a directory: {p}")
    if p.name.lower() == "x64" and (p / "default.archcfg").is_file():
        return p.parent  # user pointed at <game>/x64
    if looks_like_som(p):
        return p
    # e.g. steamapps/common, or a parent folder holding the game folder
    cands = []
    try:
        for child in sorted(p.iterdir()):
            if child.is_dir() and looks_like_som(child, strict=True):
                cands.append(child)
    except OSError:
        pass
    if len(cands) == 1:
        return cands[0]
    if len(cands) > 1:
        raise InstallerError(
            "multiple Shadow of Mordor-looking folders found under "
            f"{p}:\n" + "\n".join(f"  {c}" for c in cands) + "\nPlease pass --game-dir with the exact game folder."
        )
    raise InstallerError(
        f"{p} does not look like a Shadow of Mordor install "
        "(no x64/default.archcfg, no x64/ShadowOfMordor.exe, no *.arch05)."
    )


def _parse_vdf_paths(text: str) -> list[str]:
    out = []
    for m in re.finditer(r'"path"\s+"((?:[^"\\]|\\.)*)"', text, re.IGNORECASE):
        val = m.group(1).replace("\\\\", "\\")
        if val:
            out.append(val)
    return out


def _parse_acf_installdir(text: str) -> str | None:
    m = re.search(r'"installdir"\s+"([^"]+)"', text, re.IGNORECASE)
    return m.group(1) if m else None


def steam_library_dirs() -> tuple[list[Path], list[str]]:
    home = Path.home()
    roots = []
    env_root = os.environ.get("STEAM_ROOT")
    if env_root:
        roots.append(Path(env_root).expanduser())
    roots += [
        home / ".steam" / "steam",
        home / ".steam" / "root",
        home / ".steam" / "debian-installation",
        home / ".local" / "share" / "Steam",
        home / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam",
        home / ".var" / "app" / "com.valvesoftware.Steam" / ".steam" / "steam",
        home / "snap" / "steam" / "common" / ".local" / "share" / "Steam",
    ]
    libs: list[Path] = []
    notes: list[str] = []
    seen_roots = set()
    for root in roots:
        try:
            if not root.exists():
                continue
            rr = root.resolve()
        except OSError:
            continue
        if rr in seen_roots:
            continue
        seen_roots.add(rr)
        notes.append(f"Steam root: {rr}")
        libs.append(rr)
        vdf = rr / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            try:
                for lp in _parse_vdf_paths(vdf.read_text(encoding="utf-8", errors="replace")):
                    p = Path(lp)
                    try:
                        if p.exists():
                            libs.append(p.resolve())
                    except OSError:
                        pass
            except OSError:
                pass
    # de-dup preserving order
    out, seen = [], set()
    for lib in libs:
        if lib not in seen:
            seen.add(lib)
            out.append(lib)
    return out, notes


def auto_discover_game_dir() -> Path:
    for env_name in ("SOM_GAME_DIR", "SHADOW_OF_MORDOR_DIR"):
        val = os.environ.get(env_name)
        if val:
            p = Path(val).expanduser()
            if not p.exists():
                raise InstallerError(f"${env_name} is set to {val}, but that path does not exist")
            return normalize_game_dir(p, explicit=True)

    libs, notes = steam_library_dirs()
    found: list[Path] = []
    seen: set[Path] = set()

    def consider(p: Path) -> None:
        try:
            if not p.is_dir():
                return
            rp = p.resolve()
        except OSError:
            return
        if rp in seen:
            return
        seen.add(rp)
        if looks_like_som(rp, strict=True):
            found.append(rp)

    checked = 0
    for lib in libs:
        steamapps = lib / "steamapps"
        if not steamapps.is_dir():
            continue
        checked += 1
        common = steamapps / "common"
        if not common.is_dir():
            continue
        # 1) appmanifest_241930.acf -> installdir
        for acf in sorted(steamapps.glob("appmanifest_241930.acf")):
            try:
                installdir = _parse_acf_installdir(acf.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                installdir = None
            if installdir:
                consider(common / installdir)
        # 2) well-known names
        for name in ("ShadowOfMordor", "Middle-earth Shadow of Mordor", "Middle-earth - Shadow of Mordor"):
            consider(common / name)
        # 3) scan steamapps/common children (cheap marker check)
        try:
            for child in sorted(common.iterdir()):
                if not child.is_dir():
                    continue
                low = child.name.lower()
                if "mordor" in low or (child / "x64" / "ShadowOfMordor.exe").is_file() or _has_arch05(child):
                    consider(child)
        except OSError:
            pass

    if len(found) == 1:
        return found[0]
    if len(found) > 1:
        raise InstallerError(
            "found more than one Shadow of Mordor install:\n"
            + "\n".join(f"  {p}" for p in found)
            + "\nPlease choose one with --game-dir PATH."
        )
    hint = [
        "Could not find a Shadow of Mordor (Steam app 241930) install automatically.",
        "Searched:",
        *[f"  - {n}" for n in notes],
        f"  - steamapps folders checked: {checked}",
        "  - env vars SOM_GAME_DIR, SHADOW_OF_MORDOR_DIR",
        "Pass --game-dir PATH, where PATH is the game folder that contains",
        "  x64/default.archcfg (Steam: Library -> right-click game -> Manage -> Browse local files).",
    ]
    raise InstallerError("\n".join(hint))


# ---------------------------------------------------------------------------
# default.archcfg handling (byte exact)
# ---------------------------------------------------------------------------


def _line_content(raw_line: bytes) -> bytes:
    return raw_line[:-1] if raw_line.endswith(b"\r") else raw_line


def _is_marker(raw_line: bytes) -> bool:
    return _line_content(raw_line).strip().lower() in _MARKER_LINES


def archcfg_state(data: bytes) -> dict:
    lines = data.split(b"\n")
    markers = [i for i, ln in enumerate(lines) if _is_marker(ln)]
    last_nonblank = -1
    for i in range(len(lines) - 1, -1, -1):
        if _line_content(lines[i]).strip():
            last_nonblank = i
            break
    lf_only = sum(1 for ln in lines[:-1] if not ln.endswith(b"\r"))
    return {
        "markers": markers,
        "present": bool(markers),
        "active": len(markers) == 1 and markers[0] == last_nonblank,
        "last_nonblank": last_nonblank,
        "crlf_ok": lf_only == 0,
        "lf_only_lines": lf_only,
    }


def strip_marker_lines(data: bytes) -> tuple[bytes, int]:
    lines = data.split(b"\n")
    kept = [ln for ln in lines if not _is_marker(ln)]
    return b"\n".join(kept), len(lines) - len(kept)


def append_marker_line(data: bytes) -> bytes:
    """Append '..\\el_overlay' as the last line, using CRLF (required by the engine)."""
    if not data:
        return OVERLAY_LINE + b"\r\n"
    if data.endswith(b"\n"):
        return data + OVERLAY_LINE + b"\r\n"
    return data + b"\r\n" + OVERLAY_LINE + b"\r\n"


def archcfg_install_bytes(original: bytes) -> bytes:
    """Compute installed default.archcfg bytes from original bytes (idempotent)."""
    st = archcfg_state(original)
    if st["active"]:
        return original  # already exactly our line at the end
    if st["present"]:
        stripped, _ = strip_marker_lines(original)
        return append_marker_line(stripped)  # move our line to the end
    return append_marker_line(original)


# ---------------------------------------------------------------------------
# manifest helpers
# ---------------------------------------------------------------------------


def backup_dir_of(root: Path) -> Path:
    return root / BACKUP_DIRNAME


def load_manifest(bdir: Path) -> dict | None:
    mp = bdir / "manifest.json"
    if not mp.is_file():
        return None
    try:
        return json.loads(mp.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise InstallerError(f"backup manifest {mp} is unreadable or corrupt: {e}")


def save_manifest(bdir: Path, manifest: dict) -> None:
    manifest["updated_at"] = utcnow()
    atomic_write_bytes(bdir / "manifest.json", (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def verify_backup_files(bdir: Path, manifest: dict) -> list[str]:
    """Verify every backed-up file exists and matches its recorded sha256."""
    problems = []
    for item in manifest.get("backed_up", []):
        bp = bdir / item["backup"]
        if not bp.is_file():
            problems.append(f"backup file missing: {bp}")
            continue
        got = sha256_file(bp)
        if got != item["sha256"]:
            problems.append(f"backup file corrupt: {bp} (sha256 {short(got)}, expected {short(item['sha256'])})")
    return problems


def supersede_backup_dir(bdir: Path, root: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = root / f"{BACKUP_DIRNAME}.superseded-{stamp}"
    n = 1
    while dest.exists():
        dest = root / f"{BACKUP_DIRNAME}.superseded-{stamp}-{n}"
        n += 1
    os.replace(bdir, dest)
    return dest


# ---------------------------------------------------------------------------
# LTAR v3 (little-endian, zlib chunks) - tables, streaming extract, patch
# ---------------------------------------------------------------------------


class LtarError(Exception):
    pass


def ltar_read_tables(path: Path) -> dict:
    """Read header/paths/file table/folder table of an LTAR v3 archive (no data)."""
    try:
        size = path.stat().st_size
    except OSError as e:
        raise LtarError(f"cannot stat {path}: {e}")
    with open(path, "rb") as f:
        head = f.read(LTAR_HEADER_SIZE)
        if len(head) < LTAR_HEADER_SIZE:
            raise LtarError("file too small for an LTAR header")
        magic = head[:4]
        if magic == b"RATL":
            raise LtarError("big-endian (RATL) archive not supported")
        if magic != b"LTAR":
            raise LtarError(f"bad magic {magic!r} (not an LTAR archive)")
        version, paths_size, folder_count, file_count, unk14 = struct.unpack_from("<5I", head, 4)
        if version != 3:
            raise LtarError(f"unsupported LTAR version {version} (only v3 zlib, .arch05, is supported)")
        if paths_size > size or file_count > 5_000_000 or folder_count > 5_000_000:
            raise LtarError("header counts are implausible (corrupt archive?)")
        f.seek(LTAR_HEADER_SIZE)
        paths = f.read(paths_size)
        if len(paths) != paths_size:
            raise LtarError("truncated path table")
        table_len = file_count * 32 + folder_count * 16
        raw_tables = f.read(table_len)
        if len(raw_tables) != table_len:
            raise LtarError("truncated file/folder tables")

    def cstr(off: int) -> str:
        if off < 0 or off >= max(1, len(paths)):
            raise LtarError("name offset out of range")
        if not paths:
            return ""
        end = paths.find(b"\x00", off)
        if end < 0:
            raise LtarError("unterminated name in path table")
        return paths[off:end].decode("utf-8", "replace")

    pos = 0
    files = []
    for _ in range(file_count):
        name_off, offset, csize, usize, flags = struct.unpack_from("<IQQQI", raw_tables, pos)
        pos += 32
        files.append(
            {
                "name": cstr(name_off),
                "name_off": name_off,
                "offset": offset,
                "compressed_size": csize,
                "size": usize,
                "flags": flags,
            }
        )
    folders = []
    for _ in range(folder_count):
        name_off, child_idx, sib_idx, fcount = struct.unpack_from("<Iiii", raw_tables, pos)
        pos += 16
        folders.append(
            {"name": cstr(name_off), "child_idx": child_idx, "sib_idx": sib_idx, "file_count": fcount}
        )
    folder_blob = raw_tables[file_count * 32 :]

    entries = []
    fi = 0
    for folder_idx, folder in enumerate(folders):
        for _ in range(folder["file_count"]):
            if fi >= len(files):
                raise LtarError("folder file counts exceed file_count")
            e = files[fi]
            full = folder["name"] + "\\" + e["name"] if folder["name"] else e["name"]
            entries.append(
                {
                    "index": fi,
                    "folder_index": folder_idx,
                    "folder": folder["name"],
                    "name": e["name"],
                    "path": full,
                    "name_off": e["name_off"],
                    "offset": e["offset"],
                    "compressed_size": e["compressed_size"],
                    "size": e["size"],
                    "flags": e["flags"],
                }
            )
            fi += 1
    if fi != file_count:
        raise LtarError(f"folder file counts ({fi}) != file_count ({file_count})")
    for e in entries:
        if e["compressed_size"] and (e["offset"] < LTAR_HEADER_SIZE or e["offset"] + e["compressed_size"] > size):
            raise LtarError(f"entry {e['path']!r} data range outside file")
    return {
        "header": head,
        "paths": paths,
        "files": files,
        "folders": folders,
        "folder_blob": folder_blob,
        "entries": entries,
        "paths_size": paths_size,
        "file_count": file_count,
        "folder_count": folder_count,
        "file_size": size,
    }


def ltar_encode_stream(data: bytes) -> bytes:
    """Encode one file's data as LTAR v3 chunk stream (zlib per 64 KiB chunk)."""
    out = bytearray()
    for off in range(0, len(data), LTAR_MAX_CHUNK):
        chunk = data[off : off + LTAR_MAX_CHUNK]
        comp = zlib.compress(chunk, 9)
        body = comp if len(comp) < len(chunk) else chunk
        out += struct.pack("<II", len(body), len(chunk))
        out += body
        while len(out) % 4:
            out += bytes([LTAR_PAD])
    return bytes(out)


def ltar_extract_entry(path: Path, entry: dict, tables: dict | None = None) -> bytes:
    """Read + decompress one entry from an archive."""
    offset, csize, usize = entry["offset"], entry["compressed_size"], entry["size"]
    if csize == 0 and usize == 0:
        return b""
    with open(path, "rb") as f:
        f.seek(offset)
        raw = f.read(csize)
    if len(raw) != csize:
        raise LtarError(f"truncated data for entry {entry['path']!r}")
    out = bytearray()
    pos = 0
    while len(out) < usize:
        if pos + 8 > len(raw):
            raise LtarError(f"truncated chunk header for entry {entry['path']!r}")
        cc, uu = struct.unpack_from("<II", raw, pos)
        pos += 8
        if cc > LTAR_MAX_CHUNK or uu > LTAR_MAX_CHUNK or cc > len(raw) - pos:
            raise LtarError(f"corrupt chunk header for entry {entry['path']!r}")
        body = raw[pos : pos + cc]
        pos += cc
        pos = (pos + 3) & ~3
        if cc < uu:
            try:
                chunk = zlib.decompress(body)
            except zlib.error as e:
                raise LtarError(f"zlib error in entry {entry['path']!r}: {e}")
            if len(chunk) != uu:
                raise LtarError(f"chunk decompressed to {len(chunk)} bytes, expected {uu} in {entry['path']!r}")
        else:
            chunk = body
        out += chunk
    if len(out) != usize:
        raise LtarError(f"entry {entry['path']!r} produced {len(out)} bytes, expected {usize}")
    return bytes(out)


def ltar_patch_archive(src: Path, dst: Path, tables: dict, replacements: dict[int, bytes]) -> dict:
    """Write a patched copy of src to dst.

    replaces the data of entries listed in ``replacements`` (entry index ->
    bytes); every other entry's compressed chunk stream is copied verbatim.
    Returns {index: {"compressed_size", "size", "offset"}} for replaced entries.
    """
    files = tables["files"]
    counts = {
        "header": tables["header"],
        "paths": tables["paths"],
        "folder_blob": tables["folder_blob"],
        "entries": len(tables["entries"]),
        "folders": len(tables["folders"]),
    }
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        fout.write(tables["header"])
        fout.write(tables["paths"])
        file_table_pos = fout.tell()
        fout.write(b"\x00" * (len(files) * 32))
        fout.write(tables["folder_blob"])
        new_recs = []
        info = {}
        for i, e in enumerate(tables["entries"]):
            new_off = fout.tell()
            if i in replacements:
                data = replacements[i]
                stream = ltar_encode_stream(data)
                fout.write(stream)
                new_recs.append((e["name_off"], new_off, len(stream), len(data), e["flags"]))
                info[i] = {"offset": new_off, "compressed_size": len(stream), "size": len(data)}
            else:
                fin.seek(e["offset"])
                remaining = e["compressed_size"]
                while remaining > 0:
                    block = fin.read(min(remaining, 4 * 1024 * 1024))
                    if not block:
                        raise LtarError(f"unexpected EOF copying entry {e['path']!r}")
                    fout.write(block)
                    remaining -= len(block)
                new_recs.append((e["name_off"], new_off, e["compressed_size"], e["size"], e["flags"]))
        end_pos = fout.tell()
        fout.seek(file_table_pos)
        for rec in new_recs:
            fout.write(struct.pack("<IQQQI", *rec))
        fout.seek(end_pos)
        fout.flush()
        os.fsync(fout.fileno())
    return info


# ---------------------------------------------------------------------------
# E1 tools adapter: tools/ltar05.py (preferred for archive read/replace)
# ---------------------------------------------------------------------------

# E1's read_archive()/write_archive_bytes() keep the whole archive in memory.
# Above this size the installer uses its streaming LTAR patcher instead.
E1_MEM_LIMIT = 300 * 1024 * 1024


def _load_sibling_module(name: str, filename: str):
    path = SCRIPT_DIR / filename
    if not path.is_file():
        return None
    try:
        if name in sys.modules:
            return sys.modules[name]
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod  # dataclasses resolve cls.__module__ via sys.modules
        spec.loader.exec_module(mod)
        return mod
    except Exception as e:
        sys.modules.pop(name, None)
        print(f"note: could not load {filename} ({e}); using built-in LTAR implementation")
        return None


def _e1_paths(archive) -> list[str]:
    """Entry paths from an E1 LtarArchive object, normalized to backslashes."""
    return [e.path.replace("/", "\\") for e in archive.files]


def _verify_patched_archive(orig: Path, tmp: Path, tables: dict, repl: dict[int, bytes]) -> None:
    """Verify a rewritten archive before it replaces the original.

    - structure (entry/folder counts) identical
    - replaced entries extract byte-identical to the payloads
    - every untouched entry keeps the same metadata and raw chunk stream
    """
    new_tables = ltar_read_tables(tmp)
    if len(new_tables["entries"]) != len(tables["entries"]) or len(new_tables["folders"]) != len(tables["folders"]):
        raise LtarError("patched archive structure differs from the original")
    for i, data in repl.items():
        if ltar_extract_entry(tmp, new_tables["entries"][i], new_tables) != data:
            raise LtarError(f"verify failed: entry {tables['entries'][i]['path']} does not match payload")
    with open(orig, "rb") as f1, open(tmp, "rb") as f2:
        for e in tables["entries"]:
            if e["index"] in repl:
                continue
            ne = new_tables["entries"][e["index"]]
            if (ne["size"], ne["compressed_size"], ne["path"], ne["flags"]) != (
                e["size"],
                e["compressed_size"],
                e["path"],
                e["flags"],
            ):
                raise LtarError(f"untouched entry metadata changed: {e['path']}")
            f1.seek(e["offset"])
            f2.seek(ne["offset"])
            if f1.read(e["compressed_size"]) != f2.read(ne["compressed_size"]):
                raise LtarError(f"untouched entry data changed: {e['path']}")


# ---------------------------------------------------------------------------
# OVERLAY MODE
# ---------------------------------------------------------------------------


def _archive_or_overlay_hint(mode: str, root: Path) -> str:
    if mode == "overlay":
        return (
            f"default.archcfg not found at {root / ARCHCFG_REL}.\n"
            "Overlay mode needs the GOTY layout (x64/default.archcfg). If this is an older/loose\n"
            "install without default.archcfg, try: --mode archive"
        )
    return ""


def overlay_install(root: Path, payloads: Payloads, dry_run: bool, style: str = DEFAULT_STYLE) -> int:
    archcfg = root / ARCHCFG_REL
    if not archcfg.is_file():
        raise InstallerError(_archive_or_overlay_hint("overlay", root))
    bdir = backup_dir_of(root)
    manifest = load_manifest(bdir) if bdir.exists() else None
    if bdir.exists() and manifest is None:
        raise InstallerError(
            f"backup folder {bdir} exists but has no manifest.json. Move it aside and re-run."
        )
    if manifest is not None and manifest.get("mode") != "overlay":
        raise InstallerError(
            f"existing backup at {bdir} is from --mode {manifest.get('mode')}. "
            "Run --restore first, then install in the mode you want."
        )

    current_archcfg = archcfg.read_bytes()
    current_sha = sha256_bytes(current_archcfg)

    # Resolve backup state. If the config was changed by someone else since our
    # backup (Steam verify resets it to original; another mod/update changes it),
    # decide whether the old backup is still the right "original".
    original_archcfg: bytes = current_archcfg
    supersede_old = False
    if manifest is not None:
        problems = verify_backup_files(bdir, manifest)
        if problems:
            raise InstallerError(
                "existing backup is damaged:\n  " + "\n  ".join(problems) + "\nRefusing to touch the game."
            )
        a = manifest.get("archcfg", {})
        orig_sha = a.get("original_sha256")
        inst_sha = a.get("installed_sha256")
        backup_file = bdir / "files" / ARCHCFG_REL
        if not backup_file.is_file():
            raise InstallerError(f"backup file missing: {backup_file}")
        backup_bytes = backup_file.read_bytes()
        if current_sha == orig_sha or (inst_sha and current_sha == inst_sha):
            original_archcfg = backup_bytes
        else:
            # default.archcfg changed externally after our backup.
            print(
                "note: x64/default.archcfg changed since the previous install "
                f"(now {short(current_sha)}). Old backup will be superseded and the current file used as the new original."
            )
            supersede_old = True

    # Check overlay target files
    overlay_root = root / OVERLAY_DIRNAME
    if overlay_root.exists() and not overlay_root.is_dir():
        raise InstallerError(f"{overlay_root} exists but is not a folder")
    old_created = {}
    if manifest is not None:
        for item in manifest.get("created", []):
            old_created[item["path"]] = item.get("sha256")
    actions: list[tuple[Path, bytes, str]] = []  # (dest, payload bytes, payload name)
    overlay_files = overlay_files_for(style)
    for rel, pname in overlay_files.items():
        dest = root / rel
        want = payloads.read(pname)
        want_sha = payloads.sha[pname]
        if dest.is_dir():
            raise InstallerError(f"{dest} is a directory, expected a file")
        if dest.exists():
            have_sha = sha256_file(dest)
            if have_sha == want_sha:
                continue
            if rel in old_created and have_sha == old_created[rel]:
                actions.append((dest, want, pname))  # our older payload version
                continue
            raise InstallerError(
                f"{dest} already exists and was not created by this installer "
                f"(sha256 {short(have_sha)}). Move it aside and re-run."
            )
        actions.append((dest, want, pname))

    desired_archcfg = archcfg_install_bytes(original_archcfg)
    archcfg_changes = desired_archcfg != current_archcfg
    original_changed = original_archcfg != current_archcfg

    # Plan output
    print(f"game folder : {root}")
    print(f"mode        : overlay ({OVERLAY_DIRNAME}/ + {ARCHCFG_REL})")
    print(f"style       : {style} — {STYLES[style]['label']}")
    print(f"payloads    : {payloads.label}" + (" (SHA256SUMS verified)" if payloads.checked_sums else ""))
    for w in payloads.warnings:
        print(f"warning     : {w}")
    for dest, _data, pname in actions:
        print(f"  copy  {dest.relative_to(root)}  <-  {pname} ({human_size(payloads.size[pname])}, sha256 {short(payloads.sha[pname])})")
    if not actions:
        print("  overlay files already up to date")
    if archcfg_changes:
        if original_changed:
            print(f"  update {ARCHCFG_REL}  (original restored from backup, then overlay line appended)")
        elif archcfg_state(current_archcfg)["present"]:
            print(f"  update {ARCHCFG_REL}  (move '..\\el_overlay' to the last line)")
        else:
            print(f"  append {ARCHCFG_REL}  + line '..\\el_overlay' (CRLF preserved)")
    else:
        print(f"  {ARCHCFG_REL} already has '..\\el_overlay' as last line")
    if supersede_old:
        print("  note: old backup folder will be renamed (kept) and a fresh backup made")
    if dry_run:
        print("dry run: no files were changed")
        return 0

    # Truly idempotent: when the installed state already matches, touch nothing
    # (not even manifest timestamps).
    prev_manifest = manifest
    required_names = style_required(style)
    expected_payloads = {n: {"sha256": payloads.sha[n], "size": payloads.size[n]} for n in required_names}
    expected_created = [
        {"path": rel, "sha256": payloads.sha[pname], "size": payloads.size[pname], "payload": pname}
        for rel, pname in overlay_files.items()
    ]
    up_to_date = (
        not supersede_old
        and prev_manifest is not None
        and prev_manifest.get("status") == "installed"
        and prev_manifest.get("style", DEFAULT_STYLE) == style
        and not actions
        and not archcfg_changes
        and prev_manifest.get("payloads") == expected_payloads
        and prev_manifest.get("created") == expected_created
        and prev_manifest.get("package_version") == VERSION
        and prev_manifest.get("archcfg", {}).get("installed_sha256") == sha256_bytes(desired_archcfg)
    )
    if up_to_date:
        print("already installed and up to date (nothing changed)")
        print("installed OK")
        print(f"  style       : {style} — {STYLES[style]['label']}")
        print(f"  backup      : {bdir.relative_to(root)}/ (restore with: ./install.sh --restore)")
        print("  Steam launch language must be English (game Properties -> Language -> English).")
        print("Next: run ./install.sh --check, then start the game from Steam.")
        return 0

    # If the old backup is stale (config changed externally), supersede it.
    if supersede_old:
        archived_old = supersede_backup_dir(bdir, root)
        print(f"note: old backup moved to {archived_old.name}")
        manifest = None
        # old_created is kept: those overlay files are still ours (from the previous install)

    # Backup default.archcfg BEFORE modifying anything
    bdir.mkdir(parents=True, exist_ok=True)
    backup_rel = f"files/{ARCHCFG_REL}"
    backup_path = bdir / backup_rel
    orig_sha = sha256_bytes(original_archcfg)
    if not (backup_path.is_file() and sha256_file(backup_path) == orig_sha):
        atomic_write_bytes(backup_path, original_archcfg)
    if sha256_file(backup_path) != orig_sha:
        raise InstallerError(f"backup verification failed for {backup_path}")
    now = utcnow()
    manifest = {
        "manifest_version": 1,
        "tool": TOOL_NAME,
        "package_version": VERSION,
        "mode": "overlay",
        "style": style,
        "status": "installing",
        "created_at": (manifest or {}).get("created_at", now),
        "updated_at": now,
        "game_dir": str(root),
        "archcfg": {
            "path": ARCHCFG_REL,
            "line": OVERLAY_LINE.decode(),
            "original_sha256": sha256_bytes(original_archcfg),
            "original_size": len(original_archcfg),
            "installed_sha256": sha256_bytes(desired_archcfg),
            "installed_size": len(desired_archcfg),
            "line_added": archcfg_state(desired_archcfg)["active"],
        },
        "backed_up": [
            {
                "path": ARCHCFG_REL,
                "backup": backup_rel,
                "sha256": sha256_bytes(original_archcfg),
                "size": len(original_archcfg),
            }
        ],
        "payloads": {
            n: {"sha256": payloads.sha[n], "size": payloads.size[n]}
            for n in required_names
        },
        "created": [],
    }
    save_manifest(bdir, manifest)

    # 1) write overlay files
    created = []
    for rel, pname in overlay_files.items():
        dest = root / rel
        data = payloads.read(pname)
        if not dest.exists() or sha256_file(dest) != payloads.sha[pname]:
            atomic_write_bytes(dest, data)
        if sha256_file(dest) != payloads.sha[pname]:
            raise InstallerError(f"verification failed right after writing {dest}")
        created.append(
            {
                "path": rel,
                "sha256": payloads.sha[pname],
                "size": len(data),
                "payload": pname,
            }
        )

    # 2) update default.archcfg (atomic, CRLF appended)
    if archcfg_changes:
        atomic_write_bytes(archcfg, desired_archcfg, like=archcfg)
    if archcfg.read_bytes() != desired_archcfg:
        raise InstallerError(f"verification failed right after writing {archcfg}")

    manifest["created"] = created
    manifest["status"] = "installed"
    save_manifest(bdir, manifest)

    print("installed OK")
    print(f"  backup      : {bdir.relative_to(root)}/ (restore with: ./install.sh --restore)")
    print("  Steam launch language must be English (game Properties -> Language -> English).")
    print("Next: run ./install.sh --check, then start the game from Steam.")
    return 0


def overlay_check(root: Path, payloads: Payloads, style: str = DEFAULT_STYLE) -> int:
    archcfg = root / ARCHCFG_REL
    print(f"game folder : {root}")
    print("mode        : overlay")
    print(f"style       : {style} — {STYLES[style]['label']}")
    ok = True

    def report(name: str, good: bool, detail: str) -> None:
        nonlocal ok
        if not good:
            ok = False
        print(f"  [{'OK' if good else 'FAIL'}] {name}: {detail}")

    if not payloads.checked_sums and payloads.label:
        print(f"payloads    : {payloads.label} (hashes computed from files)")

    for rel, pname in overlay_files_for(style).items():
        dest = root / rel
        want = payloads.sha[pname]
        if not dest.is_file():
            report(rel, False, f"missing (expected payload {pname} {short(want)})")
        else:
            got = sha256_file(dest)
            report(rel, got == want, f"sha256 {short(got)}" + ("" if got == want else f", expected {short(want)} ({pname})"))

    bdir = backup_dir_of(root)
    manifest = load_manifest(bdir) if bdir.exists() else None
    if manifest is None:
        report("backup manifest", False, f"{BACKUP_DIRNAME}/manifest.json missing (install not complete; restore unavailable)")
    elif manifest.get("mode") != "overlay":
        report("backup manifest", False, f"belongs to mode {manifest.get('mode')!r}, not overlay")
    else:
        probs = verify_backup_files(bdir, manifest)
        installed_style = manifest.get("style", DEFAULT_STYLE)
        if installed_style != style:
            probs = [*probs, f"installed style is {installed_style!r}, expected {style!r}"]
        report("backup manifest", not probs, "present, mode overlay, backup file verified" if not probs else "; ".join(probs))

    if not archcfg.is_file():
        report(ARCHCFG_REL, False, "missing")
        print("RESULT: NOT installed correctly")
        return 1
    data = archcfg.read_bytes()
    st = archcfg_state(data)
    report(
        f"{ARCHCFG_REL} line",
        st["active"],
        ("'..\\el_overlay' is the last line" if st["active"] else f"markers at lines {st['markers']} (need exactly one, as last non-empty line)"),
    )
    report(
        f"{ARCHCFG_REL} CRLF",
        st["crlf_ok"],
        "all lines CRLF" if st["crlf_ok"] else f"{st['lf_only_lines']} LF-only line(s) found",
    )
    if manifest is not None and manifest.get("mode") == "overlay":
        a = manifest.get("archcfg", {})
        orig_sha = a.get("original_sha256")
        inst_sha = a.get("installed_sha256")
        cur_sha = sha256_bytes(data)
        bp = bdir / "files" / ARCHCFG_REL
        orig_bytes = bp.read_bytes() if bp.is_file() else b""
        rest_cur, n_cur = strip_marker_lines(data)
        rest_orig, _n_orig = strip_marker_lines(orig_bytes)
        exact = cur_sha == inst_sha and n_cur > 0 and rest_cur == rest_orig
        report(
            "config matches manifest (our line only added on top of original backup)",
            exact,
            f"current sha256 {short(cur_sha)} (manifest installed {short(inst_sha)}); "
            f"without our line {short(sha256_bytes(rest_cur))} {'==' if rest_cur == rest_orig else '!='} original backup {short(orig_sha)}",
        )
    print("RESULT: " + ("installed and verified" if ok else "NOT installed correctly (see FAIL lines)"))
    return 0 if ok else 1


def overlay_restore(root: Path) -> int:
    bdir = backup_dir_of(root)
    archcfg = root / ARCHCFG_REL
    if not bdir.exists():
        print(f"nothing to restore: no {BACKUP_DIRNAME}/ folder in {root}")
        return 0
    manifest = load_manifest(bdir)
    if manifest is None:
        raise InstallerError(f"{bdir} exists but manifest.json is missing; cannot restore safely")
    if manifest.get("mode") != "overlay":
        raise InstallerError(f"backup at {bdir} is for mode {manifest.get('mode')!r}; run --restore with --mode {manifest.get('mode')}")

    problems = verify_backup_files(bdir, manifest)
    if problems:
        raise InstallerError("backup is damaged; refusing to restore:\n  " + "\n  ".join(problems))

    a = manifest["archcfg"]
    orig_sha = a["original_sha256"]
    inst_sha = a.get("installed_sha256")
    original = (bdir / a["backup"]).read_bytes() if "backup" in a else (bdir / "files" / ARCHCFG_REL).read_bytes()
    if sha256_bytes(original) != orig_sha:
        raise InstallerError("backup default.archcfg does not match manifest sha256")

    print(f"game folder : {root}")
    print("mode        : overlay (restore)")

    # 1) config first: remove our line
    current = archcfg.read_bytes() if archcfg.is_file() else b""
    cur_sha = sha256_bytes(current)
    kept_backup = False
    if cur_sha == orig_sha:
        print(f"  {ARCHCFG_REL}: already original (sha256 {short(orig_sha)})")
    elif cur_sha == inst_sha:
        atomic_write_bytes(archcfg, original, like=archcfg)
        print(f"  {ARCHCFG_REL}: original bytes restored (sha256 {short(orig_sha)})")
    else:
        # Config changed after install (another mod, manual edit, update).
        stripped, removed = strip_marker_lines(current)
        if removed:
            atomic_write_bytes(archcfg, stripped, like=archcfg)
            print(f"  {ARCHCFG_REL}: removed {removed} '..\\el_overlay' line(s), kept other changes")
        else:
            print(f"  {ARCHCFG_REL}: no '..\\el_overlay' line present; left as is")
        if sha256_bytes(archcfg.read_bytes()) != orig_sha:
            kept_backup = True
            print(
                "  WARNING: default.archcfg has changes made after install; it is not byte-identical to the\n"
                f"           original backup. Compare with {bdir / 'files' / ARCHCFG_REL}."
            )
        else:
            print(f"  {ARCHCFG_REL}: byte-identical to original again (sha256 {short(orig_sha)})")

    if not kept_backup and sha256_bytes(archcfg.read_bytes()) != orig_sha:
        raise InstallerError("restore verification failed: default.archcfg sha256 does not match original")

    # 2) remove overlay files we created (only if unchanged since install)
    for item in manifest.get("created", []):
        rel = item["path"]
        dest = root / rel
        if not dest.exists():
            continue
        if dest.is_file() and sha256_file(dest) in (item["sha256"],):
            dest.unlink()
            print(f"  removed {rel}")
        else:
            print(f"  left {rel} in place (content differs from what the installer wrote)")

    # clean up empty overlay directories (never delete non-empty ones)
    for d in (
        root / OVERLAY_DIRNAME / "globalbundles",
        root / OVERLAY_DIRNAME / "interface" / "bundles" / "gfx",
        root / OVERLAY_DIRNAME / "interface" / "bundles",
        root / OVERLAY_DIRNAME / "interface",
        root / OVERLAY_DIRNAME,
    ):
        try:
            d.rmdir()
        except OSError:
            pass

    if kept_backup:
        print("RESULT: partial restore - our overlay line is gone, backup folder kept for safety.")
        return 1

    # 3) clean backup
    shutil.rmtree(bdir)
    print("  backup folder removed")
    print("RESULT: restored to original (default.archcfg sha256 verified, overlay files removed)")
    return 0


# ---------------------------------------------------------------------------
# ARCHIVE MODE (optional fallback): patch *.arch05 entries and loose files
# ---------------------------------------------------------------------------


def _find_archives(root: Path) -> list[Path]:
    out = []
    for p in sorted(root.rglob("*.arch05")):
        try:
            rel = p.relative_to(root)
        except ValueError:
            continue
        parts = rel.parts
        if any(part.startswith(BACKUP_DIRNAME) or part == OVERLAY_DIRNAME for part in parts[:-1]):
            continue
        if len(parts) > 3:
            continue
        if p.is_file():
            out.append(p)
    return out


def archive_install(root: Path, payloads: Payloads, dry_run: bool, style: str = DEFAULT_STYLE) -> int:
    bdir = backup_dir_of(root)
    manifest = load_manifest(bdir) if bdir.exists() else None
    if bdir.exists() and manifest is None:
        raise InstallerError(f"backup folder {bdir} exists but has no manifest.json. Move it aside and re-run.")
    if manifest is not None and manifest.get("mode") != "archive":
        raise InstallerError(
            f"existing backup at {bdir} is from --mode {manifest.get('mode')}. Run --restore first."
        )

    archives = _find_archives(root)
    ltar_mod = _load_sibling_module("ltar05", "ltar05.py")
    print(f"game folder : {root}")
    print("mode        : archive (patching *.arch05 entries / loose game files)")
    print(f"style       : {style} — {STYLES[style]['label']}")
    print(f"payloads    : {payloads.label}" + (" (SHA256SUMS verified)" if payloads.checked_sums else ""))
    for w in payloads.warnings:
        print(f"warning     : {w}")

    targets = archive_payload_map(style)
    loose_map = loose_files_for(style)
    archive_required = archive_required_for(style)
    strings_payload = STYLES[style]["strings"]
    strings_manifest = STYLES[style]["manifest"]

    # 1) scan archive tables; only decompress entries whose file name is a target
    plan_archives: list[dict] = []
    already: list[str] = []
    fuzzy: list[str] = []
    unreadable: list[str] = []
    payload_cache = {n: payloads.read(n) for n in archive_required}
    for arch in archives:
        try:
            tables = ltar_read_tables(arch)
        except (LtarError, OSError) as e:
            unreadable.append(f"{arch.relative_to(root)}: {e}")
            continue
        hits: list[tuple[dict, str]] = []
        for e in tables["entries"]:
            base = e["name"].lower()
            if base in targets:
                pname = targets[base]
                try:
                    needs = ltar_extract_entry(arch, e, tables) != payload_cache[pname]
                except LtarError:
                    needs = True
                if needs:
                    hits.append((e, pname))
                else:
                    already.append(pname)
            elif any(k in base for k in ("globalresources", "font_latin", "fonts_latin", "string.strdb")):
                fuzzy.append(f"{arch.relative_to(root)} :: {e['path']}")
        if hits:
            # E1 tools/ltar05.py locates the target entries as well (cross-check + preferred patcher)
            e1_ok = False
            if ltar_mod is not None and arch.stat().st_size <= E1_MEM_LIMIT:
                try:
                    e1_ar = ltar_mod.read_archive(str(arch), load_data=False)
                    e1_names = set(_e1_paths(e1_ar))
                    local_names = {e["path"] for e in tables["entries"]}
                    e1_ok = True
                    if e1_names != local_names:
                        print(
                            f"note        : ltar05.py listed {len(e1_names)} entries for {arch.name}, "
                            f"built-in reader {len(local_names)}; using built-in reader"
                        )
                        e1_ok = False
                    else:
                        missing_e1 = [p for _e, pn in hits if not ltar_mod.find_entries(e1_ar, pn)]
                        if missing_e1:
                            print(f"note        : ltar05.py could not locate {missing_e1} in {arch.name}; using built-in reader")
                            e1_ok = False
                    del e1_ar
                except Exception as ex:
                    print(f"note        : ltar05.py could not read {arch.name} ({ex}); using built-in reader")
            elif ltar_mod is not None:
                print(
                    f"note        : {arch.name} is {human_size(arch.stat().st_size)} (> {human_size(E1_MEM_LIMIT)}); "
                    "using built-in streaming patcher to keep memory low"
                )
            plan_archives.append({"path": arch, "tables": tables, "hits": hits, "e1_ok": e1_ok})

    plan_loose: list[dict] = []
    for rel, pname in loose_map.items():
        p = root / rel
        if p.is_file() and sha256_file(p) != payloads.sha[pname]:
            plan_loose.append({"path": p, "rel": rel, "payload": pname})

    found = set(already) | {n for pa in plan_archives for _e, n in pa["hits"]} | {pl["payload"] for pl in plan_loose}
    for rel, pname in loose_map.items():
        if (root / rel).is_file():
            found.add(pname)

    if strings_payload not in found or "font_latin.embb" not in found:
        lines = [
            "expected game assets were not found; nothing was changed.",
            f"Archives scanned: {len(archives)}" + (f" ({len(unreadable)} unreadable)" if unreadable else ""),
        ]
        for u in unreadable:
            lines.append(f"  unreadable: {u}")
        lines.append("Target entries looked for (by file name): " + ", ".join(targets))
        missing = [n for n, p in ((strings_payload, "string bundle"), ("font_latin.embb", "font bundle")) if n not in found]
        lines.append("Missing: " + ", ".join(missing))
        if fuzzy:
            lines.append("Related entries that DO exist (for diagnostics):")
            lines += [f"  {f}" for f in fuzzy[:25]]
        lines.append("Loose paths checked: " + ", ".join(loose_map))
        lines.append("This install may not be a layout archive mode understands. Try: --mode overlay (default),")
        lines.append("or run --check / send this output to the maintainer.")
        raise InstallerError("\n".join(lines))
    for n in (strings_manifest, "font_latin.bndlxml05"):
        if n not in found:
            print(f"warning     : {n} not found in any archive or loose file; only the .embb will be replaced")
    if unreadable:
        print(f"warning     : {len(unreadable)} archive(s) could not be read (skipped):")
        for u in unreadable:
            print(f"  {u}")

    # 2) print plan
    touched_size = 0
    for pa in plan_archives:
        rel = pa["path"].relative_to(root).as_posix()
        touched_size += pa["path"].stat().st_size
        print(f"  patch archive {rel} ({human_size(pa['path'].stat().st_size)})")
        for e, pname in pa["hits"]:
            print(f"    - {e['path']}  <-  {pname} ({human_size(payloads.size[pname])}, sha256 {short(payloads.sha[pname])})")
    for pl in plan_loose:
        touched_size += pl["path"].stat().st_size
        print(f"  replace loose {pl['rel']}  <-  {pl['payload']} (sha256 {short(payloads.sha[pl['payload']])})")
    if not plan_archives and not plan_loose:
        print("  target entries already contain the Greek payloads (nothing to replace)")

    # 3) existing backup checks
    old_files: dict[str, dict] = {}
    if manifest is not None:
        problems = verify_backup_files(bdir, manifest)
        if problems:
            raise InstallerError("existing backup is damaged:\n  " + "\n  ".join(problems) + "\nRefusing to touch the game.")
        old_files = {item["path"]: item for item in manifest.get("backed_up", [])}
        installed_of: dict[str, str | None] = {}
        for a in manifest.get("archives", []):
            installed_of[a["path"]] = a.get("installed_sha256")
        for l in manifest.get("loose", []):
            installed_of[l["path"]] = l.get("installed_sha256")
        for item in manifest.get("backed_up", []):
            cur = root / item["path"]
            cur_sha = sha256_file(cur) if cur.is_file() else None
            if cur_sha == item["sha256"] or (installed_of.get(item["path"]) and cur_sha == installed_of[item["path"]]):
                continue
            print(f"note: {item['path']} changed since the previous install; old backup will be superseded.")
            archived = supersede_backup_dir(bdir, root)
            print(f"note: old backup moved to {archived.name}")
            manifest = None
            old_files = {}
            break

    # 4) free space check
    free = shutil.disk_usage(root).free
    needed = touched_size + 64 * 1024 * 1024
    if free < needed:
        raise InstallerError(
            f"not enough free disk space: need about {human_size(needed)} in {root}, only {human_size(free)} free"
        )
    print(f"disk space  : {human_size(free)} free, about {human_size(needed)} needed for backups + temp files")
    if dry_run:
        print("dry run: no files were changed")
        return 0

    # Truly idempotent: nothing to replace and manifest already installed in this style.
    if (
        not plan_archives
        and not plan_loose
        and manifest is not None
        and manifest.get("status") == "installed"
        and manifest.get("style", DEFAULT_STYLE) == style
    ):
        want_payloads = {n: {"sha256": payloads.sha[n], "size": payloads.size[n]} for n in archive_required}
        if manifest.get("package_version") != VERSION or manifest.get("payloads") != want_payloads:
            manifest["package_version"] = VERSION
            manifest["payloads"] = want_payloads
            save_manifest(bdir, manifest)
        print("already installed and up to date (nothing changed)")
        print("installed OK (archive mode)")
        print(f"  style       : {style} — {STYLES[style]['label']}")
        print(f"  backup      : {bdir.relative_to(root)}/ (restore with: ./install.sh --restore)")
        print("  Steam launch language must be English. Run ./install.sh --check next.")
        return 0

    old_manifest = manifest
    old_archives = {a["path"]: a for a in (old_manifest or {}).get("archives", [])}
    old_loose = {l["path"]: l for l in (old_manifest or {}).get("loose", [])}

    # 5) backup everything we are about to touch BEFORE writing
    bdir.mkdir(parents=True, exist_ok=True)
    planned = [pa["path"] for pa in plan_archives] + [pl["path"] for pl in plan_loose]
    new_backed: list[dict] = []
    for p in planned:
        rel = p.relative_to(root).as_posix()
        if rel in old_files:
            new_backed.append(dict(old_files[rel]))
            continue
        orig_sha = sha256_file(p)
        backup_rel = f"files/{rel}"
        copy_file_atomic(p, bdir / backup_rel, expect_sha=orig_sha)
        new_backed.append({"path": rel, "backup": backup_rel, "sha256": orig_sha, "size": p.stat().st_size})
    backed_rels = {x["path"] for x in new_backed}
    for rel, item in old_files.items():
        if rel not in backed_rels and (root / rel).is_file():
            new_backed.append(dict(item))  # still patched from an earlier run

    now = utcnow()
    manifest = {
        "manifest_version": 1,
        "tool": TOOL_NAME,
        "package_version": VERSION,
        "mode": "archive",
        "style": style,
        "status": "installing",
        "created_at": (old_manifest or {}).get("created_at", now),
        "updated_at": now,
        "game_dir": str(root),
        "payloads": {n: {"sha256": payloads.sha[n], "size": payloads.size[n]} for n in archive_required},
        "backed_up": new_backed,
        "archives": [],
        "loose": [],
        "created": [],
    }
    save_manifest(bdir, manifest)

    # 6) patch archives
    handled_archives: set[str] = set()
    for pa in plan_archives:
        arch: Path = pa["path"]
        rel = arch.relative_to(root).as_posix()
        tables = pa["tables"]
        backup_arch = bdir / "files" / rel
        repl: dict[int, bytes] = {}
        entry_info = []
        prev = old_archives.get(rel, {})
        prev_entries = {e["path"]: e for e in prev.get("entries", [])}
        for e, pname in pa["hits"]:
            data = payload_cache[pname]
            repl[e["index"]] = data
            pe = prev_entries.get(e["path"], {})
            try:
                orig_sha = sha256_bytes(ltar_extract_entry(backup_arch, e, tables))
                orig_size = e["size"]
            except Exception:
                orig_sha = pe.get("original_sha256")
                orig_size = pe.get("original_size", e["size"])
            entry_info.append(
                {
                    "path": e["path"],
                    "payload": pname,
                    "original_size": orig_size,
                    "original_sha256": orig_sha,
                    "installed_sha256": payloads.sha[pname],
                    "installed_size": len(data),
                }
            )
        tmp = arch.with_name(f"{arch.name}.greekmod.tmp")
        tmp.unlink(missing_ok=True)
        backend = "builtin-stream"
        try:
            # Prefer E1's tools/ltar05.py (read_archive -> replace_entries -> write_archive_bytes)
            # for archives that fit comfortably in memory; otherwise stream-copy.
            if pa.get("e1_ok") and ltar_mod is not None:
                try:
                    e1_ar = ltar_mod.read_archive(str(arch), load_data=False)
                    specs = [(tables["entries"][i]["path"], data) for i, data in sorted(repl.items())]
                    ltar_mod.replace_entries(e1_ar, specs)
                    new_bytes = ltar_mod.write_archive_bytes(e1_ar, recompress_all=False)
                    del e1_ar
                    with open(tmp, "wb") as f:
                        f.write(new_bytes)
                        f.flush()
                        os.fsync(f.fileno())
                    del new_bytes
                    backend = "ltar05.py"
                except Exception as ex:
                    print(f"note        : ltar05.py replace failed for {arch.name} ({ex}); using built-in streaming patcher")
                    tmp.unlink(missing_ok=True)
            if backend == "builtin-stream":
                ltar_patch_archive(arch, tmp, tables, repl)
                with open(tmp, "r+b") as f:
                    os.fsync(f.fileno())
            _verify_patched_archive(arch, tmp, tables, repl)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        try:
            os.chmod(tmp, arch.stat().st_mode & 0o7777)
        except OSError:
            pass
        os.replace(tmp, arch)
        _fsync_dir(arch.parent)
        manifest["archives"].append(
            {
                "path": rel,
                "backup": f"files/{rel}",
                "original_sha256": sha256_file(backup_arch),
                "original_size": backup_arch.stat().st_size,
                "installed_sha256": sha256_file(arch),
                "installed_size": arch.stat().st_size,
                "backend": backend,
                "entries": entry_info,
            }
        )
        handled_archives.add(rel)
        print(f"  patched {rel}: {len(repl)} entr{'y' if len(repl) == 1 else 'ies'} replaced [{backend}]")

    # carry over archive records for archives already up to date (idempotent re-install)
    for rel, prev in old_archives.items():
        if rel in handled_archives:
            continue
        cur = root / rel
        if not cur.is_file():
            continue
        entries = []
        for ent in prev.get("entries", []):
            ent2 = dict(ent)
            if ent.get("payload") in payloads.sha:
                ent2["installed_sha256"] = payloads.sha[ent["payload"]]
                ent2["installed_size"] = payloads.size[ent["payload"]]
            entries.append(ent2)
        rec = dict(prev)
        rec["installed_sha256"] = sha256_file(cur)
        rec["installed_size"] = cur.stat().st_size
        rec["entries"] = entries
        manifest["archives"].append(rec)

    # 7) loose files
    handled_loose: set[str] = set()
    for pl in plan_loose:
        p: Path = pl["path"]
        rel = pl["rel"]
        pname = pl["payload"]
        data = payload_cache[pname]
        orig_backup = bdir / "files" / rel
        manifest["loose"].append(
            {
                "path": rel,
                "payload": pname,
                "backup": f"files/{rel}",
                "original_sha256": sha256_file(orig_backup),
                "original_size": orig_backup.stat().st_size,
                "installed_sha256": payloads.sha[pname],
                "installed_size": len(data),
            }
        )
        handled_loose.add(rel)
        if sha256_file(p) != payloads.sha[pname]:
            atomic_write_bytes(p, data, like=p)
        if sha256_file(p) != payloads.sha[pname]:
            raise InstallerError(f"verification failed right after writing {p}")
        print(f"  replaced {rel}")
    for rel, prev in old_loose.items():
        if rel in handled_loose:
            continue
        p = root / rel
        if not p.is_file():
            continue
        rec = dict(prev)
        pname = rec.get("payload") or loose_map.get(rel)
        if pname in payloads.sha:
            rec["payload"] = pname
            rec["installed_sha256"] = payloads.sha[pname]
            rec["installed_size"] = payloads.size[pname]
        manifest["loose"].append(rec)

    manifest["status"] = "installed"
    save_manifest(bdir, manifest)
    print("installed OK (archive mode)")
    print(f"  backup      : {bdir.relative_to(root)}/ (restore with: ./install.sh --restore)")
    print("  Steam launch language must be English. Run ./install.sh --check next.")
    return 0


def archive_check(root: Path, payloads: Payloads, style: str | None = None) -> int:
    bdir = backup_dir_of(root)
    manifest = load_manifest(bdir) if bdir.exists() else None
    installed_style = (manifest or {}).get("style", DEFAULT_STYLE)
    check_style = style or installed_style
    print(f"game folder : {root}")
    print("mode        : archive")
    print(f"style       : {check_style} — {STYLES[check_style]['label']}")
    ok = True

    def report(name: str, good: bool, detail: str) -> None:
        nonlocal ok
        if not good:
            ok = False
        print(f"  [{'OK' if good else 'FAIL'}] {name}: {detail}")

    if manifest is None or manifest.get("mode") != "archive":
        report("backup manifest", False, "no archive-mode backup manifest found (nothing installed in archive mode)")
        print("RESULT: NOT installed correctly")
        return 1
    probs = verify_backup_files(bdir, manifest)
    if style is not None and installed_style != style:
        probs = [*probs, f"installed style is {installed_style!r}, expected {style!r}"]
    report("backup files", not probs, "all intact" if not probs else "; ".join(probs))
    for a in manifest.get("archives", []):
        p = root / a["path"]
        if not p.is_file():
            report(a["path"], False, "archive missing")
            continue
        got = sha256_file(p)
        report(a["path"], got == a["installed_sha256"], f"sha256 {short(got)}" + ("" if got == a["installed_sha256"] else f", expected {short(a['installed_sha256'])}"))
        try:
            tables = ltar_read_tables(p)
            by_path = {e["path"]: e for e in tables["entries"]}
            for ent in a.get("entries", []):
                e = by_path.get(ent["path"])
                if e is None:
                    report(f"{a['path']} :: {ent['path']}", False, "entry missing")
                    continue
                data = ltar_extract_entry(p, e, tables)
                got_sha = sha256_bytes(data)
                report(f"{a['path']} :: {ent['path']}", got_sha == ent["installed_sha256"], f"sha256 {short(got_sha)}")
        except LtarError as ex:
            report(a["path"], False, f"unreadable: {ex}")
    for l in manifest.get("loose", []):
        p = root / l["path"]
        if not p.is_file():
            report(l["path"], False, "missing")
        else:
            got = sha256_file(p)
            report(l["path"], got == l["installed_sha256"], f"sha256 {short(got)}")
    print("RESULT: " + ("installed and verified" if ok else "NOT installed correctly (see FAIL lines)"))
    return 0 if ok else 1


def archive_restore(root: Path) -> int:
    bdir = backup_dir_of(root)
    if not bdir.exists():
        print(f"nothing to restore: no {BACKUP_DIRNAME}/ folder in {root}")
        return 0
    manifest = load_manifest(bdir)
    if manifest is None:
        raise InstallerError(f"{bdir} exists but manifest.json is missing; cannot restore safely")
    if manifest.get("mode") != "archive":
        raise InstallerError(f"backup at {bdir} is for mode {manifest.get('mode')!r}; run --restore with --mode {manifest.get('mode')}")
    problems = verify_backup_files(bdir, manifest)
    if problems:
        raise InstallerError("backup is damaged; refusing to restore:\n  " + "\n  ".join(problems))
    print(f"game folder : {root}")
    print("mode        : archive (restore)")
    for item in manifest.get("backed_up", []):
        bp = bdir / item["backup"]
        target = root / item["path"]
        cur_sha = sha256_file(target) if target.is_file() else None
        if cur_sha == item["sha256"]:
            print(f"  {item['path']}: already original")
            continue
        copy_file_atomic(bp, target, expect_sha=item["sha256"])
        if sha256_file(target) != item["sha256"]:
            raise InstallerError(f"restore verification failed for {item['path']}")
        print(f"  {item['path']}: restored original (sha256 {short(item['sha256'])})")
    shutil.rmtree(bdir)
    print("  backup folder removed")
    print("RESULT: restored to original (all sha256 verified)")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def normalize_style(raw: str | None) -> str | None:
    if raw is None:
        return None
    value = raw.strip().lower()
    value = STYLE_ALIASES.get(value, value)
    if value not in STYLES:
        raise InstallerError(f"unknown style {raw!r}; choose full or subtitles")
    return value


def installed_style_of(root: Path, mode: str) -> str | None:
    bdir = backup_dir_of(root)
    manifest = load_manifest(bdir) if (bdir / "manifest.json").is_file() else None
    if manifest and manifest.get("mode") == mode:
        return manifest.get("style", DEFAULT_STYLE)
    return None


def choose_style_interactive(default: str = DEFAULT_STYLE) -> str:
    print("Choose a Greek language style:")
    print("  1) Full Greek — UI, menus, HUD, items, tutorials, dialogue and subtitles all in Greek")
    print("  2) Subtitles & dialogue only — spoken dialogue and subtitles in Greek; UI, menus, items and tutorials stay English")
    while True:
        try:
            answer = input("Select 1 or 2 [1]: ").strip().lower()
        except EOFError:
            return default
        if answer in ("", "1", "full"):
            return "full"
        if answer in ("2", "subtitles", "subtitles-only", "dialogue", "dialog", "subs"):
            return "subtitles"
        print("Please enter 1 or 2.")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="install.sh",
        description="Greek localization installer for Middle-earth: Shadow of Mordor (GOTY, Steam).",
        epilog=(
            "Default action: install (overlay mode). Use --dry-run to preview, --check to verify, --restore to uninstall. "
            "Run without --style in a terminal to pick Full Greek or Subtitles & dialogue only interactively."
        ),
    )
    ap.add_argument("--game-dir", metavar="PATH", help="Shadow of Mordor game folder (contains x64/default.archcfg and *.arch05)")
    ap.add_argument("--mode", choices=("overlay", "archive"), default="overlay", help="install method (default: overlay)")
    ap.add_argument(
        "--style",
        choices=("full", "subtitles"),
        default=None,
        help="language style: 'full' (all text Greek) or 'subtitles' (only dialogue/subtitles Greek; UI stays English). "
             "Default: ask when interactive, otherwise full; --check auto-detects the installed style.",
    )
    ap.add_argument("--payload-dir", metavar="DIR", help="folder with the payload .embb/.bndlxml05 files (default: package payload/)")
    ap.add_argument("--dry-run", action="store_true", help="show what would be done, change nothing")
    ap.add_argument("--check", action="store_true", help="verify the installed Greek files and backup")
    ap.add_argument("--restore", action="store_true", help="uninstall: restore original files and remove the overlay")
    ap.add_argument("--version", action="version", version=f"{TOOL_NAME} {VERSION}")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.game_dir:
            root = normalize_game_dir(Path(args.game_dir), explicit=True)
        else:
            root = auto_discover_game_dir()

        print(f"Shadow of Mordor Greek installer v{VERSION}")

        if args.check and args.restore:
            raise InstallerError("use either --check or --restore, not both")

        # --restore does not need payloads
        if args.restore:
            # Determine mode from the manifest if present (mode flag is only a hint)
            bdir = backup_dir_of(root)
            manifest = load_manifest(bdir) if bdir.exists() else None
            mode = manifest.get("mode") if manifest else args.mode
            if mode == "archive":
                return archive_restore(root)
            return overlay_restore(root)

        if args.check:
            style = normalize_style(args.style) or installed_style_of(root, args.mode) or DEFAULT_STYLE
        else:
            style = normalize_style(args.style)
            if style is None:
                style = choose_style_interactive() if sys.stdin.isatty() else DEFAULT_STYLE

        if args.mode == "overlay":
            required = style_required(style)
        else:
            required = archive_required_for(style)
        payloads = resolve_payloads(args.payload_dir, required)

        if args.check:
            if args.mode == "overlay":
                return overlay_check(root, payloads, style)
            return archive_check(root, payloads, style)
        if args.mode == "overlay":
            return overlay_install(root, payloads, args.dry_run, style)
        return archive_install(root, payloads, args.dry_run, style)
    except InstallerError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except PermissionError as e:
        print(f"error: permission denied: {e}\nClose the game and check that you own the game folder (no root needed).", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
