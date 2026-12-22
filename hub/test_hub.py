"""The hub's checks and its worker (hub_check.py, hub_worker.py), on zips made here, with a
stand-in for clamscan that finds the EICAR test string (the real one is tested in the image,
README.md). With FORZA_GAME_REPO set to a checkout of the game's repository, the zips the worker
writes are also added with the launcher's own Add mod and Add pack code.

Refused: zip slip (.., absolute and drive paths, backslashes), links, special files, encryption,
other compressions, zip bombs (the ratio, the whole, one file, the entry count, sizes the zip
lies about), nested archives, programs and scripts by name and by what they start with, names
the game cannot use, Windows' device names, names that differ only in case, a file that is also
a folder, files outside the allow-list, textures the game would not load, broken manifests,
manifests with markup or hidden characters in what the launcher shows (of either kind, in any
folder), too many manifests, anything that is not a zip.
Passed: mods and packs at the zip's top or in its one folder, and the clean zip: only the checked
files, in one folder, fixed times, no comment, no extra fields, plain permissions, media/,
mod.toml and pack.toml in lower case.

  python3 -m unittest discover -s hub -p 'test_*.py' -v
"""

import hashlib
import io
import json
import os
import stat
import struct
import sys
import tempfile
import time
import unittest
import zipfile
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import hub_check  # noqa: E402
import hub_worker  # noqa: E402

EICAR = rb"X5O!P%@AP[4\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


def dds(w=64, h=64, fourcc=b"DXT1", short=False):
    head = bytearray(128)
    head[0:4] = b"DDS "
    struct.pack_into("<IIII", head, 4, 124, 0x1007, h, w)
    struct.pack_into("<I4s", head, 80, 0x4, fourcc)
    body = (w // 4) * (h // 4) * (8 if fourcc in (b"DXT1", b"ATI1") else 16)
    return bytes(head) + b"\x11" * (body - (1 if short else 0))


def rgba8_flat(w, h, colour=b"\x5a\x5a\x5a\xff"):
    """An uncompressed RGBA8 DDS of one colour (compresses several hundred times)."""
    head = bytearray(128)
    head[0:4] = b"DDS "
    struct.pack_into("<IIII", head, 4, 124, 0x1007, h, w)
    struct.pack_into("<I4sIIII", head, 80, 0x41, b"\0\0\0\0", 32, 0xFF, 0xFF00, 0xFF0000)
    return bytes(head) + colour * (w * h)


def flat_dds(size, bc7=False):
    """A flat-colour BC1 or BC7 DDS with all its mips, as Make HD pack writes one."""
    head = bytearray(128)
    head[0:4] = b"DDS "
    levels = size.bit_length()
    struct.pack_into("<IIII", head, 4, 124, 0x21007, size, size)
    struct.pack_into("<I", head, 28, levels)
    if bc7:
        struct.pack_into("<I4s", head, 80, 0x4, b"DX10")
        head += struct.pack("<IIIII", 98, 3, 0, 1, 0)
        block = bytes([0x40, 0xb4, 0x2d, 0x5a, 0xa5, 0x96, 0x4b, 0xfe, 0x7f]) + b"\x00" * 7
    else:
        struct.pack_into("<I4s", head, 80, 0x4, b"DXT1")
        block = struct.pack("<HHI", 0x5bd2, 0x5bd2, 0)
    body = b"".join(block * max(1, (size >> i) // 4) ** 2 for i in range(levels))
    return bytes(head) + body


def png_noise(n):
    """A PNG of about n bytes that does not compress (a detailed texture)."""
    side = max(8, int((n / 4) ** 0.5))
    raw = b"".join(b"\x00" + os.urandom(4 * side) for _ in range(side))
    import zlib as z

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", z.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", z.compress(raw, 0)) + chunk(b"IEND", b""))


def png(w=8, h=8):
    import zlib as z
    raw = b"".join(b"\x00" + b"\x80\x40\x20\xff" * w for _ in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", z.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", z.compress(raw)) + chunk(b"IEND", b""))


