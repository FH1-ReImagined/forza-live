"""The checks of an uploaded mod or texture pack (website #2), for the isolated scanning worker
(hub_worker.py). Standard library only. Every upload is untrusted: nothing in it is trusted to say
how big it is, what it holds or where it goes.

check(path, kind, work, limits) reads the zip at `path` and returns a Checked: either refused,
with the reason in words for the uploader, or the files to publish (their paths in the zip that
will be made, and where each was decompressed in `work`, counting every byte), with the
manifest.

The rules, on top of the launcher's own (launcher/forza_launcher/mods.py and texture_packs.py,
Add mod... and Add pack..., which a downloaded file must pass):
- A zip of stored or deflated entries only: no encryption, no other compression, no links, no
  device or other special files, at most `max_entries` entries and `max_unpacked` bytes once
  unpacked, no entry over `max_file`, no entry over `ratio_floor` that unpacks to more than
  `max_ratio` times its compressed size, and no zip that unpacks to more than `max_total_ratio`
  times its own size in all, above `total_ratio_floor` (zip bombs). The sizes the zip states are
  not believed: every byte is counted as it is decompressed, and the zip is refused at the first
  byte over a limit.
- Names: relative, "/"-separated, printable ASCII without :*?"<>| or "\\", no "." or ".."
  part, no empty part, no part named like a Windows device (CON, NUL, COM1.txt...), at most 255
  bytes, unique without regard to case.
- The layout the launcher finds: the files at the zip's top or in its one folder.
- An allow-list of what may be in it, by kind:
  - mod: mod.toml (optional), read-me and licence files (.txt, .md) beside it, and media/ with
    files of the game's own types (GAME_TYPES) at the game's paths; no archive under media/
    (the game does not replace whole archives);
  - texture pack: <16 hex digits>.dds or .png textures (in folders too), checked as the game
    reads them (texture_header), pack.toml (optional) and .txt, .md and .toml files.
- No nested archive, executable or script, by name (REFUSED_TYPES) and by what the file starts
  with (MAGIC): a renamed .exe is refused like an .exe.
- Every mod.toml and pack.toml, of either kind and in any folder (the launcher may read one that
  is not the kind's own), at most MAX_MANIFESTS of them: UTF-8 TOML of at most 64 KiB, with no
  markup (MARKUP, in each field and in the launcher's summary line), no character reference and
  no hidden character (hidden_character) in name, version, author or description. The four of
  the manifest the launcher shows are kept as text (clean_text), nothing else.
- A mod's media/ and mod.toml, and a pack's pack.toml, are spelt in lower case in the clean zip,
  as the launcher looks for them.

The worker then scans the files with ClamAV and writes a new zip of only these files (repack):
fixed times, no comments, no extra fields, no permissions, in one folder named for the item.
"""

import os
import re
import stat
import struct
import tomllib
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass, field

MOD, PACK = "mod", "pack"
KINDS = (MOD, PACK)
MAX_NAME = 255
CHUNK = 1 << 16
HEAD = 148           # bytes kept of each file: what it starts with, a texture's header
MANIFEST_MAX = 64 << 10
DOC_MAX = 1 << 20

