"""Forza Live: a self-hostable Xbox LIVE stand-in for the Forza Horizon PC port.

Adapted from RecompiledHaloReach's Reach Live server (the rendezvous, relay, presence and
session core is game-agnostic). Players point the game at a server with live_server =
"host[:port]" (or FORZA_SERVER=host[:port]); tools/play.sh starts one on this machine when
none is set. Everyone connected to the same server (and room) is on one virtual network
and sees the others online (games up to v0.1.14 count them all as LIVE friends; newer ones
keep a friends list here, friends.py), and game traffic flows between them: directly
when UDP hole punching works, through this server when it doesn't. Nothing here talks to Microsoft or
Turn 10 services.

    python3 forza_live_server.py [--port 21200] [--http-port 21201]

The wire format is RecompiledHaloReach's (its docs/online_plan.md, section 5). Standard library only.
"""

import argparse
import asyncio
import contextvars
import json
import logging
import math
import os
import random
import signal
import sqlite3
import struct
import sys
import threading
import time
import _thread
import urllib.parse

from forza_live.core import auth
from forza_live.core import bans
from forza_live.competition import challenge
from forza_live.social import chat
from forza_live.world import club_world
from forza_live.content import community
from forza_live.content import design_feed
from forza_live.content import videos
from forza_live.social import discord_status
from forza_live.social import friends
from forza_live.social import notifications
from forza_live.competition import events
from forza_live.core import limits
from forza_live.core import media
from forza_live.core import rooms
from forza_live.content import online
from forza_live.title_services import lsp
from forza_live.network import proxy
from forza_live.panel import routes as panel
from forza_live.network import relay_broker
from forza_live.network import relay_node
from forza_live.competition import score_token
from forza_live.competition import scores
from forza_live.competition import stats
from forza_live.world import campaign
from forza_live.world import coop_ledger
from forza_live.world import world
from forza_live.world import world_host
from forza_live.core import durable
from forza_live.core import journal
from forza_live.core import watchdog

MAGIC = b"RLV1"
VERSION = 1

(HELLO, WELCOME, ERROR, BROADCAST, RELAY, FORWARD, PUNCH, PUNCH_ACK, DATA, BYE, LIST, PEERS,
 PRESENCE, INVITE) = range(1, 15)
MATCH_PUBLISH, MATCH_SEARCH, MATCH_RESULTS = 15, 16, 17  # matchmaking sessions
# Invites one player may send per INVITE_WINDOW seconds; the rest are dropped (#90: games up
# to v0.1.12 invited everyone in the room at once, and accepted every invite by themselves).
INVITE_LIMIT, INVITE_WINDOW = 4, 30.0
# HELLO's features byte (after the gamertag; older games send none). FEATURE_INVITE_PICK:
# the game sends invites only to players its player picked and asks before joining one
# (#90). Invites from or to a game without it are dropped.
FEATURE_INVITE_PICK = 0x01
# FEATURE_FRIENDS: the game shows the server's friends list (FRIEND messages,
# friends.py, #92) instead of everyone in the room; its signed auth block (or, from games
# before signed requests, its friends key) follows the features byte (u8 length + bytes;
# auth.py, which also adds the server's time and a challenge to the WELCOME).
FEATURE_FRIENDS = friends.FEATURE
FRIEND = friends.KIND  # 22
# FEATURE_CHAT: the game has text chat (CHAT messages, chat.py, #92).
FEATURE_CHAT = chat.FEATURE
# FEATURE_LOBBY: the game's standby records follow the lobby: its search key (a custom
# game's game type) when the host changes the setup, and, from the player the game made the
# lobby's host, the description that game gives it (#391, standby_view). Older games send
# the key and description they found the lobby with.
FEATURE_LOBBY = 0x10
# FEATURE_RELAYS: the game pings the volunteer relays and takes offers to use one for the
# players it cannot reach directly (RELAY_INFO, network/relay_broker.py, FH1 #516).
FEATURE_RELAYS = relay_broker.FEATURE_RELAYS
RELAY_INFO = relay_node.RELAY_INFO  # 27
CHAT = chat.KIND  # 23
WORLD_EVENT = 18  # server -> a Horizon World's host: end the free roam for an event
CHALLENGE = challenge.KIND  # 19: head-to-head challenges in the world (challenge.py)
STATS, STATS_ROWS = 20, 21  # Xbox LIVE stats written and read, the rows (stats.py)
# The datagrams' names, for the watchdog's lines (core/watchdog.py)
DATAGRAM_NAMES = {
    HELLO: "HELLO", BROADCAST: "BROADCAST", RELAY: "RELAY", LIST: "LIST", PRESENCE: "PRESENCE",
    INVITE: "INVITE", BYE: "BYE", MATCH_PUBLISH: "MATCH_PUBLISH", MATCH_SEARCH: "MATCH_SEARCH",
    CHALLENGE: "CHALLENGE", STATS: "STATS", FRIEND: "FRIEND", CHAT: "CHAT", events.KIND: "EVENT",
    RELAY_INFO: "RELAY_INFO", relay_node.RELAY_LINK: "RELAY_LINK",
    relay_node.RELAY_PONG: "RELAY_PONG"}
MATCH_RESULTS_BODY = 1400
MAX_MATCH_RECORD = MATCH_RESULTS_BODY - 6 - 14  # request/count, then player id/XUID/length
MATCH_RESULTS_MAX = 25  # sessions answered per search (Forza asks for up to 25)
SESSION_INFO_SIZE = 0x3C  # XSESSION_INFO: session id, host XNADDR, key-exchange key
MAX_PRESENCE_EXTRA = 1024
MAX_LOBBY_TAILS = 4096  # lobby descriptions kept for standby records (standby_view)

PEER_TIMEOUT = 30.0  # seconds without a HELLO before a peer is dropped
# A player dropped for silence whose game says HELLO again with its token and XUID gets its id
# back for this long (#140: a Steam Deck that slept, a game that was stopped): its XNADDR, the
# session it hosts and the others' view of it stay the same. At most GONE_MAX are kept.
GONE_KEEP = 12 * 3600.0
GONE_MAX = 5000
# A restarting server keeps its players (#93): registrations are written to
# DATA_DIR/live_state.json when they change, every STATE_REFRESH seconds and on shutdown,
# and loaded again if the file is at most STATE_MAX_AGE seconds old.
STATE_FILE = "live_state.json"
STATE_MAX_AGE = 600.0
STATE_REFRESH = 30.0
STATE_VERSION = 1
MAX_PAYLOAD = 1500
# Per-player limit on bytes the server sends for it (relayed datagrams; a broadcast counts
# once per recipient). Measured through the relay (#12): a game sends each peer one
# datagram a frame of about 100 bytes per car it runs (its own, and in an event its share
# of the CPU drivers), so a full world of 8 costs a player about 7 x fps x 108 bytes with
# the relay header: 106 KB/s at 144 fps, 181 KB/s at 240. Defaults to 256 KB/s with 1 MB
# bursts (--rate-limit).
RATE_LIMIT = 256 * 1024
RATE_BURST = 4 * RATE_LIMIT


def set_rate_limit(bytes_per_second):
    global RATE_LIMIT, RATE_BURST
    RATE_LIMIT, RATE_BURST = bytes_per_second, 4 * bytes_per_second
MAX_NAME = 15  # XUSER_NAME_SIZE minus the terminator
MAX_ROOM = 64
MAX_MOTD = 64  # keeps the WELCOME about as large as the HELLO that asks for it
# Limits against abuse from the internet (every datagram is untrusted). "One address" is the
# sender's (an IPv6 one's /64, limits.address_key); behind a trusted proxy (a tunnel agent) the
# one its PROXY header gave the flow (source_key). The tunnelled games without one cannot be told
# apart: with --proxy-protocol-udp they share one pool of PROXY_POOL_SHARE of --max-peers, so
# their number never fills the server. (They are the flows older than the server or than its
# first minutes, and those opened while the flows' table was full: after a restart that lost its
# state, everyone who signs in first.)
#   A UDP source is its sender's word (through the tunnel too: the agent's header repeats what
# the datagram said), and a real address is often many players'. So a place under an address is
# only held against others by a game that answered the challenge the server sent there
# (auth.answered: it is where it says, with the key of its XUID). The registrations that have
# not are its unproven ones: when the address is full, the one that has waited longest gives way
# to a newcomer that may answer (a game with signed requests), so sign-ins made in a player's
# name from elsewhere never keep that player's own game out (gives_way).
MAX_PEERS_PER_IP = 16  # registered players behind one public address (a LAN, a CGNAT)
PROXY_POOL_SHARE = 0.5
POOL = "tunnel"  # per_ip's key for them
# A game that gave way does not take another's place itself for this long: two games that
# cannot answer (an XUID linked to another installation) would take each other's for ever.
DISPLACED_HOLD = 15.0
DISPLACED_MAX = 4096
# datagrams/s and burst accepted from one address (a player in a world of 8 at 240 fps: 1680/s)
PACKETS_PER_IP = (2500, 5000)
HELLOS_PER_IP = (2, 20)  # new registrations/s and burst from one address
# What a registered game that answered its challenge changes about itself (another profile's
# XUID): a rate of its own, not its address's, which anyone who names that address can spend.
CHANGES_PER_GAME = (0.5, 10)
ERRORS_PER_IP = (2, 10)  # "not registered" replies/s and burst to one address
# ERROR codes (u8 code, u16 length, text). The game logs every one ("server error N: text") and
# says HELLO again at once after 1; it says HELLO every second anyway until it is welcomed.
#   1 not registered (an unknown address: the server restarted, or the game spoke first)
#   2 protocol version   3 server full   4 kicked or banned   5 needs event unlocks (TU4)
#   6 too many sign-ins from this address (HELLOS_PER_IP): the game's next HELLO may get in.
#     Not 1, which would make the game say HELLO again at once.
ERR_SLOW_DOWN = 6
# An address whose player was kicked or banned (a dropped game, or a refused HELLO) is kept for
# REMOVED_KEEP s, at most REMOVED_MAX of them: its game's other packets get error 4 with the
# reason, not "not registered" (which only makes it say HELLO again). Its HELLOs are checked
# afresh: a lifted ban lets it in at once.
REMOVED_KEEP = 600.0
REMOVED_MAX = 4096
# HELLO refusals (codes 2-6, malformed HELLOs) are logged at most once per address and reason
# in REFUSAL_LOG_SECONDS, for operators asked "why can't X join".
REFUSAL_LOG_SECONDS = 300.0
REFUSAL_LOG_MAX = 20000
REMOVED = {"banned": "banned from this server",  # drop() reason -> error 4 text
           "kicked by the admin": "removed by the server admin"}
# PROXY protocol v2 on UDP (--proxy-protocol-udp, proxy.py). A playit agent sends
# its header only when it opens a flow, and closes a flow at most 106 s after the player's
# last datagram (90 s, checked every 16 s). A header is believed only as the first datagram
# of an agent socket not heard for PROXY_FLOW_IDLE s, and not for PROXY_FLOW_IDLE s after
# the server started or last could not remember a socket (a flow first heard then may be
# older): never mid-flow, where it would be the player's own bytes. At most PROXY_FLOWS_MAX
# sockets are remembered (or twice --max-peers); while full, a new socket gets no address.
PROXY_FLOW_IDLE = 120.0
PROXY_FLOWS_MAX = 16384
# Flows one PROXY address may have at once besides those of its games that answered their
# challenge (the flows of games that were just restarted, of games before signed requests, and
# of whoever names the address): over it, the one opened longest ago is refused for the newest,
# which is the one a game that is starting needs. A refused flow's datagrams are dropped
# (remembered apart, at most REFUSED_FLOWS_MAX of them: an agent has fewer sockets), and every
# REFUSED_RETRY s it is tried again as its address's newest. So one address cannot fill the
# flows' table, nor get flows without an address by opening many, and flows opened in an
# address's name keep its own games' flows out no longer than they keep coming.
FLOWS_PER_ADDRESS = 4 * MAX_PEERS_PER_IP
REFUSED_FLOWS_MAX = 65536
REFUSED_RETRY = 2.0
# How a socket's first datagram began: with the agent's header alone (agents from 0.16),
# with a header in front of the payload (up to 0.15.26: every datagram has one), or with none.
FLOW_HEADER, FLOW_PREFIXED, FLOW_PLAIN = "header", "prefixed", "plain"
# Windows answers a datagram sent to a port nobody listens on any more (a game that quit) with an
# ICMP port unreachable, and the UDP socket's next receive fails with WSAECONNRESET. When that is
# the receive asyncio's proactor loop posts next, the loop stops reading the socket for good
# (proactor_events._ProactorDatagramTransport._loop_reading only reports the error): the server
# would hear no game until it restarts. SIO_UDP_CONNRESET off: such ICMP messages are dropped,
# as Linux does for an unconnected socket.
SIO_UDP_CONNRESET = 0x9800000C  # _WSAIOW(IOC_VENDOR, 12)


def ignore_port_unreachable(sock):
    """SIO_UDP_CONNRESET off for a UDP socket on Windows (nothing to do elsewhere). False when
    it could not be done."""
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        from ctypes import wintypes
        ioctl = ctypes.WinDLL("ws2_32").WSAIoctl
        ioctl.argtypes = (ctypes.c_size_t, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                          ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                          ctypes.c_void_p, ctypes.c_void_p)
        ioctl.restype = ctypes.c_int
        off, returned = wintypes.BOOL(False), wintypes.DWORD()
        return ioctl(sock.fileno(), SIO_UDP_CONNRESET, ctypes.byref(off), ctypes.sizeof(off),
                     None, 0, ctypes.byref(returned), None, None) == 0
    except (OSError, AttributeError, ValueError):
        return False


def take(buckets, key, limit, cost=1.0):
    """Token bucket per key: limit = (tokens per second, burst). False = over the limit."""
    rate, burst = limit
    now = time.monotonic()
    tokens, last = buckets.get(key, (burst, now))
    tokens = min(burst, tokens + (now - last) * rate)
    ok = tokens >= cost
    buckets[key] = (tokens - cost if ok else tokens, now)
    return ok

log = logging.getLogger("forza-live")


class Peer:
    def __init__(self, peer_id, addr, token, xuid, name, room, local):
        self.id = peer_id
        self.addr = addr  # public (ip, port) as this server sees it
        self.token = token
        self.xuid = xuid
        self.name = name
        self.room = room
        self.local = local  # (ip, port) the client reports for its LAN side
        self.proxied = False  # connected through a trusted proxy (addr is the proxy's socket)
        self.source = None  # what the per-address limits count it under (ForzaLive.source_key)
        # Behind a trusted proxy: the public (ip, port) its PROXY header gave, which other
        # players punch to; None without one (the relay carries its traffic).
        self.real_addr = None
        self.seen = time.monotonic()
        self.since = time.time()
        self.relayed_bytes = 0
        # Token bucket for what this player makes the server send (relay, broadcast).
        self.budget = RATE_BURST
        self.budget_time = time.monotonic()
        self.changes = {}  # its own rate of sign-ins as another profile (CHANGES_PER_GAME)
        # Presence, as friends see it: X_ONLINE_FRIENDSTATE flags, the joinable session
        # (an XSESSION_INFO, zeros when none) and a status line.
        self.state = 0
        self.session = bytes(SESSION_INFO_SIZE)
        self.status = ""
        self.extra = b""  # slots and QoS data of the hosted session, opaque to the server
        self.invite_times = []  # when its last invites went out (INVITE_LIMIT per INVITE_WINDOW)
        self.features = 0  # HELLO's features byte (FEATURE_*)
        self.friends_ok = False  # FEATURE_FRIENDS and its friends key owns the XUID's friends
        self.events_identity = None  # fresh HELLO proof; never restored from live_state.json
        self.chat_sessions = set()  # the session ids the game reports for chat (chat.py)
        # Matchmaking: the session it hosts and the one it is in (see ForzaLive.on_match)
        self.match = None  # (playlist key, record, since)
        self.standby = None
        self.standby_host = False


class ProxyFlow:
    """A trusted proxy's socket while PROXY protocol is on for UDP: how its first datagram
    began, when it was last heard, the public address its header gave and the (token, XUID)
    of the first game whose HELLO on it was accepted, which alone gets that address. `source`:
    the IP of the first address a header gave it, which the per-address limits count its games
    under for as long as the flow lasts (whoever says HELLO on it)."""
    __slots__ = ("mode", "seen", "public", "owner", "source")

    def __init__(self, mode, seen, public=None, owner=None):
        self.mode, self.seen, self.public, self.owner = mode, seen, public, owner
        self.source = None


def ip_to_u32(ip):
    a, b, c, d = (int(x) for x in ip.split("."))
    return a << 24 | b << 16 | c << 8 | d


def u32_to_ip(v):
    return f"{v >> 24}.{v >> 16 & 255}.{v >> 8 & 255}.{v & 255}"


