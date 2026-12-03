"""ROM hash utilities.

RetroAchievements identifies ROMs by an "RA hash" computed per-platform.
For most cartridge systems the RA hash is an MD5 of the raw ROM data, sometimes
with a platform-specific header stripped first.  Disc-based systems (PlayStation,
Saturn, Dreamcast, etc.) require the external RAHasher binary — those are handled
by rahasher.py which is tried first in the download flow.

RA hash algorithm sources:
  https://github.com/RetroAchievements/rcheevos/blob/master/src/rhash/
"""

import hashlib
import logging
import struct
import zipfile
from pathlib import Path

logger = logging.getLogger(__name__)


def _matches(member_name: str, prefer_name: str | None) -> bool:
    """True if an archive member's stem matches the expected ROM name."""
    if not prefer_name:
        return False
    return Path(member_name).stem.lower() == Path(prefer_name).stem.lower()


# Extensions treated as ROM files when extracting archives
_ROM_EXTENSIONS = {
    ".nes", ".fds",                                      # Nintendo
    ".sfc", ".smc",                                      # SNES
    ".gba", ".gb", ".gbc",                               # Game Boy
    ".n64", ".z64", ".v64",                              # N64
    ".nds", ".3ds",                                      # DS
    ".md", ".gen", ".smd", ".32x",                       # Sega
    ".sms", ".gg",                                       # Master System / Game Gear
    ".pce",                                              # PC Engine
    ".ngp", ".ngc",                                      # Neo Geo Pocket
    ".ws", ".wsc",                                       # WonderSwan
    ".lnx",                                              # Atari Lynx
    ".a26", ".a78",                                      # Atari 2600 / 7800
    ".col",                                              # Colecovision
    ".int",                                              # Intellivision
    ".vb",                                               # Virtual Boy
    ".min",                                              # Pokemon Mini
    ".hex",                                              # Arduboy
    ".bin", ".rom",                                      # Generic cartridge
    ".iso", ".cue", ".chd", ".bin",                      # Disc images
    ".rvz", ".wbfs", ".wia", ".gcz",                     # GameCube / Wii disc images
    ".wad",                                              # WiiWare
    ".psp", ".cso",                                      # PSP
}


# ---------------------------------------------------------------------------
# Cartridge system hashers
# ---------------------------------------------------------------------------

def md5_file(path: Path) -> str:
    """MD5 of the raw file bytes — correct for most cartridge systems."""
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def md5_nes(path: Path) -> str:
    """NES: MD5 of ROM data, skip 16-byte iNES header if magic 'NES\\x1a' present."""
    with open(path, "rb") as f:
        header = f.read(16)
        data = f.read() if header[:4] == b"NES\x1a" else header + f.read()
    return hashlib.md5(data).hexdigest()


def md5_fds(path: Path) -> str:
    """Famicom Disk System: skip 16-byte FDS header if magic '\\x01*NINTENDO-HVC*' present."""
    with open(path, "rb") as f:
        header = f.read(16)
        # FDS header magic: 0x01 followed by ASCII "*NINTENDO-HVC*"
        data = f.read() if header[0:1] == b"\x01" and b"NINTENDO-HVC" in header else header + f.read()
    return hashlib.md5(data).hexdigest()


def md5_lynx(path: Path) -> str:
    """Atari Lynx: skip 64-byte LYNX header if 'LYNX' magic present at offset 0."""
    with open(path, "rb") as f:
        magic = f.read(4)
        f.seek(0)
        if magic == b"LYNX":
            f.read(64)  # skip header
            data = f.read()
        else:
            data = f.read()
    return hashlib.md5(data).hexdigest()


def md5_a7800(path: Path) -> str:
    """Atari 7800: skip 128-byte A7800 header if magic 'ATARI7800' present at offset 1."""
    with open(path, "rb") as f:
        header = f.read(128)
        if header[1:10] == b"ATARI7800":
            data = f.read()
        else:
            f.seek(0)
            data = f.read()
    return hashlib.md5(data).hexdigest()


def md5_snes(path: Path) -> str:
    """SNES: skip a 512-byte copier header when present, per rcheevos rc_hash_snes:
    strip 512 iff `size % 0x2000 == 512`. Headerless No-Intro ROMs are unaffected.
    (In prod RAHasher handles this; this keeps the Python fallback faithful.)"""
    with open(path, "rb") as f:
        data = f.read()
    if (len(data) % 0x2000) == 512:
        data = data[512:]
    return hashlib.md5(data).hexdigest()


def md5_pce(path: Path) -> str:
    """PC Engine: skip a 512-byte copier header when present, per rcheevos
    rc_hash_pce: strip 512 iff `size & 512`. Headerless ROMs are unaffected."""
    with open(path, "rb") as f:
        data = f.read()
    if len(data) & 512:
        data = data[512:]
    return hashlib.md5(data).hexdigest()


