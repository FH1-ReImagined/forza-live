"""Forza Live title servers ("LSP"): Turn 10's title services for Forza Horizon.

server.py calls handle() for every HTTP request on --http-port that isn't the
status page. The game calls Turn 10's services with POST /Services.Horizon/o.xtsw
(X-ClassName, X-Method; xtsw.py has the format, docs/title_services.md the
services). This answers the ones online play needs:

    Forza.WebServices.User     Logon2 (the "Horizon server" sign-in, with a permission
                               table that allows every feature), GetPermissionsTable,
                               RetrieveOnlineCredits, WriteRaceStats(Ex) (kept per player)
    Forza.WebServices.OnlineProfile  UpdateAll (online XP and credits, kept per player:
                               the game takes its online XP from Logon2), UpdateAllTables
    Forza.WebServices.Hopper   GetList (the Find Game playlists; GetListEx on Title
                               Update 4), GetSearchSettings,
                               GetGameOptions (each round's track and game type),
                               GetSessionListFilterSettings, UserRegister, ReportQosData,
                               ReportVoting, GetRaceMultipliers
    Forza.WebServices.Scoreboard  scores, leaderboards, Rivals and ghosts (scores.py)
    Forza.WebServices.Auction, Gifting  the Auction House and car gifts (market.py)
    Xls.WebServices.Clan, User; Forza.WebServices.CarClub, SharedCar  car clubs and the
                               club garage (clubs.py)
    Forza.WebServices.LargeFileUpload, StorefrontPhoto.Create, Storefront (photos); Xls.WebServices.Content
                               photo uploads and their downloads (photos.py)
    Forza.WebServices.StorefrontLivery, StorefrontLayerGroup, Storefront (designs)
                               the design storefront: paint jobs and vinyl groups (designs.py)
    GET /community/..., /admin/photos  community photos: signed photo mode uploads published
                               for the website's gallery (community.py)
    GET /community/online.json  how many players are online now, for the website's home
                               page: counts only (online.py)
    GET /community/designs.json, /community/design-img/..., /admin/designs
                               the design storefront's designs on the website, after
                               screening (design_feed.py)
    GET /community/videos.json, /community/video/..., /admin/videos
                               community videos: the game's movie uploads, converted to MP4
                               off the request path and published after screening (videos.py)
    POST /owner/photos/<id>/delete, /owner/designs/<id>/delete, /owner/videos/<id>/delete
                               a player deletes their own photo, design or video from the
                               website, through the website accounts service (owners.py)
    Xls.WebServices.Notifications  the Message Center (notifications.py): Rivals,
                               gifts, auctions and car club messages

Other methods get an empty answer: success and zero bytes, which read as zero, false,
empty strings and empty lists whatever the method's results are (the game ignores bytes
after the results). Every
request is logged (with --dump-requests saved under DATA_DIR/requests); player records go
to DATA_DIR/players/<XUID>.json. Files an operator puts under DATA_DIR/storage/<path> are
served as they are for GET /storage/<path>.
"""

import argparse
import collections
import contextvars
import hmac
import ipaddress
import json
import logging
import os
import time
import urllib.parse
import uuid

from forza_live.core import auth
from forza_live.core import bans
from forza_live.world import campaign
from forza_live.social import clubs
from forza_live.content import community
from forza_live.content import videos
from forza_live.world import coop_ledger
from forza_live.content import design_feed
from forza_live.content import designs
from forza_live.social import friends
from forza_live.core import limits
from forza_live.core import media
from forza_live.content import online
from forza_live.content import owners
from forza_live.core import relays
from forza_live.core import rooms
from forza_live.core import server_list
from forza_live.competition import leaderboards
from forza_live.competition import objectives
from forza_live.content import market
from forza_live.social import notifications
from forza_live.content import photos
from forza_live.competition import score_token
from forza_live.competition import scores
from forza_live.content import shader_lists
from forza_live.competition import stats
from forza_live.world import world
from forza_live.network import xtsw as x
from forza_live.network import xtsw_all as A
from forza_live.core import durable

log = logging.getLogger("forza-live")

DATA_DIR = "forza_live_data"
DUMP = False
# The world's rounds are endless: the client (world_drop_in, on by default) runs them as
# an online free roam that later players JUMP IN to, and a free roam has no timed end.
# Clients with world_drop_in off run them as Find Game's race-like free roam, whose lobby
# does not let a player into a game in progress ("WAITING FOR PLAYERS TO FINISH GAME");
# for them a round length (minutes) ends each round on a timer, and the players waiting in
# the lobby load in with everyone at the next round (docs/online_vision.md).
WORLD_ROUND_MINUTES = 0.0
WORLD_FREE_ROAM_RIVALS = 0

# The playlists "Find Game" offers. Hopper ids are Turn 10's: the game keeps per-hopper
# options in its database (HopperRaces) and media/gametunablesettings
# (Default{Races,Playground}HopperOptions.xml).
# Find Game lists the first category's hoppers; "Horizon World" is its first row.
WORLD_HOPPER = 3
PLAYGROUND_HOPPER_ID = 2
# The Co-op Festival (#309, campaign.py): a Horizon World whose placement only finds
# worlds led by a friend, where the host starts festival events with /event in WORLD chat.
# Listed only to games that run it as a world (HELLO feature COOP_FEATURE: drop-in, events,
# the campaign CPU drivers' skill); older games would run it as a plain free roam.
# Not 4 (nor 2-9): Find Custom Game searches with the game type tab's value as the key (Street
# Race is 4, docs/title_services.md), and the server only sees the key.
COOP_HOPPER = 20
COOP_FEATURE = 0x08
WORLD_HOPPERS = (WORLD_HOPPER, COOP_HOPPER)
# The features byte of the HELLO of the game signed in with a XUID (server sets
# it; None: unknown, as in tests without a server).
client_features = None
# Find Game lists the first category's hoppers only, so all of them are in it.
HOPPER_CATEGORIES = [
    {"name": "Online", "description": "The shared world, races and playground games.",
     "hopperStartIndex": 0},
]
HOPPERS = [
    # The shared world: online free roam (the game's own Quick Match playlist,
    # DefaultPlaygroundHopperOptions.xml, is free roam through matchmaking too). Everyone
    # who picks it is placed into the fullest world session with room (the Forza Live
    # server answers the session search), or hosts a new one.
    {"id": WORLD_HOPPER, "name": "Horizon World",
     "description": "Free roam with everyone online. JUMP IN to a world with room, "
                    "or open a new one and drive at once.",
     "playerCount": 8, "allowVoteToSkip": False, "allowVoteToKick": False,
     "shouldVoteCarClassBeforeLaunch": False, "intermissionTimeMs": 5000},
    {"id": 1, "name": "Races", "description": "We pick the routes, you pick the game type, "
                                              "and everyone votes for the Car class.",
     "playerCount": 8},
    {"id": PLAYGROUND_HOPPER_ID, "name": "Playground Games",
     "description": "Infected, Cat & Mouse and King, in turn.", "playerCount": 8},
    # last, so the other rows keep their places
    {"id": COOP_HOPPER, "name": "Co-op Festival",
     "description": "A Horizon World with your friends only. Its host starts festival events "
                    "for everyone in it: type /event FR05 in World chat (/events lists them), or on "
                    "Title Update 4 pick an event's Details on the map, then SELECT.",
     "playerCount": 8, "allowVoteToSkip": False, "allowVoteToKick": False,
     "shouldVoteCarClassBeforeLaunch": False, "intermissionTimeMs": 5000},
]
HOPPER_DEFAULTS = {"allowVoteToSkip": True, "allowVoteToKick": True,
                   "allowVoteToRebalance": False, "payoutModifier": 1.0, "hideTrueSkill": True,
                   # -1: no limit (beginner hoppers set them: a player may join while
                   # minAllowedRaces <= races < maxAllowedRaces and wins < maxAllowedWins)
                   "maxPartySize": 8, "icon": 0, "minAllowedRaces": -1, "maxAllowedRaces": -1,
                   "maxAllowedWins": -1, "shouldVoteCarClassBeforeLaunch": True,
                   "randomizedOrder": False, "intermissionTimeMs": 30000}
