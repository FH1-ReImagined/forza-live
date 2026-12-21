"""Forza Live: scoreboards (leaderboards), Rivals and their ghosts.

The game submits a score at the end of an event (Scoreboard.SubmitScore / SubmitScoreEx:
the scoreboard id of the event, the time or score, the car, its class and performance
index, assists and tuning) and reads scoreboards for its leaderboard screens and for
Rivals (GetRows, GetRival, GetRivalAndPersonalBest, GetBestScores). The answer to a
submission asks for the ghost (uploadFiles) when the score is the player's new best; the
game then uploads it (UploadFile: the lap's recording, up to 250 KB, checked by ghost.py
and kept without its driver's name) and another player racing that score as a rival
downloads it (DownloadFile, by the row's ghostFileId). docs/title_services.md has the details.

The 1000 Club (Title Update 4) reports each car challenge a player completes
(Challenge.ChallengeCompleted: the car and the challenge's thumbprint); its leaderboard
(GetRows type 5) ranks the players by the challenges (medals) they completed.

Integrity (FH1 #517). The boards (the game's and the public JSON, leaderboards.py) take
results only from players signed in to this server: a call that carries its player's own key
(lsp.caller_trusted). Each new row keeps the server that took it (SERVER_ID) and
the build the game names (X-Forza-Build). A result kept off the boards is "unranked", as osu!
does: kept for review (STORE.unranked, the player's best one per board) but never shown. That
is a result from an unverified caller, one whose ghost fails the checks (ghost.py; the
player's previous row stays), one faster than the time since its event started (score_token:
GetBestScores as a race loads, a speed zone's GetRows as the car enters it; with --score-tokens
enforce, only logged with log, the default), one from a call that names a mod of
UNRANKED_MODS (X-Forza-Mods, signed V2: auth.py), and rows an operator unranks. An unverified
caller is still told its own unranked best (own_best), to itself alone, so the game does not
send its slower times again, and races it in Rivals when nobody else is on the board; a
signed-in caller is told its ranked best only. /admin/scores
(admin()) lists, unranks, ranks again or deletes rows by server, build or player. Rows from
before the tags stay as they are.

Everything is kept in DATA_DIR/scoreboards.json (the best score of each player on each
scoreboard, the unranked ones, the 1000 Club medals), DATA_DIR/ghosts/<id>.bin and
DATA_DIR/ghosts/review/<scoreId>.bin (refused ghosts, kept with their unranked rows).

scoreboards.json is megabytes (26 MB on the public server), so it is not written at every
change (#67): a change is a line in DATA_DIR/scoreboards.journal, flushed to disk before the
game is answered (Store.save), and the file is written whole by a thread every FULL_EVERY
seconds while the journal has changes it lacks (keep_written), and once more as the server
stops (Store.stop). A start reads the file and then the journal (core/journal.py). The file is
the JSON it always was, so a previous version of the server reads it; it knows nothing of the
journal, and after a stop that was not clean it lacks what only the journal held: at most the
changes of the last FULL_EVERY seconds and of the write under way (docs/operating.md, "Scores
on disk", has what that costs and the command that folds the journal into the file first).
"""

import asyncio
import contextvars
import json
import logging
import os
import re
import secrets
import time
import urllib.parse
import uuid

from forza_live.competition import ghost as ghostfile
from forza_live.competition import score_token
from forza_live.core import auth
from forza_live.core import bans
from forza_live.core import journal
from forza_live.core import limits
from forza_live.core import rooms
from forza_live.network import xtsw as x
from forza_live.network import xtsw_all as A
from forza_live.core import durable

log = logging.getLogger("forza-live")

DATA_DIR = "forza_live_data"
GHOST_MAX = ghostfile.GHOST_MAX  # the game's download buffer (DownloadFile maxSize)
RIVAL_BOUNTY = 1000          # credits for beating a rival, shown as BOUNTY BONUS
FLT_MAX = 3.4028234663852886e38  # the game's "no time yet" (no_best)

# Score types: SubmitScore's `type`, GetRows' `type`, GetBestScores' scoreType, NotifyRival's
# `type`. A board is a (type, gameScoreboardId, isServerTimeTrial): the ids overlap, e.g. the
# I-70 speed trap is board 230 and so is the event with Id 230 (docs/title_services.md,
# "Every leaderboard").
SPEED_TRAP = 1      # speed cameras (Colorado/speed_camera.xml, boards 201-230): the speed, m/s
SPEED_ZONE = 2      # average speed zones (Colorado/average_speed.xml, boards 101-112): m/s
EVENT_TIME = 3      # events and Rivals (SubmitScoreEx): the best lap or race time, s
ONLINE_XP_TYPE = 4  # Race Central's ONLINE XP: GetRows(type 4, board 1); SubmitScore type 4
CLUB_TYPE = 5       # the 1000 Club's leaderboard: GetRows(type 5, board 1)
# Types whose scores are better when bigger (speeds, XP); times are better when smaller.
BIGGER_IS_BETTER = {SPEED_TRAP, SPEED_ZONE, ONLINE_XP_TYPE}
KEPT_TYPES = {SPEED_TRAP, SPEED_ZONE, EVENT_TIME}  # submissions kept on a board
GHOST_TYPES = {EVENT_TIME}  # a new best asks for its ghost (laps; a speed trap has none)
# GetRows view 5 ("Friends & Club"): what the speed traps and zones read at the trap.
FRIENDS_AND_CLUB = 5
# Speed trap limits (#349), km/h. A fast travel onto a trap recorded the speed the car had
# before the fast travel (fixed in the game by src/hooks/teleport_velocity.cpp). The public
# server sets no limit: players drive modified and modded cars. With --trap-limits a speed
# trap score above its trap's SPEED_TRAP_LIMIT_KMH (the best known Xbox 360 result on that
# trap: Cyberscore's Forza Horizon speed trap charts, cyberscore.me.uk charts 230405-230426)
# or any trap/zone speed above SPEED_CEILING_KMH is not kept, and such kept speeds are
# removed at load. Without it they are only logged.
SPEED_CEILING_KMH = 470.0   # fastest stock results on long straights: about 435-442 km/h
ENFORCE_TRAP_LIMITS = False  # --trap-limits turns it on
SPEED_TRAP_LIMIT_KMH = {
    201: 423.1,   # Gladstone
    202: 350.8,   # C-987
    203: 412.6,   # East Rt. 20
    205: 390.3,   # Carson
    206: 233.0,   # Red Rock
    209: 229.1,   # C-203
    210: 267.7,   # Sth Rt. 38
    211: 362.3,   # East Rt. 27
    212: 354.5,   # Rt. 38
    213: 411.2,   # Finley Dam
    214: 340.3,   # Rt. 25
    215: 371.5,   # Beaumont
    216: 275.3,   # West Rt. 27
    218: 436.8,   # I-70
    220: 298.8,   # C-642
    224: 436.9,   # I-76
    225: 439.6,   # Rt. 20
    226: 241.3,   # C-201
    227: 372.9,   # Rt. 27
    228: 348.9,   # Rt. 6
    229: 260.4,   # Rt. 33
    230: 348.3,   # Rt. 29
}
MAX_BOARDS = 4096   # boards on the server (the game has about 160)
FULL_EVERY = 60.0   # seconds between two writes of the whole of scoreboards.json (keep_written)
MAX_PENDING_GHOSTS = 4096  # new bests waiting for their ghost (UploadFile follows at once)

# The server that takes a row (--server-id; without it an id made at the first start and kept
# in DATA_DIR/server_id.txt) and who the call is from (lsp.service_call sets it for
# each call: whether it carries its player's own key, and the build the game names). Outside a
# call (tests, tools) a submission is the server's own: trusted, no build.
SERVER_ID = ""
_server_id = None
_source = contextvars.ContextVar("score_source", default=None)
_mods = contextvars.ContextVar("score_mods", default=())
# Gameplay mods whose results stay off the ranked boards (kept unranked, the reason "mod: <name>"):
# a call signed V2 names the mods that are on (auth.py). drag-tires: the launcher's drag tire for
# every car (ForzaHorizon1-ReImagined #924), more grip off the line and a lower PI, which a row
# (car, class, PI, assists) does not show. auth.UNREADABLE_MODS: a signed value too long to read,
# which may name one of them.
UNRANKED_MODS = frozenset({"drag-tires", auth.UNREADABLE_MODS})
ID_CHARS = re.compile(r"[^A-Za-z0-9._+/-]")


def clean_id(text, limit=64):
    """A server id or build as kept: printable ASCII from a short set, at most `limit` chars."""
    return ID_CHARS.sub("_", text.strip())[:limit] if isinstance(text, str) else ""


def server_id():
    global _server_id
    if _server_id is None:
        _server_id = clean_id(SERVER_ID)
        path = os.path.join(DATA_DIR, "server_id.txt")
        if not _server_id:
            try:
                with open(path) as f:
                    _server_id = clean_id(f.read())
            except OSError:
                pass
        if not _server_id:
            _server_id = "server-" + secrets.token_hex(4)
            try:
                os.makedirs(DATA_DIR, exist_ok=True)
                with open(path, "w") as f:
                    f.write(_server_id + "\n")
            except OSError as e:
                log.warning("scoreboards: cannot keep the server id in %s: %s", path, e)
    return _server_id