# The file types of the game's media archives (their extensions, counted in the game's own
# archives, October 2026), which a mod may replace. Not .sh, .lua, .py or .html: scripts and
# pages are refused even where the game has a file of that type.
GAME_TYPES = frozenset((
    ".bin", ".bix", ".pgeo", ".fiz", ".xds", ".xml", ".carbin", ".soundscape", ".pvsz", ".str",
    ".tga", ".txt", ".bundle", ".bgf", ".bsg", ".fbf", ".fxobj", ".gr2", ".skinbin", ".fev",
    ".fsb", ".owt", ".dds", ".png", ".jpg", ".dt", ".xpr", ".ini", ".slt", ".sch", ".fmbin",
))
DOC_TYPES = frozenset((".txt", ".md"))
PACK_DOC_TYPES = frozenset((".txt", ".md", ".toml"))
FINGERPRINT = re.compile(r"[0-9a-fA-F]{16}\.(dds|png)", re.IGNORECASE)
# Never allowed, whatever the kind: archives, executables, scripts, installers, shortcuts.
REFUSED_TYPES = frozenset((
    ".zip", ".7z", ".rar", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".zst", ".cab", ".iso", ".jar",
    ".apk", ".exe", ".dll", ".sys", ".scr", ".com", ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe",
    ".js", ".jse", ".wsf", ".wsh", ".hta", ".msi", ".msp", ".lnk", ".url", ".reg", ".cpl", ".so",
    ".dylib", ".sh", ".bash", ".py", ".pyc", ".pl", ".rb", ".lua", ".php", ".html", ".htm", ".svg",
    ".xhtml", ".appimage", ".deb", ".rpm", ".desktop", ".command", ".app", ".pkg", ".dmg",
    ".docm", ".xlsm", ".pptm",
))
# What refused files start with: executables, archives, scripts.
MAGIC = (
    (b"MZ", "a Windows program"), (b"\x7fELF", "a Linux program"),
    (b"\xfe\xed\xfa\xce", "a macOS program"), (b"\xfe\xed\xfa\xcf", "a macOS program"),
    (b"\xce\xfa\xed\xfe", "a macOS program"), (b"\xcf\xfa\xed\xfe", "a macOS program"),
    (b"\xca\xfe\xba\xbe", "a macOS or Java program"), (b"#!", "a script"),
    (b"PK\x03\x04", "an archive"), (b"PK\x05\x06", "an archive"), (b"7z\xbc\xaf\x27\x1c", "an archive"),
    (b"Rar!\x1a\x07", "an archive"), (b"\x1f\x8b", "an archive"), (b"BZh", "an archive"),
    (b"\xfd7zXZ\x00", "an archive"), (b"\x28\xb5\x2f\xfd", "an archive"), (b"MSCF", "an archive"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "an Office or installer file"), (b"%PDF", "a PDF"),
    (b"<!DOCTYPE html", "a web page"), (b"<html", "a web page"), (b"<script", "a script"),
    (b"<?php", "a script"),
)
BAD_CHARS = set(':*?"<>|\\')
# Windows' device names: a file or folder named one of these (with any extension, "nul.dds")
# cannot be made on Windows, or opens the device instead, so the launcher could not add it there.
RESERVED = frozenset(["con", "prn", "aux", "nul", "conin$", "conout$"]
                     + ["com%d" % i for i in range(10)] + ["lpt%d" % i for i in range(10)])
# The four fields of a manifest the launcher shows.
MANIFEST_SHOWN = ("name", "version", "author", "description")
MANIFEST_NAMES = ("mod.toml", "pack.toml")
MAX_MANIFESTS = 16               # mod.toml and pack.toml files in one upload, in any folder
# The start of a tag, a comment or a declaration: a < and, after any spacing (Qt skips it, a
# line break and wide spaces too), a letter, /, ! or ?.
MARKUP = re.compile(r"<\s*[A-Za-z/!?]")
# A character reference, which brings back any character once the text is read as markup.
REFERENCE = "&#"
# Zero-width joiners are kept between two visible characters that are not ASCII (emoji
# sequences, Persian and Indic words), and refused elsewhere: in Latin text they only hide a
# difference.
JOINERS = {"\u200c": "a zero-width non-joiner", "\u200d": "a zero-width joiner"}
HIDDEN = ("Cc", "Cf", "Cs", "Co", "Zl", "Zp")


def reserved(part):
    """Whether a file or folder name is one of Windows' device names."""
    return part.split(".", 1)[0].rstrip(" ").lower() in RESERVED