SESSION_FILTER = {
    "numStartingMatchmakingQueryResults": 25, "shouldQosProbe": False,
    "shouldReportQosToServer": False, "maxWaitingForQosDataSeconds": 5,
    "maxBpsConsumedDuringQos": 64000, "maxProbesToSend": 4, "maxMedQosRttAllowedMs": 500,
    "maxMinQosRttAllowedMs": 500, "minUpstreamBandwidth": 0, "minDownstreamBandwidth": 0,
    "scoreBonusForJoinInProgress": 0.0, "scoreBonusForJoinInShortIntermission": 0.0,
    "scoreBonusForEmptySlots": 0.0, "rankFactorMinPing": 0.0, "rankFactorAvgPing": 0.0,
    "rankFactorUpstreamBandwidth": 0.0, "rankFactorDownstreamBandwidth": 0.0,
    "minScoreToConnect": -1000000.0}
SEARCH_SETTINGS = {
    "sessionFilterSettings": SESSION_FILTER, "maxConnectAttemptsBeforeCreating": 3,
    "maxConnectSecondsBeforeCreating": 20, "maxWaitingForClientsToConnectSeconds": 20,
    "minPlayersToLaunch": 2, "intermissionTimeMs": 30000, "shortIntermissionTimeMs": 10000}
# The world starts with its first player: nobody waits in a lobby for a second one (this
# and the client's world_drop_in, which runs the launch check a host alone never ran).
WORLD_SEARCH_SETTINGS = dict(SEARCH_SETTINGS, minPlayersToLaunch=1, intermissionTimeMs=5000,
                             shortIntermissionTimeMs=5000, maxConnectAttemptsBeforeCreating=2,
                             maxConnectSecondsBeforeCreating=10)


def hopper_get_search_settings(xuid, body):
    params, _ = x.decode(x.HopperGetSearchSettings_Params, body)
    settings = WORLD_SEARCH_SETTINGS if params["hopperId"] in WORLD_HOPPERS else SEARCH_SETTINGS
    return x.reply(x.HopperGetSearchSettings_Results, {"settings": settings})


def add_arguments(parser):
    auth.add_arguments(parser)
    parser.add_argument("--data-dir", default=os.environ.get("FORZA_LIVE_DATA", "forza_live_data"),
                        help="player records and operator-provided title storage files "
                             "(default ./forza_live_data)")
    parser.add_argument("--dump-requests", action="store_true",
                        help="save every title server request to DATA_DIR/requests")
    parser.add_argument("--website-address", action="append", default=[], metavar="IP[/BITS]",
                        help="address of the website's web server or builder when it reaches "
                             "this server from a public address or through the tunnel: no "
                             "per-address budget for it on /community/img and /community/video "
                             "(media.py; addresses on the home network and this machine never "
                             "have one). Repeatable; env FORZA_WEBSITE_ADDRESSES, comma separated")
    parser.add_argument("--playground-games", default="",
                        help="the Playground Games playlist's rounds in turn, as game type "
                             "presets: 4 Infected, 5 Cat & Mouse, 6 King (default: all three, "
                             "4,5,6)")
    parser.add_argument("--test-notifications", action="store_true",
                        help="queue a sample Message Center notification of each kind, a "
                             "credits gift and a car gift for every player who signs in (once "
                             "per server run)")
    parser.add_argument("--server-id", default=os.environ.get("FORZA_SERVER_ID", ""),
                        help="the name this server's leaderboard rows are tagged with (default: "
                             "an id made at the first start, kept in DATA_DIR/server_id.txt)")
    parser.add_argument("--time-trials", action="store_true",
                        help="offer the server's Monthly Rivals time trials "
                             "(scores.TIME_TRIALS; a trial needs a score on its board "
                             "to have a rival)")
    parser.add_argument("--trap-limits", action="store_true",
                        help="reject speed trap scores above the trap's Xbox record "
                             "(scores.SPEED_TRAP_LIMIT_KMH) and trap/zone speeds above "
                             "470 km/h, and remove kept ones at start; by default they are "
                             "only logged (modified and modded cars go faster)")
    parser.add_argument("--no-trap-limits", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--daily-challenges", action="store_true",
                        default=os.environ.get("FORZA_DAILY_CHALLENGES") == "1",
                        help="run daily and weekly challenges (objectives.py; off by default: "
                             "/challenges answers 404)")
    parser.add_argument("--daily-challenges-seed",
                        default=os.environ.get("FORZA_DAILY_CHALLENGES_SEED", ""),
                        help="the secret seed the challenges are chosen with (default: a random "
                             "one made at the first start, kept in "
                             "DATA_DIR/daily_challenges_seed.txt); never served")
    parser.add_argument("--daily-challenges-gifts", action="store_true",
                        default=os.environ.get("FORZA_DAILY_CHALLENGES_GIFTS") == "1",
                        help="send a weekly credits gift (objectives.GIFT_CREDITS) through the "
                             "Message Center for finished challenges; for the main server")
    parser.add_argument("--score-tokens", type=str.lower, choices=score_token.MODES,
                        default=os.environ.get("FORZA_SCORE_TOKENS", "log").lower(),
                        help="what a result faster than the time since its event's start (or "
                             "with no start) does: enforce keeps it unranked, log (the "
                             "default) only logs and counts it, off skips the check "
                             "(score_token.py)")
    parser.add_argument("--world-free-roam-rivals", type=int, choices=range(5), default=0,
                        help="number of shared CPU rivals in Horizon World free roam (default 0)")
    parser.add_argument("--world-round-minutes", type=float, default=WORLD_ROUND_MINUTES,
                        help="length of a Horizon World round in minutes (default "
                             "%(default)s: endless). Only for clients with world_drop_in off, "
                             "whose players wait in the lobby until the round ends; with "
                             "drop-in the world is a free roam without a timed end")


def configure(args):
    global DATA_DIR, DUMP, WORLD_ROUND_MINUTES, WORLD_FREE_ROAM_RIVALS
    DATA_DIR = args.data_dir
    DUMP = args.dump_requests
    auth.configure(args)
    WORLD_ROUND_MINUTES = max(0.0, args.world_round_minutes)
    WORLD_FREE_ROAM_RIVALS = args.world_free_roam_rivals
    scores.TIME_TRIALS_ENABLED = args.time_trials
    scores.ENFORCE_TRAP_LIMITS = args.trap_limits and not args.no_trap_limits
    TEST_NOTIFICATIONS["on"] = args.test_notifications
    if args.playground_games:
        wanted = [p.strip() for p in args.playground_games.split(",") if p.strip()]
        by_preset = {xml.split(b'GameTypePreset="')[1].split(b'"')[0].decode(): xml
                     for xml in load_playground_rounds()}
        PLAYGROUND_ROUNDS[:] = [by_preset[p] for p in wanted if p in by_preset]
    os.makedirs(DATA_DIR, exist_ok=True)
    check_admin_token()
    bans.configure(DATA_DIR)
    media.configure(os.environ.get("FORZA_WEBSITE_ADDRESSES", ""), *args.website_address)
    if media.WEBSITE:
        log.info("website addresses (no media budget of their own): %s",
                 ", ".join(map(str, media.WEBSITE)))
    limits.configure(DATA_DIR)
    scores.configure(DATA_DIR, args.server_id, scored=first_score)
    _scored.clear()
    backfill_first_scores()
    score_token.configure(args.score_tokens)   # a bad FORZA_SCORE_TOKENS stops the start
    log.info("scoreboards: rows are tagged with server id %s; score tokens: %s", scores.server_id(),
             score_token.MODE)
    stats.configure(DATA_DIR)
    market.configure(DATA_DIR)
    clubs.configure(DATA_DIR, load_player)
    notifications.configure(DATA_DIR)
    # Read now: one that cannot be read stops the start (journal.Unreadable), as the boards do
    notifications.STORE.load()
    community.configure(DATA_DIR, gamertag=lambda xuid: load_player(xuid).get("gamertag", ""))
    videos.configure(DATA_DIR)
    # a finished upload is a movie (videos.py) or a picture (community.py)
    photos.configure(DATA_DIR, proven=caller_signed, finished=videos.upload_finished,
                     removed=community.photo_removed)
    designs.configure(DATA_DIR, proven=caller_signed, trusted=caller_trusted)
    design_feed.configure()
    shader_lists.configure(DATA_DIR)
    leaderboards.configure(DATA_DIR)
    objectives.configure(DATA_DIR, args.daily_challenges_seed, args.daily_challenges,
                         args.daily_challenges_gifts)
    server_list.configure(DATA_DIR, scores.server_id)
    relays.configure(DATA_DIR)