class ForzaLive(asyncio.DatagramProtocol):
    def __init__(self, motd, max_peers):
        self.motd = motd.encode()[:MAX_MOTD]
        self.packet_buckets = {}  # ip -> token bucket of datagrams accepted
        self.hello_buckets = {}
        self.error_buckets = {}
        self.removed = {}  # (ip, port) -> (error 4 text, monotonic time it is forgotten)
        self.refusals_logged = {}  # (limit key, reason) -> monotonic time last logged
        self.per_ip = {}  # source_key's address (POOL for a tunnelled game without one) -> registered peers
        self.max_peers = max_peers
        self.epoch = random.randrange(1, 0x10000)  # changes when the server restarts
        self.peers = {}  # id -> Peer
        self.by_addr = {}  # (ip, port) -> Peer
        self.next_id = random.randrange(1, 0x1000)
        self.transport = None
        self.handling = None  # the type of the datagram being handled, for the watchdog
        self.started = time.time()
        self.relayed_packets = 0
        self.http_port = 0  # TCP port of the title servers, told to clients; 0 = none
        # The same port as a tunnel publishes it (it differs from --http-port): told to
        # players that arrive through a trusted proxy.
        self.proxy_http_port = 0
        self.invites = True  # deliver game invites (--no-invites: log and drop them)
        self.dropped_packets = 0  # over a player's rate limit
        # PROXY protocol v2 from the trusted proxies, off unless the operator turned it on
        # with the tunnel's setting (--proxy-protocol-udp / -tcp): the server never guesses.
        self.proxy_udp = self.proxy_tcp = False
        self.proxy_flows = {}  # (ip, port) of the agent's socket -> ProxyFlow
        self.proxy_flows_max = max(PROXY_FLOWS_MAX, 2 * max_peers)
        self.address_flows = {}  # PROXY address (IP) -> {agent socket: None} of its flows, oldest first
        # agent socket of a flow its address had no room for -> [last heard, when refused, the flow]
        self.refused_flows = {}
        self.displaced = {}  # token of a game that gave way (gives_way) -> monotonic time
        # Until then a socket heard for the first time may be mid-flow (older than this
        # server, or not remembered while the flows were full): its header is not taken.
        self.proxy_unsure_until = time.monotonic() + PROXY_FLOW_IDLE
        self.proxy_stats = {"udp_headers": 0, "http_headers": 0, "rejected": 0}
        self.proxy_told = set()  # the one-time log lines of proxy said already
        self.state_path = None  # where registrations are kept across a restart (#93)
        self.state_dirty = False
        self.state_saved = 0.0  # monotonic time of the last write
        self.restored = set()  # ids of players loaded from the state file, not heard from yet
        self.gone = {}  # token -> (id, xuid, monotonic time): players dropped for silence
        self.friends = friends.Friends(self)
        self.chat = chat.Chat(self, self.friends.store)
        self.events = events.Events(self)
        self.chat.commands = self.chat_command
        self.world_keys = {}  # world session id -> its playlist (lsp.WORLD_HOPPERS)
        # XUID -> (world key, token, room, monotonic time) of its last converted world session
        # that left (player_world, rooms.LEFT_KEEP)
        self.left_worlds = {}
        # session id -> (search key, record after the slots, monotonic time): the newest
        # description of a lobby from its host (op 1) or the game's host (op 4) (#391)
        self.lobby_tails = {}
        lsp.client_features = self.features_of
        self.challenges = challenge.Challenges(self.challenge_send, self.world_of_peer,
                                               lambda pid: getattr(self.peers.get(pid), "name", None))
        # Volunteer relays (FH1 #516): off until the operator lists one (core/relays.py)
        self.relays = relay_broker.RelayBroker(self, rate=lambda: RATE_LIMIT)
        # A ban (core/bans.py) drops the banned player's games at once.
        bans.listen(self.on_ban)

    @staticmethod
    def limit_key(addr):
        """What the rates of datagrams, error replies and logged refusals count: the IP, but
        for a trusted proxy (one address for all the players behind it) the IP and port, i.e.
        each tunnelled player's flow."""
        return addr if limits.is_trusted_proxy(addr[0]) else limits.address_key(addr[0])

    def source_key(self, addr):
        """What a game's players-per-address cap, sign-in rate, first-use bindings and
        signature checks count: its address, a string. Behind a trusted proxy the address its
        flow's PROXY header gave, or without one the agent's socket, a tuple: no address of
        its own (the pool)."""
        if not limits.is_trusted_proxy(addr[0]):
            return limits.address_key(addr[0])
        flow = self.proxy_flows.get(addr) if self.proxy_udp else None
        return flow.source if flow is not None and flow.source else addr

    @property
    def flow_sources(self):
        """PROXY address -> how many flows it has."""
        return {ip: len(flows) for ip, flows in self.address_flows.items()}

    @property
    def pool_cap(self):
        """The most tunnelled players without an address, or None for no cap: a tunnel that
        sends no PROXY headers (no --proxy-protocol-udp) names nobody's, and its players are
        limited as before, by --max-peers alone."""
        if not self.proxy_udp:
            return None
        return max(MAX_PEERS_PER_IP, int(self.max_peers * PROXY_POOL_SHARE))

    def room_for(self, key):
        """Whether another player may register under source_key's key."""
        if isinstance(key, tuple):
            cap = self.pool_cap
            return cap is None or self.per_ip.get(POOL, 0) < cap
        return self.per_ip.get(key, 0) < MAX_PEERS_PER_IP

    def gives_way(self, key, token, features, slot):
        """The registration under `key` that gives way to a newcomer there when there is no
        room, or None for none. Only to a game that may answer its challenge (signed requests:
        the friends feature, and no raw key in its slot), and never one that answered its own
        (auth.answered): of the others, the one registered longest ago. A game that gave way
        itself waits DISPLACED_HOLD before it takes a place this way."""
        if not features & FEATURE_FRIENDS or len(slot) == auth.KEY_SIZE:
            return None
        if time.monotonic() - self.displaced.get(token, float("-inf")) < DISPLACED_HOLD:
            return None
        pool = isinstance(key, tuple)
        found = None
        for p in self.peers.values():
            if ((isinstance(p.source, tuple) if pool else p.source == key) and not auth.answered(p)
                    and (found is None or p.since < found.since)):
                found = p
        return found

    def displace(self, peer):
        """Drops a registration that gives way (gives_way). Its game is told "not registered"
        at its next datagram and says HELLO again."""
        self.displaced.pop(peer.token, None)
        self.displaced[peer.token] = time.monotonic()
        while len(self.displaced) > DISPLACED_MAX:
            del self.displaced[next(iter(self.displaced))]  # the oldest
        self.drop(peer, "gave way to a newer game at its address")

    def may_sign_in(self, key, peer=None):
        """Whether a sign-in under `key` is within its rate: the address's (HELLOS_PER_IP), or
        for a registered game that answered its challenge its own (CHANGES_PER_GAME)."""
        if peer is not None and auth.answered(peer):
            return take(peer.changes, 0, CHANGES_PER_GAME)
        return take(self.hello_buckets, key, HELLOS_PER_IP)

    def count(self, peer, key):
        """Counts the peer under key (and no longer under what it was counted)."""
        self.uncount(peer)
        peer.source = key
        k = POOL if isinstance(key, tuple) else key
        self.per_ip[k] = self.per_ip.get(k, 0) + 1

    def uncount(self, peer):
        if peer.source is None:
            return
        k = POOL if isinstance(peer.source, tuple) else peer.source
        left = self.per_ip.get(k, 1) - 1
        if left > 0:
            self.per_ip[k] = left
        else:
            self.per_ip.pop(k, None)
        peer.source = None

    def connection_made(self, transport):
        self.transport = transport

    def send(self, addr, kind, body=b""):
        self.transport.sendto(MAGIC + bytes([kind]) + body, addr)

    def error(self, addr, code, message):
        text = message.encode()
        self.send(addr, ERROR, struct.pack(">BH", code, len(text)) + text)

    def take_error(self, addr):
        """Whether an error reply to addr is within ERRORS_PER_IP (its source may be forged)."""
        return take(self.error_buckets, self.limit_key(addr), ERRORS_PER_IP)

    def tell_refusal(self, addr, reason, detail, xuid=None, name=None):
        """Logs a refused HELLO at info, at most once per address and reason in
        REFUSAL_LOG_SECONDS."""
        now = time.monotonic()
        key = (self.limit_key(addr), reason)
        if now - self.refusals_logged.get(key, -REFUSAL_LOG_SECONDS) < REFUSAL_LOG_SECONDS:
            return
        if len(self.refusals_logged) >= REFUSAL_LOG_MAX:
            self.refusals_logged.clear()
        self.refusals_logged[key] = now
        who = " xuid %016X %r" % (xuid, name) if xuid is not None else ""
        log.info("refused HELLO from %s:%d%s: %s", addr[0], addr[1], who, detail)

    def refuse(self, addr, code, message, xuid, name):
        """A HELLO refused with an error (rate limited: the sender's address may be forged),
        logged (tell_refusal). Error 4 remembers the address (removed_from)."""
        self.tell_refusal(addr, code, "%s (error %d)" % (message, code), xuid, name)
        if code == 4:
            self.remember_removed(addr, message)
        if self.take_error(addr):
            self.error(addr, code, message)

    def remember_removed(self, addr, message):
        now = time.monotonic()
        self.removed.pop(addr, None)
        self.removed[addr] = (message, now + REMOVED_KEEP)
        while self.removed:
            oldest, (_, until) = next(iter(self.removed.items()))
            if until > now and len(self.removed) <= REMOVED_MAX:
                break
            del self.removed[oldest]

    def removed_from(self, addr):
        """Why the player at addr was kicked or banned in the last REMOVED_KEEP s, or None."""
        entry = self.removed.get(addr)
        if entry is None:
            return None
        if entry[1] <= time.monotonic():
            del self.removed[addr]
            return None
        return entry[0]

    def datagram_received(self, data, addr):
        """handle_datagram, timed by the watchdog (core/watchdog.py): a datagram that held the
        loop over its limit is in the log with its type and its player."""
        began = watchdog.clock()
        self.handling = None
        try:
            self.handle_datagram(data, addr)
        finally:
            took = watchdog.clock() - began
            if took > watchdog.LIMIT:
                self.slow_datagram(addr, began, took)

    def slow_datagram(self, addr, began, took):
        """The watchdog's line of a datagram that held the loop: never raises into the datagram's
        handling, whatever went wrong in it."""
        try:
            kind = self.handling
            peer = self.by_addr.get(addr)
            watchdog.WATCH.report(
                watchdog.DATAGRAM,
                "?" if kind is None else DATAGRAM_NAMES.get(kind, "type %d" % kind),
                None if peer is None else "#%d %r" % (peer.id, peer.name), began, took)
        except Exception:  # noqa: BLE001 - the watchdog never costs a datagram
            log.debug("loop: the watchdog's datagram report failed", exc_info=True)

    def handle_datagram(self, data, addr):
        if self.proxy_udp and limits.is_trusted_proxy(addr[0]):
            # the tunnel agent's socket of one player's flow: every datagram, its header
            # too, counts against the flow's rate
            if not take(self.packet_buckets, addr, PACKETS_PER_IP):
                self.dropped_packets += 1
                return
            data = self.proxy_datagram(data, addr)
            if len(data) < 5 or data[:4] != MAGIC or len(data) > 2048:
                return
        else:
            if len(data) < 5 or data[:4] != MAGIC or len(data) > 2048:
                return
            if not take(self.packet_buckets, self.limit_key(addr), PACKETS_PER_IP):
                self.dropped_packets += 1
                return
        self.handling = kind = data[4]
        body = data[5:]
        try:
            if kind == HELLO:
                self.on_hello(body, addr)
                return
            if kind == relay_node.RELAY_LINK:  # a volunteer relay's link (relay_broker.py)
                self.relays.on_link(body, addr)
                return
            if kind == relay_node.RELAY_PONG:  # a relay answers this server's probe
                self.relays.on_pong(body, addr)
                return
            peer = self.by_addr.get(addr)
            if peer is None:
                # Unknown sender (e.g. the server restarted): ask it to register again, or tell
                # a kicked or banned player why it is not (rate limited: the sender's address
                # may be forged).
                removed = self.removed_from(addr)
                if take(self.error_buckets, self.limit_key(addr), ERRORS_PER_IP):
                    if removed is not None:
                        self.error(addr, 4, removed)
                    else:
                        self.error(addr, 1, "not registered")
                return
            if peer.xuid in bans.cached():  # banned while online (core/bans.py): nothing more
                self.drop(peer, "banned")
                if self.take_error(addr):
                    self.error(addr, 4, REMOVED["banned"])
                return
            peer.seen = time.monotonic()
            self.restored.discard(peer.id)
            if kind == BROADCAST:
                self.on_broadcast(peer, body)
            elif kind == RELAY:
                self.on_relay(peer, body)
            elif kind == LIST:
                self.on_list(peer, addr)
            elif kind == PRESENCE:
                self.on_presence(peer, body)
            elif kind == INVITE:
                self.on_invite(peer, body)
            elif kind == BYE:
                self.drop(peer, "left")
            elif kind in (MATCH_PUBLISH, MATCH_SEARCH):
                before = (peer.match, peer.standby, peer.standby_host)
                self.on_match(peer, kind, body)
                if (peer.match, peer.standby, peer.standby_host) != before:
                    self.state_dirty = True
            elif kind == CHALLENGE and body:
                self.challenges.on_message(peer.id, body)
            elif kind == STATS and body:
                self.on_stats(peer, body)
            elif kind == FRIEND and body:
                self.friends.on_message(peer, body)
            elif kind == CHAT and body:
                self.chat.on_message(peer, body)
            elif kind == events.KIND:
                self.events.on_message(peer, body)
            elif kind == RELAY_INFO and body:
                self.relays.on_info(peer, body)
        except Exception as e:  # a malformed datagram must never end the server
            log.debug("bad packet from %s: %r", addr, e)

    # --- PROXY protocol v2 from the tunnel agent (--proxy-protocol-udp, proxy.py) ---
    # A trusted proxy's flow whose header named its player's public address gives that
    # address to the first game that says HELLO on it, in WELCOME, and to the others in
    # forward_header, as for a player connecting directly: they punch to it, and the relay
    # stays the fallback. A flow without a header (one older than the tunnel's setting or
    # than this server) is relayed as before. The flow's games are counted under the header's
    # address for the players-per-address cap and the sign-in rate (source_key); the rates of
    # datagrams and error replies stay those of the agent's socket (limit_key).

    def tell_once(self, what, message):
        if what not in self.proxy_told:
            self.proxy_told.add(what)
            log.info("%s", message)

    def refuse_header(self, what, message):
        self.proxy_stats["rejected"] += 1
        self.tell_once(what, "proxy protocol: " + message)

    def proxy_datagram(self, data, addr):
        """A datagram from a trusted proxy: learns its flow's player from the agent's header
        and returns what is left to handle (b"" for nothing)."""
        now = time.monotonic()
        refused = self.refused_flows.get(addr)
        if refused is not None:  # a flow its address had no room for (refuse_flow)
            heard, since, flow = refused
            refused[0] = now
            if now - heard > PROXY_FLOW_IDLE:
                del self.refused_flows[addr]  # the agent closed that flow: this is a new one
            elif now - since < REFUSED_RETRY:
                return b""  # nothing of it for now
            elif len(self.proxy_flows) >= self.proxy_flows_max and not self.expire_proxy_flows(now):
                refused[1] = now  # no room to remember it: later
                return b""
            else:  # tried again, as its address's newest flow: as it was, mid-flow
                del self.refused_flows[addr]
                self.proxy_flows[addr] = flow
                ip, flow.source, flow.seen = flow.source, None, now
                self.admit_flow(addr, flow, ip)
        flow = self.proxy_flows.get(addr)
        if flow is not None and now - flow.seen > PROXY_FLOW_IDLE:
            self.forget_flow(addr)  # the agent closed that flow: this is a new one
            flow = None
        header = data.startswith(proxy.SIGNATURE)
        if flow is not None:
            flow.seen = now
            if flow.mode == FLOW_PREFIXED and header:  # the agent's header leads each datagram
                return self.take_header(data, addr, flow)
            if header:  # mid-flow: a player's own bytes (the agent's header came first, if any)
                self.refuse_header("mid-flow", "ignored a PROXY header in the middle of a flow "
                                   "(a player's own bytes)")
                return b""
            return data
        if len(self.proxy_flows) >= self.proxy_flows_max and not self.expire_proxy_flows(now):
            # full: not remembered, so its later datagrams will look like a first one
            self.proxy_unsure_until = now + PROXY_FLOW_IDLE
            if header:
                self.refuse_header("full", "refused a PROXY header: too many flows to remember")
                return b""
            return data
        if not header:
            self.proxy_flows[addr] = ProxyFlow(FLOW_PLAIN, now)
            return data
        if now <= self.proxy_unsure_until:
            # the flow may be older than this server (its header went to the one before):
            # its first datagram here need not be the agent's
            self.refuse_header("early", "refused PROXY headers of flows first heard in the "
                               "server's first %d s or after it was full (they may be older "
                               "than it knows): those are relayed" % PROXY_FLOW_IDLE)
            self.proxy_flows[addr] = ProxyFlow(FLOW_PLAIN, now)
            return b""
        flow = self.proxy_flows[addr] = ProxyFlow(FLOW_HEADER, now)
        rest = self.take_header(data, addr, flow)
        if rest:
            flow.mode = FLOW_PREFIXED
        return rest

    def take_header(self, data, addr, flow):
        """The agent's header in front of data: the flow's address; the bytes after it."""
        try:
            source, rest = proxy.parse(data, proxy.DGRAM)
        except (ValueError, struct.error):
            self.refuse_header("bad udp", "ignored a malformed PROXY header from the tunnel agent")
            if flow.mode == FLOW_HEADER:
                flow.mode = FLOW_PLAIN
            self.set_flow_public(addr, flow, None)
            return b""
        self.proxy_stats["udp_headers"] += 1
        self.tell_once("udp", "proxy protocol: the tunnel agent sends PROXY v2 headers on UDP; "
                       "its new flows' players get their public address")
        public = proxy.client_address(source, ipv4=True)
        if public and flow.source is None:  # the flow's first address: what its limits count
            self.admit_flow(addr, flow, public[0])
        if flow.mode == FLOW_PREFIXED:
            # A restored legacy socket may now carry a newer agent's raw client bytes.
            # Repeated legacy headers may confirm the first address, never replace it.
            if public != flow.public:
                self.refuse_header("changed udp", "dropped an address changed within a legacy "
                                   "flow; its traffic is relayed until a fresh flow")
                public = None
            if not rest:  # a valid standalone header: the newer agent's header-once format
                flow.mode = FLOW_HEADER
                self.state_dirty = True
        self.set_flow_public(addr, flow, public)
        return rest

    def admit_flow(self, addr, flow, ip):
        """Counts the flow from addr under the PROXY address `ip`. Over FLOWS_PER_ADDRESS flows
        there without a game that answered its challenge, the one of them opened longest ago
        is refused for it (refuse_flow)."""
        flows = self.address_flows.setdefault(ip, {})
        if len(flows) >= FLOWS_PER_ADDRESS:
            unproven = [a for a in flows if not self.flow_proven(a)]
            if len(unproven) >= FLOWS_PER_ADDRESS:
                self.refuse_flow(unproven[0])
                flows = self.address_flows.setdefault(ip, {})
        flow.source = ip
        flows[addr] = None

    def flow_proven(self, addr):
        """The game registered on the flow from addr answered its challenge (auth.answered)."""
        peer = self.by_addr.get(addr)
        return peer is not None and auth.answered(peer)

    def refuse_flow(self, addr):
        """The flow from addr gives way to a newer one of its address: forgotten as a flow and
        remembered as refused, with what it was (proxy_datagram drops its datagrams, and tries
        it again later). Its game's registration ends by itself, unheard."""
        now = time.monotonic()
        flow = self.proxy_flows.get(addr)
        self.forget_flow(addr)
        if flow is None:
            return
        if len(self.refused_flows) >= REFUSED_FLOWS_MAX:
            for a in [a for a, r in self.refused_flows.items() if now - r[0] > PROXY_FLOW_IDLE]:
                del self.refused_flows[a]
        if len(self.refused_flows) < REFUSED_FLOWS_MAX:
            self.refused_flows[addr] = [now, now, flow]
        self.refuse_header("flows", "an address has more than %d flows without a signed-in game: "
                           "the oldest of them are refused for the newest (their datagrams are "
                           "dropped, and they are tried again every %d s)"
                           % (FLOWS_PER_ADDRESS, REFUSED_RETRY))

    def set_flow_public(self, addr, flow, public):
        """The address of the flow from addr; a new one belongs to the next game that says
        HELLO on it. A registered player keeps it only if it is that flow's owner."""
        if public != flow.public:
            flow.public, flow.owner = public, None
        peer = self.by_addr.get(addr)
        if peer is not None and peer.proxied:
            real = flow.public if flow.owner == (peer.token, peer.xuid) else None
            if peer.real_addr != real:
                peer.real_addr = real
                self.state_dirty = True

    def flow_public(self, addr, identity):
        """(the flow from addr, the public address a HELLO of identity (token, XUID) may have
        from it). The first game whose HELLO is accepted owns the address (on_hello claims
        it); another one (the socket reused without a header) gets none, and the flow loses
        it. Nothing either while addr is no longer a trusted proxy."""
        flow = self.proxy_flows.get(addr) if self.proxy_udp else None
        if flow is None:
            return None, None
        if not limits.is_trusted_proxy(addr[0]):
            self.forget_flow(addr)
            return None, None
        if flow.owner is not None and flow.owner != identity:
            flow.public = flow.owner = None
            self.tell_once("owner", "proxy protocol: another game said HELLO on a flow without "
                           "a new header: its address is dropped, the flow is relayed")
        return flow, flow.public

    def forget_flow(self, addr):
        """Removes the flow from addr, and from the count of its address's flows."""
        flow = self.proxy_flows.pop(addr, None)
        if flow is not None and flow.source:
            flows = self.address_flows.get(flow.source)
            if flows is not None:
                flows.pop(addr, None)
                if not flows:
                    del self.address_flows[flow.source]

    def expire_proxy_flows(self, now):
        """Forgets the agent's sockets not heard for PROXY_FLOW_IDLE s (the agent closed those
        flows). True when there is room for another."""
        for addr in [a for a, f in self.proxy_flows.items() if now - f.seen > PROXY_FLOW_IDLE]:
            self.forget_flow(addr)
        for addr in [a for a, r in self.refused_flows.items() if now - r[0] > PROXY_FLOW_IDLE]:
            del self.refused_flows[addr]
        return len(self.proxy_flows) < self.proxy_flows_max

    def public_of(self, peer):
        """The (ip, port) other players punch to: the player's as this server sees it, or
        behind a trusted proxy the one its PROXY header gave (None without one, or once its
        agent is no longer a trusted proxy)."""
        if peer.proxied:
            if peer.real_addr and limits.is_trusted_proxy(peer.addr[0]):
                return peer.real_addr
            return None
        return peer.addr

    def on_hello(self, body, addr):
        try:
            version, token, xuid, local_ip, local_port = struct.unpack_from(">HQQIH", body, 0)
            pos = 24
            room_len = body[pos]
            room = body[pos + 1:pos + 1 + room_len].decode("utf-8", "replace")[:MAX_ROOM]
            pos += 1 + room_len
            name_len = body[pos]
            name = limits.clean_gamertag(body[pos + 1:pos + 1 + name_len].decode("utf-8", "replace"),
                                         xuid)
            pos += 1 + name_len
        except (struct.error, IndexError):
            self.tell_refusal(addr, "malformed", "malformed (%d bytes)" % len(body))
            return
        features = body[pos] if pos < len(body) else 0
        signed = body[:pos + 1]  # what a HELLO's signature covers (auth.py)
        friend_key = b""  # after the features byte: u8 length + an auth block or the friends key
        if pos + 1 < len(body):
            friend_key = body[pos + 2:pos + 2 + body[pos + 1]]
        if version != VERSION:
            self.tell_refusal(addr, 2, "server speaks protocol %d, client %d (error 2)"
                              % (VERSION, version), xuid, name)
            self.error(addr, 2, f"server speaks protocol {VERSION}, client {version}")
            return
        if self.events.required and not features & events.FEATURE:
            self.tell_refusal(addr, 5, "no event-unlock support (error 5)", xuid, name)
            self.error(addr, 5, "this server requires event-unlock support (TU4)")
            return
        if self.chat.banned(xuid):  # /admin/kick
            self.refuse(addr, 4, REMOVED["kicked by the admin"], xuid, name)
            return
        if bans.banned(xuid):  # the operator's ban list (core/bans.py): no sign-in at all
            peer = self.by_addr.get(addr)
            if peer is not None:
                self.drop(peer, "banned")
            self.refuse(addr, 4, REMOVED["banned"], xuid, name)
            return
        flow, real = self.flow_public(addr, (token, xuid))  # PROXY protocol: its flow's address
        peer = self.by_addr.get(addr)
        if peer is not None and peer.token != token:
            self.drop(peer, "restarted")  # same address, new game process
            peer = None
        if peer is None:
            peer = self.rebind_restored(addr, token, xuid)
        new = peer is None
        key = self.source_key(addr)  # the player's own address, behind a tunnel too
        if peer is not None and (peer.xuid != xuid or peer.source != key):
            # A registered game that names another XUID (another profile), or is another
            # address's now, registers again as far as the limits go: within its address's
            # players and the sign-in rate (its own once it answered its challenge, else its
            # address's). So one registration is one XUID at a time, at a price.
            other = None
            if peer.source != key and not self.room_for(key):
                other = self.gives_way(key, token, features, friend_key)
                if other is None or other is peer:
                    self.refuse(addr, 3, "server full", xuid, name)
                    return
            if not self.may_sign_in(key, peer):
                self.refuse(addr, ERR_SLOW_DOWN,
                            "too many sign-ins from this address, trying again", xuid, name)
                return
            if other is not None:
                self.displace(other)
            self.count(peer, key)
        if peer is None:
            proxied = limits.is_trusted_proxy(addr[0])
            other = None
            if not self.room_for(key):  # its address is full: an unproven one may give way
                other = self.gives_way(key, token, features, friend_key)
            if other is None and (len(self.peers) >= self.max_peers or not self.room_for(key)):
                self.refuse(addr, 3, "server full", xuid, name)
                return
            if not self.may_sign_in(key):
                self.refuse(addr, ERR_SLOW_DOWN,
                            "too many sign-ins from this address, trying again", xuid, name)
                return
            if other is not None:
                self.displace(other)
            back = self.take_gone(token, xuid)
            if back is None:
                reserved = {pid for pid, _, _ in self.gone.values()}
                while self.next_id in self.peers or self.next_id == 0 or self.next_id in reserved:
                    self.next_id = (self.next_id + 1) & 0xFFFFFF
            peer = Peer(back if back is not None else self.next_id, addr, token, xuid, name, room,
                        (local_ip, local_port))
            if back is None:
                self.next_id = (self.next_id + 1) & 0xFFFFFF
            peer.proxied = proxied
            self.peers[peer.id] = peer
            self.by_addr[addr] = peer
            self.count(peer, key)
            self.state_dirty = True
            log.info("%s  #%d %r xuid %016X room %r from %s:%d (lan %s:%d)%s",
                     "join" if back is None else "back", peer.id, name, xuid, room, addr[0],
                     addr[1], u32_to_ip(local_ip), local_port,
                     (" via proxy, public address from PROXY" if real else " via proxy")
                     if proxied else "")
        if real is not None and flow.owner is None:  # accepted: the flow's address is its own
            flow.owner = (token, xuid)
            self.state_dirty = True
        peer.seen = time.monotonic()
        self.restored.discard(peer.id)
        self.removed.pop(addr, None)  # signed in again: its packets are its own now
        if peer.proxied and peer.real_addr != real:
            peer.real_addr = real
            self.state_dirty = True
        if ((peer.name, peer.xuid, peer.room, peer.local, peer.features) !=
                (name, xuid, room, (local_ip, local_port), features)):
            self.state_dirty = True
        was_ok = peer.friends_ok
        if (peer.xuid, peer.name) != (xuid, name):
            # What the peer proved (friends, chat, events) was for the XUID and gamertag it had:
            # nothing of it is left before it takes others, which this HELLO proves or not.
            peer.friends_ok, peer.events_identity, peer.auth_proved = False, None, None
        peer.name, peer.xuid, peer.room, peer.local = name, xuid, room, (local_ip, local_port)
        peer.features = features
        self.friends.hello(peer, friend_key, signed)
        peer.events_identity = (peer.xuid, self.events.credential(peer)) if peer.friends_ok else None
        if peer.friends_ok != was_ok:
            self.state_dirty = True
        if new:
            self.friends.came_or_went(peer.xuid)
        # Behind a proxy the observed address is the proxy's local socket: report the public
        # address the player's PROXY header gave, or none (0.0.0.0:0), as in forward_header.
        public = self.public_of(peer)
        public = (ip_to_u32(public[0]), public[1]) if public else (0, 0)
        body = struct.pack(">IHIHH", peer.id, self.epoch, *public, len(self.motd))
        http_port = self.proxy_http_port if peer.proxied and self.proxy_http_port else self.http_port
        welcome = body + self.motd + struct.pack(">H", http_port)
        if peer.features & events.FEATURE:
            welcome += bytes([self.events.required])
        welcome += auth.welcome(self.friends.store, peer)  # last: signed requests (auth.py)
        self.send(addr, WELCOME, welcome)
        self.events.hello(peer)
        self.relays.hello(peer)

    def forward_header(self, src):
        """Who a forwarded datagram is from, with the addresses other players punch to. A
        player behind a trusted proxy has the public address its PROXY header gave, or none
        (its observed address is the proxy's socket, useless to others): clients punch only
        toward a nonzero public address, so they keep using the server relay for it."""
        public = self.public_of(src)
        if public is None:
            return struct.pack(">IIHIH", src.id, 0, 0, 0, 0)
        return struct.pack(">IIHIH", src.id, ip_to_u32(public[0]), public[1], src.local[0],
                           src.local[1])

    def room_peers(self, src):
        return [p for p in self.peers.values() if p.room == src.room and p is not src]

    def spend(self, peer, nbytes):
        """Takes nbytes from the player's budget; False (drop it) when over the limit."""
        now = time.monotonic()
        peer.budget = min(RATE_BURST, peer.budget + (now - peer.budget_time) * RATE_LIMIT)
        peer.budget_time = now
        if peer.budget < nbytes:
            self.dropped_packets += 1
            return False
        peer.budget -= nbytes
        return True

    def on_broadcast(self, src, body):
        if len(body) < 4 or len(body) - 4 > MAX_PAYLOAD:
            return
        if not self.spend(src, len(body) * max(1, len(self.room_peers(src)))):
            return
        packet = self.forward_header(src) + body
        for peer in self.room_peers(src):
            self.send(peer.addr, FORWARD, packet)

    def on_relay(self, src, body):
        if len(body) < 8 or len(body) - 8 > MAX_PAYLOAD:
            return
        if not self.spend(src, len(body)):
            return
        (dst_id,) = struct.unpack_from(">I", body, 0)
        dst = self.peers.get(dst_id)
        if dst is None or dst.room != src.room:
            return
        src.relayed_bytes += len(body) - 8
        self.relayed_packets += 1
        self.send(dst.addr, FORWARD, self.forward_header(src) + body[4:])
        self.relays.note_relayed(src, dst)  # a pair that cannot connect directly (FH1 #516)

    def on_presence(self, peer, body):
        """State u32, XSESSION_INFO, status (u8 length + UTF-8), then optional bytes the
        clients define (session slots, QoS data), passed on as they are."""
        (state,) = struct.unpack_from(">I", body, 0)
        session = body[4:4 + SESSION_INFO_SIZE]
        status_len = body[4 + SESSION_INFO_SIZE]
        end = 5 + SESSION_INFO_SIZE + status_len
        status = body[5 + SESSION_INFO_SIZE:end].decode()
        extra = body[end:end + MAX_PRESENCE_EXTRA]
        if len(session) != SESSION_INFO_SIZE:
            return
        if (state, session, status, extra) != (peer.state, peer.session, peer.status, peer.extra):
            self.state_dirty = True
        if (state, session, status) != (peer.state, peer.session, peer.status):
            log.info("presence #%d %r state %08X session %s %r", peer.id, peer.name, state,
                     session[:8].hex(), status)
        peer.state, peer.session, peer.status, peer.extra = state, session, status, extra

    def on_invite(self, src, body):
        """A game invite: target XUID u64 + the inviter's XSESSION_INFO. Delivered to
        that player in the same room as: inviter id u32, inviter XUID u64, gamertag
        (u8 length + UTF-8), XSESSION_INFO."""
        (target,) = struct.unpack_from(">Q", body, 0)
        session = body[8:8 + SESSION_INFO_SIZE]
        if len(session) != SESSION_INFO_SIZE:
            return
        name = src.name.encode()
        for peer in self.room_peers(src):
            if peer.xuid == target:
                if not self.invites:
                    log.info("invite #%d %r -> #%d %r dropped (invites off)", src.id, src.name,
                             peer.id, peer.name)
                    return
                if not src.features & FEATURE_INVITE_PICK or not peer.features & FEATURE_INVITE_PICK:
                    # A game up to v0.1.12 invites everyone online, and joins any invite
                    # at once.
                    log.info("invite #%d %r -> #%d %r dropped (%s game)", src.id, src.name,
                             peer.id, peer.name,
                             "inviter's" if not src.features & FEATURE_INVITE_PICK else "invitee's")
                    return
                now = time.monotonic()
                src.invite_times = [t for t in src.invite_times if now - t < INVITE_WINDOW]
                if len(src.invite_times) >= INVITE_LIMIT:
                    log.info("invite #%d %r -> #%d %r dropped (over %d invites in %d s)", src.id,
                             src.name, peer.id, peer.name, INVITE_LIMIT, INVITE_WINDOW)
                    return
                if self.friends.store.blocks(peer.xuid, src.xuid):
                    log.info("invite #%d %r -> #%d %r dropped (blocked)", src.id, src.name,
                             peer.id, peer.name)
                    return
                src.invite_times.append(now)
                log.info("invite #%d %r -> #%d %r", src.id, src.name, peer.id, peer.name)
                self.send(peer.addr, INVITE, struct.pack(">IQB", src.id, src.xuid, len(name)) +
                          name + session)

    def on_list(self, src, addr):
        """The room's players (the asker first): the friends list of a Live player.
        Each: id u32, XUID u64, gamertag (u8 length + UTF-8), presence state u32,
        XSESSION_INFO, status (u8 length + UTF-8), extra (u16 length + bytes). Sent in
        parts that fit a datagram."""
        peers = ([src] + self.room_peers(src))[:100]
        if not self.spend(src, 600):
            return
        entries = []
        for p in peers:
            name, status = p.name.encode(), p.status.encode()[:255]
            entries.append(struct.pack(">IQB", p.id, p.xuid, len(name)) + name +
                           struct.pack(">I", p.state) + p.session + bytes([len(status)]) + status +
                           struct.pack(">H", len(p.extra)) + p.extra)
        # Part header: total players u16, index of the first entry u16, entries in part u16.
        start = 0
        while True:
            part, size = [], 6
            while start + len(part) < len(entries) and size + len(entries[start + len(part)]) <= 1200:
                size += len(entries[start + len(part)])
                part.append(entries[start + len(part)])
            self.send(addr, PEERS, struct.pack(">HHH", len(entries), start, len(part)) + b"".join(part))
            start += len(part)
            if start >= len(entries) or not part:
                break

    # --- Matchmaking sessions (RecompiledHaloReach's docs/online_plan.md section 5.4) ---
    # A player hosting a matchmaking session publishes it with a search key (the
    # playlist); players searching with that key get the room's matching sessions. The
    # session record is the client's (XSESSION_INFO, slots, properties, contexts, QoS).
    # Every searching group also hosts a session (Reach). Two groups that find each
    # other both join the other and wait for it forever, so a searcher with a session
    # of its own only sees older sessions: newer groups join older ones.
    #
    # Placement: a search gets only sessions with a free public slot, the fullest first
    # (then the oldest), so players gather in as few sessions as possible. Forza's game
    # searches before it hosts and joins the first session it can reach, which makes the
    # Horizon World playlist one shared world per 8 players (docs/online_vision.md).

    @staticmethod
    def match_slots(record):
        """(filled public slots, free public slots) of a session record."""
        if len(record) < SESSION_INFO_SIZE + 4:
            return 0, 1
        max_public, _, filled_public, _ = record[SESSION_INFO_SIZE:SESSION_INFO_SIZE + 4]
        return filled_public, max_public - filled_public

    # Standby records: a player in a session someone else hosts publishes it with its own
    # address as the host (op 2). Forza's game picks a new host among the remaining
    # players when its host leaves, without telling Xbox LIVE, so once nobody hosts a
    # session id any more (or a member reports to host it: a host whose game closed stays
    # registered until it times out), its standby records stand in for it: searchers get
    # the record of the member the game made its host (the client sees the game's host
    # flag and sends op 4 instead of op 2; the latest one), else of the oldest remaining
    # member, with the number of members as the filled slots (world_host.py).

    def standby_sessions(self, src, key):
        """Advertisable standby sessions for playlist key: [(peer, record, since)]."""
        room = [p for p in self.peers.values() if p.room == src.room]
        hosted = {p.match[1][:8] for p in room if getattr(p, "match", None)}
        hosted -= world_host.taken_over(room, key)
        groups = {}
        for p in self.room_peers(src):
            standby = getattr(p, "standby", None)
            if standby and self.standby_view(p)[0] == key and standby[1][:8] not in hosted:
                groups.setdefault(standby[1][:8], []).append(p)
        own = getattr(src, "standby", None)
        found = []
        for sid, members in groups.items():
            if own and own[1][:8] == sid:
                continue  # the searcher is in it already
            members.sort(key=world_host.lead_order)
            record = bytearray(self.standby_view(members[0])[1])
            if len(record) >= SESSION_INFO_SIZE + 4:
                record[SESSION_INFO_SIZE + 2] = min(len(members), 255)
            found.append((members[0], bytes(record), members[0].standby[2]))
        return found

    # A member's standby record describes the lobby as it was when the member found it: its
    # search key (a custom game's game type) and, after the slots, the properties and the
    # QoS data that Find Custom Game shows (game type, track, class, time limit, the host's
    # name). The lobby's host describes it as it is now (op 1), and so does the game's later
    # host with FEATURE_LOBBY (op 4), so any other member's record goes out with the newest
    # of their descriptions (#391: a lobby playing King was listed under Infected, with the
    # details and the host of rounds long gone).

    @staticmethod
    def match_record(record):
        """Return the record for a search reply and whether it came with a description.

        The client rejects a record cut inside any field (live_xmsg.cpp, ParseRecord).
        Keep the whole QoS description when it fits. Otherwise send the ordinary no-QoS
        form, still replacing any older description of this lobby. A host releasing its
        QoS data before it withdraws leaves the last description in place for the members.
        Ignore incomplete records.
        """
        pos = SESSION_INFO_SIZE + 4
        try:
            pos += 1 + 13 * record[pos]
            pos += 1 + 8 * record[pos]
            size = struct.unpack_from(">H", record, pos)[0]
        except (IndexError, struct.error):
            return None, False
        end = pos + 2 + size
        if end > len(record) or pos + 2 > MAX_MATCH_RECORD:
            return None, False
        if end > MAX_MATCH_RECORD:
            return record[:pos] + bytes(2), True
        return record[:end], bool(size)

    def note_lobby(self, key, record):
        tails = self.lobby_tails
        tails.pop(record[:8], None)
        tails[record[:8]] = (key, bytes(record[SESSION_INFO_SIZE + 4:]), time.monotonic())
        while len(tails) > MAX_LOBBY_TAILS:
            del tails[next(iter(tails))]  # the oldest description

    @staticmethod
    def describes_lobby(peer):
        """Whether peer's standby record describes its lobby as it is now."""
        return getattr(peer, "standby_host", False) and peer.features & FEATURE_LOBBY

    def standby_view(self, peer):
        """(search key, record) a member's standby record is advertised with."""
        key, record, _ = peer.standby
        tail = self.lobby_tails.get(record[:8])
        if tail is None or self.describes_lobby(peer) or len(record) < SESSION_INFO_SIZE + 4:
            return key, record
        return tail[0], record[:SESSION_INFO_SIZE + 4] + tail[1]

    def match_candidates(self, peer, key, ignore_own=False):
        """The open sessions of playlist `key` a search of `peer` is offered: [(the session's
        host peer, its record, since)], those with a free public slot. A searcher that hosts a
        session of its own is offered only older ones, unless ignore_own."""
        own = None if ignore_own else getattr(peer, "match", None)
        stale = world_host.taken_over([peer] + self.room_peers(peer), key)
        found = [(p, p.match[1], p.match[2]) for p in self.room_peers(peer)
                 if getattr(p, "match", None) and p.match[0] == key
                 and not (own and own[0] == key and p.match[2] >= own[2])
                 and p.match[1][:8] not in stale]
        found += self.standby_sessions(peer, key)
        return [f for f in found if self.match_slots(f[1])[1] > 0]

    def on_match(self, peer, kind, body):
        if kind == MATCH_PUBLISH:
            if not body:
                return
            op = body[0]
            if op == 0:  # withdraw our session
                if getattr(peer, "match", None):
                    log.info("match #%d %r withdrew its session", peer.id, peer.name)
                peer.match = None
                return
            if op == 3:  # withdraw our standby record
                peer.standby = None
                peer.standby_host = False
                return
            # op 1: hosted session, 2: standby, 4: standby of the game's new host.
            # Each carries a search key u32 and one complete session record.
            if op not in (1, 2, 4):
                return
            record, described = self.match_record(body[5:])
            if record is None:
                return
            (key,) = struct.unpack_from(">I", body, 1)
            if op in (2, 4):
                host = op == 4
                if host != getattr(peer, "standby_host", False):
                    log.info("match #%d %r %s the game's host of %s", peer.id, peer.name,
                             "is now" if host else "is no longer", record[:8].hex())
                world_host.note_host(peer, host)
                peer.standby_host = host
                old = getattr(peer, "standby", None)
                if not old or old[1][:8] != record[:8]:
                    log.info("match #%d %r is in %s (playlist %d)", peer.id, peer.name,
                             record[:8].hex(), key)
                peer.standby = (key, record, old[2] if old and old[1][:8] == record[:8]
                                else time.monotonic())
            else:
                old = getattr(peer, "match", None)
                since = old[2] if old and old[1][:8] == record[:8] else time.monotonic()
                if (not old or old[0] != key
                        or old[1][:SESSION_INFO_SIZE + 4] != record[:SESSION_INFO_SIZE + 4]):
                    filled, free = self.match_slots(record)
                    log.info("match #%d %r hosts %s for playlist %d (%d/%d)", peer.id, peer.name,
                             record[:8].hex(), key, filled, filled + free)
                peer.match = (key, record, since)  # since: when this session first appeared
            if described and (op == 1 or self.describes_lobby(peer)):
                self.note_lobby(key, record)
            return
        # search key u32, request number u32. Reply: request number u32, count u16, then
        # per session the host's id u32, XUID u64 and record (u16 length + bytes), in the
        # order below. A record is about 900 bytes (most of it the lobby's QoS data, which
        # Find Custom Game shows), so the sessions go in as many datagrams as they need, up
        # to MATCH_RESULTS_MAX: bit 15 of the count says that another datagram follows
        # (#61: with one datagram, a second public lobby of a game type was never listed).
        # The client answers the game once the last datagram is in.
        key, request = struct.unpack_from(">II", body, 0)
        found = self.match_candidates(peer, key)
        if key == lsp.COOP_HOPPER:
            found = self.coop_placement(peer, found)
        # the fullest first, then the oldest; in the Horizon World the worlds with clubmates
        # of the searcher come before that (club_world.py)
        club = club_world.preference(self, peer, key)
        found.sort(key=lambda f: (club.rank(f[1]), -self.match_slots(f[1])[0], f[2]))
        if found:
            filled, free = self.match_slots(found[0][1])
            log.info("match #%d %r playlist %d: %d open session(s), first %s from #%d %r (%d/%d)%s",
                     peer.id, peer.name, key, len(found), found[0][1][:8].hex(), found[0][0].id,
                     found[0][0].name, filled, filled + free,
                     ", %d clubmate(s) in it" % club.mates(found[0][1])
                     if club.mates(found[0][1]) else "")
        else:
            log.info("match #%d %r playlist %d: no open session, it hosts", peer.id, peer.name, key)
        datagrams, entries, size = [], [], 6
        for p, record, _ in found[:MATCH_RESULTS_MAX]:
            entry = struct.pack(">IQH", p.id, p.xuid, len(record)) + record
            if entries and size + len(entry) > MATCH_RESULTS_BODY:
                datagrams.append(entries)
                entries, size = [], 6
            entries.append(entry)
            size += len(entry)
        datagrams.append(entries)
        for i, entries in enumerate(datagrams):
            more = 0x8000 if i + 1 < len(datagrams) else 0
            body = struct.pack(">IH", request, more | len(entries)) + b"".join(entries)
            if not self.spend(peer, len(body)):
                break
            self.send(peer.addr, MATCH_RESULTS, body)

    def on_stats(self, peer, body):
        """Xbox LIVE stats (stats.py): op 1 a write (for the player or a player in its
        room: a game's host writes everyone's result), op 2 a read answered with STATS_ROWS."""
        if body[0] == 1:
            key = rooms.world_key(peer.room)
            if key:  # a converted world's game: its results are not Colorado's (core/rooms.py)
                rooms.left_out("Xbox LIVE stats", "a stats write", (key, peer.token, peer.room),
                               peer.xuid)
                return
            room = {p.xuid: p.name for p in self.room_peers(peer)}
            room[peer.xuid] = peer.name
            stats.write(peer.xuid, lambda x: room.get(x) or lsp.gamertag_of(x), body[1:],
                        allowed=set(room), verified=bool(getattr(peer, "friends_ok", False)))
        elif body[0] == 2:
            names = {p.xuid: p.name for p in self.peers.values()}
            reply = stats.read(peer.xuid, body[1:], lambda x: names.get(x) or lsp.gamertag_of(x))
            if self.spend(peer, len(reply)):
                self.send(peer.addr, STATS_ROWS, reply)

    # --- Horizon World events (world.py) ---

    def world_sessions(self):
        """The Horizon World and Co-op Festival sessions: {session id: (its host peer,
        humans)} (self.world_keys says which playlist). A session whose host left is led by
        its standby host (see standby_sessions)."""
        worlds = {}
        keys = {}
        for key in lsp.WORLD_HOPPERS:
            found = {}
            stale = world_host.taken_over(self.peers.values(), key)
            for p in self.peers.values():
                match = getattr(p, "match", None)
                if match and match[0] == key and match[1][:8] not in stale:
                    found[match[1][:8]] = (p, self.match_slots(match[1])[0])
            members = {}
            for p in self.peers.values():
                standby = getattr(p, "standby", None)
                if standby and standby[0] == key and standby[1][:8] not in found:
                    members.setdefault(standby[1][:8], []).append(p)
            for sid, group in members.items():
                group.sort(key=world_host.lead_order)
                found[sid] = (group[0], len(group))
            for sid in found:
                keys[sid] = key
            worlds.update(found)
        self.world_keys = keys
        return worlds

    def world_members(self, sid):
        """The players in a world (hosting it or in it): [peer]."""
        return [p for p in self.peers.values() if self.world_of_peer(p.id) == sid]

    def world_of(self, xuid):
        """(session id, humans) of the world the player with this XUID hosts, or None."""
        for sid, (host, humans) in self.world_sessions().items():
            if host.xuid == xuid:
                return sid, humans
        return None

    def world_tick(self):
        """Every 2 s: tell each world's host about an event waiting for it (op u8 1,
        event id u32); the client ends the free roam once the event is its next round. A
        campaign round's CPU skill goes to every console of its world (op 2,
        campaign.ai_message) until the round starts."""
        worlds = self.world_sessions()
        scheduled = {sid for sid in worlds if self.world_keys.get(sid) == lsp.WORLD_HOPPER}
        for sid, event in world.WORLDS.tick(set(worlds), scheduled):
            host = worlds[sid][0]
            self.send(host.addr, WORLD_EVENT, struct.pack(">BI", 1, event[0]) + sid)
        for sid, event, code in world.WORLDS.empty:  # a campaign round nobody raced
            cars = (": its cars must be %s" % event.restriction_text()) if event is not None else ""
            for p in self.world_members(sid):
                if p.features & chat.FEATURE:
                    self.chat.notice(p, "%s ended at once and nobody raced it%s (a game that has no "
                                        "such car shows NO CARS AVAILABLE)" % (code, cars))
        world.WORLDS.empty = []
        for sid, st in world.WORLDS.dropped:  # a campaign the host's game never took
            for p in self.world_members(sid):
                if p.features & chat.FEATURE:
                    self.chat.notice(p, "%s did not start: the world's host must be driving in "
                                        "the free roam. Try /event again" % st["campaign"].code)
        coop_ledger.LEDGER.maybe_save()
        world.WORLDS.members = {sid: {p.xuid: p.name for p in self.world_members(sid)}
                                for sid in worlds}
        for sid, event in world.WORLDS.campaigns():
            body = campaign.ai_message(event, sid)
            for p in self.world_members(sid):
                self.send(p.addr, WORLD_EVENT, body)

    def world_request(self, session, event_id):
        """GET /world/event?session=<id hex>|all[&event=<id>]: start an event in a world.
        Co-op Festival worlds are left out: their events are their host's (/event)."""
        worlds = self.world_sessions()
        worlds = {sid: w for sid, w in worlds.items() if self.world_keys.get(sid) != lsp.COOP_HOPPER}
        sids = list(worlds) if session in ("", "all") else \
            [sid for sid in worlds if sid.hex() == session.lower()]
        return {"requested": [{"session": sid.hex(), "host": worlds[sid][0].name,
                               "humans": worlds[sid][1],
                               "event": world.WORLDS.request(sid, event_id)[0]} for sid in sids],
                "worlds": [sid.hex() for sid in worlds]}

    # --- head-to-head challenges (challenge.py) ---

    def challenge_send(self, peer_id, body):
        peer = self.peers.get(peer_id)
        if peer is not None:
            self.send(peer.addr, CHALLENGE, body)

    def world_of_peer(self, peer_id):
        """The Horizon World session id the player is in (its hosted or joined session), or
        None."""
        p = self.peers.get(peer_id)
        if p is None:
            return None
        for record in (getattr(p, "match", None), getattr(p, "standby", None)):
            if record and record[0] in lsp.WORLD_HOPPERS:
                return bytes(record[1][:8])
        return None

    # --- the Co-op Festival (campaign.py, #309) ---

    def features_of(self, xuid):
        """The HELLO features of the game signed in with this XUID (lsp.client_features),
        or None when it is not online."""
        found = [p.features for p in self.peers.values() if p.xuid == xuid]
        return max(found) if found else None

    # --- the converted worlds' rooms (core/rooms.py) ---

    def counts_for_world(self, peer):
        """Whether this session's room speaks for its XUID: it proved the XUID (its HELLO's
        friends key or signature), or the XUID has no key on record (then nothing can prove it,
        and its results are unranked anyway). Anyone can say HELLO with another player's XUID in
        a world's room: that must not take the player's Colorado results off the boards."""
        return bool(peer.friends_ok) or not auth.bound(self.friends.store, peer.xuid)

    def player_world(self, xuid):
        """(world key, session token, room) of the converted world the player's game is in, or
        None (Colorado): its live sessions' rooms, else its world session that left within
        rooms.LEFT_KEEP (rooms.world_of_sessions). lsp.service_call asks it for every title
        call.

        The sessions that proved the XUID decide (counts_for_world). When none has, the XUID's
        unproven sessions in a world's room do: a game's HELLO is unproven for a while in which
        its title calls already come (its first HELLO, signed before it was told its challenge;
        a restored session's first HELLO after a restart, signed with the old server's; a HELLO
        the signature budgets left unchecked), and a world's result must never reach Colorado's
        boards in it. Failing closed costs little: a HELLO forged with the XUID in a world's
        room takes a player's Colorado results only while none of the player's sessions has
        proved it, and never from a proven Colorado session."""
        if not xuid:
            return None
        mine = [p for p in self.peers.values() if p.xuid == xuid]
        proven = [p for p in mine if self.counts_for_world(p)]
        if not proven:
            proven = [p for p in mine if rooms.world_key(p.room)]
        sessions = [(p.room, p.token, p.seen) for p in proven]
        return rooms.world_of_sessions(sessions, self.left_worlds.get(xuid), time.monotonic())

    def coop_placement(self, peer, found):
        """Co-op Festival placement: only worlds led by one of the searcher's friends (the
        friends list kept by friends.py, accepted both ways), both of them proven by
        their friends keys (friends_ok: a HELLO's XUID alone could be anyone's). Without one
        the searcher's game opens a world of its own, which its friends are then placed
        into."""
        store = self.friends.store
        if not getattr(peer, "friends_ok", False):
            log.info("match #%d %r co-op: its XUID is not proven (friends key): no world", peer.id,
                     peer.name)
            return []
        kept = [f for f in found if getattr(f[0], "friends_ok", False)
                and store.relation(peer.xuid, f[0].xuid) == friends.FRIEND]
        if len(kept) != len(found):
            log.info("match #%d %r co-op: %d of %d world(s) led by a friend", peer.id,
                     peer.name, len(kept), len(found))
        return kept

    def chat_command(self, peer, channel, text):
        """A chat line starting with "/" (chat.Chat.say): True when it was a command
        (answered with notices, not relayed). /event and /events, in WORLD chat; /club in any."""
        word = text.split()[0].lower()
        if word == "/club":  # in any channel (club_world.py)
            return club_world.command(self, peer, text)
        if word not in ("/event", "/events"):
            return False
        arg = text[len(word):].strip()
        random_event = arg.lower() == "random"
        if channel != chat.WORLD:
            self.chat.notice(peer, campaign.NOT_WORLD_CHAT)
            return True
        if word == "/events" or not arg or arg.lower() == "help":
            if word == "/event":
                self.chat.notice(peer, campaign.USAGE)
            level = arg.lower() if arg.lower() == "street" else int(arg) if arg.isdigit() else None
            if word == "/events":
                for line in campaign.listing(level):
                    self.chat.notice(peer, line)
            return True
        sid = self.world_of_peer(peer.id)
        worlds = self.world_sessions()
        if sid is None or sid not in worlds:
            self.chat.notice(peer, campaign.NOT_IN_WORLD)
        elif self.world_keys.get(sid) != lsp.COOP_HOPPER and not (
                random_event and self.world_keys.get(sid) == lsp.WORLD_HOPPER):
            self.chat.notice(peer, campaign.IN_HORIZON_WORLD)
        elif worlds[sid][0].xuid != peer.xuid:
            self.chat.notice(peer, "Only the world's host (%s) can start an event" %
                             worlds[sid][0].name)
        elif world.WORLDS.state.get(sid):
            self.chat.notice(peer, "An event is already starting in this world")
        elif sid in world.WORLDS.racing:
            self.chat.notice(peer, "An event is running in this world: start the next one when "
                                   "you are back in the free roam")
        elif self.world_keys.get(sid) == lsp.COOP_HOPPER and coop_ledger.LEDGER.open_round(sid):
            self.chat.notice(peer, "An event is running in this world: start the next one when "
                                   "you are back in the free roam")
        elif (self.world_keys.get(sid) == lsp.COOP_HOPPER
              and coop_ledger.LEDGER.waiting_for(peer.xuid) >= coop_ledger.MAX_WAITING):
            self.chat.notice(peer, coop_ledger.LEDGER.refusal(peer.xuid))
        else:
            if random_event and self.world_keys.get(sid) == lsp.WORLD_HOPPER:
                # Resolve once on the server; every player gets the same ordinary
                # round options. The fallback playlist has no actionable event IDs.
                choices = [e for e in world.load_events() if e[0] > 0]
                if not choices:
                    self.chat.notice(peer, "No random races are available: the server needs "
                                           "the game's event database")
                    return True
                event = random.choice(choices)
                world.WORLDS.request(sid, event_id=event[0], by=peer.name,
                                     by_xuid=peer.xuid)
                for p in self.world_members(sid):
                    if p.features & chat.FEATURE:
                        self.chat.notice(p, "%s starts a random race" % peer.name)
                return True
            choices = campaign.available() if random_event else []
            if random_event and not choices:
                self.chat.notice(peer, "No random races are available in this Co-op Festival")
                return True
            event = random.choice(choices) if random_event else campaign.find(arg)
            if event is None:
                self.chat.notice(peer, "No festival or street race %r to race online (/events "
                                       "lists them)" % arg[:20])
                return True
            world.WORLDS.request(sid, campaign=event, by=peer.name, by_xuid=peer.xuid)
            text = "%s starts %s" % (peer.name, event.describe())
            if event.loaners == 0:  # the lobby lends a stock car that meets it: there is none
                text += (". No stock car fits it (%s): only players whose own upgraded car "
                         "fits can race it" % event.restriction_text())
            if rooms.world_key(peer.room):  # a converted world: the campaign is Colorado's
                text += (". This world's races are not the campaign's: no result is kept for "
                         "your career")
            for p in self.world_members(sid):
                if p.features & chat.FEATURE:
                    self.chat.notice(p, text)
        return True

    # --- keeping the players across a server restart (#93) ---
    # A restart used to forget everyone: the games' next packet got "not registered", they
    # signed in again under NEW player ids and a lobby's members lost each other (each
    # game keeps the other's old id), and the two halves of a Horizon World each became a
    # host. The server now writes who is registered (id, token, XUID, gamertag, room,
    # addresses, presence, hosted and joined sessions, the id counter and the epoch) to the
    # data folder, and a server that starts within STATE_MAX_AGE seconds loads it. The games
    # change nothing: they keep sending HELLO with the same token every 5 s from the same
    # socket, which finds the restored player and gets the same id and epoch back.

    def snapshot(self):
        now_m, now_w = time.monotonic(), time.time()

        def wall(mono):  # monotonic timestamps do not survive a restart
            return now_w - (now_m - mono)

        def sess(s):
            return None if not s else [s[0], s[1].hex(), wall(s[2])]

        peers = []
        for p in self.peers.values():
            peers.append({
                "id": p.id, "addr": list(p.addr), "token": p.token, "xuid": p.xuid,
                "name": p.name, "room": p.room, "local": list(p.local), "proxied": p.proxied,
                "since": p.since, "state": p.state, "session": p.session.hex(),
                "status": p.status, "extra": p.extra.hex(), "features": p.features,
                "friends_ok": p.friends_ok,
                "match": sess(p.match), "standby": sess(p.standby),
                "standby_host": p.standby_host})
        state = {"version": STATE_VERSION, "saved_at": now_w, "epoch": self.epoch,
                 "next_id": self.next_id, "peers": peers}
        # the converted world sessions that left lately (player_world): a call after the
        # restart from a game whose session had left is still its world's
        state["left_worlds"] = [[xuid, key, token, room, wall(when)]
                                for xuid, (key, token, room, when) in self.left_worlds.items()
                                if now_m - when < rooms.LEFT_KEEP]
        if self.proxy_udp:  # the agent's flows go on through a restart, without a new header
            state["proxy_flows"] = [[a[0], a[1], f.mode, list(f.public), list(f.owner)]
                                    for a, f in self.proxy_flows.items() if f.public and f.owner]
        return state

    def save_state(self):
        """Writes the registrations to the state file (atomically). False on failure."""
        if not self.state_path:
            return False
        try:
            data = json.dumps(self.snapshot())
            tmp = self.state_path + ".tmp"
            with open(tmp, "w") as f:
                f.write(data)
            durable.replace(tmp, self.state_path)
        except OSError as e:
            log.warning("cannot write %s: %s", self.state_path, e)
            return False
        self.state_dirty = False
        self.state_saved = time.monotonic()
        return True

    def maybe_save_state(self):
        """Every second from the main loop: write after a change (at most every 2 s), and
        every STATE_REFRESH s while players are on, which keeps the file young."""
        if not self.state_path:
            return
        age = time.monotonic() - self.state_saved
        if (self.state_dirty and age >= 2) or (self.peers and age >= STATE_REFRESH):
            self.save_state()

    def load_state(self, max_age=STATE_MAX_AGE):
        """Restores the players of the state file if it is young enough. Returns how many."""
        if not self.state_path or self.peers:
            return 0
        try:
            state = durable.load(self.state_path)
            age = time.time() - state["saved_at"]
            if state["version"] != STATE_VERSION or not -60 <= age <= max_age:
                log.info("state file ignored (%s)", "version" if state["version"] != STATE_VERSION
                         else "%d s old" % age)
                return 0
            now_m, now_w = time.monotonic(), time.time()

            def sess(s):
                if not s:
                    return None
                # Older servers could save a record cut at byte 1300. The game
                # republishes it with its next keep-alive.
                record, _ = self.match_record(bytes.fromhex(s[1]))
                return None if record is None else (s[0], record, now_m - (now_w - s[2]))

            for d in state["peers"]:
                addr = (d["addr"][0], d["addr"][1])
                if d["id"] in self.peers or addr in self.by_addr or bans.banned(d["xuid"]):
                    continue
                peer = Peer(d["id"], addr, d["token"], d["xuid"],
                            limits.clean_gamertag(d["name"], d["xuid"]), d["room"],
                            tuple(d["local"]))
                peer.proxied = d["proxied"]
                peer.since = d["since"]
                peer.state, peer.session = d["state"], bytes.fromhex(d["session"])
                peer.status, peer.extra = d["status"], bytes.fromhex(d["extra"])
                peer.features = d["features"]
                peer.friends_ok = d.get("friends_ok", False)
                peer.match, peer.standby = sess(d["match"]), sess(d["standby"])
                peer.standby_host = bool(peer.standby and d["standby_host"])
                self.peers[peer.id] = peer
                self.by_addr[addr] = peer
                self.restored.add(peer.id)
            for row in state.get("left_worlds", []):  # a row it cannot read is left out
                if (isinstance(row, list) and len(row) == 5 and isinstance(row[0], int)
                        and rooms.world_key(row[3]) == row[1] and row[1] is not None
                        and isinstance(row[4], (int, float))):
                    xuid, key, token, room, when = row
                    self.left_worlds[xuid] = (key, token, room, now_m - (now_w - when))
            if self.proxy_udp:
                self.load_proxy_flows(state.get("proxy_flows", []), now_m)
            for pid in self.restored:  # counted as they were, whatever the caps say now
                self.count(self.peers[pid], self.source_key(self.peers[pid].addr))
            self.epoch = state["epoch"]
            self.next_id = max([state["next_id"]] + [p + 1 for p in self.peers]) & 0xFFFFFF or 1
        except (OSError, ValueError, KeyError, TypeError, IndexError) as e:
            if not isinstance(e, FileNotFoundError):
                log.warning("cannot read %s: %s", self.state_path, e)
            return 0
        log.info("restored %d player(s) from %s (%d s old, epoch %04X)", len(self.peers),
                 self.state_path, age, self.epoch)
        return len(self.peers)

    def load_proxy_flows(self, saved, now):
        """The flows with a PROXY address of the state file: they went on through the restart
        without a new header. Kept while their agent is still a trusted proxy and there is
        room; their restored owners (token and XUID) get the address back."""
        try:
            for ip, port, mode, public, owner in saved:
                public = proxy.client_address((public[0], public[1]), ipv4=True)
                owner = tuple(owner) if isinstance(owner, list) and len(owner) == 2 else None
                if (public and mode in (FLOW_HEADER, FLOW_PREFIXED) and isinstance(port, int)
                        and owner is not None and limits.is_trusted_proxy(ip)
                        and len(self.proxy_flows) < self.proxy_flows_max
                        and (ip, port) not in self.proxy_flows
                        and len(self.address_flows.get(public[0], ())) < FLOWS_PER_ADDRESS):
                    flow = self.proxy_flows[(ip, port)] = ProxyFlow(mode, now, public, owner)
                    flow.source = public[0]
                    self.address_flows.setdefault(public[0], {})[(ip, port)] = None
        except (ValueError, TypeError, IndexError) as e:  # never lose the registrations for it
            log.warning("state file: PROXY flows not restored (%s)", e)
        for pid in self.restored:
            peer = self.peers[pid]
            flow = self.proxy_flows.get(peer.addr)
            if peer.proxied and flow is not None and flow.owner == (peer.token, peer.xuid):
                peer.real_addr = flow.public

    def rebind_restored(self, addr, token, xuid):
        """A HELLO from a new address whose token and XUID match a player restored from the
        state file that has not been heard from since: its NAT mapping changed during the
        restart. It keeps its id. (Only restored players: a live registration is never
        taken over from another address.)"""
        for pid in list(self.restored):
            peer = self.peers.get(pid)
            if peer is None or peer.token != token or peer.xuid != xuid:
                continue
            if self.by_addr.get(peer.addr) is peer:
                del self.by_addr[peer.addr]
            log.info("rebind #%d %r %s:%d -> %s:%d", peer.id, peer.name, *peer.addr, *addr)
            peer.addr = addr
            self.by_addr[addr] = peer
            self.count(peer, self.source_key(addr))
            self.restored.discard(pid)
            self.state_dirty = True
            return peer
        return None

    def take_gone(self, token, xuid):
        """The id of a player dropped for silence that says HELLO again with its token and XUID
        (GONE_KEEP), or None."""
        entry = self.gone.pop(token, None)
        if entry is None:
            return None
        pid, gone_xuid, when = entry
        if gone_xuid != xuid or time.monotonic() - when > GONE_KEEP or pid in self.peers:
            return None
        return pid

    def drop(self, peer, why):
        if self.counts_for_world(peer):
            key = rooms.world_key(peer.room)
            if key:
                self.left_worlds[peer.xuid] = (key, peer.token, peer.room, time.monotonic())
                if len(self.left_worlds) > 10000:
                    now = time.monotonic()
                    self.left_worlds = {x: v for x, v in self.left_worlds.items()
                                        if now - v[3] < rooms.LEFT_KEEP}
            else:
                self.left_worlds.pop(peer.xuid, None)
        if why == "timed out":
            self.gone[peer.token] = (peer.id, peer.xuid, time.monotonic())
            while len(self.gone) > GONE_MAX:
                del self.gone[next(iter(self.gone))]  # the oldest
        self.challenges.drop(peer.id)
        self.peers.pop(peer.id, None)
        self.relays.drop(peer)
        self.restored.discard(peer.id)
        self.state_dirty = True
        if self.by_addr.get(peer.addr) is peer:
            del self.by_addr[peer.addr]
        self.uncount(peer)
        if why in REMOVED:  # its game's next packets are told why (error 4), not "not registered"
            self.remember_removed(peer.addr, REMOVED[why])
        log.info("leave #%d %r (%s)", peer.id, peer.name, why)
        self.friends.came_or_went(peer.xuid)

    def on_ban(self, xuid, banned):
        """core/bans.py changed the list: a banned player's games are told and dropped (their
        sessions, lobbies and chat go with them), and their next HELLO is refused."""
        if banned:
            self.drop_banned({xuid})

    def drop_banned(self, xuids=None):
        """Drops the players on the ban list (or of `xuids`). Returns how many."""
        xuids = bans.banned_xuids() if xuids is None else xuids
        found = [p for p in self.peers.values() if p.xuid in xuids]
        for p in found:
            if p.features & FEATURE_CHAT:
                self.chat.notice(p, "The server admin banned you from this server")
            self.drop(p, "banned")
        return len(found)

    def expire(self):
        now = time.monotonic()
        self.drop_banned()  # the list edited by hand: read again when it changed (core/bans.py)
        for peer in [p for p in self.peers.values() if now - p.seen > PEER_TIMEOUT]:
            self.drop(peer, "timed out")
        for token in [t for t, (_, _, when) in self.gone.items() if now - when > GONE_KEEP]:
            del self.gone[token]
        listed = {r[1][:8] for p in self.peers.values()
                  for r in (getattr(p, "match", None), getattr(p, "standby", None)) if r}
        for sid in [sid for sid in self.lobby_tails if sid not in listed]:
            del self.lobby_tails[sid]
        self.expire_proxy_flows(now)
        self.relays.tick()
        for buckets in (self.packet_buckets, self.hello_buckets, self.error_buckets):
            if len(buckets) > 5000:  # forgotten addresses (forged sources)
                for ip in [ip for ip, (_, last) in buckets.items() if now - last > 60]:
                    del buckets[ip]

    @staticmethod
    def match_game_type(record):
        """The game type a custom game's record carries (its property 0x10000030, which Create
        Custom Game sets and Find Game does not), or None."""
        if len(record) < SESSION_INFO_SIZE + 5:
            return None
        pos = SESSION_INFO_SIZE + 4
        count, pos = record[pos], pos + 1
        for _ in range(count):
            if pos + 13 > len(record):
                return None
            pid, = struct.unpack_from(">I", record, pos)
            if pid == 0x10000030:
                return struct.unpack_from(">I", record, pos + 5)[0]
            pos += 13
        return None

    def match_status(self, match):
        """A published session for status(): playlist, session id, slots and game type."""
        if not match:
            return None
        filled, free = self.match_slots(match[1])
        return {"playlist": match[0], "session": match[1][:8].hex(), "players": filled,
                "slots": filled + free, "game_type": self.match_game_type(match[1])}

    def peer_sessions(self, p):
        """A player's published sessions for status(): the one it hosts and the one it is in."""
        return {"match": self.match_status(getattr(p, "match", None)),
                "standby": self.match_status(getattr(p, "standby", None))}

    def lobby_rooms(self):
        """status()'s rooms with only what the lobby counts read (discord_status.sessions):
        each player's id and published sessions, no gamertag, XUID or address. In memory,
        for the website's player counts (content/online.py)."""
        rooms = {}
        for p in self.peers.values():
            rooms.setdefault(p.room, []).append({"id": p.id, **self.peer_sessions(p)})
        return rooms

    def status(self):
        proxy_on = self.proxy_udp or self.proxy_tcp  # its fields only then: as before otherwise
        rooms = {}
        for p in self.peers.values():
            rooms.setdefault(p.room, []).append(
                {"id": p.id, "gamertag": p.name, "xuid": f"{p.xuid:016X}",
                 "online_for": int(time.time() - p.since), "relayed_bytes": p.relayed_bytes,
                 "via_proxy": p.proxied,
                 **({"proxy_address": p.real_addr is not None} if proxy_on else {}),
                 "state": f"{p.state:08X}", "session": p.session[:8].hex(), "status": p.status,
                 **self.peer_sessions(p)})
        worlds = {sid.hex(): {"host": host.name, "humans": humans,
                              "event": world.WORLDS.state.get(sid)}
                  for sid, (host, humans) in self.world_sessions().items()}
        return {"server": "forza-live", "protocol": VERSION, "uptime": int(time.time() - self.started),
                "players": len(self.peers),
                "via_proxy": sum(1 for p in self.peers.values() if p.proxied),
                **({"via_proxy_address": sum(1 for p in self.peers.values() if p.real_addr),
                    "proxy_protocol": {**self.proxy_stats, "flows": len(self.proxy_flows),
                                       **({"refused_flows": len(self.refused_flows)}
                                          if self.refused_flows else {})}}
                   if proxy_on else {}),
                "relayed_packets": self.relayed_packets,
                "dropped_packets": self.dropped_packets, "rooms": rooms, "worlds": worlds,
                **self.challenges.status(), **self.friends.status(), **auth.status(),
                **score_token.status(),
                "chat": {"with_chat": len(self.chat.chatters()), "kept": len(self.chat.ring)},
                **(self.relays.status() if self.relays.entries else {}),
                **watchdog.WATCH.status()}