def set_source(trusted, build, mods=()):
    """Who the title service call being handled is from, and the mods its signature names;
    returns the token for reset_source."""
    return _source.set((bool(trusted), clean_id(build or ""))), _mods.set(tuple(mods))


def reset_source(token):
    _source.reset(token[0])
    _mods.reset(token[1])


def unranked_mod():
    """The first mod of UNRANKED_MODS the call being handled names, or None."""
    return next((m for m in _mods.get() if m in UNRANKED_MODS), None)


def source():
    """(trusted, build) of the call being handled."""
    return _source.get() or (True, "")


def board_key(kind, sbid, stt):
    return "%d:%d:%d" % (kind, sbid, 1 if stt else 0)


class Store:
    """Best score per player per scoreboard, and the ghosts.

    boards, unranked and club change through put(), drop() and put_club() only, and a row (or a
    club entry) is never changed once it is there: a change puts a new one. That is what lets a
    change be one line of the journal (save), and what lets a thread write the whole file while
    the event loop goes on (snapshot)."""

    def __init__(self):
        if getattr(self, "journal", None) is not None:
            self.journal.close()  # configured again: the journal of the folder before
        self.boards = {}       # "type:sbid:stt" -> {xuid hex: entry}
        self.unranked = {}     # the same, of the results kept off the boards (for review)
        # scoreId hex -> (board key, xuid hex, the row it replaced or None): waiting for UploadFile
        self.ghosts = {}
        self.club = {}         # 1000 Club: xuid hex -> {gamertag, cars: {carId: [thumbprints]}}
        self.next_file = 1
        self.loaded = False
        self.journal = None    # scoreboards.journal (load)
        self.changes = {}      # since the last save(), as the journal's line will have them

    def path(self):
        return os.path.join(DATA_DIR, "scoreboards.json")

    def load(self):
        """The boards from scoreboards.json and its journal, once. journal.Unreadable when the
        file is there but cannot be read, nor its .bak, or is damaged and its .bak is there but
        cannot be read: the server does not start on empty boards. The store is loaded only once this succeeded: a load that raised is made again
        at the next call, never taken for boards with nothing on them (#70)."""
        if self.loaded:
            return
        self.boards, self.unranked, self.club, self.next_file = {}, {}, {}, 1
        self.journal = journal.Journal(self.path())
        data, changes = self.journal.load()
        if data is not None:
            self.boards = migrate(data.get("boards", {}))
            self.unranked = data.get("unranked", {})
            self.club = data.get("club1000", {})
            self.next_file = data.get("nextFileId", 1)
        skipped = 0
        for change in changes:
            try:
                self.apply(change)
            except (AttributeError, KeyError, TypeError, ValueError):
                skipped += 1
        if changes:
            log.log(logging.WARNING if skipped else logging.INFO,
                    "scoreboards: %d changes from %s on top of %s%s", len(changes) - skipped,
                    os.path.basename(self.journal.name), os.path.basename(self.path()),
                    ", %d that cannot be read skipped" % skipped if skipped else "")
        # Entries put back by hand after the 2026-10-27 outage had no "xuid".
        for key, entry in self.club.items():
            entry.setdefault("xuid", key)
        # Speeds kept before the limits (or by --no-trap-limits) would otherwise stay the
        # players' bests and block their real ones (#349).
        for key, xuid in drop_impossible_speeds(self.boards):
            self.changes.setdefault("boards", {}).setdefault(key, {})[xuid] = None
        self.loaded = True
        self.save()

    def apply(self, change):
        """A line of the journal on the tables. It has the file's own names, with only what
        changed: {"boards" or "unranked": {board: {xuid: row, or null for a row that went}},
        "club1000": {xuid: entry or null}, "nextFileId": n}. Applied twice, or on a file that
        already has it, it changes nothing."""
        for table in ("boards", "unranked"):
            for key, rows in change.get(table, {}).items():
                for xuid, row in rows.items():
                    self._set(table, key, xuid, row)
        for xuid, entry in change.get("club1000", {}).items():
            if entry is None:
                self.club.pop(xuid, None)
            else:
                self.club[xuid] = entry
        self.next_file = int(change.get("nextFileId", self.next_file))

    def _set(self, table, key, xuid, row):
        boards = getattr(self, table)
        if row is not None:
            boards.setdefault(key, {})[xuid] = row
        elif key in boards:
            boards[key].pop(xuid, None)
            if not boards[key]:
                del boards[key]

    def put(self, table, key, xuid, row):
        """The player's row on a board (table "boards") or kept off it ("unranked"): in memory
        now, on disk at the next save(). The row is not to be changed afterwards."""
        self.load()
        self._set(table, key, xuid, row)
        self.changes.setdefault(table, {}).setdefault(key, {})[xuid] = row

    def drop(self, table, key, xuid):
        """The player's row goes, and the board with its last row."""
        self.put(table, key, xuid, None)

    def put_club(self, xuid, entry):
        """The player's 1000 Club entry: as put()."""
        self.load()
        self.club[xuid] = entry
        self.changes.setdefault("club1000", {})[xuid] = entry

    def new_file(self):
        """The id of the next ghost file."""
        self.load()
        file_id = self.next_file
        self.next_file += 1
        self.changes["nextFileId"] = self.next_file
        return file_id

    def save(self):
        """The changes since the last save, on disk when this returns: one line appended to the
        journal and flushed, milliseconds whatever the boards' size. OSError when they could
        not be written: they stay in memory and go with the next save."""
        if not self.changes:
            return
        os.makedirs(DATA_DIR, exist_ok=True)
        self.journal.append(self.changes)
        self.changes = {}

    def snapshot(self):
        """What a write of the whole file needs, taken on the event loop in a millisecond or two
        for 50,000 rows: the journal, the place in it, and a copy of the tables down to the
        rows. The rows are not copied: they never change (put), so the thread that writes them
        reads nothing the loop is changing."""
        self.load()
        return self.journal, self.journal.mark(), {
            "boards": {key: dict(board) for key, board in self.boards.items()},
            "unranked": {key: dict(board) for key, board in self.unranked.items()},
            "club1000": dict(self.club), "nextFileId": self.next_file}

    def write(self, snapshot=None, stopping=False):
        """scoreboards.json written whole and flushed, its journal cut back to what the file
        before it lacked (journal.checkpoint). The slow one, a thread's work (keep_written): on
        an event loop it runs only as the server stops. Without a snapshot it takes one, which
        is right only where nothing changes the boards meanwhile (the stop, a tool, a test)."""
        if not stopping:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                raise RuntimeError("Store.write() writes the whole of scoreboards.json: run it "
                                   "in a thread (asyncio.to_thread), never on the event loop")
        beside, mark, tables = snapshot or self.snapshot()
        os.makedirs(os.path.dirname(beside.path) or ".", exist_ok=True)
        return beside.checkpoint(mark, lambda f: dump(f, tables))

    def stop(self):
        """The server is stopping: scoreboards.json gets what only its journal had, so the file
        alone is complete (all a previous version of the server reads). The log says which it
        was, in one line that ends with what the boards hold (what was read, for the command
        that folds the journal into the file): written, nothing to write, or not written (the
        journal then has what it lacks, unless it could not take the last changes either)."""
        if not self.loaded:
            return
        name = os.path.basename(self.path())
        try:
            self.save()
            unsaved = None
        except OSError as e:
            unsaved = e  # still in memory: the whole file takes them, if it can be written
        if unsaved is None and not self.journal.behind():
            if self.journal.base not in (journal.NO_FILE, journal.UNREADABLE):
                log.info("scoreboards: nothing to write at the stop: %s has every change: %s",
                         name, self.held())
            else:  # a wrong folder for the command of docs/operating.md looks like this
                log.info("scoreboards: %s, and no journal to apply: nothing was read, nothing to "
                         "write at the stop", ("no %s in %s" if self.journal.base == journal.NO_FILE
                                               else "%s in %s could not be read")
                         % (name, os.path.abspath(DATA_DIR)))
            return
        began = time.monotonic()
        try:
            written = self.write(stopping=True)
        except OSError as e:
            if unsaved is None:
                log.warning("scoreboards: %s not written at the stop (%s); its journal has every "
                            "change", self.path(), e)
            else:
                log.warning("scoreboards: %s not written at the stop (%s), and the last changes "
                            "could not be added to its journal either (%s): those are lost, the "
                            "journal keeps the changes before them", self.path(), e, unsaved)
            return
        if written:
            log.info("scoreboards: %s written whole at the stop in %.2f s: it has every change: "
                     "%s", name, time.monotonic() - began, self.held())

    def held(self):
        """What the boards hold, for the log: "2 boards, 40 rows, 1 unranked row, 3 players in
        the 1000 Club"."""
        def count(n, one, many):
            return "%d %s" % (n, one if n == 1 else many)
        return ", ".join((
            count(len(self.boards), "board", "boards"),
            count(sum(len(b) for b in self.boards.values()), "row", "rows"),
            count(sum(len(b) for b in self.unranked.values()), "unranked row", "unranked rows"),
            count(len(self.club), "player", "players") + " in the 1000 Club"))

    def board(self, kind, sbid, stt, create=False):
        """A board's entries by player: {} for a board nobody is on, or with create the
        stored board (made when missing; None when the server has MAX_BOARDS)."""
        self.load()
        key = board_key(kind, sbid, stt)
        if create and key not in self.boards:
            if len(self.boards) >= MAX_BOARDS:
                return None
            self.boards[key] = {}
        return self.boards[key] if create else self.boards.get(key, {})

    def ranked(self, kind, sbid, stt):
        """The board's entries, best first, without banned players' rows (core/bans.py: kept,
        shown again when the ban is lifted)."""
        entries = bans.visible(self.board(kind, sbid, stt).values())
        bigger = kind in BIGGER_IS_BETTER
        entries.sort(key=lambda e: (-e["score"] if bigger else e["score"], e["submitted"]))
        return entries, bigger