def dump(method, path, headers, body):
    folder = os.path.join(DATA_DIR, "requests")
    os.makedirs(folder, exist_ok=True)
    name = "%d-%s-%s" % (int(time.time() * 1000), method,
                         urllib.parse.quote(headers.get("x-method", path), safe="")[:100])
    with open(os.path.join(folder, name), "wb") as f:
        f.write(("\r\n".join(f"{k}: {v}" for k, v in headers.items()) + "\r\n\r\n").encode())
        f.write(body)


def stored_file(path):
    """GET /storage/<path>: a file under DATA_DIR/storage, never one outside it (DATA_DIR
    itself holds the friends keys and the players' records)."""
    base = os.path.realpath(os.path.join(DATA_DIR, "storage"))
    full = os.path.realpath(os.path.join(DATA_DIR, path.lstrip("/")))
    try:
        if full == base or os.path.commonpath([base, full]) != base:
            return None
    except ValueError:  # another drive on Windows
        return None
    if os.path.isfile(full):
        with open(full, "rb") as f:
            return f.read()
    return None


# ---- Player records ----

def player_path(xuid):
    return os.path.join(DATA_DIR, "players", "%016X.json" % xuid)


def load_player(xuid):
    try:
        return durable.load(player_path(xuid))
    except (OSError, ValueError):
        return {}


# New player records an hour (and at once) for callers that prove nothing: an XUID with no key
# on record, from a game older than the keys (or from anyone: X-UserId is the caller's word). A
# call signed by its player's own key makes its record whenever it comes; a record that exists
# is kept up as before. Without it, calls that name made-up XUIDs filled the players' folder to
# limits.MAX_PLAYERS, after which no new player's record was kept.
NEW_UNVERIFIED = (30 / 3600.0, 30)
_new_unverified = {}  # DATA_DIR -> token bucket


def keep_player(xuid, record):
    """save_player for a title service call: a new record only for a caller that proved the
    XUID, or within NEW_UNVERIFIED. False when it was not kept (the call is answered all the
    same)."""
    if not caller_trusted() and not os.path.exists(player_path(xuid)):
        bucket = _new_unverified.setdefault(DATA_DIR, [float(NEW_UNVERIFIED[1]), time.monotonic()])
        if not auth.spend(bucket, NEW_UNVERIFIED):
            auth.COUNTS["unverified records refused"] += 1
            auth.told("unverified records", logging.WARNING, "title: more new players without a key "
                      "on record than %d an hour: their records are not kept (calls that name "
                      "made-up XUIDs, or many games older than signed requests)", NEW_UNVERIFIED[1])
            return False
    save_player(xuid, record)
    return True


def save_player(xuid, record):
    path = player_path(xuid)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not os.path.exists(path) and sum(n.endswith(".json") for n in os.listdir(os.path.dirname(path))) \
            >= limits.MAX_PLAYERS:  # players only: not their .bak copies (durable)
        log.warning("player limit reached: %016X not saved", xuid)
        return
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(record, f, indent=1, sort_keys=True)
    durable.replace(tmp, path)


# ---- Services ----

# --test-notifications: samples of every kind for each player at their first sign-in.
TEST_NOTIFICATIONS = {"on": False, "sent": set()}
TEST_SENDER = 0x0009000000C0FFEE
TEST_GIFT_CAR = 1103  # Data_Car: 2010 Nissan 370Z

# The game asks the permission table before opening an online feature (Rivals is feature
# 61, others 20, 21, 22, 28, 45, 66, 84, 123...: sub_8264D570 -> sub_82CE97B8 looks the
# feature up by MethodId in the table Logon2 / GetPermissionsTable gave and returns its
# Access as the error code). A feature missing from the table is error 4 and the game says
# "The Forza Horizon server is not available at this time". Everything is allowed here.
PERMISSIONS = [{"MethodId": i, "Tier": 0, "IsEnabled": True, "Access": 0} for i in range(256)]


def signed_logon(record, now):
    """A sign-in signed by the player's own key: firstSigned (its time), signedDays (the UTC days
    with one) and lastSignedDay. The website accounts service (accounts/, website #4) reads them
    only for its optional likes wait (FORZA_LIKES_AFTER_HOURS, FORZA_LIKES_SIGNED_DAYS, off by
    default). An unsigned or forged sign-in adds nothing, so nobody can age an XUID before its
    key is bound."""
    day = now // 86400
    record.setdefault("firstSigned", now)
    if record.get("lastSignedDay") != day:
        record["signedDays"] = record.get("signedDays", 0) + 1
        record["lastSignedDay"] = day


# {XUID: (mtime_ns, size) of its record when it last had firstScore}: a result only stats the
# record, and reads it again when it changed (a record put back without firstScore gets it again).
_scored = {}


def _stamp(xuid):
    try:
        st = os.stat(player_path(xuid))
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _has_first_score(xuid, record):
    if isinstance(record.get("firstScore"), int):
        _scored[xuid] = _stamp(xuid)
        return True
    return False


def first_score(xuid):
    """firstScore in the player's record: when it first got a result on this server's boards (a
    speed trap, speed zone, event time or 1000 Club medal from a call that carries its own key:
    scores.SCORED). The website accounts service links a website account to a key, and counts
    its likes, only when its record has this. A player without a record (none, or
    unreadable) gets none: Logon2 makes it."""
    stamp = _stamp(xuid)
    if stamp is None or _scored.get(xuid) == stamp:
        return
    record = load_player(xuid)
    if not record or _has_first_score(xuid, record):
        return
    record["firstScore"] = int(time.time())
    save_player(xuid, record)
    _has_first_score(xuid, record)


def backfill_first_scores():
    """firstScore for the players who already had results on the boards before the server kept
    it (scores.first_results: the time of their earliest row), so they need no new one. At every
    start; a record that has it stays as it is, and an XUID without a record (it never signed in
    here) gets none. Returns how many records it wrote."""
    wrote = 0
    for key, at in scores.first_results().items():
        try:
            xuid = int(key, 16)
        except (TypeError, ValueError):
            continue
        if not os.path.exists(player_path(xuid)):
            continue
        record = load_player(xuid)
        if not record or _has_first_score(xuid, record):
            continue
        record["firstScore"] = at or int(time.time())
        save_player(xuid, record)
        _has_first_score(xuid, record)
        wrote += 1
    if wrote:
        log.info("title: firstScore kept for %d players with results from before it", wrote)
    return wrote