# How long a kept-alive connection may sit idle between requests. The game opens one
# connection to its title server and keeps it for every later call; when we closed it
# after 15 idle seconds the game's next call (e.g. Rivals from an event, minutes into the
# single-player free roam) was never sent and timed out (0x80500010, "The Forza Horizon
# server is not available") until the game found its title server again minutes later.
KEEP_ALIVE_IDLE = 6 * 3600


# A title service call whose signature the server had no budget to check (auth.VERIFY_RATE, under
# load) is answered lsp.BUSY_REPLY: the server checks it again up to BUSY_RETRIES times,
# BUSY_WAIT s apart (the budget refills meanwhile), before that is the answer. The game's
# Logon2 would otherwise fail as a forged one does (the Horizon server shown as unavailable).
# The signature's nonce is remembered only once it checked out, so a check again is no replay.
BUSY_RETRIES = 4
BUSY_WAIT = 0.25


async def lsp_answer(server, method, path, headers, body, peer):
    """lsp.handle's answer, checked again while it is lsp.BUSY_REPLY (BUSY_RETRIES): not when
    the check was refused for signatures that failed (auth.Client.halted), which waiting does
    not change, so such a connection is answered at once and holds nothing meanwhile."""
    who = auth.client()
    for attempt in range(BUSY_RETRIES + 1):
        if attempt:
            await asyncio.sleep(BUSY_WAIT)
        try:
            answer = lsp.handle(server, method, path, headers, body, peer)
        except Exception:  # a bad request must not take the server down
            log.exception("LSP %s %s failed", method, lsp.loggable(path))
            return 500, "text/plain", b"error"
        if answer[2] != lsp.BUSY_REPLY:
            return answer
        if who is not None and who.halted:
            return answer
    auth.COUNTS["busy after retries"] += 1
    return answer


