#!/usr/bin/env python3
"""The mods and texture packs hub's scanning worker (website #2; README.md in this folder).

It runs in its own container with no network, a read-only root and no privileges, and talks to
the website accounts service only through two folders:

  /incoming   read-only here: the accounts service writes <id>.zip (the upload as it came) and
              then <id>.json, the job: {"version": 1, "id", "kind": "mod"|"pack", "title",
              "size", "sha256"}
  /checked    written here: <id>.zip, the new zip of only the checked files (hub_check.repack),
              then <id>.json, the result (below). The accounts service reads it, moves the zip
              to the download host's folder once a maintainer approved it, and deletes the job

For each job without a result: the upload's size and SHA-256 are checked against the job, the zip
against hub_check's rules (decompressed into /work/<id>, never under a name from the zip), the
files it would publish are scanned with ClamAV (clamscan, the signatures in the read-only
--clamav-db folder that the updater container keeps fresh), and a clean copy is written. Then the
result, written last (so a result is always whole):

  {"version": 1, "id", "ok": true, "sha256", "size", "files", "unpacked", "textures", "folder",
   "manifest": {"name", "version", "author", "description"}, "names": [first 500 paths], "scanner"}
  {"version": 1, "id", "ok": false, "reason": "<for the uploader>", "error": true|false,
   "infected": "<signature>" (when ClamAV found something), "scanner"}

"error" means the check itself failed (ClamAV missing, its signatures missing, a timeout): the
upload is not judged and can be sent again.

"scanner" is the engine and the signatures the upload was scanned with: "ClamAV 1.4.3, daily
27500 of 2026-12-21 08:12 UTC" (the daily database, daily.cvd or daily.cld, from its header).
Nothing is scanned while there are no signatures, no daily database whose header can be read
(a fresh main or bytecode does not stand in for it), or a daily older than
FORZA_HUB_SIGNATURES_MAX_DAYS (3 by default): the jobs wait, and are done once the updater has
fresh signatures. "off" there checks no age and needs no daily (only for tests with signatures
of their own); any other value but a whole number of days from 1 to 365 stops the worker at its
start.

  python3 -I hub_worker.py [--incoming /incoming] [--checked /checked] [--work /work]
                           [--clamav-db /clamav-db] [--clamscan clamscan] [--once]
"""

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hub_check  # noqa: E402

log = logging.getLogger("hub-worker")

ID_RE = re.compile(r"[A-Z2-7]{12}")
SHA_RE = re.compile(r"[0-9a-f]{64}")
JOB_MAX = 4096
POLL_SECONDS = 5
SCAN_TIMEOUT = 1800
NAMES_LISTED = 500
MAX_UPLOAD = int(os.environ.get("FORZA_HUB_MAX_MB", "512")) << 20
_stop = [False]


def write_atomic(path, data):
    tmp = path.with_name(path.name + ".part")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_job(path):
    """The job, checked, or None (logged)."""
    try:
        if path.stat().st_size > JOB_MAX:
            raise ValueError("too big")
        job = json.loads(path.read_text(encoding="utf-8"))
        if not (isinstance(job, dict) and job.get("version") == 1 and isinstance(job.get("id"), str)
                and ID_RE.fullmatch(job["id"]) and job["id"] == path.stem and job.get("kind") in hub_check.KINDS
                and isinstance(job.get("title"), str) and isinstance(job.get("size"), int)
                and isinstance(job.get("sha256"), str) and SHA_RE.fullmatch(job["sha256"])):
            raise ValueError("not a job")
        return job
    except (OSError, ValueError) as e:
        log.warning("hub: job %s skipped: %s", path.name[:40], e)
        return None


def scanner_version(clamscan):
    try:
        out = subprocess.run([clamscan, "--version"], capture_output=True, text=True, timeout=60)
        return out.stdout.strip().split("/")[0][:60] or "ClamAV"
    except (OSError, subprocess.SubprocessError):
        return "ClamAV (not found)"