def user_logon2(xuid, body):
    params, _ = x.decode(x.UserLogon2_Params, body)
    login = params["loginData"]
    named = login["qwXuid"]
    if named and bans.refused(named, "sign-in (Logon2)"):  # the body's XUID: an X-UserId may be another's
        return x.failure(5, BANNED)
    if named and named != xuid:
        # The call was checked for its X-UserId (verify_caller): the record it writes is that
        # XUID's, never the one its body names, which may be anyone's.
        who = auth.client()
        log.warning("title: Logon2 for %016X names %016X in its body%s: refused", xuid, named,
                    " (from %s)" % who.address if who is not None and who.address else "")
        return x.failure(5, "not this player's call")
    login["wzGamerTag"] = limits.clean_gamertag(login["wzGamerTag"], xuid)
    record = load_player(xuid)
    now = int(time.time())
    record.update(gamertag=login["wzGamerTag"], lastLogon=now,
                  careerLevel=login["currentCareerLevel"], logons=record.get("logons", 0) + 1)
    if caller_signed():
        signed_logon(record, now)
    keep_player(xuid, record)
    log.info("title: Logon2 %016X '%s' level %d", xuid, login["wzGamerTag"],
             login["currentCareerLevel"])
    if TEST_NOTIFICATIONS["on"] and xuid not in TEST_NOTIFICATIONS["sent"]:
        TEST_NOTIFICATIONS["sent"].add(xuid)
        for ntype, params in notifications.samples(TEST_SENDER, "Turn 10").items():
            notifications.send(xuid, ntype, params)
        market.gift_credits(xuid, 10000, "Have fun!")
        market.gift_stock_car(xuid, TEST_GIFT_CAR)
    # The sign-in's userData is the game's own copy of the player: the party lobby's [TAG] and
    # INVITE CLUB MEMBERS read the club from it, so it carries the club like GetUserData does
    # (#566: without it the game knew the club only after the car club sign's GetUserData).
    user_data = {"qwXuid": xuid, "wzGamerTag": login["wzGamerTag"],
                 "currentCareerLevel": login["currentCareerLevel"],
                 "currentBadgeId": login["currentBadgeId"],
                 "currentPlayerTitleId": login["currentPlayerTitleId"],
                 "currentXPTotal": record.get("profile", {}).get("onlineXP", 0)}
    user_data.update(clubs.clan_fields(xuid))
    return x.reply(x.UserLogon2_Results, {"responseData": {
        "isProfileValid": True, "permissions": PERMISSIONS,
        "userData": user_data,
        # The Message Center's first poll (RetrieveForUser) comes this long after the
        # sign-in; later ones after each answer's nextRetrieveSeconds.
        "notificationNonce": 1,
        "notificationPollIntervalSeconds": notifications.FIRST_POLL_SECONDS,
        "notificationCategories": notifications.CATEGORIES,
        "gameplayLogConfig": {"Enabled": False, "Throttle": bytes(26)},
        "defaultTimeoutMs": 30000, "defaultContentTimeoutMs": 60000}})


def race_multipliers(xuid, body):
    """Hopper.GetRaceMultipliers at a race's start: 1.0, or the campaign's for the players of
    an open campaign round (campaign.RACE_MULTIPLIERS, a test knob)."""
    value = 1.0
    rid = coop_ledger.LEDGER.open_round_of(xuid)
    if rid is not None and campaign.RACE_MULTIPLIERS != [1.0]:
        value = campaign.race_multiplier(rid)
        log.info("title: race multiplier %.2f for %016X (campaign round %s)", value, xuid, rid)
    return x.reply(x.HopperGetRaceMultipliers_Results, {"specialMultiplier": value})


def race_class(body, pos):
    """The car's class from the scoreData after a WriteRaceStats(Ex) head (both start with the
    submission's ScoreSubmission), or None when the call has none."""
    try:
        return x.decode(x.ScoreSubmission, body, pos)[0]["carClassId"]
    except ValueError:
        return None


def user_write_race_stats(xuid, body):
    head, pos = x.decode(x.UserWriteRaceStats_Head, body)
    stats = head["raceStats"]
    record = load_player(xuid)
    record.update(userLevel=stats["userLevel"], userXP=stats["userXP"],
                  currentCredits=stats["currentCredits"], totalWinnings=stats["totalWinnings"],
                  onlineWinnings=stats["onlineWinnings"],
                  races=record.get("races", 0) + 1, lastRace=dict(
                      {k: (v.hex() if isinstance(v, bytes) else v) for k, v in stats.items()},
                      verified=caller_trusted()))
    keep_player(xuid, record)
    log.info("title: race stats %016X: event %d hopper %d place %d/%d finished %d, level %d "
             "XP %d credits %d%s", xuid, stats["eventId"], stats["hopperId"],
             stats["userFinishPosition"], stats["maxPlaces"], stats["finished"],
             stats["userLevel"], stats["userXP"], stats["currentCredits"],
             "" if caller_trusted() else " (unverified caller)")
    if caller_trusted():  # what the player's last co-op round paid online (coop_ledger)
        coop_ledger.LEDGER.race_written(xuid, stats["onlineWinnings"])
        if not scores.unranked_mod():  # a mod of UNRANKED_MODS on: no challenge step
            objectives.race(xuid, stats, race_class(body, pos))  # daily and weekly challenges
    if stats["hopperId"] in WORLD_HOPPERS:
        world.WORLDS.result(xuid, stats["userFinishPosition"], stats["maxPlaces"],
                            stats["finished"], session=stats["sessionId"],
                            trusted=caller_trusted(), coop=stats["hopperId"] == COOP_HOPPER,
                            winnings=stats["onlineWinnings"])
    return x.reply()


PROFILE_FIELDS = ("level", "xp", "onlineXP", "onlineWristbandLevel", "numOnlineRaces",
                  "numOnlineVictories", "numRaces", "numVictories", "numCreditsEarned",
                  "onlineWinnings", "totalWinnings")


def online_profile_update_all(xuid, body):
    """The profile upload: keeps the player's levels, XP (career and online) and credits."""
    params, _ = x.decode(x.OnlineProfileUpdateAll_Params, body)
    record = load_player(xuid)
    profile = {}
    if params["playerRaceHistory"]:
        race = params["playerRaceHistory"][0]
        profile = {k: race[k] - (1 << 32) if race[k] >= 1 << 31 else race[k]
                   for k in PROFILE_FIELDS}
    if params["playerHistory"]:
        profile["credits"] = params["playerHistory"][0]["credits"]
    # Online XP lives on the server: the game takes it from Logon2 (userData.currentXPTotal)
    # and reports it back here, so the upload right after signing in carries what we gave.
    # It only grows; keep the largest.
    stored = record.get("profile", {})
    for key in ("onlineXP", "onlineWristbandLevel"):
        if key in profile:
            profile[key] = max(profile[key], stored.get(key, 0))
    # An upload carries only the tables that changed: after a Playground Games round without
    # credits won there is no playerHistory, and the stored credits read 0 (#13).
    if profile:
        profile = dict(stored, **profile)
        if profile != record.get("profile"):
            log.info("title: profile %016X: level %d, online XP %d (wristband %d), %d online "
                     "races, %d credits", xuid, profile.get("level", 0),
                     profile.get("onlineXP", 0), profile.get("onlineWristbandLevel", 0),
                     profile.get("numOnlineRaces", 0), profile.get("credits", 0))
        record.update(profile=profile, profileUpdated=int(time.time()))
        keep_player(xuid, record)
    return x.reply()


def hoppers_for(xuid):
    """The playlists offered to a player: the Co-op Festival only to games that have it, and
    only when the server has events for it (the game's database, --game-db)."""
    features = client_features(xuid) if client_features else None
    coop = features is not None and features & COOP_FEATURE and bool(campaign.available())
    return [dict(HOPPER_DEFAULTS, **h) for h in HOPPERS if coop or h["id"] != COOP_HOPPER]


def hopper_get_list(xuid, body):
    params, _ = x.decode(x.HopperGetList_Params, body)
    hoppers = hoppers_for(xuid)
    return x.reply(x.HopperGetList_Results, {
        "hopperCategories": HOPPER_CATEGORIES[:params["maxCategoryResults"]],
        "hoppers": hoppers[:params["maxHopperResults"]]})


def hopper_get_list_ex(xuid, body):
    """Title Update 4's GetList: the same playlists, none of them needing a DLC offer."""
    params, _ = x.decode(x.HopperGetList_Params, body)
    hoppers = hoppers_for(xuid)
    return x.reply(x.HopperGetListEx_Results, {
        "hopperCategories": HOPPER_CATEGORIES[:params["maxCategoryResults"]],
        "hoppers": hoppers[:params["maxHopperResults"]]})


def hopper_user_register(xuid, body):
    params, _ = x.decode(x.HopperUserRegister_Params, body)
    log.info("title: hopper %d register %016X session %s", params["hopperId"], xuid,
             params["sessionId"].hex())
    return x.reply(x.HopperUserRegister_Results, {"nextRegisterSeconds": 60})


EMPTY_ANSWER = 4096  # zero bytes after the header for methods without a handler

# Each hopper's rounds: (GameTypePreset, TrackId, laps). The game's database lists the
# races of its own default playlist in HopperRaces (1 = circuit, 2 = point to point);
# 7 is the playground game of DefaultPlaygroundHopperOptions.xml.
HOPPER_ROUNDS = {
    1: [(1, 322, 3), (2, 155, 1), (1, 107, 3), (2, 145, 1)],
    2: [(7, 317, 0)],  # unused: PLAYGROUND_ROUNDS
    # Free roam (GameOptionPresets.xml's IDS_PresetFreeRoam) from the festival (track 1101,
    # the custom game's default starting location), no end condition.
    WORLD_HOPPER: [(7, 1101, 0)],
    COOP_HOPPER: [(7, 1101, 0)],
}