async def read_request(reader, idle=15):
    """One HTTP/1.x request: (method, path, headers, body). Waits up to `idle` seconds
    for the request to start."""
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), idle)
    lines = head.decode("latin-1").split("\r\n")
    method, path = lines[0].split(" ")[:2]
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            headers[key.strip().lower()] = value.strip()
    if len(lines) > MAX_HEADERS:
        raise ValueError("too many headers")
    length = int(headers.get("content-length", 0) or 0)
    if not 0 <= length <= MAX_BODY:
        raise ValueError("body of %d bytes refused" % length)
    body = await asyncio.wait_for(reader.readexactly(length), 30) if length else b""
    return method, path, headers, body


MAX_BODY = 8388608  # bytes of one request body (uploads); larger requests are refused
MAX_HEADERS = 64
HTTP_PER_IP = 32  # simultaneous connections from one address (an IPv6 one's /64)
HTTP_TOTAL = 1024
# Of them, the connections that are not kept for a player (http_kept): every new one, a
# browser's, the website's, a game older than the keys. The rest stays free for the games'. A new
# connection over it, or over HTTP_TOTAL, takes the place of the one of them that has waited
# longest (for its next request, or for its answer to be read), or when none waits of the one
# open longest, so connections that cost their sender a request now and then never keep anyone
# out, though they may idle KEEP_ALIVE_IDLE like a game's while there is room (a game without a
# key needs that as much).
HTTP_UNPROVEN = HTTP_TOTAL * 3 // 4
# A connection is kept for its player (never closed for a newer one) while a title call on it was
# signed by that player's key (auth.Client.proved) and the player is online with the key proven,
# or signed a call on it in the last HTTP_KEPT_IDLE s; of one player's connections, the
# HTTP_PER_KEY used last (a game has one; a second installation, a tool). So a key keeps its
# game's connection for as long as the game runs, and no key keeps many, or any for hours after
# one call.
HTTP_PER_KEY = 4
HTTP_KEPT_IDLE = 900.0
http_conns = {}  # address -> open connections
# each open connection's auth.Client -> [its writer, since when it waits (None: being answered),
# since when it is open]
http_open = {}