def clamscan(args, folder, names):
    """(None, None) when ClamAV finds nothing; ("signature", path) when it finds something;
    raises RuntimeError when the scan could not be done."""
    cmd = [args.clamscan, "--database=" + args.clamav_db, "--recursive", "--infected", "--no-summary",
           "--stdout", "--scan-archive=yes", "--max-filesize=1024M", "--max-scansize=4096M",
           "--max-files=100000", "--max-recursion=8", "--alert-encrypted=yes", "--heuristic-alerts=yes",
           "--", str(folder)]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=SCAN_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError("clamscan did not run (%s)" % type(e).__name__) from None
    if out.returncode == 0:
        return None, None
    if out.returncode == 1:
        for line in out.stdout.splitlines():
            if line.endswith(" FOUND") and ": " in line:
                where, sig = line[:-len(" FOUND")].rsplit(": ", 1)
                return sig.strip()[:120], names.get(os.path.basename(where), "?")
        return "unknown", "?"
    raise RuntimeError("clamscan failed (%d): %s" % (out.returncode, (out.stderr or out.stdout).strip()[-300:]))


def process(job, args, scanner):
    """The result of a job (a dict); the clean zip is in place when it says ok. `scanner` is
    scanner_text()."""
    jid, incoming, checked = job["id"], Path(args.incoming), Path(args.checked)
    base = {"version": 1, "id": jid, "scanner": scanner}
    upload = incoming / (jid + ".zip")
    try:
        size = upload.stat().st_size
    except OSError:
        return dict(base, ok=False, error=True, reason="the upload is missing: send it again")
    if size != job["size"] or size > MAX_UPLOAD:
        return dict(base, ok=False, error=False, reason="the upload is not the size it should be")
    if sha256_of(upload) != job["sha256"]:
        return dict(base, ok=False, error=True, reason="the upload changed on the way: send it again")
    work = Path(args.work) / jid
    shutil.rmtree(work, ignore_errors=True)
    (work / "files").mkdir(parents=True)
    try:
        result = hub_check.check(str(upload), job["kind"], str(work / "files"))
        if not result.ok:
            return dict(base, ok=False, error=False, reason=result.reason)
        names = {str(i): rel for i, (rel, _, _) in enumerate(result.files)}
        try:
            sig, where = clamscan(args, work / "files", names)
        except RuntimeError as e:
            log.warning("hub: %s not scanned: %s", jid, e)
            return dict(base, ok=False, error=True, reason="the malware scan could not be done: send it again later")
        if sig:
            log.warning("hub: %s: ClamAV found %s in %s", jid, sig, where)
            return dict(base, ok=False, error=False, infected=sig,
                        reason="the malware scan found %s in %s" % (sig, hub_check._shown(where)))
        folder = hub_check.folder_name(result.manifest.get("name") or job["title"], jid)
        part = checked / (jid + ".zip.part")
        with open(part, "wb") as out:
            hub_check.repack(result, folder, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(part, checked / (jid + ".zip"))
        clean = checked / (jid + ".zip")
        return dict(base, ok=True, sha256=sha256_of(clean), size=clean.stat().st_size, files=len(result.files),
                    unpacked=result.unpacked, textures=result.textures, folder=folder, manifest=result.manifest,
                    names=[rel for rel, _, _ in result.files[:NAMES_LISTED]])
    finally:
        shutil.rmtree(work, ignore_errors=True)


MAX_ATTEMPTS = 2


def attempt(job, args, scanner):
    """process(), never raising, and at most MAX_ATTEMPTS times per job: a job that crashed or
    was killed (out of memory) twice is refused, so one upload can never stop the queue."""
    marker = Path(args.work) / (job["id"] + ".attempts")
    try:
        tries = int(marker.read_text() or "0")
    except (OSError, ValueError):
        tries = 0
    base = {"version": 1, "id": job["id"], "scanner": scanner}
    if tries >= MAX_ATTEMPTS:
        marker.unlink(missing_ok=True)
        log.warning("hub: %s refused after %d attempts that did not finish", job["id"], tries)
        return dict(base, ok=False, error=False, reason="it could not be checked (it stopped the checker)")
    write_atomic(marker, str(tries + 1).encode())
    try:
        return process(job, args, scanner)
    except Exception as e:  # noqa: BLE001: whatever a hostile file does, the queue goes on
        log.warning("hub: %s failed: %s", job["id"], type(e).__name__)
        return dict(base, ok=False, error=False, reason="it could not be read (%s)" % type(e).__name__)
    finally:
        marker.unlink(missing_ok=True)


SIGNATURES = (".cvd", ".cld", ".cud", ".ndb", ".hdb", ".hsb", ".ldb", ".yar", ".yara")
DAILY = ("daily.cvd", "daily.cld")  # as freshclam writes it: the header has its version and date
DAY = 86400
MAX_DAYS_DEFAULT = 3               # FORZA_HUB_SIGNATURES_MAX_DAYS
AHEAD_SLACK = DAY                  # a date further ahead of this clock than this is not believed
LOG_AGAIN = 3600                   # while the uploads wait, the reason is logged again this often


def signatures_ready(folder):
    """Whether the signature folder holds a database (the updater fills it at its first run)."""
    try:
        return any(p.suffix in SIGNATURES and p.stat().st_size > 0 for p in Path(folder).iterdir())
    except OSError:
        return False


def max_age_setting(text):
    """FORZA_HUB_SIGNATURES_MAX_DAYS as seconds: unset or empty is the default, "off" is None (no
    age check). Anything else but a whole number of days from 1 to 365 is a ValueError."""
    text = (text or "").strip()
    if not text:
        return MAX_DAYS_DEFAULT * DAY
    if text.lower() == "off":
        return None
    if not (text.isascii() and text.isdigit()) or not 1 <= int(text) <= 365:
        raise ValueError(text[:20])
    return int(text) * DAY


def database_header(path):
    """(version, built: seconds since 1970, UTC) of a .cvd, .cld or .cud database, from its
    512-byte header, without ClamAV and without the network:
      ClamAV-VDB:<built, "21 Dec 2026 08-12 +0000">:<version>:<signatures>:<level>:<md5>:<dsig>:
      <builder>:<built, in seconds; older databases leave it out>
    padded with spaces. None when the file does not start with one."""
    try:
        with open(path, "rb") as f:
            head = f.read(512)
    except OSError:
        return None
    if len(head) < 512 or not head.startswith(b"ClamAV-VDB:"):
        return None
    try:
        fields = head.decode("ascii").rstrip(" \0").split(":")
    except UnicodeDecodeError:
        return None
    if len(fields) < 3 or not (fields[2].isdigit() and len(fields[2]) <= 10):
        return None
    if len(fields) > 8 and fields[8].isdigit() and len(fields[8]) <= 10:
        built = int(fields[8])
    else:
        try:
            built = int(datetime.strptime(fields[1], "%d %b %Y %H-%M %z").timestamp())
        except ValueError:
            return None
    return (int(fields[2]), built) if 0 < built < 1 << 33 else None


def signature_info(folder):
    """The daily database (daily.cvd or daily.cld; the newer when both are there):
    {"name": "daily", "version", "built"}, or None when neither has a header that can be read.
    The age is daily's alone: main and bytecode change rarely, and a fresh one of them says
    nothing about daily."""
    best = None
    for name in DAILY:
        head = database_header(Path(folder) / name)
        if head and (best is None or (head[1], head[0]) > (best["built"], best["version"])):
            best = {"name": "daily", "version": head[0], "built": head[1]}
    return best


def utc(seconds):
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(seconds))