def make_zip(entries, compression=zipfile.ZIP_DEFLATED):
    """entries: {name: bytes} or [(name, bytes) or ZipInfo-making tuples]."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as z:
        for item in (entries.items() if isinstance(entries, dict) else entries):
            if isinstance(item[0], zipfile.ZipInfo):
                z.writestr(item[0], item[1])
            else:
                z.writestr(item[0], item[1])
    return buf.getvalue()


MOD = {"mod.toml": b'name = "Better title"\nversion = "1.2"\nauthor = "Sam"\ndescription = "A new title\\nscreen"\n',
       "README.txt": b"How to use it.\n", "media/stringtables/en/main.str": b"\x00\x01strings",
       "media/db/gamedb.slt": b"SQLite format 3\x00" + b"\x00" * 100, "media/ui/logo.dds": dds()}
PACK = {"pack.toml": b'name = "HD roads"\n', "roads/0123456789abcdef.dds": dds(128, 128, b"DXT5"),
        "roads/FEDCBA9876543210.png": png(), "LICENSE.txt": b"CC-BY\n"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.n = 0

    def check(self, data, kind="mod", limits=None):
        self.n += 1
        path = self.root / ("u%d.zip" % self.n)
        path.write_bytes(data)
        work = self.root / ("w%d" % self.n)
        work.mkdir()
        return hub_check.check(str(path), kind, str(work), limits)

    def refused(self, data, words, kind="mod", limits=None):
        r = self.check(data, kind, limits)
        self.assertFalse(r.ok, "passed, but should be refused for: %s" % words)
        self.assertIn(words, r.reason)
        return r


class Passes(Base):
    def test_a_mod_at_the_top_or_in_one_folder(self):
        for prefix in ("", "BetterTitle/"):
            r = self.check(make_zip({prefix + k: v for k, v in MOD.items()}))
            self.assertTrue(r.ok, r.reason)
            self.assertEqual(sorted(rel for rel, _, _ in r.files), sorted(MOD))
            self.assertEqual(r.manifest, {"name": "Better title", "version": "1.2", "author": "Sam",
                                          "description": "A new title\nscreen"})
            self.assertEqual(r.unpacked, sum(len(v) for v in MOD.values()))

    def test_a_texture_pack(self):
        r = self.check(make_zip({"pack/" + k: v for k, v in PACK.items()}), "pack")
        self.assertTrue(r.ok, r.reason)
        self.assertEqual(r.textures, 2)
        r = self.check(make_zip(dict(PACK, **{"dir/": b""})), "pack")
        self.assertTrue(r.ok, r.reason)

    def test_the_clean_zip(self):
        r = self.check(make_zip({"x/" + k: v for k, v in MOD.items()}))
        out = io.BytesIO()
        hub_check.repack(r, "Better-title", out)
        with zipfile.ZipFile(io.BytesIO(out.getvalue())) as z:
            self.assertEqual(sorted(i.filename for i in z.infolist()), sorted("Better-title/" + k for k in MOD))
            for i in z.infolist():
                self.assertEqual(i.date_time, (1980, 1, 1, 0, 0, 0))
                self.assertEqual(i.external_attr >> 16, stat.S_IFREG | 0o644)
                self.assertEqual(i.comment, b"")
                self.assertEqual(z.read(i), MOD[i.filename.split("/", 1)[1]])
            self.assertEqual(z.comment, b"")
        again = io.BytesIO()
        hub_check.repack(r, "Better-title", again)
        self.assertEqual(hashlib.sha256(out.getvalue()).digest(), hashlib.sha256(again.getvalue()).digest())

    def test_folder_names(self):
        self.assertEqual(hub_check.folder_name("Better Title: v2!", "ID"), "Better-Title-v2")
        self.assertEqual(hub_check.folder_name("../..", "ID"), "ID")
        self.assertEqual(hub_check.folder_name(".hidden", "ID"), "hidden")
        self.assertEqual(hub_check.folder_name("Café | *", "ID"), "Cafe")
        self.assertEqual(hub_check.folder_name("x" * 80, "ID"), "x" * 40)
        for title in ("CON", "nul", "Com1", "lpt0", "aux!"):
            self.assertEqual(hub_check.folder_name(title, "ID"), "ID", title)
        self.assertEqual(hub_check.folder_name("Console", "ID"), "Console")

    def test_the_launcher_spelling_in_the_clean_zip(self):
        upper = {"MOD.TOML" if k == "mod.toml" else k.replace("media/", "Media/"): v for k, v in MOD.items()}
        r = self.check(make_zip({"x/" + k: v for k, v in upper.items()}))
        self.assertTrue(r.ok, r.reason)
        self.assertEqual(sorted(rel for rel, _, _ in r.files), sorted(MOD))
        self.assertEqual(r.manifest["name"], "Better title")
        r = self.check(make_zip({"Pack.TOML": PACK["pack.toml"], "roads/Pack.toml": b'name = "x"\n',
                                 "roads/0123456789abcdef.dds": PACK["roads/0123456789abcdef.dds"]}), "pack")
        self.assertTrue(r.ok, r.reason)
        self.assertEqual(sorted(rel for rel, _, _ in r.files),
                         ["pack.toml", "roads/0123456789abcdef.dds", "roads/pack.toml"])
        self.assertEqual(r.manifest, {"name": "HD roads"})

    def test_manifest_text_is_cleaned(self):
        # The website's copy: spaces collapsed, cut to its length, numbers as text, the rest left out.
        toml = ('name = "A   B\u00a0C %s"\nversion = 2\nauthor = true\n'
                'description = "line  one\\n\\nline two"\n' % ("x" * 100)).encode()
        r = self.check(make_zip(dict(MOD, **{"mod.toml": toml})))
        self.assertTrue(r.ok, r.reason)
        self.assertEqual(r.manifest, {"name": ("A B C " + "x" * 100)[:60], "version": "2",
                                      "description": "line one\nline two"})


class ZipSlipAndNames(Base):
    def test_paths_that_leave_the_folder(self):
        for name in ("../evil.str", "media/../../evil.str", "/etc/passwd", "C:/x/media/a.str", "media/./a.str",
                     "media//a.str", "media\\a.str", "media/a.str/", "media/ a.str", "media/a."):
            with self.subTest(name=name):
                r = self.check(make_zip(dict(MOD, **{name: b"x"})))
                self.assertFalse(r.ok, name)

    def test_names_the_game_cannot_use(self):
        for name in ("media/caf\u00e9.str", "media/a\x01.str", "media/a|b.str", "media/a:b.str", "media/" + "a" * 260 + ".str"):
            with self.subTest(name=name):
                self.assertFalse(self.check(make_zip(dict(MOD, **{name: b"x"}))).ok)

    def test_windows_device_names(self):
        for name in ("media/con.str", "media/NUL.dds", "media/aux/a.str", "media/Com1.bin", "media/lpt9.xml",
                     "media/conin$.str", "media/nul.tar.str", "README/prn.txt", "media/con .str"):
            with self.subTest(name=name):
                self.refused(make_zip(dict(MOD, **{name: b"x"})), "Windows keeps for itself")
        self.refused(make_zip({"Aux/" + k: v for k, v in PACK.items()}), "Windows keeps for itself", "pack")
        for name in ("media/console.str", "media/null.str", "media/com10.bin", "media/a.con.str", "media/lpt.xml"):
            with self.subTest(name=name):
                self.assertTrue(self.check(make_zip(dict(MOD, **{name: b"x"}))).ok, name)

    def test_names_that_differ_only_in_case_and_file_folder_clashes(self):
        self.refused(make_zip(dict(MOD, **{"media/DB/gamedb.SLT": b"x"})), "differ only in case")
        self.refused(make_zip(dict(MOD, **{"media/db": b"x"})), "both a file and a folder")
        self.refused(make_zip(list(MOD.items()) + [("README.txt", b"again")]), "differ only in case")

    def test_links_and_special_files(self):
        link = zipfile.ZipInfo("media/link.str")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        self.refused(make_zip(list(MOD.items()) + [(link, b"/etc/passwd")]), "is a link")
        fifo = zipfile.ZipInfo("media/fifo.str")
        fifo.external_attr = (stat.S_IFIFO | 0o644) << 16
        self.refused(make_zip(list(MOD.items()) + [(fifo, b"")]), "not a plain file")
        folder = zipfile.ZipInfo("media/dir/")
        folder.external_attr = (stat.S_IFDIR | 0o755) << 16
        self.assertTrue(self.check(make_zip(list(MOD.items()) + [(folder, b"")])).ok)

    def test_the_layout(self):
        self.refused(make_zip({"a/media/x.str": b"x", "b/media/y.str": b"y"}), "there is no mod in it")
        self.refused(make_zip({"notes.txt": b"x"}), "there is no mod in it")
        self.refused(make_zip({"mod.toml": b'name = "x"'}), "no files under media")
        self.refused(make_zip({"readme.txt": b"x"}), "no texture pack", "pack")


class AllowList(Base):
    def test_what_a_mod_may_hold(self):
        self.refused(make_zip(dict(MOD, **{"tool.bin": b"x"})), "only mod.toml, .txt and .md")
        self.refused(make_zip(dict(MOD, **{"other/a.str": b"x"})), "go under media/")
        self.refused(make_zip(dict(MOD, **{"media/a.weird": b"x"})), "not one of the game's file types")
        self.refused(make_zip(dict(MOD, **{"media/noext": b"x"})), "a file without a type")
        for name in ("media/x.zip", "media/run.sh", "media/s.lua", "media/p.py", "media/page.html", "setup.exe",
                     "media/a.7z", "media/x.dll", "media/x.lnk", "install.bat", "media/x.svg"):
            with self.subTest(name=name):
                self.refused(make_zip(dict(MOD, **{name: b"data"})), "not allowed")

    def test_programs_and_archives_by_what_they_start_with(self):
        for head, what in ((b"MZ\x90\x00", "a Windows program"), (b"\x7fELF\x02", "a Linux program"),
                           (b"PK\x03\x04rest", "an archive"), (b"7z\xbc\xaf\x27\x1c", "an archive"),
                           (b"#!/bin/sh\nrm -rf ~", "a script"), (b"\xef\xbb\xbf  <script>x", "a script"),
                           (b"\n<!DOCTYPE HTML>", "a web page"), (b"\x1f\x8b\x08", "an archive"),
                           (b"\xcf\xfa\xed\xfe", "a macOS program")):
            with self.subTest(what=what):
                self.refused(make_zip(dict(MOD, **{"media/data.bin": head + b"\x00" * 32})), what)
        self.refused(make_zip(dict(MOD, **{"README.txt": b"MZ program"})), "a Windows program")

    def test_what_a_pack_may_hold(self):
        self.refused(make_zip(dict(PACK, **{"tex/abc.dds": dds()})), "<fingerprint>.dds or .png", "pack")
        self.refused(make_zip(dict(PACK, **{"tex/0123456789abcdee.jpg": b"x"})), "<fingerprint>.dds or .png", "pack")
        self.refused(make_zip(dict(PACK, **{"tex/0123456789abcdee.dds": b"MZ" + b"\x00" * 200})), "a Windows program", "pack")

    def test_textures_the_game_would_not_load(self):
        for data, words in ((dds(short=True), "shorter than its header"), (dds(fourcc=b"ABCD"), "does not read"),
                            (b"DDS " + b"\x00" * 200, "damaged DDS"), (png(20000, 8), "over 16384"),
                            (b"GIF89a" + b"\x00" * 200, "neither a DDS nor a PNG")):
            with self.subTest(words=words):
                self.refused(make_zip(dict(PACK, **{"tex/0123456789abcdee.dds": data})), words, "pack")
        self.refused(make_zip(dict(MOD, **{"media/ui/x.dds": b"\x00" * 200})), "not the image its name says")

    def test_manifests(self):
        self.refused(make_zip(dict(MOD, **{"mod.toml": b"name = "})), "mod.toml could not be read")
        self.refused(make_zip(dict(MOD, **{"mod.toml": b"\xff\xfe"})), "mod.toml could not be read")
        self.refused(make_zip(dict(MOD, **{"mod.toml": b"# " + b"x" * (70 << 10)})), "bigger than 64 KB")
        self.refused(make_zip(dict(MOD, **{"README.md": os.urandom(600_000).hex().encode()})), "bigger than 1 MB")
        for key in ("name", "version", "author", "description"):
            with self.subTest(key=key):
                self.refused(make_zip(dict(MOD, **{"mod.toml": ('%s = "<b>big</b>"\n' % key).encode()})),
                             "its %s looks like markup" % key)
        # A pack.toml in a folder is checked too: the launcher reads it when the textures sit there.
        self.refused(make_zip({"a/sub/pack.toml": b'name = "<b>x</b>"\n',
                               "a/sub/0123456789abcdef.dds": dds()}), "sub/pack.toml: its name looks like markup",
                     "pack")
        self.refused(make_zip({"a/sub/pack.toml": b"name = ", "a/sub/0123456789abcdef.dds": dds()}),
                     "could not be read", "pack")
        # And the other kind's: Add mod reads a pack's mod.toml when the pack has a media folder.
        self.refused(make_zip({"mod.toml": b'name = "<b>x</b>"\n', "media/0123456789abcdef.dds": dds()}),
                     "mod.toml: its name looks like markup", "pack")
        self.refused(make_zip({"mod.toml": b"name = ", "0123456789abcdef.dds": dds()}), "mod.toml could not be read",
                     "pack")
        # Other keys, which the launcher does not show, may hold anything.
        self.assertTrue(self.check(make_zip(dict(MOD, **{"mod.toml": b'name = "a"\nnotes = "<i>x</i>"\n'}))).ok)
        # A pack's mod.toml is only a text file, not its manifest.
        r = self.check(make_zip({"mod.toml": b'name = "not this"\n', "0123456789abcdef.dds": dds()}), "pack")
        self.assertTrue(r.ok, r.reason)
        self.assertEqual(r.manifest, {})

    def test_markup_in_the_shown_fields(self):
        def toml(value, key="name"):
            return (("" if key == "name" else 'name = "x"\n') + "%s = %s\n" % (key, json.dumps(value, ensure_ascii=False))).encode()
        # A < that cannot start a tag, a lone >, and entities other than character references.
        for value in ("thanks <3", "x>y", "speed > 200 km/h", "<", "1 <= 2", "C<->D", "<-- here", "&lt;b&gt;",
                      "R&D", "Tom & Jerry", "&amp;"):
            with self.subTest(value=value):
                r = self.check(make_zip(dict(MOD, **{"mod.toml": toml(value)})))
                self.assertTrue(r.ok, r.reason)
        # A < before a letter, /, ! or ?, also after spacing (Qt reads those as tags too); a < and
        # a space before a word is refused even where Qt would find no tag ("a < b").
        for value in ("<b>", "</b>", "<!--", "<?xml", "<B", "a <img src=x> b", "big<span>", "< b>bold",
                      "<\u00a0b>x", "<\u3000b>x", "<\tb>x", "a < b"):
            with self.subTest(value=value):
                r = self.refused(make_zip(dict(MOD, **{"mod.toml": toml(value)})), "its name looks like markup")
                self.assertIn("write it without the <", r.reason)
        self.refused(make_zip(dict(MOD, **{"mod.toml": toml("<\nb>bold", "description")})),
                     "its description looks like markup")
        # Character references, which bring back any character once the line is read as markup.
        for value in ("&lt; a &#x202E;abc", "&#8238;", "a&#65;"):
            with self.subTest(value=value):
                r = self.refused(make_zip(dict(MOD, **{"mod.toml": toml(value)})), "its name has a character reference")
                self.assertIn("write the character itself, or leave it out", r.reason)

    def test_markup_in_the_launchers_summary_line(self):
        def toml(**fields):
            return "".join("%s = %s\n" % (k, json.dumps(v, ensure_ascii=False)) for k, v in fields.items()).encode()
        # Each field alone passes; joined as the launcher shows them ("name version by author"),
        # they make a tag.
        r = self.refused(make_zip(dict(MOD, **{"mod.toml": toml(name="Roads <", version="b>bold")})),
                         "as the launcher shows them on one line, look like markup")
        self.assertIn("write them without the <", r.reason)
        self.refused(make_zip(dict(MOD, **{"mod.toml": toml(name="x", version="2 <", author="b>")})), "on one line")
        # A < at the end before "by <author>" counts as a < before a word too.
        self.refused(make_zip(dict(MOD, **{"mod.toml": toml(name="Roads <", author="Sam")})), "on one line")
        for fields in ({"name": "<", "version": "1.0"}, {"name": "Roads <", "version": "2"}, {"version": "<"}):
            with self.subTest(fields=fields):
                r = self.check(make_zip(dict(MOD, **{"mod.toml": toml(**fields)})))
                self.assertTrue(r.ok, r.reason)
        self.assertEqual(hub_check.summary_line({"name": " A ", "version": 2, "author": "Sam"}), "A 2 by Sam")
        self.assertEqual(hub_check.summary_line({"author": "Sam"}, "Folder"), "Folder by Sam")

    @unittest.skipUnless(os.environ.get("FORZA_GAME_REPO"), "FORZA_GAME_REPO: the game's repository")
    def test_the_summary_line_is_the_launchers(self):
        sys.path.insert(0, os.path.join(os.environ["FORZA_GAME_REPO"], "launcher"))
        from forza_launcher import mods, texture_packs
        for info in ({"name": "Roads", "version": "1.2", "author": "Sam"}, {"name": "Roads"}, {"author": "Sam"},
                     {"version": "2", "author": "Sam"}, {"name": "A <", "version": "b>"}):
            with self.subTest(info=info):
                fields = {k: str(v).strip() for k, v in info.items()}
                self.assertEqual(hub_check.summary_line(info, "Folder"), mods.Mod(folder="Folder", **fields).summary())
                self.assertEqual(hub_check.summary_line(info, "Folder"),
                                 texture_packs.Pack(folder="Folder", **fields).summary())

    def test_hidden_characters_in_the_shown_fields(self):
        def toml(key, value):
            return (("" if key == "name" else 'name = "x"\n') + "%s = %s\n" % (key, json.dumps(value, ensure_ascii=False))).encode()
        refused = (
            ("name", "A\u202eB", "the character right-to-left override (U+202E)"),
            ("name", "A\u0007C", "a control character (U+0007)"),
            ("author", "Sam\u200b", "the character zero width space (U+200B)"),
            ("version", "1\ufeff", "the character zero width no-break space (U+FEFF)"),
            ("name", "a\ue000", "a private-use character (U+E000)"),
            ("name", "two\nlines", "a control character (U+000A)"),
            ("name", "a\tb", "a tab (U+0009)"), ("version", "1\t2", "a tab"), ("author", "a\tb", "a tab"),
            ("description", "a\u2066b", "left-to-right isolate"), ("description", "a\rb", "U+000D"),
            ("name", "Dy\u200dotson", "a zero-width joiner (U+200D)"),       # inside Latin text
            ("name", "\u200d\U0001F308", "a zero-width joiner"),             # with nothing before it
            ("name", "caf\u00e9\u200cx", "a zero-width non-joiner (U+200C)"),  # an ASCII letter after it
            ("name", "\U0001F3F4\U000E0067\U000E0062\U000E0065\U000E006E\U000E0067\U000E007F",
             "the character tag latin small letter g"),                       # a flag of tag characters
            ("name", "co\u00adop", "the character soft hyphen"),
            ("name", "a\u200eb", "the character left-to-right mark"),
            ("author", "\u0627\u061c\u0628", "the character arabic letter mark"),
            ("name", "a\u2028b", "the character line separator (U+2028)"),
            ("version", "1\u20292", "the character paragraph separator (U+2029)"),
            ("description", "one\u2028two", "line separator"),
        )
        for key, value, words in refused:
            with self.subTest(key=key, value=value):
                r = self.refused(make_zip(dict(MOD, **{"mod.toml": toml(key, value)})), "its %s has " % key)
                self.assertIn(words, r.reason)
                self.assertIn("take it out", r.reason)
        family = "\U0001F468\u200d\U0001F469\u200d\U0001F467"
        rainbow = "\U0001F3F3\ufe0f\u200d\U0001F308"
        persian = "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"
        for key, value in (("name", family), ("author", rainbow), ("name", persian), ("description", "one\ntwo"),
                           ("description", "one\r\ntwo"), ("description", "a\tb"), ("name", "caf\u00e9 \u65e5\u672c")):
            with self.subTest(key=key, value=value):
                r = self.check(make_zip(dict(MOD, **{"mod.toml": toml(key, value)})))
                self.assertTrue(r.ok, r.reason)
        # The website's copy keeps the joiners where they pass, and makes a tab one space.
        r = self.check(make_zip(dict(MOD, **{"mod.toml": toml("description", persian + "\t" + family)})))
        self.assertEqual(r.manifest["description"], persian + " " + family)
        # Text the launcher does not show may hold anything.
        self.assertTrue(self.check(make_zip(dict(MOD, **{"mod.toml": toml("notes", "a\u202eb\u0007")}))).ok)

    def test_the_listing_takes_the_manifest_the_launcher_shows(self):
        # The launcher's find_root goes down single folders to the first with pack.toml or a texture.
        deep = {"a/b/pack.toml": b'name = "Deep roads"\n', "a/b/0123456789abcdef.dds": dds()}
        r = self.check(make_zip(deep), "pack")
        self.assertTrue(r.ok, r.reason)
        self.assertEqual(r.manifest, {"name": "Deep roads"})
        r = self.check(make_zip(dict(deep, **{"a/LICENSE.txt": b"CC-BY\n"})), "pack")   # files do not stop it
        self.assertEqual(r.manifest, {"name": "Deep roads"})
        # A texture at the top: the launcher stays there, and so does the listing.
        r = self.check(make_zip(dict(deep, **{"a/fedcba9876543210.dds": dds()})), "pack")
        self.assertEqual(r.manifest, {})
        # Two folders: it stops above them.
        r = self.check(make_zip(dict(deep, **{"a/c/fedcba9876543210.dds": dds()})), "pack")
        self.assertEqual(r.manifest, {})
        # A folder with capitals, and the manifest spelt Pack.toml (written pack.toml in the clean zip).
        r = self.check(make_zip({"a/Deep Roads/Pack.toml": b'name = "Deep roads"\n',
                                 "a/Deep Roads/0123456789abcdef.dds": dds()}), "pack")
        self.assertTrue(r.ok, r.reason)
        self.assertEqual(r.manifest, {"name": "Deep roads"})
        self.assertIn("Deep Roads/pack.toml", [rel for rel, _, _ in r.files])
        self.assertEqual(hub_check.launcher_pack_root(["b/pack.toml", "b/x.dds"]), "b/")
        self.assertEqual(hub_check.launcher_pack_root(["pack.toml", "b/x.dds"]), "")

    def test_how_many_manifests(self):
        def pack(n):  # PACK's own pack.toml and n - 1 more in folders
            return make_zip(dict(PACK, **{"more%d/pack.toml" % i: b'name = "x"\n' for i in range(n - 1)}))
        self.assertTrue(self.check(pack(16), "pack").ok)
        with mock.patch.object(hub_check, "manifest", side_effect=AssertionError("parsed")) as parse:
            self.refused(pack(17), "too many mod.toml/pack.toml files (17, at most 16)", "pack")
        parse.assert_not_called()


class Bombs(Base):
    def test_the_ratio(self):
        low = hub_check.Limits(ratio_floor=1 << 20)
        self.refused(make_zip(dict(MOD, **{"media/zeros.bin": b"\x00" * (8 << 20)})), "zip bomb", limits=low)
        ok = hub_check.Limits(ratio_floor=1 << 20, max_ratio=100000)
        self.assertTrue(self.check(make_zip(dict(MOD, **{"media/zeros.bin": b"\x00" * (8 << 20)})), limits=ok).ok)
        # Both sides of the floor: an entry up to it is not judged by its own ratio.
        floor = hub_check.Limits(ratio_floor=2 << 20)
        self.assertTrue(self.check(make_zip(dict(MOD, **{"media/zeros.bin": b"\x00" * (2 << 20)})), limits=floor).ok)
        self.refused(make_zip(dict(MOD, **{"media/zeros.bin": b"\x00" * ((2 << 20) + 1)})), "zip bomb", limits=floor)
        self.assertEqual(hub_check.Limits().ratio_floor, 128 << 20)

    def test_flat_textures_from_make_hd_pack(self):
        # A flat-colour texture upscaled 4x and compressed with its mips: 2048x2048 BC1 (2.8 MB,
        # packs about 680 times) and 4096x4096 BC7 (22 MB, about 510 times). Both pass.
        for size, bc7 in ((2048, False), (4096, True)):
            with self.subTest(size=size, bc7=bc7):
                r = self.check(make_zip(dict(PACK, **{"hd/0123456789abcdee.dds": flat_dds(size, bc7)})), "pack")
                self.assertTrue(r.ok, r.reason)

    def test_the_whole_zips_expansion(self):
        # Many entries, each too small to be judged by its own ratio: 200 flat 256x256 RGBA8 (50 MB)
        # in a zip of a few hundred KB. With a floor of 4 MB: refused at the first byte over the
        # cap, so no more than the cap was unpacked.
        small = dict(PACK, **{"flat/%016x.dds" % (0x1000 + i): rgba8_flat(256, 256) for i in range(200)})
        data = make_zip(small)
        limits = hub_check.Limits(total_ratio_floor=4 << 20)
        cap = max(4 << 20, len(data) * limits.max_total_ratio)
        self.assertLess(cap, 200 * (256 * 256 * 4))
        r = self.refused(data, "in all, it unpacks to more than %d MB" % (cap >> 20), "pack", limits)
        self.assertIn("split it into smaller packs or mods", r.reason)
        written = sum(p.stat().st_size for p in (self.root / ("w%d" % self.n)).iterdir())
        self.assertLessEqual(written, cap)   # each chunk is checked before it is written
        # Both sides of N x the zip's size (no floor).
        unpacked = sum(len(v) for v in small.values())
        over = unpacked // len(data) + 1          # N x size >= what it unpacks to
        self.assertTrue(self.check(data, "pack", hub_check.Limits(total_ratio_floor=0, max_total_ratio=over)).ok)
        under = (unpacked - 1) // len(data)       # N x size < what it unpacks to
        self.refused(data, "in all, it unpacks to more than %d MB" % ((len(data) * under) >> 20), "pack",
                     hub_check.Limits(total_ratio_floor=0, max_total_ratio=under))
        # Both sides of the floor (a ratio of 1).
        self.assertTrue(self.check(data, "pack", hub_check.Limits(total_ratio_floor=unpacked, max_total_ratio=1)).ok)
        self.refused(data, "in all, it unpacks to more", "pack",
                     hub_check.Limits(total_ratio_floor=unpacked - 1, max_total_ratio=1))

    def test_packs_of_flat_textures(self):
        # Only flat 4096x4096 BC7 textures: 23 fit under the 512 MB floor, the 24th does not.
        one = len(flat_dds(4096, True))
        self.assertTrue(23 * one <= hub_check.Limits().total_ratio_floor < 24 * one)
        # With no floor, the ratio alone (50): flat textures with 1% of the bytes in detailed ones
        # are refused, with 3% they pass.
        flat = dict(PACK, **{"flat/%016x.dds" % (0x1000 + i): rgba8_flat(256, 256) for i in range(40)})
        size = sum(len(v) for v in flat.values())
        no_floor = hub_check.Limits(total_ratio_floor=0)
        for share, ok in ((0.01, False), (0.03, True)):
            with self.subTest(share=share):
                detailed = dict(flat, **{"detailed/fedcba9876543210.png": png_noise(int(size * share))})
                r = self.check(make_zip(detailed), "pack", no_floor)
                self.assertEqual(r.ok, ok, r.reason)

    def test_honest_uploads_pass_the_default_limits(self):
        # That 50 MB pack of flat-colour textures (an honest pack can be all flat), under the floor.
        flat = dict(PACK, **{"flat/%016x.dds" % (0x1000 + i): rgba8_flat(256, 256) for i in range(200)})
        self.assertTrue(self.check(make_zip(flat), "pack").ok)
        # Textures and game files that do not compress (as compressed DDS, PNG and most game files).
        busy = dict(MOD, **{"media/a.bin": os.urandom(2 << 20), "media/b.bin": os.urandom(2 << 20)})
        self.assertTrue(self.check(make_zip(busy)).ok)
        defaults = hub_check.Limits()
        self.assertEqual((defaults.max_total_ratio, defaults.total_ratio_floor), (50, 512 << 20))

    def test_the_whole_one_file_and_the_count(self):
        data = make_zip(dict(MOD, **{"media/a.bin": os.urandom(300_000), "media/b.bin": os.urandom(300_000)}))
        self.refused(data, "unpacks to more than", limits=hub_check.Limits(max_unpacked=500_000))
        self.refused(data, "bigger than", limits=hub_check.Limits(max_file=200_000))
        self.refused(data, "entries, more than", limits=hub_check.Limits(max_entries=6))
        self.assertTrue(self.check(data, limits=hub_check.Limits(max_entries=7)).ok)

    def test_sizes_the_zip_lies_about(self):
        data = bytearray(make_zip(dict(MOD, **{"media/big.bin": os.urandom(100_000)}), zipfile.ZIP_STORED))
        # The central directory says media/big.bin is 10 bytes.
        i = 0
        while True:
            i = data.find(b"PK\x01\x02", i)
            if i < 0:
                break
            n = struct.unpack_from("<H", data, i + 28)[0]
            if data[i + 46:i + 46 + n] == b"media/big.bin":
                struct.pack_into("<I", data, i + 24, 10)
                struct.pack_into("<I", data, i + 20, 10)
            i += 4
        self.assertFalse(self.check(bytes(data)).ok)

    def test_encryption_and_other_compressions(self):
        self.refused(make_zip(MOD, zipfile.ZIP_BZIP2), "compression")
        self.refused(make_zip(MOD, zipfile.ZIP_LZMA), "compression")
        data = bytearray(make_zip(MOD, zipfile.ZIP_STORED))
        i = 0
        while (i := data.find(b"PK\x01\x02", i)) >= 0:
            data[i + 8] |= 1
            i += 4
        i = 0
        while (i := data.find(b"PK\x03\x04", i)) >= 0:
            data[i + 6] |= 1
            i += 4
        r = self.check(bytes(data))
        self.assertFalse(r.ok)

    def test_a_directory_bigger_than_the_limits_is_refused_before_it_is_read(self):
        data = bytearray(make_zip(MOD))
        i = data.rfind(b"PK\x05\x06")
        struct.pack_into("<HH", data, i + 8, 60000, 60000)  # says 60,000 entries
        self.refused(bytes(data), "entries, more than")
        data = bytearray(make_zip(MOD))
        struct.pack_into("<I", data, i + 12, 1 << 31)       # a directory of 2 GB
        self.refused(bytes(data), "list of files is too big")

    def test_a_damaged_header_offset(self):
        data = bytearray(make_zip(MOD, zipfile.ZIP_STORED))
        i = data.rfind(b"PK\x05\x06")
        struct.pack_into("<I", data, i + 16, 0)             # the directory starts at 0: offsets go wrong
        r = self.check(bytes(data))
        self.assertFalse(r.ok)

    def test_not_zips(self):
        for data in (b"", b"MZ" + b"\x00" * 100, b"PK\x03\x04" + os.urandom(100), make_zip({}), os.urandom(5000)):
            self.assertFalse(self.check(data).ok)


FAKE_CLAMSCAN = r'''#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
if "--version" in args:
    print("ClamAV 1.4.3/27000/Fake"); sys.exit(0)
db = [a for a in args if a.startswith("--database=")][0].split("=", 1)[1]
if not os.path.isdir(db):
    print("LibClamAV Error: no database", file=sys.stderr); sys.exit(2)
root = args[-1]
for d, _, files in os.walk(root):
    for f in sorted(files):
        p = os.path.join(d, f)
        if b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE" in open(p, "rb").read():
            print(p + ": Eicar-Signature FOUND"); sys.exit(1)
sys.exit(0)
'''


def database(path, built=None, version=27000, seconds=True, zone=0):
    """A ClamAV database's 512-byte header, as freshclam's daily.cld starts (the stand-in for
    clamscan reads nothing else). built: seconds since 1970 (now when None); seconds=False leaves
    out the header's last field, as older databases do, so only the written date is there, in the
    time zone `zone` (minutes east of UTC: -240 writes "-0400")."""
    built = int(time.time()) if built is None else int(built)
    written = time.strftime("%d %b %Y %H-%M", time.gmtime(built + zone * 60)) + " %s%02d%02d" % (
        "-" if zone < 0 else "+", abs(zone) // 60, abs(zone) % 60)
    head = "ClamAV-VDB:%s:%d:2073567:90:%s:dsig:builder" % (written, version, "0" * 32)
    if seconds:
        head += ":%d" % built
    Path(path).write_bytes(head.encode().ljust(512) + b"\0" * 64)


class Worker(Base):
    def setUp(self):
        super().setUp()
        for d in ("incoming", "checked", "work", "db"):
            (self.root / d).mkdir()
        (self.root / "db" / "test.ndb").write_text("Eicar-Signature:0:*:45494341522d5354414e44415244\n")
        database(self.root / "db" / "daily.cld")
        hub_worker._waiting.update(why=None, at=0.0)
        fake = self.root / "clamscan"
        fake.write_text(FAKE_CLAMSCAN.replace("#!/usr/bin/env python3", "#!" + sys.executable))
        fake.chmod(0o755)
        self.args = type("A", (), dict(incoming=str(self.root / "incoming"), checked=str(self.root / "checked"),
                                       work=str(self.root / "work"), clamav_db=str(self.root / "db"),
                                       clamscan=str(fake)))

    def job(self, jid, data, kind="mod", title="Better title", **over):
        (self.root / "incoming" / (jid + ".zip")).write_bytes(data)
        doc = dict(version=1, id=jid, kind=kind, title=title, size=len(data), sha256=hashlib.sha256(data).hexdigest())
        doc.update(over)
        (self.root / "incoming" / (jid + ".json")).write_text(json.dumps(doc))

    def result(self, jid):
        return json.loads((self.root / "checked" / (jid + ".json")).read_text())

    def run_once(self):
        return hub_worker.once(self.args, "ClamAV test")

    def test_a_good_mod_gets_a_clean_zip(self):
        self.job("AAAAAAAAAAAA", make_zip({"x/" + k: v for k, v in MOD.items()}))
        self.assertEqual(self.run_once(), 1)
        r = self.result("AAAAAAAAAAAA")
        self.assertTrue(r["ok"], r)
        clean = (self.root / "checked" / "AAAAAAAAAAAA.zip").read_bytes()
        self.assertEqual(r["sha256"], hashlib.sha256(clean).hexdigest())
        self.assertEqual((r["size"], r["files"], r["folder"]), (len(clean), len(MOD), "Better-title"))
        self.assertEqual(r["manifest"]["author"], "Sam")
        self.assertEqual(sorted(r["names"]), sorted(MOD))
        self.assertEqual(list((self.root / "work").iterdir()), [])  # nothing left behind
        self.assertEqual(self.run_once(), 0)  # done once

    def test_malware_and_refusals(self):
        self.job("BBBBBBBBBBBB", make_zip(dict(MOD, **{"media/readme.txt": EICAR})))
        self.job("CCCCCCCCCCCC", make_zip(dict(MOD, **{"../x.str": b"x"})))
        self.run_once()
        r = self.result("BBBBBBBBBBBB")
        self.assertEqual((r["ok"], r["error"], r["infected"]), (False, False, "Eicar-Signature"))
        self.assertIn("media/readme.txt", r["reason"])
        self.assertFalse((self.root / "checked" / "BBBBBBBBBBBB.zip").exists())
        self.assertFalse(self.result("CCCCCCCCCCCC")["ok"])

    def test_a_scanner_that_fails_is_an_error_not_a_pass(self):
        (self.root / "db" / "test.ndb").unlink()
        (self.root / "db" / "daily.cld").unlink()
        self.job("DDDDDDDDDDDD", make_zip(MOD))
        self.assertEqual(self.run_once(), 0)  # no signatures yet: the job waits
        self.assertFalse((self.root / "checked" / "DDDDDDDDDDDD.json").exists())
        database(self.root / "db" / "daily.cld")
        self.args.clamscan = self.args.clamscan + "-fails"
        (self.root / "clamscan-fails").write_text("#!/bin/sh\necho 'LibClamAV Error: broken' >&2\nexit 2\n")
        (self.root / "clamscan-fails").chmod(0o755)
        self.run_once()
        r = self.result("DDDDDDDDDDDD")
        self.assertEqual((r["ok"], r["error"]), (False, True))
        self.args.clamscan = str(self.root / "missing")
        self.job("EEEEEEEEEEEE", make_zip(MOD))
        self.run_once()
        self.assertEqual(self.result("EEEEEEEEEEEE")["error"], True)

    def test_the_signatures_are_read_from_the_database_header(self):
        built = 1766304720  # 2025-12-21 08:12 UTC
        db = self.root / "db"
        database(db / "daily.cld", built, 27500)
        self.assertEqual(hub_worker.database_header(db / "daily.cld"), (27500, built))
        database(db / "main.cvd", built - 86400 * 400, 62, seconds=False)   # only the written date
        self.assertEqual(hub_worker.database_header(db / "main.cvd"), (62, built - 86400 * 400))
        database(db / "main.cvd", built, 62, seconds=False, zone=-240)       # "21 Dec 2025 04-12 -0400"
        self.assertIn(b":21 Dec 2025 04-12 -0400:62:", (db / "main.cvd").read_bytes())
        self.assertEqual(hub_worker.database_header(db / "main.cvd"), (62, built))   # 08:12 UTC
        for junk in (b"", b"ClamAV-VDB:" + b" " * 501, b"MZ" + b"\0" * 600, b"ClamAV-VDB:x:9" * 50):
            (db / "bytecode.cvd").write_bytes(junk)
            self.assertIsNone(hub_worker.database_header(db / "bytecode.cvd"), junk[:20])
        info = hub_worker.signature_info(db)    # daily's; main and test.ndb are not looked at
        self.assertEqual(info, {"name": "daily", "version": 27500, "built": built})
        self.assertEqual(hub_worker.scanner_text("ClamAV 1.4.3", info), "ClamAV 1.4.3, daily 27500 of 2025-12-21 08:12 UTC")
        self.assertLessEqual(len(hub_worker.scanner_text("C" * 60, dict(info, version=10 ** 10 - 1))), 80)
        # daily.cvd and daily.cld both there (an update between the two forms): the newer one.
        database(db / "daily.cvd", built + 3600, 27501)
        self.assertEqual(hub_worker.signature_info(db)["version"], 27501)
        database(db / "daily.cvd", built - 3600, 27499)
        self.assertEqual(hub_worker.signature_info(db)["version"], 27500)
        (db / "daily.cld").write_bytes(b"MZ" + b"\0" * 600)   # the .cld unreadable: the .cvd
        self.assertEqual(hub_worker.signature_info(db)["version"], 27499)

    def test_only_daily_dates_the_signatures(self):
        now = time.time()
        db = self.root / "db"
        database(db / "main.cvd", now - 3600, 63)                # main and bytecode built today
        database(db / "bytecode.cvd", now - 3600, 335)
        database(db / "daily.cld", now - 4 * 86400, 27000)       # daily stale
        self.job("TTTTTTTTTTTT", make_zip(MOD))
        with self.assertLogs("hub-worker", "WARNING") as logged:
            self.assertEqual(self.run_once(), 0)
        self.assertIn("daily 27000 of", logged.output[0])
        (db / "daily.cld").unlink()                              # no daily at all
        with self.assertLogs("hub-worker", "WARNING") as logged:
            self.assertEqual(self.run_once(), 0)
        self.assertIn("no daily ClamAV database", logged.output[0])
        (db / "daily.cld").write_bytes(b"ClamAV-VDB:garbage".ljust(512))   # one that cannot be read
        self.assertEqual(self.run_once(), 0)
        self.assertFalse((self.root / "checked" / "TTTTTTTTTTTT.json").exists())
        database(db / "daily.cld", now - 60, 27002)
        self.assertEqual(self.run_once(), 1)
        self.assertIn("daily 27002 of", self.result("TTTTTTTTTTTT")["scanner"])

    def test_the_signatures_are_looked_at_again_before_each_job(self):
        # The signatures go old while the first job is scanned: the second waits.
        database(self.root / "old.cld", time.time() - 10 * 86400, 26000)
        stale = self.root / "clamscan-then-stale"
        stale.write_text('#!/bin/sh\ncp "%s" "%s"\nexec "%s" "$@"\n'
                         % (self.root / "old.cld", self.root / "db" / "daily.cld", self.args.clamscan))
        stale.chmod(0o755)
        self.args.clamscan = str(stale)
        self.job("UUUUUUUUUUUU", make_zip(MOD))
        self.job("VVVVVVVVVVVV", make_zip(MOD))
        t = time.time()
        os.utime(self.root / "incoming" / "UUUUUUUUUUUU.json", (t - 60, t - 60))   # the older job first
        os.utime(self.root / "incoming" / "VVVVVVVVVVVV.json", (t, t))
        self.assertEqual(self.run_once(), 1)
        self.assertTrue(self.result("UUUUUUUUUUUU")["ok"])
        self.assertFalse((self.root / "checked" / "VVVVVVVVVVVV.json").exists())
        self.assertFalse((self.root / "work" / "VVVVVVVVVVVV.attempts").exists())

    def test_old_signatures_scan_nothing_until_they_are_fresh(self):
        now = time.time()
        database(self.root / "db" / "daily.cld", now - 4 * 86400, 27000)   # the default is 3 days
        self.job("QQQQQQQQQQQQ", make_zip(MOD))
        with self.assertLogs("hub-worker", "WARNING") as logged:
            self.assertEqual(self.run_once(), 0)
        self.assertIn("daily 27000 of", logged.output[0])
        self.assertIn("older than 3 days", logged.output[0])
        self.assertFalse((self.root / "checked" / "QQQQQQQQQQQQ.json").exists())   # it waits, not refused
        with self.assertNoLogs("hub-worker", "WARNING"):    # said once, not at every poll
            self.assertEqual(self.run_once(), 0)
        hub_worker._waiting["at"] -= hub_worker.LOG_AGAIN   # an hour later: said again
        with self.assertLogs("hub-worker", "WARNING"):
            self.run_once()
        self.args.signatures_max_age = 5 * 86400            # FORZA_HUB_SIGNATURES_MAX_DAYS=5
        self.assertEqual(self.run_once(), 1)
        del self.args.signatures_max_age
        self.job("RRRRRRRRRRRR", make_zip(MOD))
        self.assertEqual(self.run_once(), 0)
        database(self.root / "db" / "daily.cld", now - 3600, 27001)         # the updater got new ones
        with self.assertLogs("hub-worker", "INFO") as logged:
            self.assertEqual(self.run_once(), 1)
        self.assertIn("usable again", logged.output[0])
        self.assertEqual(self.result("RRRRRRRRRRRR")["scanner"],
                         "ClamAV test, daily 27001 of %s" % time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(now - 3600)))
        self.assertIn("daily 27000 of", self.result("QQQQQQQQQQQQ")["scanner"])   # each keeps its own

    def test_signatures_with_no_date_or_a_date_ahead_scan_nothing(self):
        (self.root / "db" / "daily.cld").unlink()   # only test.ndb: no date
        self.job("SSSSSSSSSSSS", make_zip(MOD))
        self.assertEqual(self.run_once(), 0)
        database(self.root / "db" / "daily.cld", time.time() + 3 * 86400)
        self.assertEqual(self.run_once(), 0)
        self.assertFalse((self.root / "checked" / "SSSSSSSSSSSS.json").exists())
        (self.root / "db" / "daily.cld").unlink()
        self.args.signatures_max_age = None          # "off": tests with signatures of their own
        self.assertEqual(self.run_once(), 1)
        self.assertEqual(self.result("SSSSSSSSSSSS")["scanner"], "ClamAV test, no daily database read")

    def test_the_max_days_setting(self):
        day = 86400
        for text, want in ((None, 3 * day), ("", 3 * day), (" 7 ", 7 * day), ("365", 365 * day), ("off", None),
                           ("OFF", None)):
            self.assertEqual(hub_worker.max_age_setting(text), want, text)
        for text in ("0", "-1", "366", "1.5", "3d", "never", "٣"):
            with self.assertRaises(ValueError, msg=text):
                hub_worker.max_age_setting(text)
        with mock.patch.dict(os.environ, {"FORZA_HUB_SIGNATURES_MAX_DAYS": "0"}), \
                mock.patch.object(sys, "argv", ["hub_worker.py", "--once", "--clamav-db", str(self.root / "db")]), \
                mock.patch.object(hub_worker, "once") as once, mock.patch("sys.stderr"):
            with self.assertRaises(SystemExit):     # the worker does not start: 0 never turns it off
                hub_worker.main()
            once.assert_not_called()

    def test_a_job_that_crashes_the_checker_does_not_stop_the_queue(self):
        self.job("LLLLLLLLLLLL", make_zip(MOD))
        self.job("MMMMMMMMMMMM", make_zip(MOD))
        real = hub_worker.process

        def crash(job, *a):
            if job["id"] == "LLLLLLLLLLLL":
                raise OSError(22, "Invalid argument")
            return real(job, *a)
        hub_worker.process = crash
        try:
            self.run_once()
        finally:
            hub_worker.process = real
        self.assertEqual((self.result("LLLLLLLLLLLL")["ok"], self.result("MMMMMMMMMMMM")["ok"]), (False, True))
        # A job that was killed twice (out of memory) is refused the third time.
        self.job("NNNNNNNNNNNN", make_zip(MOD))
        (self.root / "work" / "NNNNNNNNNNNN.attempts").write_text("2")
        self.run_once()
        self.assertIn("stopped the checker", self.result("NNNNNNNNNNNN")["reason"])

    def test_jobs_that_do_not_match_their_upload(self):
        self.job("FFFFFFFFFFFF", make_zip(MOD), sha256="0" * 64)
        self.job("GGGGGGGGGGGG", make_zip(MOD), size=5)
        self.job("HHHHHHHHHHHH", make_zip(MOD), id="../../etc")   # not its own name: skipped
        self.job("IIIIIIIIIIII", make_zip(MOD), kind="exe")       # skipped
        (self.root / "incoming" / "junk.json").write_text("{}")
        self.run_once()
        self.assertFalse(self.result("FFFFFFFFFFFF")["ok"])
        self.assertFalse(self.result("GGGGGGGGGGGG")["ok"])
        self.assertFalse((self.root / "checked" / "HHHHHHHHHHHH.json").exists())
        self.assertFalse((self.root / "checked" / "IIIIIIIIIIII.json").exists())

    @unittest.skipUnless(os.environ.get("FORZA_GAME_REPO"), "FORZA_GAME_REPO: the game's repository")
    def test_the_launcher_adds_what_the_worker_writes(self):
        sys.path.insert(0, os.path.join(os.environ["FORZA_GAME_REPO"], "launcher"))
        from forza_launcher import mods, texture_packs
        self.job("JJJJJJJJJJJJ", make_zip(MOD))
        self.job("KKKKKKKKKKKK", make_zip(PACK), kind="pack", title="HD roads")
        self.run_once()
        mod = mods.install(self.root / "checked" / "JJJJJJJJJJJJ.zip", self.root / "mods")
        self.assertEqual((mod.folder, mod.name, mod.files, mod.problem), ("Better-title", "Better title", 3, ""))
        pack = texture_packs.install(self.root / "checked" / "KKKKKKKKKKKK.zip", self.root / "textures")
        self.assertEqual((pack.folder, pack.files, pack.problem), ("HD-roads", 2, ""))
        # A mod zipped with Media/ and MOD.TOML is added on any system (Linux finds only lower case).
        upper = {"MOD.TOML" if k == "mod.toml" else k.replace("media/", "Media/"): v for k, v in MOD.items()}
        self.job("OOOOOOOOOOOO", make_zip(upper), title="Upper case")
        self.run_once()
        mod = mods.install(self.root / "checked" / "OOOOOOOOOOOO.zip", self.root / "mods2")
        self.assertEqual((mod.folder, mod.name, mod.files, mod.problem), ("Better-title", "Better title", 3, ""))
        # A pack one folder deeper: the launcher shows the nested pack.toml's name, and the listing has it too.
        self.job("PPPPPPPPPPPP", make_zip({"a/b/pack.toml": b'name = "Deep roads"\n', "a/b/0123456789abcdef.dds": dds()}),
                 kind="pack", title="Deep")
        self.run_once()
        self.assertEqual(self.result("PPPPPPPPPPPP")["manifest"], {"name": "Deep roads"})
        pack = texture_packs.install(self.root / "checked" / "PPPPPPPPPPPP.zip", self.root / "textures2")
        self.assertEqual((pack.name, pack.files, pack.problem), ("Deep roads", 1, ""))


if __name__ == "__main__":
    unittest.main()