def http_release(ip):
    left = http_conns.get(ip, 1) - 1
    if left > 0:
        http_conns[ip] = left
    else:
        http_conns.pop(ip, None)


def http_kept(server=None):
    """The connections kept for their players (above)."""
    now = time.monotonic()
    online = {p.xuid for p in server.peers.values() if p.friends_ok} if server is not None else ()
    players = {}
    for c in http_open:
        if c.proved and (c.player in online or now - c.used <= HTTP_KEPT_IDLE):
            players.setdefault(c.player, []).append(c)
    kept = set()
    for conns in players.values():
        if len(conns) > HTTP_PER_KEY:
            conns.sort(key=lambda c: c.used, reverse=True)
        kept.update(conns[:HTTP_PER_KEY])
    return kept


def http_make_room(server=None):
    """Whether a new connection may be taken: there is room, or a connection that is not kept
    for a player was closed for it (the one that has waited longest; when all of them are being
    answered, the one open longest)."""
    if len(http_open) < min(HTTP_TOTAL, HTTP_UNPROVEN):
        return True
    kept = http_kept(server)
    others = [c for c in http_open if c not in kept]
    if len(http_open) < HTTP_TOTAL and len(others) < HTTP_UNPROVEN:
        return True
    if not others:
        return False
    waiting = [c for c in others if http_open[c][1] is not None]
    oldest = (min(waiting, key=lambda c: http_open[c][1]) if waiting
              else min(others, key=lambda c: http_open[c][2]))
    http_open.pop(oldest)[0].close()  # its handler ends at once and gives its address's count back
    return True