# scoreboards.json: its tables, and how deep their rows are.
LAYOUT = (("boards", 2), ("unranked", 2), ("club1000", 1), ("nextFileId", 0))


def dump(f, tables):
    """The tables as scoreboards.json, to the text file f: plain JSON, as json.dump gave with
    an indent down to the rows, and a row to a line. Each row is one call of the C encoder: the
    whole file in one call would hold the interpreter that long (and the event loop with it,
    thread or not), and json.dump with an indent is two and a half times the work."""
    def rows(table, pad):
        return ",\n".join("%s%s: %s" % (pad, json.dumps(str(key)), json.dumps(row))
                          for key, row in table.items())

    def block(table, pad, inside):
        return "{\n%s\n%s}" % (inside(table, pad + " "), pad) if table else "{}"

    f.write("{")
    for n, (name, depth) in enumerate(LAYOUT):
        f.write("%s\n %s: " % ("," if n else "", json.dumps(name)))
        if depth == 0:
            f.write(json.dumps(tables[name]))
        elif depth == 1:
            f.write(block(tables[name], " ", rows))
        else:
            f.write("{")
            for m, (key, board) in enumerate(tables[name].items()):
                f.write("%s\n  %s: %s" % ("," if m else "", json.dumps(str(key)),
                                         block(board, "  ", rows)))
            f.write("\n }" if tables[name] else "}")
    f.write("\n}\n")


async def keep_written(every=None):
    """The server's task: every FULL_EVERY seconds, when the journal has changes that
    scoreboards.json lacks, the file is written whole by a thread from a snapshot taken here.
    A write that fails is logged and made again at the next round; nothing is lost meanwhile,
    the journal has every change."""
    while True:
        await asyncio.sleep(FULL_EVERY if every is None else every)
        store = STORE
        if not store.loaded or not store.journal.behind():
            continue
        began = time.monotonic()
        try:
            snapshot = store.snapshot()
            written = await asyncio.to_thread(store.write, snapshot)
        except Exception:
            log.exception("scoreboards: writing %s failed; the journal keeps every change",
                          store.path())
            continue
        if written:
            log.info("scoreboards: %s written whole in %.2f s, off the event loop",
                     os.path.basename(store.path()), time.monotonic() - began)


def migrate(boards):
    """Boards kept before the type was part of the key ("sbid:stt", 2026-10): each entry
    goes to the board of its type. Where one player had a speed and a time on the same id,
    only the later submission was kept; it stays."""
    out = {}
    for key, board in boards.items():
        parts = key.split(":")
        if len(parts) == 3:
            out.setdefault(key, {}).update(board)
            continue
        sbid, stt = int(parts[0]), int(parts[1])
        for xuid, e in board.items():
            out.setdefault(board_key(e.get("type", EVENT_TIME), sbid, stt), {})[xuid] = e
    return out


STORE = Store()
# Called with the XUID of each result a signed-in player's call gets on the boards (a speed trap,
# speed zone, event time or 1000 Club medal, a best or not): lsp.first_score keeps firstScore in
# the player's record, which the website's accounts service reads.
SCORED = None


def configure(data_dir, server=None, scored=None):
    global DATA_DIR, SERVER_ID, SCORED, _server_id
    DATA_DIR = data_dir
    if server is not None:
        SERVER_ID = server
    SCORED = scored
    _server_id = None
    STORE.__init__()
    score_token.configure()


def scored(xuid):
    """The SCORED hook: a failure there (a full disk, the players folder) is logged and never
    fails the result itself."""
    if SCORED is not None and not rooms.call_world():  # a converted world's: not Colorado's
        try:
            SCORED(xuid)
        except Exception as e:  # noqa: BLE001 - the score counts whatever the hook does
            log.warning("title: firstScore of %016X not kept: %s", xuid, e)


def first_results():
    """{XUID hex: the time of its earliest kept result} for every player with a row on a board or
    a 1000 Club medal: what a player had before the server kept firstScore (lsp.backfill_first_scores).
    Also the unranked rows of unverified callers (reason "unverified": a game from before signed
    requests): the link itself is signed by the XUID's bound key, so a row is no proof of who drove
    it either way. And the rows kept for a mod ("mod: ..."): a signed call's results (submit
    calls scored for them). Not the rows kept off for a too-fast time ("start: ...") or a refused
    ghost ("ghost: ..."), and implausible speeds are never kept."""
    STORE.load()
    out = {}

    def add(key, at):
        at = at if isinstance(at, (int, float)) and not isinstance(at, bool) and at > 0 else 0
        if key not in out or (at and (not out[key] or at < out[key])):
            out[key] = int(at)

    for board in STORE.boards.values():
        for key, e in board.items():
            if isinstance(e, dict):
                add(key, e.get("submitted"))
    for board in STORE.unranked.values():
        for key, e in board.items():
            if isinstance(e, dict) and (e.get("unranked") == "unverified" or is_mod_row(e)):
                add(key, e.get("submitted"))
    for key, e in STORE.club.items():
        if isinstance(e, dict) and isinstance(e.get("cars"), dict) and club_medals(e):
            add(e.get("xuid", key), e.get("submitted"))
    return out


def better(new, old, bigger):
    return new > old if bigger else new < old


def speed_over_limit(kind, sbid, score):
    """(limit in km/h, enforced) when a speed on a trap or zone board is above a limit: the
    trap's record or SPEED_CEILING_KMH, enforced with ENFORCE_TRAP_LIMITS; else None."""
    if kind not in (SPEED_TRAP, SPEED_ZONE):
        return None
    kmh = score * 3.6
    if kmh > SPEED_CEILING_KMH:
        return SPEED_CEILING_KMH, ENFORCE_TRAP_LIMITS
    limit = SPEED_TRAP_LIMIT_KMH.get(sbid) if kind == SPEED_TRAP else None
    if limit is not None and round(kmh, 1) > limit:   # at the records' precision, 0.1 km/h
        return limit, ENFORCE_TRAP_LIMITS
    return None


def implausible_speed(xuid, kind, sbid, score):
    """True when a speed on a trap or zone board is not to be kept (logged either way)."""
    over = speed_over_limit(kind, sbid, score)
    if over is None:
        return False
    limit, enforced = over
    if limit == SPEED_CEILING_KMH:
        log.warning("title: score %s: board %d type %d: %.1f km/h is more than any stock car "
                    "reaches (%.0f km/h)%s", public_id(xuid), sbid, kind, score * 3.6,
                    limit, "; not kept" if enforced else "")
    else:
        log.warning("title: score %s: speed trap %d: %.1f km/h is above the trap's record "
                    "(%.1f km/h)%s", public_id(xuid), sbid, score * 3.6, limit,
                    "; not kept" if enforced else "")
    return enforced


def drop_impossible_speeds(boards):
    """Removes the kept speeds a submission would not be kept with now (speed_over_limit,
    enforced): the store's scores from before the limits, or kept with --no-trap-limits.
    Logs each one; returns those that went, as (board key, xuid hex)."""
    removed = []
    for key in list(boards):
        try:
            kind, sbid = (int(p) for p in key.split(":")[:2])
        except ValueError:
            continue
        board = boards[key]
        for xuid_hex, e in list(board.items()):
            score = e.get("score", 0) if isinstance(e, dict) else 0
            over = speed_over_limit(kind, sbid, score)
            if over is None or not over[1]:
                continue
            del board[xuid_hex]
            removed.append((key, xuid_hex))
            log.warning("title: scoreboards: removed %s's %.1f km/h from board %d type %d, above "
                        "%.1f km/h", public_id(xuid_hex), score * 3.6, sbid, kind,
                        over[0])
        if not board:
            del boards[key]
    return removed


def public_id(xuid):
    """The player (an XUID, or a board's key for one) as the public leaderboards name them
    (leaderboards.player_id)."""
    from forza_live.competition import leaderboards  # it imports this module
    return leaderboards.player_id(xuid if isinstance(xuid, str) else "%016X" % xuid)


def tag(entry, trusted, build):
    """The row's source: this server, the build the game named, whether the call was its own."""
    entry.update(server=server_id(), build=build, verified=trusted)
    return entry


def is_mod_row(entry):
    """An unranked row kept because the player's game named a mod of UNRANKED_MODS."""
    return bool(entry) and entry.get("unranked", "").startswith("mod: ")


def driven_with_mod(entry):
    """A result driven with a mod of UNRANKED_MODS, whatever it was kept off the boards for: a
    row kept for the mod, or one kept for review (the start check) whose mods name one. It is
    never ranked (admin_change)."""
    return is_mod_row(entry) or \
        any(m in UNRANKED_MODS for m in (entry.get("mods") or "").split(","))