# The car class of a round without one of its own: the Horizon World takes any class (-1,
# as the game's IDS_PresetFreeRoam and DefaultPlaygroundHopperOptions.xml do; 255 is not a
# class id and made the lobby accept only S-class cars, #6), the Races playlist keeps 255
# for the lobby's class vote.
ANY_CAR_CLASS = -1
RACES_CAR_CLASS = 255


GAME_OPTIONS_XML = """<GameOptions GameTypePreset="{preset}"{filter} TrackId="{track}" UseTraffic="false"
    CollisionMode="Default" MaxPlayers="{players}" MaxAIPlayers="{rivals}" NumPlayerBuckets="1"
    NumTeams="0" HorizonTimeOfDayIsRandom="true" HorizonTimeOfDay="Invalid"
    PauseTimeOfDay="false" MinRecommendedCarClass="{car_class}" MaxRecommendedCarClass="{car_class}">
  <Buckets>
    <Bucket Name="GROUP 1" CanStartEndOfRaceCountdown="1" MinPlayers="1" MaxPlayers="{players}">
      <CarRestrictions CarClassId="{car_class}"/>
    </Bucket>
  </Buckets>
  <StartingGridOptions StartType="OpenWorld" GridOrderingType="Random"/>
  <EndConditionOptions Type="{end}" NumLaps="{laps}"{time} EndRaceCounter="30.0"/>
  <ScoringOptions Type="TimeBased" BiggerIsBetter="0"/>
</GameOptions>
"""


# The Playground Games playlist (hopper 2): the game's own Infected, Cat & Mouse and King
# presets (playground_rounds.xml, from GameOptionPresets.xml), one per round.
PLAYGROUND_HOPPER = 2


def load_playground_rounds():
    import xml.etree.ElementTree as ET
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "playground_rounds.xml")
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as e:
        log.warning("playground rounds: %s", e)
        return []
    return [ET.tostring(g, encoding="unicode").strip().encode() for g in root]


PLAYGROUND_ROUNDS = load_playground_rounds()


# A Monthly Rivals time trial's options (Scoreboard.GetTimeTrials gives the hopper and
# index): a circuit (preset 1) alone.
TIME_TRIAL_XML = """<GameOptions GameTypePreset="1" GameTypeFilterType="Circuit" TrackId="{track}"
    UseTraffic="false" CollisionMode="Default" MaxPlayers="1" MaxAIPlayers="0"
    NumPlayerBuckets="1" NumTeams="0" HorizonTimeOfDayIsRandom="false" HorizonTimeOfDay="Noon"
    PauseTimeOfDay="true" MinRecommendedCarClass="255" MaxRecommendedCarClass="255">
  <Buckets>
    <Bucket Name="GROUP 1" CanStartEndOfRaceCountdown="1" MinPlayers="1" MaxPlayers="1">
      <CarRestrictions CarClassId="{cls}"/>
    </Bucket>
  </Buckets>
  <StartingGridOptions StartType="Standing" GridOrderingType="Random"/>
  <EndConditionOptions Type="NumLaps" NumLaps="{laps}" EndRaceCounter="30.0"/>
  <ScoringOptions Type="TimeBased" BiggerIsBetter="0"/>
</GameOptions>
"""


def default_round_xml(hopper, round_num):
    """The built-in round (HOPPER_ROUNDS) of a hopper as GameOptions XML bytes."""
    rounds = HOPPER_ROUNDS.get(hopper, HOPPER_ROUNDS[1])
    preset, track, laps = rounds[round_num % len(rounds)]
    players = next((h["playerCount"] for h in HOPPERS if h["id"] == hopper), 8)
    # A free roam (laps 0) has no end, or a timed one (Type "Time", seconds) in the world.
    end, time_attr = ("NumLaps", "") if laps else ("None", "")
    if hopper in WORLD_HOPPERS and WORLD_ROUND_MINUTES > 0:
        end, time_attr = "Time", ' Time="%d"' % round(WORLD_ROUND_MINUTES * 60)
    return GAME_OPTIONS_XML.format(
        preset=preset, track=track, laps=max(laps, 1), players=players,
        rivals=WORLD_FREE_ROAM_RIVALS if hopper == WORLD_HOPPER and preset == 7 else 0,
        car_class=ANY_CAR_CLASS if hopper in WORLD_HOPPERS else RACES_CAR_CLASS,
        # the custom game's Free Roam preset sets it (GameOptionPresets.xml)
        filter=' GameTypeFilterType="FreeRoam"' if preset == 7 else "",
        end=end, time=time_attr).encode()


def hopper_get_game_options(server, xuid, body):
    """A round's options as GameOptions XML (the format of the game's
    media/gametunablesettings Default*HopperOptions.xml). DATA_DIR/hoppers/<hopperId>.xml
    overrides the built-in rotation (HOPPER_ROUNDS, picked by roundNum). In the Horizon
    World the session host asks for the next round when a round starts, and again when the
    server asked it to run an event (world.py)."""
    params, _ = x.decode(x.HopperGetGameOptions_Params, body)
    hopper, round_num = params["hopperId"], params["roundNum"]
    path = os.path.join(DATA_DIR, "hoppers", "%d.xml" % hopper)
    found = server.world_of(xuid) if hopper in WORLD_HOPPERS and server else None
    # a converted world's co-op round is not the campaign's: Colorado's career (WORLD_ANSWERS)
    event_xml = world.WORLDS.next_round(*found, trusted=caller_trusted(),
                                        ledger_round=not rooms.call_world()) if found else None
    if event_xml:
        xml = event_xml
        log.info("title: hopper %d round %d for %016X: world %s event", hopper, round_num, xuid,
                 found[0].hex())
    elif os.path.isfile(path):
        with open(path, "rb") as f:
            xml = f.read()
    elif hopper == scores.TIME_TRIAL_HOPPER:
        track, laps, cls = scores.time_trial_rounds().get(round_num, scores.time_trial_rounds()[0])
        xml = TIME_TRIAL_XML.format(track=track, laps=laps, cls=cls).encode()
        log.info("title: time trial %d options for %016X: track %d laps %d class %d", round_num,
                 xuid, track, laps, cls)
    elif hopper == PLAYGROUND_HOPPER and PLAYGROUND_ROUNDS:
        # roundNum counts up by one per round from a large start (12259, 12260, ...)
        xml = PLAYGROUND_ROUNDS[round_num % len(PLAYGROUND_ROUNDS)]
        log.info("title: hopper %d round %d for %016X: playground preset %s", hopper, round_num,
                 xuid, xml.split(b'GameTypePreset="')[1].split(b'"')[0].decode())
    else:
        xml = default_round_xml(hopper, round_num)
        log.info("title: hopper %d round %d for %016X: built-in round", hopper, round_num, xuid)
    return x.reply(x.HopperGetGameOptions_Results, {"gameOptionsXml": xml})


def dlc_string_table_info(xuid, body):
    """No DLC string table (#79). The game saves the table this names to its "marketplace"
    save (marketplace:\\<Path>) and downloads it with Content.DownloadContent(Id); with the
    empty answer (Id 0, no Path) it saved a file without a name, that failed, the marketplace
    manager (0x833F4CEC) went to state 3, and its check on the way into Horizon Rally
    (sub_82753DB0) said "MARKETPLACE ERROR: There was not enough space for the marketplace
    save file". Id -1 is the game's own "none": it skips the download and the save."""
    return x.reply(A.ForzaDLCMetadataGetStringTableInfo_Results,
                   {"stringTableInfo": {"base": {"Id": -1}, "DigestId": -1}})


def gamertag_of(xuid):
    return limits.clean_gamertag(load_player(xuid).get("gamertag"), xuid)