async def read_proxy_header(server, reader, idle):
    """With --proxy-protocol-tcp, a connection from a trusted proxy starts with the agent's
    PROXY v2 header: the client's (ip, port), or None when it names none a player could
    have (LOCAL: the agent's own). ValueError for anything else: the connection is
    refused, as the agent always sends one first."""
    try:
        data = await asyncio.wait_for(reader.readexactly(proxy.HEADER_SIZE), idle)
        if data.startswith(b"PROXY "):
            server.tell_once("v1", "proxy protocol: a version 1 PROXY header from the tunnel "
                             "agent; set the tunnel to proxy-protocol-v2")
        data += await asyncio.wait_for(reader.readexactly(proxy.header_length(data) -
                                                          proxy.HEADER_SIZE), idle)
        source, _ = proxy.parse(data, proxy.STREAM)
    except (ValueError, struct.error):
        server.refuse_header("bad http", "refused a connection from a trusted proxy that did "
                             "not start with a PROXY v2 header (is the TCP tunnel's Proxy "
                             "Protocol proxy-protocol-v2?)")
        raise ValueError("no PROXY v2 header") from None
    server.proxy_stats["http_headers"] += 1
    server.tell_once("http", "proxy protocol: the tunnel agent sends PROXY v2 headers on TCP")
    return proxy.client_address(source)


def response(status, body, content_type="application/octet-stream", extra=(), cors=True):
    """cors: answer any site's page (Access-Control-Allow-Origin: *); the operator panel's
    answers do not."""
    reason = {200: "OK", 206: "Partial Content", 304: "Not Modified", 400: "Bad Request", 401: "Unauthorized",
              403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed", 409: "Conflict",
              413: "Payload Too Large", 415: "Unsupported Media Type",
              416: "Range Not Satisfiable", 429: "Too Many Requests",
              500: "Internal Server Error"}
    head = [f"HTTP/1.1 {status} {reason.get(status, 'OK')}", f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}", *(["Access-Control-Allow-Origin: *"] if cors else []),
            f"X-Forza-Time: {int(time.time())}", *extra]  # signed requests' clock (auth.py)
    head = ("\r\n".join(head) + "\r\n\r\n").encode()
    # a file's body (media.FileBody) is not in memory: send() writes it after the head
    return head if isinstance(body, media.FileBody) else head + body


# The reader of a file's answer (media.FileBody: the community photos and videos) has this long
# to take each piece of it (media.PIECE): the time between two writes it accepts, never the
# whole answer's, as a web server's send timeout (nginx's is 60 s too). One piece in that time
# is about 4 KiB a second, slower than anything that shows a picture or plays a video; a
# reader that is slower, or reads nothing, is dropped with what was buffered for it. Before,
# such an answer waited for its reader without end, a video of 32 MiB whole in memory.
# Every other answer (the game's title calls, the feeds, the status page) is written as it
# always was, with no time limit: a player's game on a slow line is never cut off by this.
DRAIN_SECONDS = 60.0


async def send(writer, reply, body=None):
    """Writes an answer: `reply`, its head and a body that is bytes. For a file (`body`, a
    media.FileBody) `reply` is the head alone and the file follows in pieces, each drained
    within DRAIN_SECONDS. asyncio.TimeoutError when the reader did not take one in time: the
    connection is aborted, not closed, so nothing stays buffered for it; the same for a
    connection closed meanwhile (http_make_room gave its place away), which gets no more of
    the file. What was not sent of the file goes back to its address's budget."""
    writer.write(reply)
    if body is None:
        await writer.drain()
        return
    sent = 0
    try:
        await asyncio.wait_for(writer.drain(), DRAIN_SECONDS)
        for piece in body.pieces():
            if writer.transport.is_closing():
                raise ConnectionResetError("closed while its answer was sent")
            writer.write(piece)
            await asyncio.wait_for(writer.drain(), DRAIN_SECONDS)
            sent += len(piece)
    except (asyncio.TimeoutError, ConnectionError):
        writer.transport.abort()
        raise
    finally:
        media.unsent(body, sent)


async def http_handler(server, reader, writer):
    """The HTTP side of the server, on --http-port. The game reaches it as its title
    servers ("LSP"; lsp.py) and keeps the connection open between calls
    (Connection: Keep-Alive). GET / or /status returns a JSON status page for people and
    web front ends."""
    peer = writer.get_extra_info("peername") or ("?", 0)
    trusted = limits.is_trusted_proxy(peer[0])
    ip = limits.address_key(peer[0])  # what its connections are counted under
    # A trusted proxy carries all its players' connections: no per-address cap for it (with
    # --proxy-protocol-tcp each is counted under its player's address, below).
    if (http_conns.get(ip, 0) >= HTTP_PER_IP and not trusted) or not http_make_room(server):
        writer.close()
        return
    http_conns[ip] = http_conns.get(ip, 0) + 1
    shown = peer  # who the log names: the client, or the player a PROXY header names
    # Who the connection's signature checks and wrong operator tokens are counted against
    # (auth.py): its address, or none for a tunnelled one whose address is not known.
    who = auth.Client(None if trusted else ip, connection=True, checks=server.friends.store.checks)
    now = time.monotonic()
    entry = http_open[who] = [writer, now, now]
    entered = auth.enter(who)
    try:
        idle = 15  # the first request
        if trusted and server.proxy_tcp:
            client = await read_proxy_header(server, reader, idle)
            if client is not None:  # from here the player's connection, under its address's cap
                counted = limits.address_key(client[0])
                if http_conns.get(counted, 0) >= HTTP_PER_IP:
                    return
                http_release(ip)
                ip, shown = counted, client
                http_conns[ip] = http_conns.get(ip, 0) + 1
                who.address = ip
        while True:
            method, path, headers, body = await read_request(reader, idle)
            watchdog.serving(method, path, headers)  # what this step of the task answers
            idle = KEEP_ALIVE_IDLE
            entry[1] = None
            keep = headers.get("connection", "").lower() == "keep-alive"
            conn = ("Connection: Keep-Alive" if keep else "Connection: close",)
            data = b""  # the answer's body, when it is a file to send in pieces (send)
            if path in ("/", "/status"):
                reply = response(200, json.dumps(server.status(), indent=2, default=str).encode(),
                                 "application/json", conn)
            elif panel.handles(path):
                # The operator panel (panel/routes.py): the home network only, the token in
                # its header; 404 through the tunnel or a proxy.
                status, content_type, data, extra = await panel.handle(server, method, path,
                                                                       headers, body, peer)
                log.info("http  %s %s %s -> %d (%d bytes)", shown[0], method,
                         urllib.parse.urlsplit(path).path, status, len(data))
                reply = response(status, data, content_type, conn + tuple(extra), cors=False)
            elif path.startswith("/admin/") and not (community.handles(path)
                                                     or design_feed.handles(path)
                                                     or videos.handles(path)):
                # Chat moderation (chat.py): /admin/chat, /admin/mute, /admin/kick.
                # (Community photos' /admin/photos, videos' /admin/videos and the designs'
                # /admin/designs have their own rules: lsp.handle.)
                url = urllib.parse.urlsplit(path)
                query = urllib.parse.parse_qs(url.query)
                if not lsp.is_admin(peer, headers, query):
                    reply = response(403, b"forbidden", "text/plain", conn)
                elif url.path == "/admin/scores" or url.path.startswith("/admin/scores/"):
                    # Leaderboard rows by source (scores.admin, #517).
                    if method == "POST" and "origin" in headers:
                        reply = response(403, b"use curl, not a cross-origin browser request",
                                         "text/plain", conn)
                    else:
                        status, content_type, data = scores.admin(method, url.path, query)
                        reply = response(status, data, content_type, conn)
                elif url.path == "/admin/events" or url.path.startswith("/admin/events/"):
                    try:
                        if "origin" in headers:
                            raise ValueError("use the organizer tool rather than a cross-origin browser request")
                        if method == "POST" and headers.get("content-type", "").split(";")[0] != "application/json":
                            raise ValueError("event changes require application/json")
                        if len(body) > 4096:
                            raise ValueError("event request is too large")
                        data = json.loads(body) if body else {}
                        if not isinstance(data, dict):
                            raise ValueError("expected a JSON object")
                        result = server.events.handle(method, url.path, data)
                        reply = response(200, json.dumps(result).encode(), "application/json", conn)
                    except (ValueError, TypeError, sqlite3.IntegrityError) as error:
                        reply = response(400, json.dumps({"error": str(error)}).encode(), "application/json", conn)
                    except (OSError, sqlite3.Error):
                        log.exception("community event storage unavailable")
                        reply = response(500, b"event storage unavailable", "text/plain", conn)
                elif url.path == "/admin/broadcasts" or url.path.startswith("/admin/broadcasts/"):
                    # The live broadcasts, and taking one back (lsp.broadcasts_admin).
                    if "origin" in headers:
                        reply = response(403, b"use curl, not a cross-origin browser request",
                                         "text/plain", conn)
                    else:
                        status, content_type, data = lsp.broadcasts_admin(method, url.path)
                        reply = response(status, data, content_type, conn)
                elif url.path == "/admin/chat":
                    reply = response(200, json.dumps(server.chat.moderation(), indent=2).encode(),
                                     "application/json", conn)
                elif url.path in ("/admin/mute", "/admin/kick"):
                    try:
                        minutes = float(query.get("minutes", ["10"])[0])
                    except ValueError:
                        minutes = -1
                    result = None if minutes < 0 else server.chat.admin(
                        url.path[7:], query.get("who", [""])[0], minutes)
                    if minutes < 0:
                        reply = response(400, b"minutes: a number, 0 lifts it", "text/plain", conn)
                    elif result is None:
                        reply = response(404, b"no such player", "text/plain", conn)
                    else:
                        reply = response(200, json.dumps(result, indent=2).encode(),
                                         "application/json", conn)
                else:
                    reply = response(404, b"not found", "text/plain", conn)
            elif path.startswith("/world/event"):
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
                if not lsp.is_admin(peer, headers, query):
                    reply = response(403, b"forbidden", "text/plain", conn)
                else:
                    event = int(query.get("event", ["0"])[0] or 0)
                    result = server.world_request(query.get("session", ["all"])[0], event)
                    reply = response(200, json.dumps(result, indent=2).encode(), "application/json",
                                     conn)
            else:
                answer = await lsp_answer(server, method, path, headers, body, peer)
                status, content_type, data = answer[:3]
                extra = tuple(answer[3]) if len(answer) > 3 else ()  # e.g. ETag, Cache-Control
                if not online.quiet(path, status):  # the polled players-online feed: errors only
                    log.info("http  %s %s %s -> %d (%d bytes)", shown[0], method, lsp.loggable(path),
                             status, len(data))
                reply = response(status, data, content_type, conn + extra)
            entry[1] = time.monotonic()  # answered: it waits again, while its answer is read too
            await send(writer, reply, data if isinstance(data, media.FileBody) else None)
            if not keep:
                break
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, ValueError,
            asyncio.LimitOverrunError, UnicodeError, OSError):
        pass
    except Exception:  # never let one connection's task fail loudly or take the server down
        log.exception("http connection from %s failed", shown)
    finally:
        auth.leave(entered)
        http_open.pop(who, None)
        http_release(ip)
        writer.close()


# The routes the watchdog may name (core/watchdog.py): those of the routing code itself, so that
# a requester's own words in a path it does not know are never on the log or /status.
watchdog.ROUTES = watchdog.routes_in(http_handler, lsp.handle)


DRIFT_LOGGED = 1 << 20  # a recount this far from the running total is in the log


async def keep_counted(stores=None, every=None):
    """The stored files' totals (limits.Stored: the videos' budget and the uploads' disk quota),
    counted in a thread now and every limits.RESCAN_SECONDS. The count walks every stored file,
    seconds on a big store: on the event loop it stopped everything else that long, about every
    40 s while players raced (#64). Uploads meanwhile are answered from the running totals. The
    videos first: they are few, and counted in a moment."""
    if stores is None:
        stores = (("videos", videos.STORED), ("uploads", limits.STORED))
    while True:
        for name, store in stores:
            began = time.monotonic()
            try:
                found = await asyncio.to_thread(store.count)
            except Exception:  # tried again at the next round; uploads stay within the allowance
                log.exception("disk usage: counting the %s failed", name)
                continue
            if found is None:  # the store was configured again meanwhile
                continue
            files, nbytes, drift = found
            if drift is None:
                log.info("disk usage: %s: %d files, %.1f MB (counted in %.1f s, off the event loop)",
                         name, files, nbytes / 1048576, time.monotonic() - began)
            elif abs(drift) >= DRIFT_LOGGED:
                log.info("disk usage: %s: %d files, %.1f MB; the running total was %+.1f MB off",
                         name, files, nbytes / 1048576, drift / 1048576)
        await asyncio.sleep(limits.RESCAN_SECONDS if every is None else every)