def md5_arduboy(path: Path) -> str:
    """Arduboy: hash the Intel-HEX as text, per RA's canonical algorithm.

    Faithful port of rcheevos `rc_hash_text` (the function `rc_hash_arduboy` calls)
    — src/rhash/hash_rom.c. It emits each line's content followed by a single '\\n',
    so \\r\\n / \\r / \\n all normalize to '\\n' AND a trailing newline is always
    appended. Hashing raw bytes makes every CRLF dump (e.g. the 'Erwin's Collection'
    set) miss; verified to reproduce RA's accepted hash exactly (game 9286).
    Source of truth for hashers is rcheevos rc_hash — see services/CLAUDE.md."""
    with open(path, "rb") as f:
        data = f.read()
    h = hashlib.md5()
    i, n = 0, len(data)
    while i < n:
        start = i
        while i < n and data[i] != 0x0D and data[i] != 0x0A:   # not \r or \n
            i += 1
        h.update(data[start:i])
        h.update(b"\n")
        if i < n and data[i] == 0x0D:   # skip \r
            i += 1
        if i < n and data[i] == 0x0A:   # skip \n (handles \r\n)
            i += 1
    return h.hexdigest()


def md5_gamecube(path: Path) -> str:
    """GameCube: faithful port of rcheevos rc_hash_gamecube /
    rc_hash_nintendo_disc_partition (src/rhash/hash_disc.c). Hashes the partition
    header + the main.dol code/data segments — NOT the whole disc — which is why a
    losslessly-decompressed ISO (e.g. nodtool's RVZ→ISO output) matches RA. Returns
    the hash, or '' if the file isn't a GameCube disc. (The standalone RALibretro
    RAHasher's GameCube hash lags RA's server, so we compute it ourselves.)"""
    base_header = 0x2440
    max_header = 1024 * 1024
    chunk = 1024 * 1024
    h = hashlib.md5()
    with open(path, "rb") as f:
        f.seek(0x1c)
        if f.read(4) != b"\xc2\x33\x9f\x3d":          # GameCube magic word
            return ""
        # Apploader sizes (big-endian) → total header size.
        f.seek(base_header + 0x14)
        body = struct.unpack(">I", f.read(4))[0]
        trailer = struct.unpack(">I", f.read(4))[0]
        header_size = min(base_header + 0x20 + body + trailer, max_header)
        # 1) hash the partition header
        f.seek(0)
        header = f.read(header_size)
        h.update(header)
        # main.dol offset is big-endian at 0x420 within the header
        dol_offset = struct.unpack_from(">I", header, 0x420)[0]
        # DOL header: 7 code + 11 data segments — offsets at 0x00.., sizes at 0x90..
        f.seek(dol_offset)
        addr = f.read(0xD8)
        if len(addr) < 0xD8:
            return ""
        # 2) hash each non-empty segment, in order
        for ix in range(18):
            off = struct.unpack_from(">I", addr, ix * 4)[0]
            size = struct.unpack_from(">I", addr, 0x90 + ix * 4)[0]
            if size == 0:
                continue
            f.seek(off)
            remaining = size
            while remaining > 0:
                data = f.read(min(remaining, chunk))
                if not data:
                    break
                h.update(data)
                remaining -= len(data)
    return h.hexdigest()


def md5_n64(path: Path) -> str:
    """N64: MD5 of ROM data, byte-swap v64 (byte-swapped) or n64 (word-swapped) to z64 first."""
    with open(path, "rb") as f:
        data = bytearray(f.read())
    if len(data) >= 4:
        # Detect byte order from magic bytes
        if data[0:4] == b"\x37\x80\x40\x12":  # v64 (byte-swapped)
            for i in range(0, len(data) - 1, 2):
                data[i], data[i + 1] = data[i + 1], data[i]
        elif data[0:4] == b"\x40\x12\x37\x80":  # n64 (word-swapped)
            for i in range(0, len(data) - 3, 4):
                data[i:i + 4] = data[i + 3:i - 1:-1]
        # z64 (big-endian) needs no conversion
    return hashlib.md5(bytes(data)).hexdigest()


# ---------------------------------------------------------------------------
# System name → hasher mapping
# (keys should match the system strings stored in Download.system)
# ---------------------------------------------------------------------------

_SYSTEM_HASHERS = {
    # NES / Famicom
    "NES": md5_nes,
    "Nintendo Entertainment System": md5_nes,
    "Famicom": md5_nes,

    # FDS
    "FDS": md5_fds,
    "Famicom Disk System": md5_fds,

    # N64
    "Nintendo 64": md5_n64,
    "N64": md5_n64,

    # Atari Lynx
    "Atari Lynx": md5_lynx,
    "Lynx": md5_lynx,

    # Atari 7800
    "Atari 7800": md5_a7800,

    # Arduboy (.hex text — line-ending normalized)
    "Arduboy": md5_arduboy,

    # SNES — 512-byte copier-header skip
    "SNES": md5_snes,
    "Super Nintendo Entertainment System": md5_snes,
    "Super Nintendo": md5_snes,
    "Super Famicom": md5_snes,

    # PC Engine / TurboGrafx-16 — 512-byte copier-header skip
    "PC Engine / TurboGrafx-16": md5_pce,
    "PC Engine": md5_pce,
    "TurboGrafx-16": md5_pce,

    # All other cartridge systems fall through to md5_file (the default)
}