SERVICES = {
    ("User", "Logon2"): user_logon2,
    ("User", "GetPermissionsTable"):
        lambda xuid, body: x.reply(x.UserGetPermissionsTable_Results, {"permissions": PERMISSIONS[
            :x.decode(x.UserGetPermissionsTable_Params, body)[0]["maxPermissions"]]}),
    ("User", "RetrieveOnlineCredits"):
        lambda xuid, body: x.reply(x.UserRetrieveOnlineCredits_Results, {"credit": 0}),
    ("User", "WriteRaceStats"): user_write_race_stats,
    ("User", "WriteRaceStatsEx"): user_write_race_stats,
    ("OnlineProfile", "UpdateAll"): online_profile_update_all,
    ("OnlineProfile", "UpdateAllTables"): lambda xuid, body: x.reply(),
    ("Hopper", "GetList"): hopper_get_list,
    ("Hopper", "GetListEx"): hopper_get_list_ex,  # Title Update 4
    ("Hopper", "GetSearchSettings"): hopper_get_search_settings,
    ("Hopper", "GetSessionListFilterSettings"):
        lambda xuid, body: x.reply(x.HopperGetSessionListFilterSettings_Results,
                                   {"settings": SESSION_FILTER}),
    ("Hopper", "UserRegister"): hopper_user_register,
    ("Hopper", "ReportQosData"): lambda xuid, body: x.reply(),
    ("Hopper", "ReportVoting"): lambda xuid, body: x.reply(),
    ("DLCMetadata", "GetStringTableInfo"): dlc_string_table_info,
    ("Hopper", "GetRaceMultipliers"): race_multipliers,
    **scores.services(gamertag_of),
    **market.services(gamertag_of),
    **clubs.services(),
    **notifications.services(),
    **photos.services(),
    **designs.services(),  # after photos: its calls shared with photos hand photo ids on
}


# --- Who is calling ---------------------------------------------------------------------------
# The game names the player of a call in X-UserId, which anyone can write. Our game signs each
# call with its Live identity's Ed25519 key (X-Forza-Auth, auth.py; forza-recomp
# src/kernel/live_auth.cpp), whose public key the XUID was bound to at a HELLO
# (friends.Store; the launcher's shader list upload proves itself the same way). Games
# before signed requests sent their friends key itself (X-Friends-Key, 32 hex digits), taken
# for an XUID still bound to it until --raw-key-cutoff. Addresses can't stand in for either:
# behind a tunnel (docs/configuration.md, playit.gg) every HTTP connection and every UDP datagram come
# from the tunnel agent's address, and the TCP source ports have nothing to do with the
# players' UDP ports.
#   TRUSTED     signed by the XUID's key (or its friends key, for an XUID still bound to it)
#   UNVERIFIED  an XUID with no key on record (it never signed in with a game that has one):
#               accepted for now, logged, and never taken as the player's word where it
#               matters (caller_trusted())
#   FORGED      a signature or friends key that is not the XUID's, a friends key the XUID may no
#               longer use, or neither for an XUID that has a key on record (its game always
#               signs, so a call without it is someone else's): calls that change anything are
#               refused, reads are answered
#   BUSY        a signature not checked: the server's budget for checks was spent (auth.py,
#               under load). Nothing is wrong with the call: one that changes anything gets
#               BUSY_REPLY, which the HTTP handler takes for "check it again in a moment"
#               (server.py lsp_answer); reads are answered
TRUSTED, UNVERIFIED, FORGED, BUSY = "trusted", "unverified", "forged", "busy"
BUSY_REPLY = x.failure(5, "server busy, try again")
_caller = contextvars.ContextVar("lsp_caller", default=UNVERIFIED)
_signed = contextvars.ContextVar("lsp_signed", default=False)
READ_PREFIXES = ("Get", "Search", "Download")
BANNED = "banned from this server"
# Reads by name that change state: the session host's next round (a world's event).
STATE_CHANGING = {("Hopper", "GetGameOptions")}
UNVERIFIED_LOG_SECONDS = 600
_unverified_logged = {}  # xuid -> when its last unverified call was logged


def caller_trusted():
    """The title service call being handled is signed by its player's own friends key."""
    return _caller.get() == TRUSTED


def caller_signed():
    """The title service call being handled carries a signature (X-Forza-Auth) by its player's
    own key: not a raw friends key, which a game sent in the clear to every server it used."""
    return _signed.get()


def verify_caller(server, xuid, headers, method="POST", path="", body=b""):
    """TRUSTED, UNVERIFIED, FORGED or BUSY for a call's X-UserId and its X-Forza-Auth signature
    (or the X-Friends-Key of a game before signed requests)."""
    store = server.friends.store if server is not None else None
    if not auth.bound(store, xuid):
        return UNVERIFIED
    checked = auth.check_request(store, method, path, headers, body)
    if checked is not None:
        if not checked.ok and checked.why == "busy" and checked.xuid == xuid:
            return BUSY
        return TRUSTED if checked.ok and checked.xuid == xuid else FORGED
    given = headers.get("x-friends-key")
    if given is None:
        return FORGED
    try:
        key = bytes.fromhex(given.strip())
    except ValueError:
        return FORGED
    return TRUSTED if auth.raw_key_ok(store, xuid, key, "http") else FORGED


BUILD_MAX = 64


def client_build(headers):
    """The build the game names (X-Forza-Build: "0.2.0/tu4", forza-recomp live_tcp.cpp); "" for
    a game before the header. The game's word only: rows keep it so a bad build's can be found."""
    return scores.clean_id(headers.get("x-forza-build", ""), BUILD_MAX)


def changes_state(short, method):
    return not method.startswith(READ_PREFIXES) or (short, method) in STATE_CHANGING


# --- Converted worlds (core/rooms.py) -----------------------------------------------------------
# A game in a converted world (Forza Horizon 2's or Fast & Furious's map, in a room of its own:
# the player's room plus "+fh2" or "+anthem") plays another map with other roads. Its results are
# not Colorado's: these calls are answered as the game expects for an accepted call, and nothing
# of them is kept (the handler is not run). The answer is the one the server already gives a call
# it keeps nothing of: a submission that is not a best or from a banned player (a new scoreId,
# no ghost asked for), and the empty success of the others, which the game takes as done and
# never sends again. kind: what the log line (once per session and kind) says was left out.
def _not_a_best(xuid, body):
    return x.reply(x.ScoreboardSubmitScore_Results, {"scoreId": uuid.uuid4().bytes,
                                                     "uploadFiles": False})


def _accepted(xuid, body):
    return x.reply()


WORLD_ANSWERS = {
    ("Scoreboard", "SubmitScore"): ("scores", _not_a_best),      # speed traps, zones, online XP
    ("Scoreboard", "SubmitScoreEx"): ("scores", _not_a_best),    # events and Rivals times
    ("Scoreboard", "UploadFile"): ("ghosts", _accepted),         # never asked for: a stray one
    ("Scoreboard", "NotifyRival"): ("rival messages", _accepted),
    ("Challenge", "ChallengeCompleted"): ("1000 Club medals", _accepted),
    ("User", "WriteRaceStats"): ("race stats", _accepted),       # also the challenges, co-op
    ("User", "WriteRaceStatsEx"): ("race stats", _accepted),
    ("OnlineProfile", "UpdateAll"): ("online profile (online XP)", _accepted),
}


def world_of_caller(server, xuid):
    """(world key, session, room) of the converted world the caller's game is in (the server's
    player_world, from the player's UDP sessions), or None: Colorado, or no server."""
    lookup = getattr(server, "player_world", None)
    if lookup is None or not xuid:
        return None
    try:
        found = lookup(xuid)
    except Exception:  # never fail a call over this: Colorado's, as before
        log.exception("title: the world of %016X could not be looked up", xuid)
        return None
    return found if isinstance(found, tuple) and len(found) == 3 else None