STOP_SIGNALS = tuple(getattr(signal, name) for name in ("SIGTERM", "SIGINT")
                     if hasattr(signal, name))


def signal_name(number):
    try:
        return signal.Signals(number).name
    except ValueError:
        return str(number)


STOP_LIMIT = 5.0  # s: a stop signal the event loop has not taken by then breaks into it (--stop-limit)
BREAK_RETRY = 0.1  # s: between the tries of the break-in, until the stop runs
BREAK_TOLD = 5.0  # s: the log says so when the tries have not reached the stop by then
STOP_LIMIT_MAX = 3600.0  # s: --stop-limit's largest (far past any container runtime's stop time)


def stop_limit(text):
    """--stop-limit: seconds, from 0 (never break in) to STOP_LIMIT_MAX; anything else (inf,
    nan, a negative number, -0 too) is refused as the server starts, with this message."""
    try:
        seconds = float(text)
    except ValueError:
        seconds = math.nan
    # (nan is neither; -0 is 0, its sign is not)
    if not 0 <= seconds <= STOP_LIMIT_MAX or math.copysign(1, seconds) < 0:
        raise argparse.ArgumentTypeError("%r: seconds from 0 (never) to %g" % (text, STOP_LIMIT_MAX))
    return seconds


def glued(argv):
    """The command line with `--stop-limit -inf` (two words) as `--stop-limit=-inf`: argparse
    takes a word that begins with "-" for an option unless it looks like -1 or -1.5 (3.12; 3.14
    also -1e5) ("expected one argument"), and the value is refused by stop_limit's message as
    any other is. Only a number, after the option's full name: `--stop-limit -v` stays as it
    is."""
    argv = list(argv)
    for i in range(len(argv) - 1):
        if argv[i] == "--stop-limit" and argv[i + 1].startswith("-"):
            try:
                float(argv[i + 1])
            except ValueError:
                continue
            argv[i:i + 2] = [argv[i] + "=" + argv[i + 1]]
            break
    return argv


class BreakIn(KeyboardInterrupt):
    """Raised in the main thread wherever a held event loop is, when a stop signal has waited
    for it past StopRequest.limit: it ends what holds the loop, as a stop signal's
    KeyboardInterrupt did before #78, and the stop runs. A KeyboardInterrupt, which asyncio
    lets through to run() where it catches the others."""


def quiet_break_in(loop, context):
    """The loop's exception handler (StopRequest.install): a task a BreakIn ended is no error to
    log, its exception is seen in finish(). A connection's task (http_handler, from asyncio's
    streams) was logged as "Unhandled exception in client_connected_cb", with a traceback, after
    the saves. Anything else as asyncio has it."""
    if isinstance(context.get("exception"), BreakIn):
        return
    loop.default_exception_handler(context)