def for_review(reason):
    """A reason that puts a result up for review: a refused ghost, the start check, an operator.
    Not a mod (the player's own choice) nor an unverified caller (anyone can send one)."""
    return not reason.startswith("mod: ") and reason != "unverified"


def unrank(key, entry, reason, ghost=None):
    """Keeps a result off the boards, for review: the player's best unranked one on the board
    (a better one replaces it), with its refused ghost (DATA_DIR/ghosts/review). A result put up
    for review (for_review) replaces a row kept for a mod, better or not: that row only says the
    player drove with a mod, and the review row must not be lost to it. False when it is not kept
    (not better, or the server has too many)."""
    STORE.load()
    review = STORE.unranked.get(key)
    if review is None:
        if len(STORE.unranked) >= MAX_BOARDS:
            return False
        review = {}
    old = review.get(entry["xuid"])
    if old and not (is_mod_row(old) and for_review(reason)) and \
            not better(entry["score"], old["score"], int(key.split(":")[0]) in BIGGER_IS_BETTER):
        return False
    if not old and len(review) >= limits.MAX_PLAYERS:
        return False
    if old:
        remove_review_ghost(old)
    entry = dict(entry, unranked=reason, unrankedAt=int(time.time()), ghostFileId=-1)
    entry.pop("reviewGhost", None)
    if ghost and len(ghost) <= GHOST_MAX:
        try:
            limits.accept(len(ghost))
            try:
                os.makedirs(os.path.dirname(review_ghost_path(entry["scoreId"])), exist_ok=True)
                limits.replacing(review_ghost_path(entry["scoreId"]))
                with open(review_ghost_path(entry["scoreId"]), "wb") as f:
                    f.write(ghost)
            except OSError:
                limits.release(len(ghost))  # not written: not counted
                raise
            entry["reviewGhost"] = True
        except (OSError, ValueError) as e:
            log.info("title: refused ghost of score %s not kept: %s", entry["scoreId"], e)
    STORE.put("unranked", key, entry["xuid"], entry)
    return True


def own_entry(xuid, kind, sbid, stt, trusted=None):
    """The caller's own best row on a board (None when it has none), as the server will treat
    its next submission:
      - a signed-in caller's results go on the board, so its ranked row is its best. A result of
        its own kept unranked (from before it signed in here, or a refused ghost) is not: it
        would keep the game from submitting a time that ranks;
      - an unverified caller's results are kept unranked (submit), and so are those of a call
        that names a mod of UNRANKED_MODS, so its best is the better of
        its ranked row (from before the tags, or from when it was signed in) and its unranked
        one: a slower time is not submitted again. Its unranked best is shown to it alone (its
        best, its own Rivals target), never in a board, another player's rival, a rollup or the
        public JSON. A signed-in caller with a mod on takes only an unranked row kept for a mod:
        one kept for an unverified caller (from before it signed in here) is its own too. One kept
        for review (a refused ghost, an operator, the start check) is not its modded best."""
    if trusted is None:
        trusted = source()[0]
    key = "%016X" % xuid
    bigger = kind in BIGGER_IS_BETTER
    rows = [STORE.board(kind, sbid, stt).get(key)]
    if not trusted or unranked_mod():
        row = STORE.unranked.get(board_key(kind, sbid, stt), {}).get(key)
        if row and (not trusted or not for_review(row.get("unranked", ""))):
            rows.append(row)
    best = None
    for e in rows:
        if e and (best is None or better(e["score"], best["score"], bigger)):
            best = e
    return best


def no_best(kind):
    """What the game takes as "no best yet" on a board: 0 for a speed, FLT_MAX for a time. The
    game keeps FLT_MAX as a time's best until GetBestScores answers, keeps the smaller of the
    two, and submits a lap only when it is below that (base 0x828967AC, 0x82897A70):
    answering 0 for a player without a time kept every lap of theirs, and every first time on
    a board, from being submitted (FH1 #591)."""
    return 0.0 if kind in BIGGER_IS_BETTER else FLT_MAX


def own_best(xuid, kind, sbid, stt, trusted=None):
    """The caller's own best score on a board (own_entry), or no_best(kind) when it has none:
    what GetBestScores and the personal best of GetRivalAndPersonalBest answer, and what the
    game compares a new time with before it submits one (FH1 #569)."""
    e = own_entry(xuid, kind, sbid, stt, trusted)
    return e["score"] if e else no_best(kind)


def submit(xuid, gamertag, kind, data, extra=None):
    """Keeps a submission if it is the player's best; returns the reply (scoreId, and
    uploadFiles when we want its ghost). A submission from an unverified caller is kept
    unranked."""
    sbid, stt, score = data["gameScoreboardId"], data["isServerTimeTrial"], data["score"]
    score_id = uuid.uuid4().bytes
    trusted, build = source()
    log.info("title: score %016X '%s': board %d%s type %d score %.3f car %d class %d PI %.3f%s%s",
             xuid, gamertag, sbid, " (time trial)" if stt else "", kind, score, data["carId"],
             data["carClassId"], data["carPerformanceIndex"],
             " passed %d" % extra if extra is not None else "",
             (" build %s" % build if build else "") + ("" if trusted else " (unverified)"))
    nothing = x.reply(x.ScoreboardSubmitScore_Results, {"scoreId": score_id, "uploadFiles": False})
    if bans.refused(xuid, "score"):  # core/bans.py (lsp.service_call refuses the call first)
        return nothing
    if implausible_speed(xuid, kind, sbid, score):
        return nothing
    # Online races submit board -1 (type 4, the XP of the game): not kept.
    if kind not in KEPT_TYPES or sbid < 0 or not 0 < score < 1e9:
        return nothing
    key = "%016X" % xuid
    entry = {"xuid": key, "gamertag": limits.clean_gamertag(gamertag, xuid), "type": kind, "score": score,
             "submitted": int(time.time()), "scoreId": score_id.hex(),
             "carId": data["carId"], "carClassId": data["carClassId"],
             "carPerformanceIndex": data["carPerformanceIndex"], "ghostFileId": -1}
    for k in ("usedSTM", "usedTCS", "usedABS", "usedAutoBrake", "usedAutoShifting", "usedClutch"):
        entry[k] = data[k]
    tag(entry, trusted, build)
    mod = unranked_mod()
    if _mods.get():
        entry["mods"] = ",".join(_mods.get())
    if trusted and not mod and kind in (SPEED_TRAP, SPEED_ZONE):
        # Daily and weekly challenges: every pass counts there, a best or not (objectives.py)
        from forza_live.competition import objectives  # it imports this module
        objectives.speed(xuid, kind, sbid, score, data["carClassId"])
    if not trusted:
        # Not this server's player (an older game, or someone else): the boards are for players
        # signed in here.
        if unrank(board_key(kind, sbid, stt), entry, "unverified"):
            STORE.save()
            log.info("title: score %016X: unverified caller, kept unranked", xuid)
        return nothing
    if mod:
        # The player's game says a gameplay mod is on (signed V2): the boards are for the game
        # as it is. The call is signed by the player's own key, so it is a result of theirs
        # (firstScore). The start check runs as for any lap: under --score-tokens enforce a
        # result faster than its start is kept for review ("start: "), not for the mod, and is
        # not the player's (no firstScore). A row kept for review (a refused ghost, an operator,
        # the start check) stays: a modded result does not replace it. A better modded result
        # replaces an unverified one (own_entry counts that row while the mod is on, so the game
        # does not send every faster lap again).
        problem = score_token.check(xuid, kind, sbid, stt, score)
        if problem:
            score_token.count(kind, sbid, stt, problem)
            if score_token.MODE == "enforce":
                if unrank(board_key(kind, sbid, stt), entry, "start: " + problem):
                    STORE.save()
                log.warning("title: score %016X on board %d type %d: %.3f %s (mod %s on); kept "
                            "unranked", xuid, sbid, kind, score, problem, mod)
                return nothing
            log.warning("title: score token: board %s, player %s, score %.3f: %s; kept for the "
                        "mod %s (--score-tokens log)", board_key(kind, sbid, stt), public_id(xuid),
                        score, problem if problem == "no start" else "too fast, " + problem, mod)
        scored(xuid)
        STORE.load()
        review = STORE.unranked.get(board_key(kind, sbid, stt), {}).get(key)
        if review and for_review(review.get("unranked", "")):
            log.info("title: score %016X: mod %s on, not kept (a row of its own is kept for "
                     "review: %s)", xuid, mod, review.get("unranked"))
            return nothing
        if unrank(board_key(kind, sbid, stt), entry, "mod: " + mod):
            STORE.save()
            log.info("title: score %016X: mod %s on, kept unranked", xuid, mod)
        return nothing
    # The time since the event's start (score_token): a result faster than that is not real.
    problem = score_token.check(xuid, kind, sbid, stt, score)
    if problem:
        score_token.count(kind, sbid, stt, problem)
        if score_token.MODE == "enforce":
            if unrank(board_key(kind, sbid, stt), entry, "start: " + problem):
                STORE.save()
            log.warning("title: score %016X on board %d type %d: %.3f %s; kept unranked", xuid,
                        sbid, kind, score, problem)
            return nothing
        # --score-tokens log: no gamertag or XUID, the public leaderboard id tells players apart
        log.warning("title: score token: board %s, player %s, score %.3f: %s; ranked "
                    "(--score-tokens log)", board_key(kind, sbid, stt), public_id(xuid), score,
                    problem if problem == "no start" else "too fast, " + problem)
    scored(xuid)
    board = STORE.board(kind, sbid, stt, create=True)
    if board is None:
        return nothing
    old = board.get(key)
    bigger = kind in BIGGER_IS_BETTER
    if old and not better(score, old["score"], bigger):
        return nothing
    if not old and len(board) >= limits.MAX_PLAYERS:
        return nothing
    STORE.put("boards", board_key(kind, sbid, stt), key, entry)
    ghost = kind in GHOST_TYPES
    if ghost:
        # The row it replaces stays (with its ghost) until the new one's ghost passes: a refused
        # ghost puts it back. A row still waiting for its own ghost passes on the one before it.
        pending = STORE.ghosts.pop(old["scoreId"], None) if old else None
        previous = pending[2] if pending else old
        if len(STORE.ghosts) >= MAX_PENDING_GHOSTS:  # uploads that never came
            dropped = STORE.ghosts.pop(next(iter(STORE.ghosts)))[2]
            if dropped and dropped.get("ghostFileId", -1) >= 0:
                remove_ghost(dropped["ghostFileId"])
        STORE.ghosts[score_id.hex()] = (board_key(kind, sbid, stt), key, previous)
    elif old and old.get("ghostFileId", -1) >= 0:
        remove_ghost(old["ghostFileId"])
    STORE.save()
    log.info("title: score %016X: new best on board %d type %d%s", xuid, sbid, kind,
             ", asking for the ghost" if ghost else "")
    return x.reply(x.ScoreboardSubmitScore_Results, {"scoreId": score_id, "uploadFiles": ghost})