def service_call(headers, body, server=None, http_method="POST", path="/Services.Horizon/o.xtsw"):
    """bin/xtsw call -> reply body."""
    cls = headers.get("x-classname", "").split(",")[0]          # Forza.WebServices.Hopper
    short = cls.rsplit(".", 1)[-1]
    method = headers.get("x-method", "")
    try:
        xuid = int(headers.get("x-userid", "0"), 16)
    except ValueError:
        xuid = 0
    if cls.startswith("Xls.WebServices."):
        short = "Xls." + short
    elif not cls.startswith("Forza.WebServices."):
        short = None
    fn = SERVICES.get((short, method))
    if (short, method) == ("Hopper", "GetGameOptions"):  # needs the server's world sessions
        fn = lambda xuid, body: hopper_get_game_options(server, xuid, body)  # noqa: E731
    if bans.refused(xuid, "%s.%s" % (short or cls, method)):
        # The operator's ban list (core/bans.py): no sign-in, read or write of any kind. Logon2
        # fails as a forged one does, which the game shows as a server it cannot sign in to.
        return x.failure(5, BANNED)
    state = verify_caller(server, xuid, headers, http_method, path, body)
    who = auth.client()
    if state == TRUSTED and who is not None:
        # A game's connection: not closed for a newer one while it is its player's (server.py)
        who.proved, who.player, who.used = True, xuid, time.monotonic()
    if state == BUSY and changes_state(short, method):
        return BUSY_REPLY  # auth.py counted and logged it
    if state == FORGED and changes_state(short, method):
        log.warning("title: %s.%s for %016X %s: refused", cls, method, xuid,
                    "not signed by its own key" if auth.HEADER in headers or "x-friends-key"
                    in headers else "unsigned")
        return x.failure(5, "not this player's call")
    if state == UNVERIFIED and xuid:
        now = time.monotonic()
        if now - _unverified_logged.get(xuid, -UNVERIFIED_LOG_SECONDS) >= UNVERIFIED_LOG_SECONDS:
            _unverified_logged[xuid] = now
            if len(_unverified_logged) > 20000:
                _unverified_logged.clear()
            log.info("title: calls for %016X carry no signature or friends key it is bound to "
                     "(an older game, or someone else): accepted as unverified", xuid)
    if fn is None:
        log.info("title: %s.%s from %016X (%d bytes): empty answer", cls, method, xuid,
                 len(body))
        return x.reply() + bytes(EMPTY_ANSWER)
    found = world_of_caller(server, xuid)
    if found and (short, method) in WORLD_ANSWERS:
        kind, fn = WORLD_ANSWERS[(short, method)]
        rooms.left_out(kind, "%s.%s" % (short, method), found, xuid)
    token = _caller.set(state)
    signed = _signed.set(state == TRUSTED and auth.HEADER in headers)
    # rows' tags (#517), and the mods a V2 signature names (the boards, ReImagined #924)
    source = scores.set_source(state == TRUSTED, client_build(headers),
                               auth.signed_mods(headers) if state == TRUSTED else ())
    in_world = rooms.set_call(found, xuid)  # what a call that stays must not keep (rooms.py)
    try:
        return fn(xuid, body)
    except ValueError as e:  # parameters that don't parse
        log.warning("title: %s.%s: bad parameters (%s): %s", cls, method, e, body.hex())
        return x.failure(2, "bad parameters")
    finally:
        rooms.reset_call(in_world)
        scores.reset_source(source)
        _signed.reset(signed)
        _caller.reset(token)


ADMIN_TOKEN = os.environ.get("FORZA_ADMIN_TOKEN", "")
# The values the documentation shows in place of a token: never one (anyone has read them).
PLACEHOLDER_TOKENS = ("choose-a-long-random-token", "choose-another-long-random-token",
                      "choose-a-token", "<token>", "changeme")
SHORT_TOKEN = 16  # characters: shorter, the start warns
# Wrong tokens: TOKEN_FAILS from one address in TOKEN_FAIL_WINDOW s, and that address gets 403
# for every token, the right one too, until the window has passed. All the requests that come
# through the tunnel without an address of their own count as one address, so nobody outside
# can lock the operator's own (the LAN, this machine) out. Each wrong token is a warning in the
# log with its address, never the token.
#   One source is the operator's and the outside's at once: this machine, when the tunnel's
# agent runs on it and names no address (no --proxy-protocol-tcp), so that every request through
# the tunnel comes from loopback as the operator's own do. A lock there would be the outside's to
# turn on the operator. A token of SHORT_TOKEN characters or more cannot be guessed at any rate
# the server answers, so there it is taken whatever came before, and wrong ones are only counted
# and logged. A shorter one keeps the lock there too (the start says so): guessing it is the
# greater harm.
TOKEN_FAILS, TOKEN_FAIL_WINDOW = 10, 300.0
_token_fails = {}  # address -> deque of monotonic times
LOOPBACK = ("127.0.0.1", "::1")
TUNNEL, SHARED = "the tunnel", "this machine (the tunnel's agent runs on it)"


def admin_token():
    """FORZA_ADMIN_TOKEN, or "" when it is unset or one of the documentation's placeholders."""
    return "" if ADMIN_TOKEN.strip().lower() in PLACEHOLDER_TOKENS else ADMIN_TOKEN


def check_admin_token():
    """At the start: says so when the token is a placeholder (ignored) or short."""
    if ADMIN_TOKEN and not admin_token():
        log.error("FORZA_ADMIN_TOKEN is the documentation's placeholder: it is not taken as a token. "
                  "Set a long random one (openssl rand -hex 32)")
    elif ADMIN_TOKEN and len(ADMIN_TOKEN) < SHORT_TOKEN:
        log.warning("FORZA_ADMIN_TOKEN has only %d characters: set a long random one (openssl rand "
                    "-hex 32). While it is this short, wrong tokens through a tunnel agent on this "
                    "machine lock this machine's own requests out too", len(ADMIN_TOKEN))


loggable = limits.loggable  # a request's path for the log: without the value of a token=


def token_source(peer):
    """What a token is counted against: the client's address (auth.Client: the PROXY header's
    behind the tunnel; an IPv6 one by its /64), else the peer's; for a tunnelled request
    without one TUNNEL, or SHARED when the tunnel's agent is on this machine."""
    who = auth.client()
    if who is not None and who.address:
        return who.address
    ip = peer[0] if peer else "?"
    if not limits.is_trusted_proxy(ip):
        return limits.address_key(ip)
    try:
        return SHARED if ipaddress.ip_address(ip).is_loopback else TUNNEL
    except ValueError:
        return TUNNEL


def token_locked(source, now=None):
    now = time.monotonic() if now is None else now
    fails = _token_fails.get(source)
    while fails and now - fails[0] > TOKEN_FAIL_WINDOW:
        fails.popleft()
    if fails is not None and not fails:
        del _token_fails[source]
    return bool(fails) and len(fails) >= TOKEN_FAILS


def token_failed(source, what, now=None, lock=True):
    """A wrong operator token from source: counted and logged. `lock`: whether TOKEN_FAILS of
    them stop every token from it (is_admin), or only their log lines."""
    now = time.monotonic() if now is None else now
    if len(_token_fails) > 10000:
        _token_fails.clear()
    fails = _token_fails.setdefault(source, collections.deque())
    fails.append(now)
    log.warning("%s: a wrong admin token from %s%s", what, source,
                " (%d in %d s: %s for now)" % (len(fails), TOKEN_FAIL_WINDOW,
                                                "no token is taken from it" if lock
                                                else "no more of them are logged")
                if len(fails) >= TOKEN_FAILS else "")


def is_admin(peer, headers, query):
    """Operator endpoints (/gift, /notify, /broadcast, /world/event): requests from this machine, or
    carrying the FORZA_ADMIN_TOKEN (header X-Admin-Token or ?token=). A request that came
    through a reverse proxy (X-Forwarded-For / X-Real-IP) counts as remote. Wrong tokens are
    counted per address (token_failed): after TOKEN_FAILS, none is taken from it for a while."""
    given = headers.get("x-admin-token") or query.get("token", [""])[0]
    if given and admin_token():
        source = token_source(peer)
        locked = token_locked(source)
        # SHARED is the operator's own source too: a long token is taken from it all the same
        open_to_all = source == SHARED and len(admin_token()) >= SHORT_TOKEN
        if not locked or open_to_all:
            if hmac.compare_digest(given.encode(), admin_token().encode()):
                return True
            if not locked:
                token_failed(source, "operator endpoints", lock=not open_to_all)
    proxied = "x-forwarded-for" in headers or "x-real-ip" in headers or "forwarded" in headers
    # Behind a tunnel agent on this machine every internet request comes from loopback:
    # a trusted proxy's address is not "this machine", only the token admits then.
    return (bool(peer) and peer[0] in LOOPBACK and not proxied
            and not limits.is_trusted_proxy(peer[0]))