class StopRequest:
    """The stop signals (SIGTERM: `docker stop`; SIGINT: Ctrl+C), taken through the event loop
    (#78). A signal only notes itself here and wakes main(), which then ends from its own code:
    the tick loop's wait returns, and the stop runs as main() has it. Python's own way, a
    KeyboardInterrupt raised in the main thread at whatever it is doing, was lost when that was
    a weakref callback, a __del__ or a garbage collector callback (it is only printed there,
    "Exception ignored in ..."): the server ran on until the container runtime killed it, and
    none of the stop's saves were made.

    install(loop) takes them with a signal.signal handler that only hands the note to the loop
    (call_soon_threadsafe): nothing is raised where the signal lands, and every signal after
    the first is noted and changes nothing. Not with loop.add_signal_handler: the loop puts
    Python's default handlers back as it lets go of them (remove_signal_handler, its close), and
    a SIGTERM in that moment, taken by any thread still running, ended the process with -15
    after the saves (a flood of signals: 1 stop in 50).

    The last resort, for a loop held so long that it never takes the note (a bug, Python code
    that runs for good): a thread (watch) waits for the stop to begin, and `limit` seconds
    after the first signal (counted from the end of the start) it breaks into what holds the
    loop, as the signal itself did before: BreakIn raised in the main thread, again every
    BREAK_RETRY until the stop runs (raised where Python only prints it, it is lost, and the
    next try is not). The stop's steps then run (stop_once) and save everything, before the
    container runtime's kill. Never inside them: they begin by turning the break-in off."""

    def __init__(self):
        self.came = []  # the stop signals, in the order they came
        self.during_start = False  # the first one came before the server was serving
        self.serving_at = None  # main() sets serving once the start is done (its time here)
        self.ended = False  # end(): the stop is done, a signal is nothing from here
        self.stopping = asyncio.Event()
        self.loop = None
        self.limit = STOP_LIMIT  # s: see the class (main(): --stop-limit); 0: never
        self.first = self.first_at = None  # the first stop signal, and its time, from the handler
        self.at_stop = None  # main()'s stop: its steps (an async function), once it serves
        self.began = False  # stop_once() has begun them: never a break-in from here
        self.begun = threading.Event()  # (the same, for the watching thread)
        self.finished = asyncio.Event()  # stop_once() is done with them
        self.forcing = False  # the watching thread breaks into the loop (its signals: poking)
        self.poking = False
        self.broken = []  # the tasks a BreakIn ended (their exception: seen, never logged)
        self.own_tasks = set()  # finish()'s: the stop's own, never cancelled by it
        self.watcher = self.wake_fds = None
        self.wakeup_set = False  # the pipe is the signals' wakeup fd too (signal.set_wakeup_fd)
        self.closing = False

    @property
    def serving(self):
        return self.serving_at is not None

    @serving.setter
    def serving(self, on):
        self.serving_at = time.monotonic() if on else None

    def install(self, loop):
        """The signals are this loop's from here, and the thread that watches for a held loop
        is started (it waits for the first signal). Nothing in a thread other than the main
        one, where signals cannot be set (none is delivered there either)."""
        self.loop = loop
        if loop.get_exception_handler() is None:  # (someone else's: left as it is)
            loop.set_exception_handler(quiet_break_in)
        try:
            for number in STOP_SIGNALS:
                signal.signal(number, self.schedule)
        except ValueError:  # not the main thread
            return self
        if self.watcher is None:
            self.wake_fds = os.pipe()
            os.set_blocking(self.wake_fds[1], False)
            if os.name == "posix":  # (Windows: the Proactor loop's own, which Ctrl+C needs)
                # Python's C handler writes each signal's number there, at once: the thread
                # knows of the signal even while the main thread is in a call that does not
                # let Python's handler run (it then waits for that call, and says so)
                try:
                    old = signal.set_wakeup_fd(self.wake_fds[1], warn_on_full_buffer=False)
                    if old != -1:  # someone else's: left as it was
                        signal.set_wakeup_fd(old)
                    else:
                        self.wakeup_set = True
                except (ValueError, OSError):
                    pass
            self.watcher = threading.Thread(target=self.watch, args=(self.wake_fds[0],),
                                            name="stop-watch", daemon=True)
            self.watcher.start()
        return self

    def schedule(self, number, frame):
        """The handler: it runs in the main thread wherever that is (a weakref callback, a
        __del__, the loop's own code), so it only hands the note to the loop, which cannot fail
        there, nor raise. After end(), nothing. The watching thread's own signal (poking) is
        the break-in: BreakIn raised here, unless the stop has begun or this is the stop's own
        code (main(), run(), this class: where it would skip the stop instead of starting
        it; the next try comes BREAK_RETRY later)."""
        if self.ended:
            return
        if self.poking:
            self.poking = False
            if self.forcing and not self.began and (frame is None or frame.f_code not in OWN_CODE):
                try:
                    self.broken.append(asyncio.current_task(self.loop))
                except RuntimeError:  # no loop (a test's request)
                    pass
                raise BreakIn("the event loop was held past the stop's limit")
            return
        self.first_signal(number)
        try:
            self.loop.call_soon_threadsafe(self.note, number)
        except RuntimeError:  # the loop is closed: the stop is over
            self.came.append(number)

    def first_signal(self, number):
        """The handler (and run(), for a signal while the code was read): the first one wakes
        the watching thread. A plain write to a pipe: no lock that the code the signal landed
        in could hold."""
        if self.first is None:
            self.first, self.first_at = number, time.monotonic()
            if self.wake_fds is not None:
                try:
                    os.write(self.wake_fds[1], b"!")
                except OSError:
                    pass

    def watch(self, fd):
        """The watching thread: from the first stop signal, it waits for the stop to begin,
        and breaks into the loop when it has not, `limit` seconds after the signal (or after
        the start's end, for a signal during the start: the start reads its files whole)."""
        while True:  # the first stop signal: its number from Python's C handler, or "!" from ours
            try:
                byte = os.read(fd, 1)
            except OSError:
                return
            if not byte or self.closing:
                return
            if byte[0] in STOP_SIGNALS:
                if self.first is None:
                    self.first = byte[0]
                break
            if byte == b"!":
                break
        if self.first_at is None:
            self.first_at = time.monotonic()
        while True:
            if self.closing or self.begun.is_set() or not self.limit or math.isnan(self.limit):
                return  # (0, or nan set by code: never; the command line refuses nan)
            if self.serving_at is None:
                self.begun.wait(0.1)
                continue
            left = max(self.first_at, self.serving_at) + self.limit - time.monotonic()
            if left <= 0:
                break
            self.begun.wait(min(left, 1.0))  # (in steps: a limit set some other way stays a wait)
        log.warning("stop: %s came %g s ago and the event loop has not taken it: something holds "
                    "the loop (the watchdog's lines say what); the stop breaks into it",
                    signal_name(self.first), self.limit)
        self.forcing = True
        tried = time.monotonic()
        told = False
        while not self.closing and not self.begun.is_set():
            self.poke()
            self.begun.wait(BREAK_RETRY)
            if not told and time.monotonic() - tried >= BREAK_TOLD:
                told = True
                if not self.begun.is_set():
                    log.warning("stop: the event loop is still held %g s later: inside a call "
                                "that cannot be broken into; the stop waits for it",
                                BREAK_TOLD)

    def poke(self):
        """One try of the break-in: the first signal again, to the main thread itself (a call
        that waits there, a sleep or a select, then ends with EINTR), its handler told it is
        the break-in (poking)."""
        self.poking = True
        try:
            if hasattr(signal, "pthread_kill"):
                signal.pthread_kill(threading.main_thread().ident, self.first)
            else:  # Windows: Python's own flag, seen once the main thread runs Python code
                _thread.interrupt_main(self.first)
        except (OSError, ValueError, RuntimeError):
            pass

    def poked(self):
        """For the saves' handler (hold_stop_signals): True for a last try of the break-in
        that reached it after the stop had begun, which is not a signal that came."""
        if self.poking:
            self.poking = False
            return True
        return False

    async def stop_once(self):
        """main()'s stop (at_stop), once: from main()'s finally, or from run() when a break-in
        ended the loop's run outside main()'s own code. A second call waits for the first."""
        if self.began:
            await self.finished.wait()
            return
        self.began = True  # first: from here the break-in is nothing
        self.begun.set()
        self.stopping.set()  # main()'s wait ends too, when the stop runs from run(): no tick
        try:
            if self.at_stop is not None:
                await self.at_stop()
        finally:
            self.finished.set()

    def finish(self, runner, context=None):
        """run(), after a BreakIn ended the loop's run: the stop, if main() did not get to it
        (the BreakIn was raised in another task, main()'s still waits), on a task of its own,
        or the end of main()'s, when main() began it first (its wakeup was queued before this
        task: a loop freed just as the break-in came). That task is part of the stop: the stop
        does not cancel it with the others (end_the_others), and lets go of it once it is done.
        It runs in main()'s context (run()'s). A further try of the break-in before the stop
        begins ends this run too: once more."""
        loop = runner.get_loop()
        while True:
            for task in self.broken:
                if task is not None and task.done() and not task.cancelled():
                    task.exception()  # what the BreakIn ended: seen, not logged as an error
            del self.broken[:]
            if self.finished.is_set():
                return
            task = loop.create_task(self.stop_once(), context=context)
            self.own_tasks.add(task)
            task.add_done_callback(self.own_tasks.discard)
            try:
                loop.run_until_complete(task)
            except BreakIn:
                continue

    def close(self):
        """The watching thread ends (quiet(), at the very end; a test's cleanup)."""
        self.closing = True
        self.begun.set()
        if self.wakeup_set:
            self.wakeup_set = False
            try:
                signal.set_wakeup_fd(-1)
            except ValueError:  # not the main thread
                pass
        if self.wake_fds is not None:
            fds, self.wake_fds = self.wake_fds, None
            try:
                os.write(fds[1], b"!")
            except OSError:
                pass
            if self.watcher is not None:
                self.watcher.join(1)
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def note(self, number):
        """A stop signal (the loop calls this, never the signal itself)."""
        if not self.came:
            self.during_start = not self.serving
        self.came.append(number)
        self.stopping.set()

    async def wait(self, seconds):
        """True once a stop was asked for (at once if it was already), False after seconds.
        (True after them too when it was asked for meanwhile: a stop that a break-in began
        while this wait's time ran out, its end not yet taken by main().)"""
        if self.stopping.is_set():
            return True
        try:
            async with asyncio.timeout(seconds):
                await self.stopping.wait()
        except TimeoutError:
            return self.stopping.is_set()
        return True

    async def until_stopped(self, coro):
        """coro until it ends by itself or a stop is asked for, which cancels it at the await it
        is at (the --relay-only relay: it has nothing to save; the tick's Discord status
        update, shielded: the stop's saves never wait for it). Its result or exception, None
        when the stop cancelled it."""
        task = asyncio.ensure_future(coro)
        stopped = asyncio.ensure_future(self.stopping.wait())
        try:
            await asyncio.wait((task, stopped), return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopped.cancel()
            if not task.done():
                task.cancel()
                await asyncio.wait((task,))
        if task.cancelled() and self.stopping.is_set():
            return None
        return task.result()

    def said(self):
        """The log's line for the stop that was asked for, or None (main() ends another way).
        (After a break-in the loop may not have noted the signal yet: the handler's first.)"""
        first = self.came[0] if self.came else self.first
        if first is None:
            return None
        if self.during_start:
            return ("stop: %s during the start: the server stops now that it is done"
                    % signal_name(first))
        return "stop: %s: the server stops" % signal_name(first)

    def end(self):
        """The stop is done (main() once its saves are, run() after main()): from here a stop
        signal is nothing at all (a container runtime's second SIGTERM, a second Ctrl+C), and
        the handler stays ours, so that no thread can be ended by Python's default action while
        the loop closes and its threads are joined (quiet() then)."""
        self.ended = True
        try:
            for number in STOP_SIGNALS:
                signal.signal(number, self.schedule)  # (the held signals' handler, until now)
        except ValueError:  # not the main thread
            pass

    def quiet(self):
        """Every stop signal ignored, to the end of the process: run() calls it last, once the
        loop is closed and its threads joined. SIG_IGN rather than a handler of ours: Python
        puts the default action back for its own handlers as the interpreter ends, and a signal
        then ended the process with that signal's status instead of 0. The main thread blocks
        the signals meanwhile: one that comes then is dropped, rather than met in Python's
        handler table by SIG_IGN ("Signal 2 ignored due to race condition", printed)."""
        blocked = None
        try:
            if hasattr(signal, "pthread_sigmask"):
                blocked = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
            for number in STOP_SIGNALS:
                signal.signal(number, signal.SIG_IGN)
        except ValueError:  # not the main thread
            pass
        finally:
            if blocked is not None:
                signal.pthread_sigmask(signal.SIG_SETMASK, blocked)


def end_the_others(stop, keep=()):
    """At the stop, before the saves: every task of the loop but this one, keep and the stop's
    own (StopRequest.finish: they only wait for this stop to end) is cancelled, the open HTTP
    connections' first (each ends at the await it is at, its request not answered), as the
    loop's close cancelled them all before #78. They end once the loop runs again, after the
    saves: nothing they would have done is left out of them."""
    me = asyncio.current_task()
    for task in asyncio.all_tasks():
        if task is not me and task not in keep and task not in stop.own_tasks:
            task.cancel()


def stop_accepting(listening):
    """No new connection on the HTTP port from here, the server object left as it is: its
    listening sockets are taken off the loop. Server.close() would do it too, but on Python
    3.13 and later a connection accepted just before it then fails in the accept (an assertion,
    silent) and again as the process ends ("Exception ignored ... _SelectorTransport.__del__",
    the closed server woken a second time): about one busy stop in 20 on 3.14. Windows' loops
    accept another way (no remove_reader): Server.close() there."""
    loop = asyncio.get_running_loop()
    try:
        for sock in listening.sockets:
            loop.remove_reader(sock.fileno())
    except NotImplementedError:
        listening.close()


DISCORD_WAIT = 5  # s: at the stop, the Discord status update under way, before the offline one
SMALL_STORES = "the registrations, co-op ledger and friends"
JOURNALED_STORES = "notifications.json and scoreboards.json"


def hold_stop_signals(skip=None):
    """From here a stop signal (SIGTERM, SIGINT) is noted and ignored, until
    release_stop_signals(held): the stop's saves run with it, and a second `docker stop` or
    Ctrl+C in the middle would otherwise reach the loop's handler only once they are done, with
    nothing in the log (#70, #78). Each signal is noted once, and is then SIG_IGN until the log
    has told of it (tell_held): a flood of them costs the saves nothing, not even a handler's call
    each. None where signals cannot be set (a thread other than the main one): nothing is held
    then. skip: a call that says a signal is not one that came (StopRequest.poked: a last
    try of the break-in), which is then nothing at all."""
    came, previous = [], {}

    def noted(number, frame):
        if skip is not None and skip():
            return
        came.append(number)
        # the rest of this part of the stop: nothing. Only this signal: one of the others may
        # be waiting for its handler in this same round of Python's, which then finds SIG_IGN
        # and prints "Signal 15 ignored due to race condition"
        signal.signal(number, signal.SIG_IGN)

    try:
        for number in STOP_SIGNALS:
            previous[number] = signal.signal(number, noted)
    except ValueError:
        release_stop_signals((came, previous, noted))
        return None
    return came, previous, noted


def tell_held(held, during=SMALL_STORES):
    """The log tells of a signal held while `during` were written, once, and the next one is
    noted again."""
    if held is None:
        return
    came, previous, noted = held
    if came:
        log.info("stop: %s again while %s were written: ignored until they were",
                 signal_name(came[0]), during)
        del came[:]
        for number in previous:
            signal.signal(number, noted)


def release_stop_signals(held, during=SMALL_STORES):
    """The handlers as they were before hold_stop_signals(), and the log told of a signal that
    came meanwhile."""
    if held is None:
        return
    came, previous, _ = held
    for number, handler in previous.items():
        signal.signal(number, handler)
    if came:
        log.info("stop: %s again while %s were written: ignored until they were",
                 signal_name(came[0]), during)
        del came[:]


def own_error(error, handled):
    """error, for the log, without the exception that was being handled when it was raised
    (`handled`, and what led to it): a store's save that fails at the stop is raised while the
    signal's KeyboardInterrupt and CancelledError are, and its traceback would be theirs too.
    What the save's own code raised on the way is kept."""
    seen, todo = set(), [error]
    while todo and handled is not None:
        e = todo.pop()
        if id(e) in seen:
            continue
        seen.add(id(e))
        if e.__cause__ is handled:
            e.__cause__ = None
        if e.__context__ is handled:
            e.__context__ = None
        todo.extend(x for x in (e.__cause__, e.__context__) if x is not None)
    return type(error), error, error.__traceback__


def save_at_stop(server, held=None):
    """What the server writes as it stops, the boards last: their last write is megabytes, and
    whatever ends it early (the stop's time running out, a kill) costs the boards nothing,
    their journal has every change (#67); so for the notifications' write before them. The
    stores before them have no journal. Each is written whatever became of the others, so that
    the boards' last write is always reached (#70), and a stop signal waits until all of them
    are written (held: what hold_stop_signals() gave, when the caller already holds them): the
    signals no longer end the stop at all (#78), they are noted, and the log says so."""
    def ledger():
        if coop_ledger.LEDGER.dirty:
            coop_ledger.LEDGER.save()

    def friends_store():
        if server.friends.store.dirty or server.friends.store.saving:
            server.friends.store.save()

    if held is None:
        held = hold_stop_signals()
    stopping = sys.exc_info()[1]  # what ends main() when it is an exception
    try:
        try:
            # the registrations first: a restart now keeps the players (#93)
            for what, save in (("registrations", server.save_state), ("co-op ledger", ledger),
                               ("friends", friends_store)):
                try:
                    save()
                except Exception as e:  # noqa: BLE001 - the stores after it, and the boards, go on
                    log.error("stop: the %s could not be written", what,
                              exc_info=own_error(e, stopping))
        finally:
            tell_held(held, SMALL_STORES)
        # The stores with a journal, which loses nothing whatever ends the stop: the boards
        # last, reached whatever ends the notifications' write.
        try:
            notifications.STORE.stop()  # notifications.json gets what only its journal had
        except Exception as e:  # noqa: BLE001 - the boards are still written
            log.error("stop: the notifications could not be written",
                      exc_info=own_error(e, stopping))
        except BaseException as e:  # (not a stop signal: those are held)
            log.warning("stop: %s while notifications.json was written whole: not written, its "
                        "journal has every change; the boards are written all the same",
                        type(e).__name__)
            raise
        finally:
            scores.STORE.stop()  # scoreboards.json gets what only its journal had
    finally:
        release_stop_signals(held, JOURNALED_STORES)


async def main(stop=None):
    """The server until a stop signal (stop: run()'s StopRequest, already installed; one is
    installed on this loop when main() is run some other way)."""
    if stop is None:
        stop = StopRequest().install(asyncio.get_running_loop())
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="0.0.0.0", help="address to listen on")
    parser.add_argument("--port", type=int, default=int(os.environ.get("FORZA_LIVE_PORT", 21200)),
                        help="UDP port for the game (default 21200; Reach Live uses 21100)")
    parser.add_argument("--http-port", type=int, default=0,
                        help="TCP port for the game's title servers (LSP) and a JSON status "
                             "page (default: off)")
    parser.add_argument("--motd", default="Welcome to Forza Live", help="message sent to clients")
    parser.add_argument("--max-peers", type=int, default=1024)
    parser.add_argument("--event-unlocks", action="store_true",
                        help="require TU4 event-unlock clients; enrolled event rewards permit unicorns online")
    parser.add_argument("--rate-limit", type=int, default=RATE_LIMIT,
                        help="bytes per second the server relays for one player (bursts of 4 s)")
    parser.add_argument("--trusted-proxy", action="append", default=[], metavar="IP[/BITS]",
                        help="address of a tunnel agent (playit.gg) relaying the players: exempt "
                             "from the per-address limits, its players use the server relay "
                             "instead of hole punching unless --proxy-protocol-udp (repeatable; "
                             "env FORZA_TRUSTED_PROXIES, comma separated)")
    parser.add_argument("--proxy-http-port", type=int,
                        default=int(os.environ.get("FORZA_PROXY_HTTP_PORT", 0)),
                        help="the TCP port a tunnel publishes --http-port on, told to players "
                             "arriving through a trusted proxy (default: the same port; env "
                             "FORZA_PROXY_HTTP_PORT)")
    parser.add_argument("--proxy-protocol-udp", action="store_true",
                        default=os.environ.get("FORZA_PROXY_PROTOCOL_UDP", "0") == "1",
                        help="the UDP tunnel sends PROXY protocol v2 headers (playit.gg: its "
                             "Proxy Protocol set to proxy-protocol-v2): its new flows' players "
                             "get their public address for hole punching. Turn it on only after "
                             "the tunnel's setting (env FORZA_PROXY_PROTOCOL_UDP=1)")
    parser.add_argument("--proxy-protocol-tcp", action="store_true",
                        default=os.environ.get("FORZA_PROXY_PROTOCOL_TCP", "0") == "1",
                        help="the TCP tunnel sends PROXY protocol v2 headers: every connection "
                             "from a trusted proxy must start with one, and is logged and "
                             "limited under the player's address (env FORZA_PROXY_PROTOCOL_TCP=1)")
    parser.add_argument("--no-invites", action="store_true",
                        default=os.environ.get("FORZA_INVITES", "1") == "0",
                        help="log and drop every game invite (#90; env FORZA_INVITES=0). "
                             "Without it invites are delivered only between games that ask "
                             "before joining (FEATURE_INVITE_PICK), at most 4 per inviter in 30 s")
    parser.add_argument("--relay-after", type=float, default=relay_broker.OFFER_AFTER,
                        help="seconds two players relay through this server before they are "
                             "given a volunteer relay, when one is listed (default 8)")
    parser.add_argument("--relay-probation", type=float, default=relay_broker.PROBATION_TIME / 60, metavar="MIN",
                        help="minutes a newly listed volunteer relay is on probation (a small "
                             "share of the pairs; default %(default)g, 0: none)")
    relay = parser.add_argument_group(
        "volunteer relay", "run as a relay of a main server instead (--relay-only): no database, "
                           "no title services, game traffic only")
    relay.add_argument("--relay-only", action="store_true",
                       help="be a volunteer relay of the main server --relay-of")
    relay.add_argument("--relay-of", metavar="HOST:PORT", help="the main server's UDP address")
    relay.add_argument("--relay-id", metavar="ID", help="this relay's id in the main server's list")
    relay.add_argument("--relay-secret-file", metavar="FILE",
                       help="the secret the main server's operator made for this relay")
    relay.add_argument("--relay-bandwidth", type=float, default=0.0, metavar="MBIT",
                       help="the upload this relay offers, in Mbit/s: the main server gives it "
                            "no more players than that carries (default: no limit but its slots)")
    relay.add_argument("--relay-allow-private", action="store_true",
                       help="also relay to private and loopback addresses (a test on one LAN)")
    parser.add_argument("--stall-limit", type=float, default=watchdog.LIMIT_MS, metavar="MS",
                        help="log what holds the event loop longer than this (a datagram, a "
                             "title-service call, a web route, a timer): milliseconds, default "
                             "%(default)g; 0 turns the watchdog off")
    parser.add_argument("--stall-stack", type=float, default=watchdog.STACK_MS, metavar="MS",
                        help="also log where the loop was when it is held longer than this: "
                             "milliseconds, default %(default)g; 0: never")
    parser.add_argument("--stop-limit", type=stop_limit, default=STOP_LIMIT, metavar="S",
                        help="a stop signal that the event loop has not taken after this many "
                             "seconds (something holds the loop) breaks into what holds it, so "
                             "that the stop's saves are made before the container runtime's "
                             "kill: default %(default)g; 0: never")
    parser.add_argument("-v", "--verbose", action="store_true")
    lsp.add_arguments(parser)
    world.add_arguments(parser)
    campaign.add_arguments(parser)
    challenge.add_arguments(parser)
    args = parser.parse_args(glued(sys.argv[1:]))
    stop.limit = args.stop_limit
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(message)s")
    if args.relay_only:  # nothing below: no data folder, no HTTP port (relay_node.py)
        stop.serving = True  # nothing to read first: a stop signal ends the relay at once
        await stop.until_stopped(relay_node.run(args))
        if stop.said():
            log.info("%s", stop.said())
        return
    limits.configure_proxies(os.environ.get("FORZA_TRUSTED_PROXIES", ""), *args.trusted_proxy)
    if limits.TRUSTED_PROXIES:
        log.info("trusted proxies: %s", ", ".join(map(str, limits.TRUSTED_PROXIES)))
    lsp.configure(args)
    world.configure(args)
    campaign.configure(args, args.game_db)
    coop_ledger.configure(args.data_dir)
    stats.on_skill_write = coop_ledger.LEDGER.host_score
    challenge.configure(args)
    set_rate_limit(args.rate_limit)
    watchdog.WATCH.configure(args.stall_limit, args.stall_stack)
    watchdog.WATCH.wrap()  # the tasks from here have their steps timed
    counting = asyncio.create_task(keep_counted())  # the disk totals, never on this loop (#64)
    writing = asyncio.create_task(scores.keep_written())  # scoreboards.json whole: a thread's (#67)
    noting = asyncio.create_task(notifications.keep_written())  # notifications.json too

    loop = asyncio.get_running_loop()
    transport, server = await loop.create_datagram_endpoint(
        lambda: ForzaLive(args.motd, args.max_peers), local_addr=(args.host, args.port))
    if not ignore_port_unreachable(transport.get_extra_info("socket")):
        log.warning("cannot turn off SIO_UDP_CONNRESET: a datagram to a game that quit may stop "
                    "this server's UDP port until it restarts")
    server.proxy_udp, server.proxy_tcp = args.proxy_protocol_udp, args.proxy_protocol_tcp
    for on, what in ((server.proxy_udp, "UDP"), (server.proxy_tcp, "TCP")):
        if on:
            log.info("PROXY protocol v2 expected from the trusted proxies on %s", what)
            if not limits.TRUSTED_PROXIES:
                log.warning("--proxy-protocol-%s does nothing without --trusted-proxy",
                            what.lower())
    server.state_path = os.path.join(args.data_dir, STATE_FILE)
    server.load_state()
    server.friends.store.path = os.path.join(args.data_dir, friends.FILE)
    server.friends.store.load()
    server.events.db.close()
    server.events = events.Events(server, os.path.join(args.data_dir, "events.sqlite3"), args.event_unlocks)
    server.chat.path = os.path.join(args.data_dir, chat.FILE)
    server.chat.load()
    server.relays.offer_after = args.relay_after
    server.relays.probation_time = max(0.0, args.relay_probation) * 60
    server.relays.configure(args.data_dir)
    log.info("Forza Live listening on UDP %s:%d (epoch %04X)", args.host, args.port, server.epoch)
    listening = None  # the HTTP port's server, closed first at the stop
    if args.http_port:
        server.http_port = args.http_port
        server.proxy_http_port = args.proxy_http_port
        server.invites = not args.no_invites
        listening = await asyncio.start_server(lambda r, w: http_handler(server, r, w), args.host,
                                               args.http_port, limit=1 << 15)
        log.info("title servers and status page on http://%s:%d/", args.host, args.http_port)
    if watchdog.WATCH.on:
        log.info("event loop watchdog: logs what holds the loop over %g ms (stacks over %g ms)",
                 args.stall_limit, args.stall_stack)
    else:  # off: the datagrams are not even timed
        server.datagram_received = server.handle_datagram
    watchdog.WATCH.start()  # the heartbeat and the watcher thread: from here, not the start's loads
    timed = watchdog.WATCH.call  # each piece of the tick, timed by itself

    def flush_events():
        try:
            server.events.flush()
        except (OSError, sqlite3.Error):
            log.warning("community event delivery storage unavailable; retrying later")

    updating = loop.create_future()  # the Discord status update under way (none yet)
    updating.set_result(None)

    async def the_stop():
        """The stop, in this order (docs/operating.md, "Stopping the server"): run once, by
        StopRequest.stop_once."""
        held = hold_stop_signals(stop.poked)  # until every store is written: noted, and ignored
        if stop.said():
            log.info("%s", stop.said())
        # Nothing new from here: no connection on the HTTP port, no datagram (no player joins),
        # and the requests of the connections still open end where they are: none of them
        # changes a store after its save (the Discord wait below runs the loop again)
        for step in (lambda: listening is None or stop_accepting(listening),
                     transport.close,
                     lambda: end_the_others(stop, keep=(updating,)),
                     watchdog.WATCH.stop,  # the saves hold the loop, on purpose
                     counting.cancel, writing.cancel, noting.cancel,
                     limits.STORED.close,  # a count under way ends now: its thread does not
                     videos.STORED.close):  # hold the exit
            try:
                step()
            except Exception:  # noqa: BLE001 - nothing before the saves keeps them from being made
                log.exception("stop: a step before the saves failed; the saves are made all "
                              "the same")
        try:
            save_at_stop(server, held)
        finally:
            stop.end()  # the saves are done: every signal from here is ignored
        if not updating.done():  # its edit first, so that the offline one is the last
            await asyncio.wait((updating,), timeout=DISCORD_WAIT)
        if updating.done() and not updating.cancelled():
            updating.exception()  # (never raises: update() catches everything) seen, not logged
        if discord_status.enabled():
            discord_status.offline(args.data_dir)
        server.events.db.close()

    stop.at_stop = the_stop
    stop.serving = True  # a stop signal during the start was noted: it stops the server here
    try:
        ticks = 0
        while not await stop.wait(1):  # a stop signal ends this wait, never a tick half way
            ticks += 1
            timed("challenges.tick", server.challenges.tick)
            if ticks % 2 == 0:
                timed("world_tick", server.world_tick)
                timed("stats.settle", stats.settle)
            if ticks % 5 == 0:
                timed("expire", server.expire)
            timed("maybe_save_state", server.maybe_save_state)
            timed("friends.maybe_save", server.friends.store.maybe_save)
            timed("videos.tick", videos.tick)  # the video converter's results (videos.collect)
            timed("events.flush", flush_events)
            if ticks % 30 == 0 and discord_status.enabled():
                # urllib blocks: off the event loop, and never fatal (it catches everything).
                # A stop does not wait for it: on a bad network it takes tens of seconds (its
                # requests' timeouts, a name lookup with none), past the stop's 20 s
                updating = asyncio.ensure_future(asyncio.to_thread(
                    discord_status.update, server.status(), args.data_dir))
                await stop.until_stopped(asyncio.shield(updating))
    finally:
        await stop.stop_once()  # (a break-in may have begun it from run(): then it waits)


def run(came=()):
    """The command line (forza_live_server.py in the repository's root calls this, with the stop
    signals that came while the server's code was read: they stop it once it has started).

    A stop signal (SIGTERM: `docker stop`; SIGINT: Ctrl+C) is the event loop's (StopRequest):
    main() returns once the stop's saves are done, and the exit status is 0. Every signal after
    the first is ignored, to the end of the process (noted, and logged, during the saves). As a
    container's first process the server would ignore SIGTERM without a handler of its own."""
    stop = StopRequest()
    context = contextvars.copy_context()  # main()'s, and the stop's when run() runs it
    try:
        with asyncio.Runner() as runner:
            try:
                stop.install(runner.get_loop())
                for number in came:
                    stop.first_signal(number)
                    stop.note(number)
                try:
                    runner.run(main(stop), context=context)
                except BreakIn:  # a held loop broken into (StopRequest.watch): the stop runs
                    stop.finish(runner, context)
            finally:
                stop.end()  # (main() did, but for the relay and the other ways it ends)
        # the loop is closed, its threads joined: SIG_IGN to the end (finally)
    except KeyboardInterrupt:  # not a stop signal any more (those are the loop's): kept as before
        pass
    except journal.Unreadable:
        # scoreboards.json or notifications.json is there and cannot be read, nor its .bak (or
        # it is damaged and the .bak cannot be read): the log has said so, and the server does
        # not start without them (docs/operating.md, "Scores on disk", "Notifications on disk")
        sys.exit(1)
    finally:
        stop.quiet()
        stop.close()


# The stop's own code, where a break-in is never raised (StopRequest.schedule): in main() it
# would skip the stop's steps rather than run them
OWN_CODE = frozenset([main.__code__, run.__code__] + [
    f.__code__ for f in vars(StopRequest).values() if hasattr(f, "__code__")])


if __name__ == "__main__":
    run()