@dataclass
class Limits:
    max_entries: int = 20_000
    max_unpacked: int = 4 << 30
    max_file: int = 1 << 30
    max_ratio: int = 100          # an entry that unpacks to more than this times its packed size
    # Entries up to this unpacked are not judged by their own ratio (the whole zip's cap below
    # still counts them): a flat or smooth texture from Make HD pack, a BC1 or BC7 DDS with its
    # mips, packs 100 to 700 times (4096x4096 BC7: 22 MB), an uncompressed 4096x4096 RGBA8 DDS
    # with mips is 90 MB.
    ratio_floor: int = 128 << 20
    # The whole zip: at most max(total_ratio_floor, max_total_ratio x its size) unpacked. Honest
    # uploads unpack to 1-1.5 times their size (textures, binary game files) and about 6 (text).
    # Flat textures pack hundreds of times; they are judged here: a pack of only flat 4096x4096
    # BC7 textures from Make HD pack (22 MB each) is refused at the 24th, and one with 3% or more
    # of its bytes in detailed textures passes (up to the 4 GB cap).
    max_total_ratio: int = 50
    total_ratio_floor: int = 512 << 20


@dataclass
class Checked:
    ok: bool
    reason: str = ""                                  # why not, for the uploader
    files: list = field(default_factory=list)         # [(path inside the item's folder, bytes)]
    manifest: dict = field(default_factory=dict)      # name, version, author, description
    unpacked: int = 0
    textures: int = 0


class Refused(Exception):
    pass


def refuse(why):
    raise Refused(why)


def _shown(name):
    """A name from the zip, safe to put in a message (no control or format characters, cut)."""
    text = "".join(c if c.isprintable() else "?" for c in name)
    return text[:80] + ("..." if len(text) > 80 else "")


def check_name(name):
    """The entry's path, checked, without a trailing "/", or Refused."""
    if not name or len(name.encode("utf-8", "replace")) > MAX_NAME:
        refuse('a file name is empty or longer than 255 characters ("%s")' % _shown(name))
    if any(not (0x20 <= ord(c) <= 0x7E) or c in BAD_CHARS for c in name):
        refuse('"%s" has characters the game cannot use: plain letters, digits, spaces and . _ - '
               '( ) only, with / between folders' % _shown(name))
    if name.startswith("/") or (len(name) > 1 and name[1] == ":"):
        refuse('"%s" is an absolute path' % _shown(name))
    trimmed = name[:-1] if name.endswith("/") else name
    parts = trimmed.split("/")
    if any(p in ("", ".", "..") for p in parts):
        refuse('"%s" leaves its folder or has an empty part' % _shown(name))
    if any(p != p.strip() or p.endswith(".") for p in parts):
        refuse('"%s" has a part that ends in a space or a dot' % _shown(name))
    if any(reserved(p) for p in parts):
        refuse('"%s" has a part with a name Windows keeps for itself (CON, NUL, AUX, COM1...)' % _shown(name))
    return trimmed


def suffix(name):
    base = name.rsplit("/", 1)[-1]
    return "." + base.rsplit(".", 1)[-1].lower() if "." in base else ""


def sniff(head):
    """What a file is when its first bytes are those of a refused type, else None."""
    text = head.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    for magic, what in MAGIC:
        if head.startswith(magic) or (magic[:1] == b"<" and text.startswith(magic.lower())):
            return what
    return None


def read_entry(z, info, limits, budget, out, whole=None):
    """Decompresses an entry into the open file `out`, counting every byte: Refused at the first
    byte over the file's limit, the ratio, what is left of the whole budget ([bytes left]) or of
    the whole zip's expansion (`whole`, [bytes left, the cap]). The entry's first HEAD bytes, and its
    size."""
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        refuse('"%s" uses a compression the launcher cannot unpack: repack it as a normal zip'
               % _shown(info.filename))
    if info.flag_bits & 0x1:
        refuse('"%s" is encrypted' % _shown(info.filename))
    ratio_cap = max(limits.ratio_floor, info.compress_size * limits.max_ratio)
    head, n = b"", 0
    try:
        with z.open(info) as f:
            while True:
                chunk = f.read(CHUNK)
                if not chunk:
                    break
                n += len(chunk)
                if n > limits.max_file:
                    refuse('"%s" is bigger than %d MB' % (_shown(info.filename), limits.max_file >> 20))
                if n > budget[0]:
                    refuse("it unpacks to more than %d MB" % (limits.max_unpacked >> 20))
                if n > ratio_cap:
                    refuse('"%s" unpacks to far more than its packed size (a zip bomb?)' % _shown(info.filename))
                if whole is not None and n > whole[0]:
                    refuse("in all, it unpacks to more than %d MB, far more than its size: split it into smaller "
                           "packs or mods" % (whole[1] >> 20))
                if len(head) < HEAD:
                    head += chunk[:HEAD - len(head)]
                out.write(chunk)
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError, ValueError, OSError,
            struct.error) as e:
        refuse('"%s" could not be read (%s)' % (_shown(info.filename), type(e).__name__))
    budget[0] -= n
    if whole is not None:
        whole[0] -= n
    return head, n