def signatures(folder, max_age, now=None):
    """(why, info): why the uploads must wait now (None when they may be scanned), and the daily
    database (signature_info). max_age None checks no age."""
    if not signatures_ready(folder):
        return "no ClamAV signatures in %s yet" % folder, None
    info = signature_info(folder)
    if max_age is None:
        return None, info
    if info is None:
        return "no daily ClamAV database (daily.cvd or daily.cld) with a header that can be read in %s" % folder, None
    now = time.time() if now is None else now
    shown = "%s %d of %s" % (info["name"], info["version"], utc(info["built"]))
    if now - info["built"] > max_age:
        return ("the daily ClamAV signatures (%s) are older than %d days: is the updater (hub-signatures) "
                "getting updates?" % (shown, max_age // DAY)), info
    if info["built"] - now > AHEAD_SLACK:
        return "the daily ClamAV signatures (%s) are dated ahead of this clock: is the clock right?" % shown, info
    return None, info


def scanner_text(engine, info):
    """The result's "scanner": the engine and the signatures (at most 80 characters)."""
    if info is None:
        return "%s, no daily database read" % engine[:50]
    return "%s, %s %d of %s" % (engine[:30], info["name"], info["version"], utc(info["built"]))


_waiting = {"why": None, "at": 0.0}


def note_waiting(why):
    """Logs why the uploads wait when the reason changes and once an hour while it lasts, and once
    when they no longer wait (never at every poll)."""
    now = time.monotonic()
    if why is None:
        if _waiting["why"] is not None:
            log.info("hub: the ClamAV signatures are usable again: the uploads are checked")
        _waiting.update(why=None)
        return
    if why != _waiting["why"] or now - _waiting["at"] >= LOG_AGAIN:
        log.warning("hub: the uploads wait: %s", why)
        _waiting.update(why=why, at=now)


def once(args, version):
    """Every job without a result, oldest first. The number done. Nothing is done while the
    signatures are missing, there is no readable daily database, or it is too old (signatures()):
    the jobs wait, and the signatures are looked at again before each job. `version` is the
    engine's."""
    incoming, checked = Path(args.incoming), Path(args.checked)
    max_age = getattr(args, "signatures_max_age", MAX_DAYS_DEFAULT * DAY)
    why, _ = signatures(args.clamav_db, max_age)
    note_waiting(why)
    if why:
        return 0
    jobs = sorted((p for p in incoming.glob("*.json") if ID_RE.fullmatch(p.stem)), key=lambda p: p.stat().st_mtime)
    done = 0
    for path in jobs:
        if _stop[0]:
            break
        if (checked / path.name).exists():
            continue
        job = read_job(path)
        if job is None:
            continue
        why, info = signatures(args.clamav_db, max_age)
        note_waiting(why)
        if why:
            break
        started = time.monotonic()
        result = attempt(job, args, scanner_text(version, info))
        write_atomic(checked / path.name, json.dumps(result, separators=(",", ":")).encode())
        log.info("hub: %s (%s) %s in %.1f s%s", job["id"], job["kind"], "passed" if result["ok"] else "refused",
                 time.monotonic() - started, "" if result["ok"] else ": " + result["reason"])
        done += 1
    return done


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--incoming", default="/incoming")
    ap.add_argument("--checked", default="/checked")
    ap.add_argument("--work", default="/work")
    ap.add_argument("--clamav-db", default="/clamav-db")
    ap.add_argument("--clamscan", default="clamscan")
    ap.add_argument("--once", action="store_true", help="do the jobs waiting now, then stop")
    args = ap.parse_args()
    try:
        args.signatures_max_age = max_age_setting(os.environ.get("FORZA_HUB_SIGNATURES_MAX_DAYS"))
    except ValueError:
        ap.error("FORZA_HUB_SIGNATURES_MAX_DAYS must be a whole number of days from 1 to 365 (or off, for tests)")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    signal.signal(signal.SIGTERM, lambda *a: _stop.__setitem__(0, True))
    version = scanner_version(args.clamscan)
    if args.signatures_max_age is None:
        log.warning("hub: FORZA_HUB_SIGNATURES_MAX_DAYS=off: the signatures' age is not checked (for tests only)")
        log.info("hub: worker started (%s; the signatures' age is not checked)", version)
    else:
        log.info("hub: worker started (%s; daily signatures at most %d days old)", version,
                 args.signatures_max_age // DAY)
    while not _stop[0]:
        try:
            once(args, version)
        except OSError as e:
            log.warning("hub: %s", e)
        if args.once:
            break
        for _ in range(POLL_SECONDS * 10):
            if _stop[0]:
                break
            time.sleep(0.1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