def ghost_path(file_id):
    return os.path.join(DATA_DIR, "ghosts", "%d.bin" % file_id)


def review_ghost_path(score_id):
    return os.path.join(DATA_DIR, "ghosts", "review", "%s.bin" % score_id)


def remove_ghost(file_id):
    try:
        limits.remove(ghost_path(file_id))  # the disk quota gets its bytes back
    except OSError:
        pass


def remove_review_ghost(entry):
    if entry.get("reviewGhost") and re.fullmatch(r"[0-9a-f]{32}", entry.get("scoreId", "")):
        try:
            limits.remove(review_ghost_path(entry["scoreId"]))
        except OSError:
            pass


def write_ghost(file_id, kept, accepted):
    """A checked ghost's file. accepted: the bytes limits.accept counted for it (the upload,
    which is larger than what is kept of it), or 0 for one that was not asked about (a ghost
    put back on the board from review): the disk quota's total ends up with the file's size."""
    os.makedirs(os.path.dirname(ghost_path(file_id)), exist_ok=True)
    limits.replacing(ghost_path(file_id))
    with open(ghost_path(file_id), "wb") as f:
        f.write(kept)
    if accepted >= len(kept):
        limits.release(accepted - len(kept))
    else:
        limits.wrote(len(kept) - accepted)


def upload_file(xuid, body):
    """UploadFile(scoreId, data): the ghost of a new best (submit asked for it). A ghost that
    fails the checks (ghost.check) is refused: the row goes unranked with it, the player's
    previous row comes back, and the game gets a failure (it carries on to the results as after
    a success; it does not upload again). A ghost that passes is kept without its driver's name."""
    params, _ = x.decode(x.ScoreboardUploadFile_Params, body)
    sid = params["scoreId"].hex()
    data = params["data"]
    found = STORE.ghosts.get(sid)
    if bans.refused(xuid, "ghost"):
        return x.reply()
    if not found or found[1] != "%016X" % xuid:
        log.info("title: UploadFile %016X: unknown score %s (%d bytes)", xuid, sid, len(data))
        return x.reply()
    del STORE.ghosts[sid]
    key, player, previous = found
    board = STORE.boards.get(key, {})
    entry = board.get(player)
    if not entry or entry["scoreId"] != sid:
        return x.reply()  # beaten again since
    problem, kept = ghostfile.check(data, entry["score"], entry["carId"], tracks_of(key))
    if problem is None:
        try:
            limits.accept(len(data))  # the disk quota: the row stays, without a ghost
        except ValueError:
            if previous and previous.get("ghostFileId", -1) >= 0:
                remove_ghost(previous["ghostFileId"])
            raise
    else:
        STORE.put("boards", key, player, previous)  # the row before it is back, or none
        unrank(key, entry, "ghost: " + problem, data)
        STORE.save()
        log.warning("title: ghost from %016X for board %s refused (%d bytes): %s; the score "
                    "%.3f is unranked%s", xuid, key, len(data), problem, entry["score"],
                    ", the previous one stays" if previous else "")
        return x.failure(2, "ghost refused: " + problem)
    if previous and previous.get("ghostFileId", -1) >= 0:
        remove_ghost(previous["ghostFileId"])
    file_id = STORE.new_file()
    write_ghost(file_id, kept, len(data))
    STORE.put("boards", key, player, dict(entry, ghostFileId=file_id))
    STORE.save()
    log.info("title: ghost %d from %016X for board %s (%d bytes, %d kept)", file_id, xuid, key,
             len(data), len(kept))
    return x.reply()


def download_file(xuid, body):
    params, _ = x.decode(x.ScoreboardDownloadFile_Params, body)
    try:
        with open(ghost_path(params["id"]), "rb") as f:
            data = f.read()
    except OSError:
        log.info("title: DownloadFile %d for %016X: no such file", params["id"], xuid)
        return x.failure(1, "no such file")
    if params["maxSize"] > 0 and len(data) > params["maxSize"]:
        return x.failure(1, "file too big")
    log.info("title: DownloadFile %d for %016X (%d bytes)", params["id"], xuid, len(data))
    return x.reply(x.ScoreboardDownloadFile_Results, {"data": data})


def user_data(entry):
    """The row's player, with their car club when they are in one (clubs)."""
    from forza_live.social import clubs
    u = {"qwXuid": int(entry["xuid"], 16), "wzGamerTag": entry["gamertag"],
         "currentCareerLevel": entry.get("level", 0)}
    club, role = clubs.membership(u["qwXuid"])
    if club:
        u.update(clanId=club["id"], clanTag=club["tag"], roleInClan=role)
    return u


def row(entry, position):
    r = {k: entry[k] for k in ("score", "carId", "carClassId", "carPerformanceIndex",
                                "usedSTM", "usedTCS", "usedABS", "usedAutoBrake",
                                "usedAutoShifting", "usedClutch", "ghostFileId")}
    r.update(position=position, rank=position, user=user_data(entry),
             submittedTime=entry["submitted"],
             bounty=RIVAL_BOUNTY)
    return r


NO_ROW = {"position": 0, "rank": 0, "ghostFileId": -1}