CD_ENTRY_MAX = 46 + MAX_NAME + 64   # a central directory entry: its name and a zip64 extra field


def directory_size(path, limits):
    """Refused when the zip's end record (or its zip64 form) says it has more entries, or a
    bigger central directory, than the limits allow: zipfile reads the whole directory into
    memory before anything else can be checked."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - (65535 + 22)))
        tail = f.read()
        i = tail.rfind(b"PK\x05\x06")
        if i < 0 or len(tail) - i < 22:
            refuse("it is not a zip file that can be read (no end record)")
        count, cd_size = struct.unpack_from("<H", tail, i + 10)[0], struct.unpack_from("<I", tail, i + 12)[0]
        j = tail.rfind(b"PK\x06\x07", 0, i)  # the zip64 end record's locator
        if j >= 0 and i - j == 20:
            offset = struct.unpack_from("<Q", tail, j + 8)[0]
            if offset > size - 56:
                refuse("it is not a zip file that can be read (bad zip64 record)")
            f.seek(offset)
            rec = f.read(56)
            if rec[:4] != b"PK\x06\x06" or len(rec) < 56:
                refuse("it is not a zip file that can be read (bad zip64 record)")
            count, cd_size = struct.unpack_from("<Q", rec, 32)[0], struct.unpack_from("<Q", rec, 40)[0]
    if count > limits.max_entries:
        refuse("it holds %d entries, more than %d" % (count, limits.max_entries))
    if cd_size > limits.max_entries * CD_ENTRY_MAX or cd_size > size:
        refuse("its list of files is too big")


def entries(path, limits):
    """The zip's file entries [(name, info)], checked: names, types of entry, count."""
    try:
        directory_size(path, limits)
        z = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError, ValueError, EOFError, struct.error) as e:
        refuse("it is not a zip file that can be read (%s)" % type(e).__name__)
    try:
        return z, _entries(z, limits)
    except Refused:
        z.close()
        raise


def _entries(z, limits):
    infos = z.infolist()
    if len(infos) > limits.max_entries:
        refuse("it holds %d entries, more than %d" % (len(infos), limits.max_entries))
    files, seen, folders = [], {}, set()
    for info in infos:
        name = check_name(info.filename)
        mode = info.external_attr >> 16
        kind = stat.S_IFMT(mode)
        if kind == stat.S_IFLNK:
            refuse('"%s" is a link' % _shown(name))
        if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
            refuse('"%s" is not a plain file or folder' % _shown(name))
        is_dir = info.filename.endswith("/") or kind == stat.S_IFDIR or (info.external_attr & 0x10)
        if is_dir:
            if info.file_size:
                refuse('"%s" is a folder with data in it' % _shown(name))
            folders.add(name.lower())
            continue
        low = name.lower()
        if low in seen:
            refuse('"%s" and "%s" differ only in case' % (_shown(name), _shown(seen[low])))
        seen[low] = name
        files.append((name, info))
    for name, _ in files:
        if name.lower() in folders:
            refuse('"%s" is both a file and a folder' % _shown(name))
        prefix = ""
        for part in name.lower().split("/")[:-1]:
            prefix = prefix + part
            if prefix in seen:
                refuse('"%s" is both a file and a folder' % _shown(seen[prefix]))
            prefix += "/"
    return files