# Disc-based systems that require RAHasher — Python MD5 will NOT produce a
# correct RA hash for these.  The download flow tries RAHasher first; these
# are listed here so we can surface a warning when it isn't available.
DISC_SYSTEMS = {
    "PlayStation",
    "PlayStation 2",
    "PlayStation Portable",
    "Sega CD",
    "Saturn",
    "Dreamcast",
    "3DO Interactive Multiplayer",
    "PC Engine CD",
    "PC-FX",
    "TurboGrafx CD",
    "GameCube",
    "Wii",
    "Wii U",
    "Atari Jaguar CD",
}


def _hash_from_archive(path: Path, system: str, prefer_name: str | None = None) -> str | None:
    """Extract a ROM-like file from a .zip/.7z and hash it. Prefers a member whose
    stem matches prefer_name (multi-ROM archives); else the largest, logging when
    that heuristic is used on an ambiguous archive."""
    import tempfile
    suffix = path.suffix.lower()
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            if suffix == ".zip":
                with zipfile.ZipFile(path, "r") as zf:
                    zf.extractall(tmp)
            elif suffix == ".7z":
                import py7zr
                with py7zr.SevenZipFile(path, mode="r") as zf:
                    zf.extractall(path=tmp)
            else:
                return None
            candidates = [f for f in tmp.rglob("*") if f.is_file()]
            rom_candidates = [f for f in candidates if f.suffix.lower() in _ROM_EXTENSIONS]
            targets = rom_candidates or candidates
            if not targets:
                return None
            match = next((f for f in targets if _matches(f.name, prefer_name)), None)
            if match is not None:
                best = match
            else:
                best = max(targets, key=lambda f: f.stat().st_size)
                if len(targets) > 1:
                    logger.warning("Archive %s has %d candidates; hashed largest (%s) — no name match",
                                   path.name, len(targets), best.name)
            hasher = _SYSTEM_HASHERS.get(system, md5_file)
            return hasher(best)
    except Exception:
        return None


def hash_rom(path: Path, system: str = "", prefer_name: str | None = None) -> str:
    """Hash a ROM using the RA algorithm for its system.

    For disc-based systems this returns a plain MD5 which will NOT match RA's
    hash — rahasher.py should be tried first for those.
    """
    if path.suffix.lower() in (".zip", ".7z"):
        result = _hash_from_archive(path, system, prefer_name)
        if result:
            return result
    hasher = _SYSTEM_HASHERS.get(system, md5_file)
    return hasher(path)


def verify_hash(path: Path, expected: str, system: str = "") -> bool:
    return hash_rom(path, system).lower() == expected.lower()


# ---------------------------------------------------------------------------
# Archive extraction
# ---------------------------------------------------------------------------

def extract_rom_from_zip(zip_path: Path, prefer_name: str | None = None, accept=None) -> Path:
    """Extract the ROM file from a zip archive next to the zip, then delete the zip.
    Prefers a member whose stem matches prefer_name (so multi-ROM zips don't pick
    the wrong game); falls back to the largest, logging when ambiguous.
    `accept(member_name) -> bool`, when given, is the ONLY test of what counts as the
    dump (no fall back to "any file") — a hunt that can't hash-verify passes one so a
    zip holding just an .exe is refused instead of extracted."""
    dest_dir = zip_path.parent
    with zipfile.ZipFile(zip_path, "r") as zf:
        members = zf.infolist()
        if accept is not None:
            rom_members = [m for m in members if not m.filename.endswith("/") and accept(m.filename)]
            if not rom_members:
                raise ValueError(f"No dump of the expected type inside {zip_path.name} "
                                 f"(contains: {', '.join(m.filename for m in members[:5])})")
        else:
            rom_members = [m for m in members if Path(m.filename).suffix.lower() in _ROM_EXTENSIONS]
        if not rom_members:
            rom_members = [m for m in members if not m.filename.endswith("/")]
        if not rom_members:
            raise ValueError(f"No files found inside {zip_path.name}")
        target = next((m for m in rom_members if _matches(m.filename, prefer_name)), None)
        if target is None:
            target = max(rom_members, key=lambda m: m.file_size)
            if len(rom_members) > 1:
                logger.warning("Zip %s has %d ROM members; extracted largest (%s) — no name match",
                               zip_path.name, len(rom_members), target.filename)
        zf.extract(target, dest_dir)
    extracted = dest_dir / target.filename
    zip_path.unlink()
    return extracted