def came_through_proxy(peer, headers):
    """The request came through the tunnel agent (--trusted-proxy) or a reverse proxy."""
    return ("x-forwarded-for" in headers or "x-real-ip" in headers or "forwarded" in headers
            or bool(peer) and limits.is_trusted_proxy(peer[0]))


def is_local_admin(peer, headers):
    """is_admin for the operator endpoints that must never be used from the internet (community
    photos', videos' and the designs' moderation, community.py, videos.py and design_feed.py): the
    token only in its header (a query string ends
    up in logs and browser history), and nothing that came through the tunnel or a proxy (the
    token would cross it in plain text). From the LAN, an ssh tunnel or this machine."""
    return not came_through_proxy(peer, headers) and is_admin(peer, headers, {})


def find_player(who):
    """A player's XUID from a gamertag or a hex XUID (players who signed in here)."""
    folder = os.path.join(DATA_DIR, "players")
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if name.endswith(".json"):
            xuid = int(name[:-5], 16)
            if who.lower() in (name[:-5].lower(), load_player(xuid).get("gamertag", "").lower()):
                return xuid
    return None


def notification_params(ntype, arg):
    """A notification's parameters from operator query fields (missing ones zero)."""
    fields = dict(notifications.TYPES[ntype][1].sub)
    params = {}
    for name, value in arg.items():
        if name in fields:
            kind = fields[name].kind
            params[name] = (float(value) if kind == "F32" else value if kind in (
                "WSTR", "SYSTIME") else int(value, 0))
    return params


def broadcast_request(query):
    """GET /broadcast?type=<n>[&days=<1-30>][&field=value...] (operator only): one Message
    Center notification for every player, stored once (notifications.broadcast)."""
    arg = {k: v[0] for k, v in query.items()}
    arg.pop("token", None)
    try:
        ntype = int(arg.pop("type", ""), 0)
        days = int(arg.pop("days", notifications.KEEP_DAYS))
    except ValueError:
        return 400, "text/plain", b"bad type or days"
    if ntype not in notifications.TYPES or not 1 <= days <= notifications.KEEP_DAYS:
        return 400, "text/plain", b"unknown type or days out of range"
    try:
        nid = notifications.broadcast(ntype, notification_params(ntype, arg), days)
    except (ValueError, OverflowError) as e:
        return 400, "text/plain", str(e).encode()
    return 200, "application/json", json.dumps({"id": nid}).encode()


def broadcasts_admin(method, path):
    """GET /admin/broadcasts (the broadcasts players can still get) and POST
    /admin/broadcasts/<id>/delete (one taken back: it leaves every Message Center at the next
    poll); operator only."""
    if path == "/admin/broadcasts":
        if method != "GET":
            return 405, "text/plain", b"GET lists them, POST /admin/broadcasts/<id>/delete"
        return 200, "application/json", json.dumps({"broadcasts": notifications.broadcasts()},
                                                   indent=1).encode()
    parts = path[len("/admin/broadcasts/"):].split("/")
    if len(parts) != 2 or parts[1] != "delete" or not parts[0].isdigit():
        return 404, "text/plain", b"not found"
    if method != "POST":
        return 405, "text/plain", b"POST"
    nid = int(parts[0])
    if not notifications.delete_broadcast(nid):
        return 404, "application/json", json.dumps({"error": "no such broadcast"}).encode()
    return 200, "application/json", json.dumps({"deleted": nid}).encode()


def notify_request(query):
    """GET /notify?to=<gamertag|XUID>&type=<n>[&field=value...] (from this machine only):
    queue a Message Center notification, its parameters from the query (missing ones
    zero); type "sample" queues one of each kind."""
    arg = {k: v[0] for k, v in query.items()}
    to = find_player(arg.pop("to", ""))
    if to is None:
        return 404, "text/plain", b"no such player"
    kind = arg.pop("type", "sample")
    if kind == "sample":
        ids = [notifications.send(to, t, p)
               for t, p in notifications.samples(TEST_SENDER, "Turn 10").items()]
    else:
        ntype = int(kind, 0)
        if ntype not in notifications.TYPES:
            return 400, "text/plain", b"unknown type"
        ids = [notifications.send(to, ntype, notification_params(ntype, arg))]
    return 200, "application/json", json.dumps({"to": "%016X" % to, "ids": ids}).encode()


def gift_request(query):
    """GET /gift?to=<gamertag|XUID>&credits=<n>[&message=...] or &car=<Data_Car id> (from
    this machine only): a gift the player collects from the Message Center."""
    arg = {k: v[0] for k, v in query.items()}
    to = find_player(arg.get("to", ""))
    if to is None:
        return 404, "text/plain", b"no such player"
    try:
        if "credits" in arg:
            gid = market.gift_credits(to, int(arg["credits"]), arg.get("message", ""))
        elif "car" in arg:
            gid = market.gift_stock_car(to, int(arg["car"]))
        else:
            return 400, "text/plain", b"credits=<n> or car=<id>"
    except ValueError as e:
        return 400, "text/plain", str(e).encode()
    return 200, "application/json", json.dumps({"to": "%016X" % to, "giftId": gid}).encode()


def handle(server, method, path, headers, body, peer):
    """Returns (HTTP status, content type, body bytes), or with a fourth item: extra header
    lines."""
    if DUMP:
        dump(method, path, headers, body)
    url = urllib.parse.urlsplit(path)
    if method == "POST" and url.path.endswith("/o.xtsw"):
        log.info("LSP %s.%s (%d bytes)", headers.get("x-classname", "?").split(",")[0],
                 headers.get("x-method", "?"), len(body))
        return 200, "bin/xtsw", service_call(headers, body, server, method, path)
    if url.path == online.PATH:  # players online now, for the website (online.py): polled,
        return online.handle(server, method, WORLD_HOPPERS)  # so not in the request log
    log.info("LSP request %s %s (%d bytes)", method, loggable(path), len(body))
    if url.path.startswith("/shader-lists"):  # players' shader lists (shader_lists.py)
        answer = shader_lists.handle(server, method, path, headers, body)
        if answer is not None:
            return answer
    if url.path.startswith("/coop/"):  # co-op campaign results (coop_ledger.py)
        answer = coop_ledger.handle(server, method, path, headers, body, shader_lists.authenticate)
        if answer is not None:
            return answer
    if url.path.startswith("/challenges"):  # daily and weekly challenges (objectives.py)
        answer = objectives.handle(server, method, path, headers, body, shader_lists.authenticate)
        if answer is not None:
            return answer
    if url.path == "/servers.json":  # the signed list of servers (server_list.py, FH1 #587)
        return server_list.handle(method)
    if url.path == "/relays.json":  # the signed list of volunteer relays (relays.py, FH1 #516)
        return relays.handle(method)
    if url.path.startswith("/leaderboards"):  # public leaderboards as JSON (leaderboards.py)
        answer = leaderboards.handle(method, path)
        if answer is not None:
            return answer
    if videos.handles(url.path):  # community videos (videos.py), ahead of /community/
        return videos.handle(method, path, headers, body,
                             lambda: is_local_admin(peer, headers), media.source(peer))
    if design_feed.handles(url.path):  # designs on the website (design_feed.py)
        return design_feed.handle(method, path, headers, body,
                                  lambda: is_local_admin(peer, headers))
    if community.handles(url.path):  # community photos (community.py)
        return community.handle(method, path, headers, body,
                                lambda: is_local_admin(peer, headers), media.source(peer))
    if owners.handles(url.path):  # a player's own photo or design, from the website (owners.py)
        return owners.handle(method, path, headers, body, came_through_proxy(peer, headers))
    if url.path in ("/notify", "/gift", "/broadcast"):
        query = urllib.parse.parse_qs(url.query)
        if not is_admin(peer, headers, query):
            return 403, "text/plain", b"forbidden"
        return {"/notify": notify_request, "/gift": gift_request,
                "/broadcast": broadcast_request}[url.path](query)
    if url.path.startswith("/storage/") and method == "GET":
        data = stored_file(url.path)
        if data is not None:
            return 200, "application/octet-stream", data
    return 404, "text/plain", b"not found"