def root_of(names, kind):
    """The folder of the zip the item is in: "" (its top) or its one folder ("name/")."""
    tops = {n.split("/", 1)[0] for n in names}

    def is_root(prefix):
        if kind == MOD:
            return any(n.lower().startswith(prefix.lower() + "media/") or n.lower() == prefix.lower() + "mod.toml"
                       for n in names)
        return any(n.startswith(prefix) and FINGERPRINT.fullmatch(n.rsplit("/", 1)[-1]) for n in names)

    if kind == MOD and is_root(""):
        return ""
    if len(tops) == 1 and all("/" in n for n in names):
        only = next(iter(tops)) + "/"
        if is_root(only):
            return only
    if kind == PACK and is_root(""):
        return ""
    refuse("there is no mod in it: a mod holds a media folder (and usually mod.toml), at the zip's top "
           "or in its one folder" if kind == MOD else
           "there is no texture pack in it: no .dds or .png files named by a texture's fingerprint "
           "(16 hexadecimal digits)")


def allowed(rel, kind):
    """Why the file at `rel` (inside the item's folder) may not be in it, or None."""
    low, ext = rel.lower(), suffix(rel)
    if ext in REFUSED_TYPES:
        return '"%s": %s files are not allowed (no archives, programs or scripts)' % (_shown(rel), ext)
    if kind == MOD:
        if low == "mod.toml":
            return None
        if "/" not in low:
            return None if ext in DOC_TYPES else ('"%s": only mod.toml, .txt and .md files may be beside the '
                                                  'media folder' % _shown(rel))
        if not low.startswith("media/"):
            return '"%s": a mod\'s files go under media/, at the game\'s paths' % _shown(rel)
        if ext not in GAME_TYPES:
            return '"%s": %s is not one of the game\'s file types' % (_shown(rel), ext or "a file without a type")
        return None
    base = low.rsplit("/", 1)[-1]
    if FINGERPRINT.fullmatch(base):
        return None
    if ext in PACK_DOC_TYPES:
        return None
    return ('"%s": a texture pack holds <fingerprint>.dds or .png textures, pack.toml and .txt or .md '
            'files only' % _shown(rel))


def launcher_spelling(rel, kind):
    """`rel` with the names the launcher looks for spelt as it looks for them (on Linux it finds
    only "media/", "mod.toml" and "pack.toml" in lower case): a mod's Media/ and MOD.TOML, and a
    pack's Pack.toml, written in lower case in the clean zip."""
    low = rel.lower()
    if kind == MOD:
        if low.startswith("media/"):
            return "media/" + rel[len("media/"):]
        return low if low == "mod.toml" else rel
    if low.rsplit("/", 1)[-1] == "pack.toml":
        return rel[:-len("pack.toml")] + "pack.toml"
    return rel


# ---- The game's texture reader (the launcher's texture_packs.read_texture_header) ----

_DDS_FOURCC = {b"DXT1": "BC1", b"DXT2": "BC2", b"DXT3": "BC2", b"DXT4": "BC3", b"DXT5": "BC3",
               b"ATI1": "BC4", b"BC4U": "BC4", b"ATI2": "BC5", b"BC5U": "BC5"}
_DXGI = {71: "BC1", 72: "BC1", 74: "BC2", 75: "BC2", 77: "BC3", 78: "BC3", 80: "BC4", 83: "BC5",
         98: "BC7", 99: "BC7", 28: "RGBA8", 29: "RGBA8", 87: "BGRA8", 91: "BGRA8", 61: "R8", 49: "RG8"}
_BLOCK_BYTES = {"BC1": 8, "BC4": 8, "BC2": 16, "BC3": 16, "BC5": 16, "BC7": 16}
_TEXEL_BYTES = {"RGBA8": 4, "BGRA8": 4, "R8": 1, "RG8": 2}
MAX_TEXTURE = 16384