def rows_view(entries, xuid, view, start_at, max_results):
    """(rows, the caller's row) for a view: 0 the top, 1 around the caller, 2 friends
    (everyone here), others the top."""
    key = "%016X" % xuid
    mine = next((i for i, e in enumerate(entries) if e["xuid"] == key), None)
    max_results = max(0, min(max_results, 200))
    if view == 1 and mine is not None:
        first = max(0, min(mine - max_results // 2, len(entries) - max_results))
    else:
        first = max(0, start_at - 1)
    rows = [row(e, i + 1) for i, e in enumerate(entries)][first:first + max_results]
    user_row = row(entries[mine], mine + 1) if mine is not None else NO_ROW
    return rows, user_row



# 1000 Club: 218 cars with 5 or 6 challenges each, 1145 in all (Title Update 4's
# gamedb.slt, CarChallenges). The limits keep a bad client from growing the store.
CLUB_MAX_PER_CAR = 8
CLUB_MAX_CARS = 400


def challenge_completed(gamertag_of):
    """Challenge.ChallengeCompleted(carId, challengeThumbprint): a 1000 Club challenge
    completed (a medal). Sent once per completion; a challenge done again in the same car
    sends the same thumbprint. No results."""
    def handler(xuid, body):
        p, _ = x.decode(A.ForzaChallengeChallengeCompleted_Params, body)
        car, thumb = p["carId"], p["challengeThumbprint"]
        trusted, build = source()
        if bans.refused(xuid, "1000 Club medal"):
            return x.reply()
        if not trusted:  # the board is for players signed in here
            log.info("title: 1000 Club %016X: challenge %08X in car %d from an unverified caller: "
                     "not counted", xuid, thumb, car)
            return x.reply()
        mod = unranked_mod()
        if mod:  # the board, and the challenges' medal step, are for the game as it is
            log.info("title: 1000 Club %016X: challenge %08X in car %d with mod %s on: not "
                     "counted", xuid, thumb, car, mod)
            if car != 0:
                scored(xuid)  # a signed result of the player's own all the same (submit)
            return x.reply()
        from forza_live.competition import objectives  # it imports this module
        objectives.medal(xuid, car, thumb)  # daily and weekly challenges
        if car != 0:
            scored(xuid)
        STORE.load()
        key = "%016X" % xuid
        kept = STORE.club.get(key)
        # a copy: the entry that is kept never changes (Store)
        entry = dict(kept or {"xuid": key, "cars": {}}, gamertag=gamertag_of(xuid))
        cars = entry["cars"]
        done = cars.get(str(car), [])
        new = thumb not in done and car != 0 and len(done) < CLUB_MAX_PER_CAR and \
            (str(car) in cars or len(cars) < CLUB_MAX_CARS)
        if new:
            entry.update(cars={**cars, str(car): done + [thumb]}, carId=car,
                         submitted=int(time.time()), server=server_id(), build=build,
                         verified=True)  # only signed-in players' medals count
        if entry != kept:
            STORE.put_club(key, entry)  # a new name alone is saved with the next change
        if new:
            STORE.save()
        log.info("title: 1000 Club %016X '%s': challenge %08X in car %d%s, %d medals", xuid,
                 entry["gamertag"], thumb, car, "" if new else " (already counted)",
                 club_medals(entry))
        return x.reply()
    return handler


def club_medals(entry):
    return sum(len(v) for v in entry["cars"].values())


def club_entries():
    """Every player with a 1000 Club medal, most medals first (the first to get there
    first on a tie)."""
    STORE.load()
    out = []
    for e in bans.visible(STORE.club.values()):
        medals = club_medals(e)
        if medals:
            out.append({"xuid": e["xuid"], "gamertag": e.get("gamertag", e["xuid"]),
                        "score": float(medals), "submitted": e.get("submitted", 0),
                        "carId": e.get("carId", 0), "carClassId": 0,
                        "carPerformanceIndex": 0.0, "usedSTM": 0, "usedTCS": 0, "usedABS": 0,
                        "usedAutoBrake": 0, "usedAutoShifting": 0, "usedClutch": 0,
                        "ghostFileId": -1})
    out.sort(key=lambda e: (-e["score"], e["submitted"]))
    return out


def club_only(entries, xuid):
    """A club board (isClubBoard): the rows of the caller's car club's members (none when
    the caller is in no club)."""
    from forza_live.social import clubs
    club, _ = clubs.membership(xuid)
    if not club:
        return []
    return [e for e in entries
            if (clubs.membership(int(e["xuid"], 16))[0] or {}).get("id") == club["id"]]


def get_rows(xuid, body):
    p, _ = x.decode(x.ScoreboardGetRows_Params, body)
    if p["type"] == SPEED_ZONE and p["view"] == FRIENDS_AND_CLUB and not rooms.call_world():
        # A speed zone's HUD board, fetched as the car enters it: the zone's start (score_token).
        # Not a converted world's zone (core/rooms.py): its results are not taken.
        score_token.start(xuid, p["type"], p["gameScoreboardId"], p["isServerTimeTrial"],
                          source()[0])
    if p["type"] == ONLINE_XP_TYPE:
        entries = online_xp_entries()
    elif p["type"] == CLUB_TYPE:
        entries = club_entries()
    else:
        entries, _ = STORE.ranked(p["type"], p["gameScoreboardId"], p["isServerTimeTrial"])
    if p["isClubBoard"]:
        entries = club_only(entries, xuid)
    rows, user_row = rows_view(entries, xuid, p["view"], p["startAt"], p["maxResults"])
    # The speed traps and zones (CAmbientChallengeLeaderboard) place a new score by walking up
    # from the caller's position through the rows sent (row[position - 2]): Turn 10's Friends
    # & Club was a small group the caller was in. Here the view sends the top of everyone, so a
    # caller ranked below those rows gets the place right after them (rank keeps the real
    # one); 713 with 200 rows read past the game's array and crashed it (#288).
    if p["view"] == FRIENDS_AND_CLUB and p["type"] in (SPEED_TRAP, SPEED_ZONE) and \
            user_row["position"] > len(rows) + 1:
        user_row = dict(user_row, position=len(rows) + 1)
    log.info("title: GetRows %016X board %d%s type %d view %d%s from %d max %d: %d of %d", xuid,
             p["gameScoreboardId"], " (time trial)" if p["isServerTimeTrial"] else "",
             p["type"], p["view"], " (club)" if p["isClubBoard"] else "", p["startAt"],
             p["maxResults"], len(rows), len(entries))
    return x.reply(x.ScoreboardGetRows_Results, {"rows": rows, "userRow": user_row,
                                                 "available": len(entries),
                                                 "totalRowCount": len(entries)})


# Rollup boards (GetRollupRows: Race Central's LEADERBOARDS, "VIEW OVERALL"): eventTypeId 1
# festival events, 2 street races, 3 showcases; pivotId -1 all, else a wristband level.
# A scoreboard id is the event's Id in the game database (Events: HorizonEventID "FR61",
# Level 6 for board 199, GoPro Millennia Masters).
EVENT_TYPES = {1: "FR", 2: "ST", 3: "EX"}
EVENTS = None  # Id -> (HorizonEventID prefix, wristband level)


def events():
    global EVENTS
    if EVENTS is None:
        EVENTS = {}
        from forza_live.world import world
        if world.GAME_DB and os.path.isfile(world.GAME_DB):
            import sqlite3
            try:
                db = sqlite3.connect("file:%s?mode=ro" % world.GAME_DB, uri=True)
                EVENTS = {i: ((h or "")[:2], lvl) for i, h, lvl in
                          db.execute("select Id, HorizonEventID, Level from Events")}
                db.close()
            except sqlite3.Error as e:
                log.warning("scoreboards: game database: %s", e)
    return EVENTS


RACE_TRACKS = None  # event Id -> {track ids of its races} (the game's database, Races)


def tracks_of(key):
    """The tracks a board's ghost may be on: a time trial's, or an event's races' (from the game's
    database); None when the server does not know them."""
    global RACE_TRACKS
    kind, sbid, stt = (int(v) for v in key.split(":"))
    if stt:
        return {t[4] for t in TIME_TRIALS if t[0] == sbid} or None
    if RACE_TRACKS is None:
        RACE_TRACKS = {}
        from forza_live.world import world
        if world.GAME_DB and os.path.isfile(world.GAME_DB):
            import sqlite3
            try:
                db = sqlite3.connect("file:%s?mode=ro" % world.GAME_DB, uri=True)
                for event, track in db.execute("select EventId, TrackId from Races"):
                    RACE_TRACKS.setdefault(event, set()).add(track)
                db.close()
            except sqlite3.Error as e:
                log.warning("scoreboards: game database: %s", e)
    return RACE_TRACKS.get(sbid)


def in_rollup(key, event_type, pivot):
    kind, sbid, stt = (int(v) for v in key.split(":"))
    if stt or kind != EVENT_TIME:
        return False
    info = events().get(sbid)
    if info is None:
        return not events()  # without the database every board counts
    prefix, level = info
    if event_type in EVENT_TYPES and prefix != EVENT_TYPES[event_type]:
        return False
    return pivot < 0 or level == pivot


def rollup_entries(event_type, pivot):
    """Every player's total over the boards of a rollup: ranked by the number of events
    they have a time on, then by the total of their best times (the score shown)."""
    STORE.load()
    players = {}
    for key, board in STORE.boards.items():
        if not in_rollup(key, event_type, pivot):
            continue
        for e in bans.visible(board.values()):
            p = players.setdefault(e["xuid"], dict(e, score=0.0, boards=0))
            p["boards"] += 1
            p["score"] += e["score"]
            p["submitted"] = max(p["submitted"], e["submitted"])
            p["ghostFileId"] = -1
    out = sorted(players.values(), key=lambda e: (-e["boards"], e["score"]))
    return out


def online_xp_entries():
    """Every player by online XP (their profile's onlineXP, kept from UpdateAll)."""
    folder = os.path.join(DATA_DIR, "players")
    out = []
    hidden = bans.banned_keys()
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if not name.endswith(".json"):
            continue  # .bak copies (durable) and leftovers
        if name[:16].upper() in hidden:
            continue
        try:
            record = durable.load(os.path.join(folder, name))
        except (OSError, ValueError):
            continue
        xp = record.get("profile", {}).get("onlineXP", 0)
        if xp > 0:
            out.append({"xuid": name[:16], "gamertag": record.get("gamertag", name[:16]),
                        "score": float(xp), "submitted": record.get("profileUpdated", 0),
                        "carId": 0, "carClassId": 0, "carPerformanceIndex": 0.0,
                        "usedSTM": 0, "usedTCS": 0, "usedABS": 0, "usedAutoBrake": 0,
                        "usedAutoShifting": 0, "usedClutch": 0, "ghostFileId": -1,
                        "level": record.get("careerLevel", 0)})
    out.sort(key=lambda e: -e["score"])
    return out


def get_rollup_rows(xuid, body):
    p, _ = x.decode(x.ScoreboardGetRollupRows_Params, body)
    if p["eventTypeId"] in EVENT_TYPES and p["type"] == 0:
        entries = rollup_entries(p["eventTypeId"], p["pivotId"])
    else:
        entries = online_xp_entries()
    rows, user_row = rows_view(entries, xuid, p["view"], p["startAt"], p["maxResults"])
    log.info("title: GetRollupRows %016X type %d view %d pivot %d event type %d: %d rows", xuid,
             p["type"], p["view"], p["pivotId"], p["eventTypeId"], len(rows))
    return x.reply(x.ScoreboardGetRollupRows_Results,
                   {"rows": rows, "userRow": user_row, "available": len(entries)})


def pick_rival(entries, mine, bigger):
    """The rival for a player whose own best is `mine` (an entry or None): the score just better
    than theirs; without a score of their own, the slowest other player (an easy first rival);
    when theirs is the best on the board, the next one down. None when nobody else is on it."""
    others = [e for e in entries if mine is None or e["xuid"] != mine["xuid"]]
    if not others:
        return None
    if mine is None:
        return others[-1]
    ahead = [e for e in others if better(e["score"], mine["score"], bigger)]
    return ahead[-1] if ahead else others[0]


def rival_reply(xuid, body, with_best, gamertag_of=None):
    """GetRival / GetRivalAndPersonalBest. The game needs a rival to start a Rivals event: with
    the rival's XUID 0 (no row) X RIVALS ends in "There was an error communicating with the Turn
    10 server" and nothing can be raced or recorded (FH1 #591). So the answer is always a row:
      - another player's ranked score (the one asked for, else pick_rival);
      - with nobody else on the board, the caller's own best (own_entry: for an unverified caller
        possibly its unranked row, told to itself alone; never to anyone else), as Turn 10's
        service answered the player at the top: the player races its own time and ghost;
      - on a board with no score at all (nobody has finished the event yet), a row of the caller
        with score 0, which the game takes as "no rival" (its bounty is 0): the event is raced
        for a first time, which becomes the board's first row."""
    p, _ = x.decode(x.ScoreboardGetRival_Params, body)
    sbid, stt = p["gameScoreboardId"], p["isServerTimeTrial"]
    # Rivals race events and the server's time trials: their boards are times.
    entries, bigger = STORE.ranked(EVENT_TIME, sbid, stt)
    mine = own_entry(xuid, EVENT_TIME, sbid, stt)
    rival = None
    if p["rivalXuid"] and p["rivalXuid"] != xuid:
        rival = next((e for e in entries if int(e["xuid"], 16) == p["rivalXuid"]), None)
    if rival is None:   # not asked for one, or the one asked for is not on the board (any more)
        rival = pick_rival(entries, mine, bigger) or mine
    if rival is not None:
        position = entries.index(rival) + 1 if rival in entries else 0
        what = "%s %.3f ghost %d%s" % (rival["gamertag"], rival["score"], rival["ghostFileId"],
                                      " (own best)" if rival is mine else "")
        result = {"rival": {"scoreData": row(rival, position), "bounty": RIVAL_BOUNTY}}
    else:
        tag = limits.clean_gamertag(gamertag_of(xuid) if gamertag_of else "", xuid)
        user = user_data({"xuid": "%016X" % xuid, "gamertag": tag})
        what = "none (an empty board: no target)"
        result = {"rival": {"scoreData": dict(NO_ROW, user=user), "bounty": 0}}
    log.info("title: rival for %016X on board %d (asked %016X): %s", xuid, sbid, p["rivalXuid"],
             what)
    if with_best:
        result["personalBest"] = {"score": own_best(xuid, EVENT_TIME, sbid, stt)}
        return x.reply(x.ScoreboardGetRivalAndPersonalBest_Results, result)
    return x.reply(x.ScoreboardGetRival_Results, result)


def get_best_scores(xuid, body):
    """The caller's own best on the board (no_best when they have none; own_entry has what counts
    for an unverified caller). The game asks this at the start of a Rivals race and only submits a
    time that beats it (FH1 #569): answering the board's record kept every slower time, and the
    player, off the board."""
    p, _ = x.decode(x.ScoreboardGetBestScores_Params, body)
    # The event's race is loading: its start, for the result that follows (score_token). Not a
    # converted world's race (core/rooms.py): its results are not taken.
    if not rooms.call_world():
        score_token.start(xuid, p["scoreType"], p["gameScoreboardId"], p["isServerTimeTrial"],
                          source()[0])
    best = own_best(xuid, p["scoreType"], p["gameScoreboardId"], p["isServerTimeTrial"])
    log.info("title: GetBestScores %016X board %d type %d car %d class %d: %s", xuid,
             p["gameScoreboardId"], p["scoreType"], p["carId"], p["carClassId"],
             "none" if best == no_best(p["scoreType"]) else "%.3f" % best)
    return x.reply(x.ScoreboardGetBestScores_Results, {"bestScore": {"score": best}})


AMBIENT_NAMES = {SPEED_TRAP: "Speed Trap %d", SPEED_ZONE: "Speed Zone %d"}


def notify_rival(xuid, body):
    """The game says it beat the rival's score: the rival gets a Message Center message
    (Rivals: "<player> beat your time")."""
    from forza_live.social import notifications
    p, _ = x.decode(x.ScoreboardNotifyRival_Params, body)
    log.info("title: %016X beat rival %016X on board %d (type %d)", xuid, p["rivalXuid"],
             p["gameScoreboardId"], p["type"])
    board = STORE.board(p["type"], p["gameScoreboardId"], p["isServerTimeTrial"])
    mine = board.get("%016X" % xuid)
    if not mine or not p["rivalXuid"] or p["rivalXuid"] == xuid:
        return x.reply()
    if not source()[0] or unranked_mod():  # its time is unranked: the row here is an older one
        log.info("title: unverified caller %016X: rival %016X not told", xuid, p["rivalXuid"])
        return x.reply()
    me = user_data(mine)
    trial = next((t for t in TIME_TRIALS if t[0] == p["gameScoreboardId"]), None) \
        if p["isServerTimeTrial"] else None
    # A speed trap or zone beaten: the game sends its board and type (1 or 2).
    name = trial[2] if trial else ""
    if not trial and p["type"] in AMBIENT_NAMES:
        name = AMBIENT_NAMES[p["type"]] % (p["gameScoreboardId"] % 100)
    notifications.send(p["rivalXuid"], notifications.RIVALS_BEATEN, {
        "senderXuid": xuid, "senderGamertag": mine["gamertag"],
        "senderClanTag": me.get("clanTag", ""), "senderClanRole": me.get("roleInClan", 0),
        "sentTime": time.time(), "timeTrialId": p["gameScoreboardId"],
        "carId": mine["carId"], "localizedTimeTrialName": name,
        "trackName": trial[5] if trial else "", "trackId": trial[4] if trial else 0,
        "score": mine["score"], "scoreType": p["type"], "category": trial[1] if trial else 0})
    return x.reply()


# Race Central's MONTHLY RIVALS: the server's time trials (GetTimeTrials). Each one is a
# scoreboard of its own (isServerTimeTrial, board = the trial id) and a round of
# TIME_TRIAL_HOPPER (Hopper.GetGameOptions(hopper, gameOptionsIndex): its track and laps).
# Categories (TimeTrial.str names FM4's: 0 time, 1 time with traffic, 2 drift, 3 Top Gear,
# 4 time spec, 5 weekly, 6 autocross): the MONTHLY RIVALS screen shows category 4 only
# (its CTimeTrialDataSource filters by the category at +0x20, which that screen sets to 4).
# With the trials in category 0 the screen had nothing to show and kept its YOUR RIVAL,
# BOUNTY and description spinners going.
TIME_TRIAL_HOPPER = 10
MONTHLY_CATEGORY = 4
TIME_TRIALS_ENABLED = False  # --time-trials
TIME_TRIALS = [
    # id, category, name, description, track id, track name, laps, car class (-1 any)
    (1001, MONTHLY_CATEGORY, "Horizon Monthly: Clear Springs", "Two laps of the Clear "
     "Springs Circuit, any car. Beat the other players' times.", 156,
     "Clear Springs Circuit", 2, -1),
    (1002, MONTHLY_CATEGORY, "Horizon Monthly: Festival Sprint", "One lap on the "
     "festival's road course in a class A car.", 322, "Festival Circuit", 1, 5),
]


def time_trial_rounds():
    """{gameOptionsIndex: (track, laps, class)} of TIME_TRIAL_HOPPER."""
    return {i: (t[4], t[6], t[7]) for i, t in enumerate(TIME_TRIALS)}


def get_time_trials(xuid, body):
    p, _ = x.decode(x.ScoreboardGetTimeTrials_Params, body)
    now = time.time()
    month = time.gmtime(now)
    start = time.mktime((month.tm_year, month.tm_mon, 1, 0, 0, 0, 0, 0, 0))
    end = start + 32 * 86400
    cats, trials = [], []
    for i, (tid, cat, name, desc, track, track_name, laps, cls) in enumerate(
            TIME_TRIALS if TIME_TRIALS_ENABLED else []):
        if not cats or cats[-1]["category"] != cat:
            cats.append({"category": cat, "startIndex": len(trials)})
        trials.append({"id": tid, "scoreType": 3, "name": name, "description": desc,
                       "trackId": track, "trackName": track_name,
                       "hopperId": TIME_TRIAL_HOPPER, "gameOptionsIndex": i,
                       "startDate": start, "endDate": end, "userRegistered": True,
                       "featured": i == 0, "active": True, "displayCarClass": cls})
    log.info("title: GetTimeTrials %016X (max %d categories, %d trials): %d", xuid,
             p["maxTimeTrialCategories"], p["maxTimeTrialResults"], len(trials))
    return x.reply(x.ScoreboardGetTimeTrials_Results, {
        "timeTrialCategories": cats[:p["maxTimeTrialCategories"]],
        "timeTrials": trials[:p["maxTimeTrialResults"]]})


# ---- /admin/scores: rows by source (operators only: server.py, lsp.is_admin) ----
#   GET  /admin/scores?<filters>         the matching rows (at most ADMIN_LIST_MAX), their count
#   POST /admin/scores/unrank?<filters>  ranked rows off the boards, kept for review (and ghosts)
#   POST /admin/scores/rank?<filters>    unranked rows back on their boards, where better than
#                                        the player's row there (a kept ghost that passes too);
#                                        never one driven with a mod of UNRANKED_MODS
#   POST /admin/scores/delete?<filters>  rows and their ghosts removed
# Filters: server, build ("none": rows from before the tags), verified (0 or 1), player (an XUID in
# hex), board ("3:199:0" or the public id, event-199), reason (part of an unranked row's reason),
# state (ranked, unranked or all, the default). A change needs one filter besides state.
ADMIN_LIST_MAX = 500
ADMIN_FILTERS = ("server", "build", "verified", "player", "board", "reason")


def admin_filter(query):
    """(predicate over (state, board key, entry), state) of a query; ValueError when bad."""
    arg = {k: v[0] for k, v in query.items() if v}
    unknown = set(arg) - set(ADMIN_FILTERS) - {"state", "token"}
    if unknown:
        raise ValueError("unknown filter: " + ", ".join(sorted(unknown)))
    state = arg.get("state", "all")
    if state not in ("ranked", "unranked", "all"):
        raise ValueError("state: ranked, unranked or all")
    board = arg.get("board")
    if board is not None and not re.fullmatch(r"\d+:-?\d+:[01]", board):
        from forza_live.competition import leaderboards
        parsed = leaderboards.parse_board(board)
        if parsed is None:
            raise ValueError("board: 3:199:0 or event-199")
        board = board_key(*parsed)
    if "verified" in arg and arg["verified"] not in ("0", "1"):
        raise ValueError("verified: 0 or 1")
    player = arg.get("player", "").upper().removeprefix("0X")

    def tagged(entry, name):
        value = entry.get(name)
        return arg[name] == "none" if value is None else value == arg[name]

    def matches(where, key, entry):
        return ((state == "all" or state == where) and (board is None or key == board) and
                ("server" not in arg or tagged(entry, "server")) and
                ("build" not in arg or tagged(entry, "build")) and
                ("verified" not in arg or
                 bool(entry.get("verified", True)) == (arg["verified"] == "1")) and
                ("player" not in arg or entry.get("xuid") == player.zfill(16)) and
                ("reason" not in arg or arg["reason"] in entry.get("unranked", "")))
    return matches, any(k in arg for k in ADMIN_FILTERS)


def admin_rows(matches):
    STORE.load()
    for where, stored in (("ranked", STORE.boards), ("unranked", STORE.unranked)):
        for key, board in list(stored.items()):
            for player, entry in list(board.items()):
                if matches(where, key, entry):
                    yield where, key, entry


def admin_row(where, key, entry):
    return {"state": where, "board": key, "xuid": entry["xuid"],
            "gamertag": entry.get("gamertag"), "score": entry["score"],
            "carId": entry.get("carId"), "classId": entry.get("carClassId"),
            "submitted": entry.get("submitted"), "server": entry.get("server"),
            "build": entry.get("build"), "verified": entry.get("verified"),
            "unranked": entry.get("unranked"), "mods": entry.get("mods"),
            "ghost": entry.get("ghostFileId", -1) >= 0 or bool(entry.get("reviewGhost"))}


def read_file(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def take_off_board(key, entry):
    """Removes a ranked row (and a pending ghost of it); returns its ghost's bytes."""
    if STORE.boards.get(key, {}).get(entry["xuid"]) is entry:
        STORE.drop("boards", key, entry["xuid"])
    STORE.ghosts.pop(entry.get("scoreId"), None)
    data = None
    if entry.get("ghostFileId", -1) >= 0:
        data = read_file(ghost_path(entry["ghostFileId"]))
        remove_ghost(entry["ghostFileId"])
    return data


def admin_change(action, key, where, entry):
    """One row through an action; True when it changed."""
    if action == "unrank" and where == "ranked":
        if not unrank(key, entry, "operator", take_off_board(key, entry)):
            log.info("title: /admin/scores/unrank: %s's %.3f on board %s removed (a better "
                     "unranked one of the player's is kept)", entry["xuid"], entry["score"], key)
        return True
    if action == "rank" and where == "unranked":
        if driven_with_mod(entry):  # never a ranked result, whatever its reason (admin() says so)
            return False
        board = STORE.board(*(int(v) for v in key.split(":")), create=True)
        if board is None:
            return False
        old = board.get(entry["xuid"])
        bigger = int(key.split(":")[0]) in BIGGER_IS_BETTER
        if old and not better(entry["score"], old["score"], bigger):
            return False
        STORE.drop("unranked", key, entry["xuid"])
        data = read_file(review_ghost_path(entry["scoreId"])) if entry.get("reviewGhost") else None
        remove_review_ghost(entry)
        if old:
            take_off_board(key, old)
        row = {k: v for k, v in entry.items() if k not in ("unranked", "unrankedAt", "reviewGhost")}
        row["ghostFileId"] = -1
        problem, kept = ghostfile.check(data, row["score"], row["carId"], tracks_of(key)) \
            if data is not None else ("none", None)
        if problem is None:
            row["ghostFileId"] = STORE.new_file()
            write_ghost(row["ghostFileId"], kept, 0)  # its review copy went just above
        STORE.put("boards", key, entry["xuid"], row)
        return True
    if action == "delete":
        if where == "ranked":
            take_off_board(key, entry)
        else:
            STORE.drop("unranked", key, entry["xuid"])
            remove_review_ghost(entry)
        return True
    return False


def admin(method, path, query):
    """(status, content type, body) for /admin/scores..., the caller already an operator."""
    action = path[len("/admin/scores"):].strip("/")
    if action not in ("", "unrank", "rank", "delete"):
        return 404, "text/plain", b"not found"
    if (method == "POST") != bool(action):
        return 405, "text/plain", b"GET lists rows, POST /admin/scores/<unrank|rank|delete> changes"
    try:
        matches, filtered = admin_filter(query)
    except ValueError as e:
        return 400, "application/json", json.dumps({"error": str(e)}).encode()
    rows = list(admin_rows(matches))
    if not action:
        return 200, "application/json", json.dumps({
            "server": server_id(), "matched": len(rows),
            "rows": [admin_row(*r) for r in rows[:ADMIN_LIST_MAX]]}, indent=1).encode()
    if not filtered:
        return 400, "application/json", json.dumps(
            {"error": "a change needs a filter: " + ", ".join(ADMIN_FILTERS)}).encode()
    changed = sum(admin_change(action, key, where, entry) for where, key, entry in rows)
    modded = sum(1 for where, _, entry in rows if where == "unranked" and driven_with_mod(entry)) \
        if action == "rank" else 0
    if changed:
        STORE.save()
        from forza_live.competition import leaderboards
        leaderboards.forget_answers()
    log.warning("title: /admin/scores/%s %s: %d of %d rows", action,
                urllib.parse.urlencode({k: v[0] for k, v in query.items() if k != "token"}),
                changed, len(rows))
    done = {"action": action, "matched": len(rows), "changed": changed}
    if modded:
        done["skipped"] = modded
        done["note"] = ("%d unranked rows driven with a mod (their \"mods\", whatever the reason) "
                        "stay off the boards: a mod's results never rank" % modded)
    return 200, "application/json", json.dumps(done).encode()


def submit_score(gamertag_of, ex):
    def handler(xuid, body):
        if ex:
            p, _ = x.decode(x.ScoreboardSubmitScoreEx_Params, body)
            return submit(xuid, gamertag_of(xuid), p["type"], p["data"]["base"],
                          p["data"]["numCarsPassed"])
        p, _ = x.decode(x.ScoreboardSubmitScore_Params, body)
        return submit(xuid, gamertag_of(xuid), p["type"], p["data"])
    return handler


def services(gamertag_of):
    return {
        ("Scoreboard", "SubmitScore"): submit_score(gamertag_of, False),
        ("Scoreboard", "SubmitScoreEx"): submit_score(gamertag_of, True),
        ("Scoreboard", "UploadFile"): upload_file,
        ("Scoreboard", "DownloadFile"): download_file,
        ("Scoreboard", "GetRows"): get_rows,
        ("Scoreboard", "GetRollupRows"): get_rollup_rows,
        ("Scoreboard", "GetRival"): lambda xuid, body: rival_reply(xuid, body, False, gamertag_of),
        ("Scoreboard", "GetRivalAndPersonalBest"):
            lambda xuid, body: rival_reply(xuid, body, True, gamertag_of),
        ("Scoreboard", "GetBestScores"): get_best_scores,
        ("Scoreboard", "NotifyRival"): notify_rival,
        ("Scoreboard", "GetTimeTrials"): get_time_trials,
        ("Challenge", "ChallengeCompleted"): challenge_completed(gamertag_of),  # TU4
    }