def texture_header(head, size):
    """Why the game would not use this .dds or .png file (its first 148 bytes and its size), or
    None."""
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        if len(head) < 33 or head[12:16] != b"IHDR":
            return "a damaged PNG file"
        w, h, depth, colour = struct.unpack(">IIBB", head[16:26])
        if depth not in (1, 2, 4, 8, 16) or colour not in (0, 2, 3, 4, 6):
            return "a damaged PNG file"
        if not w or not h or w > MAX_TEXTURE or h > MAX_TEXTURE:
            return "its size %dx%d is over %d" % (w, h, MAX_TEXTURE)
        return None
    if head[:4] != b"DDS ":
        return "neither a DDS nor a PNG file"
    if len(head) < 128 or struct.unpack_from("<I", head, 4)[0] != 124:
        return "a damaged DDS file"
    flags, h, w = struct.unpack_from("<III", head, 8)
    depth = struct.unpack_from("<I", head, 24)[0]
    pixel_flags, four_cc, bits = struct.unpack_from("<I4sI", head, 80)
    masks = struct.unpack_from("<III", head, 92)
    caps2 = struct.unpack_from("<I", head, 112)[0]
    offset, fmt = 128, None
    if caps2 & 0x200:
        return "a cube map (not supported yet)"
    if caps2 & 0x200000 or (flags & 0x800000 and depth > 1):
        return "a volume texture (not supported yet)"
    if pixel_flags & 0x4:
        if four_cc in _DDS_FOURCC:
            fmt = _DDS_FOURCC[four_cc]
        elif four_cc == b"DX10":
            offset = 148
            if len(head) < 148:
                return "a damaged DDS file"
            dxgi, dimension, misc, array = struct.unpack_from("<IIII", head, 128)
            if dimension != 3 or array > 1 or misc & 0x4:
                return "not a single 2D texture"
            if dxgi not in _DXGI:
                return "DXGI format %d, which the game does not read" % dxgi
            fmt = _DXGI[dxgi]
        else:
            return "a DDS format the game does not read"
    elif pixel_flags & 0x40 and bits == 32:
        if masks == (0xFF, 0xFF00, 0xFF0000):
            fmt = "RGBA8"
        elif masks == (0xFF0000, 0xFF00, 0xFF):
            fmt = "BGRA8"
        else:
            return "a 32-bit channel order the game does not read"
    elif pixel_flags & 0x20000 and bits == 8:
        fmt = "R8"
    elif pixel_flags & 0x20000 and pixel_flags & 0x1 and bits == 16:
        fmt = "RG8"
    else:
        return "a pixel format the game does not read"
    if not w or not h or w > MAX_TEXTURE or h > MAX_TEXTURE:
        return "its size %dx%d is over %d" % (w, h, MAX_TEXTURE)
    blocks = _BLOCK_BYTES.get(fmt)
    base = ((w + 3) // 4) * ((h + 3) // 4) * blocks if blocks else w * h * _TEXEL_BYTES[fmt]
    if size < offset + base:
        return "shorter than its header says"
    return None


# ---- Manifests ----

FIELDS = {"name": 60, "version": 20, "author": 40, "description": 1000}


def _visible_non_ascii(c):
    return ord(c) > 0x7F and unicodedata.category(c)[0] not in "CZ"


def joined(text, i):
    """Whether text[i], a zero-width joiner or non-joiner, sits between two visible non-ASCII
    characters (where it is kept)."""
    return 0 < i < len(text) - 1 and _visible_non_ascii(text[i - 1]) and _visible_non_ascii(text[i + 1])


def clean_text(value, limit):
    """The website's copy of a manifest field: format, private-use and other hidden characters
    out (joiners kept where hidden_character lets them through), other spacing made one space,
    empty lines out, cut to `limit`."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    text = str(value)
    text = "".join(c for i, c in enumerate(text)
                   if (c in JOINERS and joined(text, i)) or unicodedata.category(c) not in ("Cf", "Cs", "Co"))
    text = "".join(c if c.isprintable() or c == "\n" or c in JOINERS else " " for c in text)
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()[:limit]


def hidden_character(value, lines):
    """The first control, format, private-use or line-separator character in `value`, else
    None. Joiners between two visible non-ASCII characters pass; with `lines` (a description),
    so do a line break (\\n or \\r\\n) and a tab."""
    for i, c in enumerate(value):
        if lines and (c in "\n\t" or (c == "\r" and value[i + 1:i + 2] == "\n")):
            continue
        if c in JOINERS and joined(value, i):
            continue
        if unicodedata.category(c) in HIDDEN:
            return c
    return None


def described(c):
    """A character the check refuses, in words."""
    if c == "\t":
        return "a tab"
    if c in JOINERS:
        return JOINERS[c]
    name = unicodedata.name(c, "")
    if name:
        return "the character " + name.lower()
    return "a private-use character" if unicodedata.category(c) == "Co" else "a control character"


def summary_line(info, folder="folder"):
    """The line the launcher shows for a mod or pack with this manifest: name (else its folder),
    version and "by author", joined with spaces. It must stay the same as the launcher's
    Mod.summary() (launcher/forza_launcher/mods.py) and Pack.summary() (texture_packs.py), which
    test_hub checks when FORZA_GAME_REPO is set."""
    def text(key):
        value = info.get(key)
        return str(value).strip() if isinstance(value, (str, int, float)) else ""
    bits = [text("name") or folder]
    if text("version"):
        bits.append(text("version"))
    if text("author"):
        bits.append("by " + text("author"))
    return " ".join(bits)


def manifest(data, name):
    """The kept text of a mod.toml or pack.toml (`name`: its path in the zip), or Refused when
    the launcher could not read it, or would show markup or hidden characters from it."""
    shown = _shown(name)
    if len(data) > MANIFEST_MAX:
        refuse("%s is bigger than 64 KB" % shown)
    try:
        info = tomllib.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        refuse("%s could not be read (%s)" % (shown, _shown(str(e))))
    for key in MANIFEST_SHOWN:
        value = info.get(key)
        if not isinstance(value, str):
            continue
        if MARKUP.search(value):
            refuse("%s: its %s looks like markup (a < before a letter, /, ! or ?): write it without the <"
                   % (shown, key))
        if REFERENCE in value:
            refuse("%s: its %s has a character reference (&#...): write the character itself, or leave it out"
                   % (shown, key))
        c = hidden_character(value, lines=key == "description")
        if c is not None:
            refuse("%s: its %s has %s (U+%04X): take it out" % (shown, key, described(c), ord(c)))
    if MARKUP.search(summary_line(info)):
        refuse("%s: its name, version and author, as the launcher shows them on one line, look like markup "
               "(a < before a letter, /, ! or ?): write them without the <" % shown)
    return {k: clean_text(info.get(k), n) for k, n in FIELDS.items() if clean_text(info.get(k), n)}


def launcher_pack_root(rels):
    """The folder (a prefix of the paths `rels`, "" or ending in "/") the launcher takes as a
    pack's, as texture_packs.find_root finds it in the item's folder: the first that has
    pack.toml or a texture at its top, going down while there is exactly one folder."""
    prefix = ""
    for _ in range(7):   # find_root looks 8 levels deep from the zip's top, which holds the item's folder
        here = [r[len(prefix):] for r in rels if r.startswith(prefix)]
        tops = [r for r in here if "/" not in r]
        if "pack.toml" in tops or any(FINGERPRINT.fullmatch(t) for t in tops):
            return prefix
        below = {r.split("/", 1)[0] for r in here if "/" in r}
        if len(below) != 1:
            return prefix
        prefix += below.pop() + "/"
    return prefix


# ---- The check ----

def check(path, kind, work, limits=None):
    """Checks the zip at `path` as a `kind`; the files it would publish are decompressed into the
    empty folder `work`, as 0, 1, 2... (never under a name from the zip)."""
    limits = limits or Limits()
    if kind not in KINDS:
        return Checked(False, "unknown kind")
    try:
        cap = max(limits.total_ratio_floor, os.path.getsize(path) * limits.max_total_ratio)
        whole = [cap, cap]   # bytes left, the cap
        z, found = entries(path, limits)
        with z:
            root = root_of([n for n, _ in found], kind)
            own_manifest = "mod.toml" if kind == MOD else "pack.toml"
            manifests = sum(1 for n, _ in found if n.rsplit("/", 1)[-1].lower() in MANIFEST_NAMES)
            if manifests > MAX_MANIFESTS:
                refuse("too many mod.toml/pack.toml files (%d, at most %d)" % (manifests, MAX_MANIFESTS))
            budget = [limits.max_unpacked]
            files, parsed, textures = [], {}, 0
            for name, info in sorted(found, key=lambda e: e[0]):
                if not name.startswith(root):
                    refuse('"%s" is outside the %s\'s folder' % (_shown(name), "mod" if kind == MOD else "pack"))
                rel = name[len(root):]
                why = allowed(rel, kind)
                if why:
                    refuse(why)
                rel = launcher_spelling(rel, kind)
                disk = os.path.join(work, str(len(files)))
                with open(disk, "xb") as out:
                    head, size = read_entry(z, info, limits, budget, out, whole)
                what = sniff(head[:64])
                if what:
                    refuse('"%s" is %s, which is not allowed' % (_shown(rel), what))
                low = rel.lower()
                if low.rsplit("/", 1)[-1] in MANIFEST_NAMES:
                    # Every mod.toml and pack.toml, of either kind and in any folder: the launcher
                    # may read one that is not this kind's own (Add mod on a pack with media/, a
                    # pack whose textures sit in a folder). Only the kind's own feeds the listing.
                    with open(disk, "rb") as f:
                        # By its path in the clean zip (launcher_spelling has made its name lower case).
                        parsed[rel] = manifest(f.read(MANIFEST_MAX + 1), rel)
                elif suffix(rel) in (".txt", ".md") and size > DOC_MAX and "/" not in rel:
                    refuse('"%s" is bigger than 1 MB' % _shown(rel))
                if kind == PACK and FINGERPRINT.fullmatch(low.rsplit("/", 1)[-1]):
                    problem = texture_header(head, size)
                    if problem:
                        refuse('"%s" would not load: %s' % (_shown(rel), problem))
                    textures += 1
                elif kind == MOD and low.startswith("media/") and suffix(rel) in (".dds", ".png"):
                    if not (head.startswith(b"DDS ") or head.startswith(b"\x89PNG\r\n\x1a\n")):
                        refuse('"%s" is not the image its name says' % _shown(rel))
                files.append((rel, disk, size))
            if kind == MOD and not any(r.lower().startswith("media/") for r, _, _ in files):
                refuse("there are no files under media/")
            if kind == PACK and not textures:
                refuse("there are no textures in it")
            # The listing's text: the manifest the launcher shows (a pack's in the folder the
            # launcher's find_root ends in).
            at = launcher_pack_root([r for r, _, _ in files]) if kind == PACK else ""
            meta = parsed.get(at + own_manifest, {})
            return Checked(True, files=files, manifest=meta, unpacked=limits.max_unpacked - budget[0],
                           textures=textures)
    except Refused as e:
        return Checked(False, str(e))
    except (zipfile.BadZipFile, zlib.error, EOFError, ValueError, RuntimeError, struct.error, OSError,
            MemoryError, OverflowError) as e:
        return Checked(False, "it could not be read (%s)" % type(e).__name__)


FIXED_TIME = (1980, 1, 1, 0, 0, 0)


def repack(checked, folder, out):
    """Writes the checked files as a new zip at `out` (a path or a file), all in `folder`/: fixed
    times, no comment, no extra fields, plain file permissions."""
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as z:
        for rel, disk, _ in checked.files:
            info = zipfile.ZipInfo(folder + "/" + rel, FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            info.create_system = 3
            with open(disk, "rb") as src, z.open(info, "w", force_zip64=True) as dst:
                while True:
                    chunk = src.read(CHUNK)
                    if not chunk:
                        break
                    dst.write(chunk)


def folder_name(title, fallback):
    """The download's folder (and file) name: the launcher takes it as the mod's or pack's
    folder. Letters, digits, - and _ only, at most 40, never starting with a dot, never one of
    Windows' device names."""
    text = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode()
    text = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")[:40].strip("-")
    return text if text and not reserved(text) else fallback
