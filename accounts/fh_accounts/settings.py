"""Settings of the website accounts service. Everything that differs between a test run and the
public site comes from environment variables, and every secret can come from a file instead
(NAME_FILE=/run/secrets/...); README.md lists them all.

Sign-in is django-allauth in headless mode (its JSON API for the static website), with Discord,
GitHub and an emailed code. Our own endpoints (me, logout-all, account delete, the game link,
likes and the player's own items) are django-ninja. Linking an account to the game's key checks the launcher's signed requests with the
game server's own code (forza_live.core.auth), imported from the repository (or the image's copy).
"""

import atexit
import ipaddress
import os
import re
import secrets
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

BASE_DIR = Path(__file__).resolve().parent.parent
# The game server's package (forza_live/), for its signed-request checks: beside manage.py in the
# image, one folder up in the repository.
if not (BASE_DIR / "forza_live").is_dir() and (BASE_DIR.parent / "forza_live").is_dir():
    sys.path.insert(1, str(BASE_DIR.parent))


def env(name, default=""):
    """$NAME, or the contents of the file $NAME_FILE names (for secrets)."""
    path = os.environ.get(name + "_FILE")
    if path:
        return Path(path).read_text().strip()
    return os.environ.get(name, default).strip()


def env_flag(name, default=False):
    value = env(name)
    return default if not value else value.lower() in ("1", "true", "yes", "on")


def networks(spec):
    return [ipaddress.ip_network(item, strict=False) for item in spec.replace(",", " ").split()]


DEBUG = env_flag("FORZA_ACCOUNTS_DEBUG")
TESTING = env_flag("FORZA_ACCOUNTS_TESTING") or sys.argv[1:2] == ["test"]

# The website's origin: the only origin trusted for CSRF, the host the service answers for, and
# the base of every redirect.
ORIGIN = env("FORZA_ACCOUNTS_ORIGIN", "https://forza.dyotson.dev").rstrip("/")
SITE_HOST = urlsplit(ORIGIN).hostname or "forza.dyotson.dev"

SECRET_KEY = env("DJANGO_SECRET_KEY")
if not SECRET_KEY:
    if not (DEBUG or TESTING):
        raise RuntimeError("set DJANGO_SECRET_KEY or DJANGO_SECRET_KEY_FILE (README.md, Settings)")
    SECRET_KEY = secrets.token_urlsafe(50)

ALLOWED_HOSTS = [SITE_HOST, "localhost", "127.0.0.1"]

# The website's nginx is the only way in from the internet. Its address (or network) is trusted
# for X-Real-IP; any other peer is taken at its own address. The admin is answered only for
# client addresses in FORZA_ADMIN_ALLOW (default this machine only).
TRUSTED_PROXIES = networks(env("FORZA_ACCOUNTS_PROXY"))
ADMIN_ALLOW = networks(env("FORZA_ADMIN_ALLOW", "127.0.0.1/32 ::1/128"))
API_DOCS = env_flag("FORZA_API_DOCS")  # the OpenAPI page at /api/docs (off in production)

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "members",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.discord",
    "allauth.socialaccount.providers.github",
    "allauth.headless",
]

MIDDLEWARE = [
    "members.middleware.ApiHeaders",
    "members.middleware.AdminOnlyFromAllowed",
    "members.middleware.AuthRoutes",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",  # the admin's CSS and scripts
    "django.contrib.sessions.middleware.SessionMiddleware",
    "members.middleware.FetchSiteCheck",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "members.middleware.SessionLifetime",
    "members.middleware.KnownBrowser",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "allauth.account.middleware.AccountMiddleware",
]

ROOT_URLCONF = "fh_accounts.urls"
WSGI_APPLICATION = "fh_accounts.wsgi.application"
AUTH_USER_MODEL = "members.User"

TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
    ]},
}]

# ---- Data: one SQLite file (and the email pepper beside it) ----

if TESTING and not env("FORZA_ACCOUNTS_DATA"):
    DATA_DIR = Path(tempfile.mkdtemp(prefix="accounts-test-"))
    atexit.register(shutil.rmtree, DATA_DIR, True)
else:
    DATA_DIR = Path(env("FORZA_ACCOUNTS_DATA", str(BASE_DIR / "data")))
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": env("FORZA_ACCOUNTS_DB", str(DATA_DIR / "accounts.sqlite3")),
        "OPTIONS": {
            # WAL, and synchronous=FULL: a power cut must not lose a committed write.
            "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;",
            "transaction_mode": "IMMEDIATE",
            "timeout": 5,
        },
    }
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
EMAIL_PEPPER_FILE = Path(env("FORZA_EMAIL_PEPPER_FILE", str(DATA_DIR / "email_pepper.bin")))
BACKUP_DIR = Path(env("FORZA_ACCOUNTS_BACKUPS", str(DATA_DIR / "backups")))

# allauth's rate limits live in the cache: in the database, so every worker shares them. Django's
# own cap of 300 rows would not hold them: above it every write deletes a third of the rows, lowest
# keys first, and the counters start again. Expired rows go nightly (members' nightly command).
CACHES = {"default": {"BACKEND": "django.core.cache.backends.db.DatabaseCache", "LOCATION": "cache",
                      "OPTIONS": {"MAX_ENTRIES": 200000}}}

# ---- Sessions and cookies ----

SESSION_ENGINE = "django.contrib.sessions.backends.db"
SESSION_COOKIE_NAME = "__Host-fh_session"
SESSION_COOKIE_SECURE = True
SESSION_COOKIE_HTTPONLY = True
# Lax, not Strict: allauth keeps the OAuth state in the session, and the provider sends the
# browser back with a cross-site top-level GET. Lax still keeps the cookie off every cross-site
# POST, frame and fetch.
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_PATH = "/"
SESSION_IDLE_DAYS = 30   # SESSION_COOKIE_AGE: refreshed at most once a day (members.middleware)
SESSION_MAX_DAYS = 90    # and never longer than this from the sign-in
SESSION_COOKIE_AGE = SESSION_IDLE_DAYS * 86400
MAX_SESSIONS = 20        # per account: a new sign-in ends the oldest

CSRF_COOKIE_NAME = "__Host-fh_csrf"
CSRF_COOKIE_SECURE = True
CSRF_COOKIE_HTTPONLY = False  # the page reads it into X-CSRFToken
CSRF_COOKIE_SAMESITE = "Strict"
CSRF_COOKIE_PATH = "/"
CSRF_HEADER_NAME = "HTTP_X_CSRFTOKEN"
CSRF_TRUSTED_ORIGINS = [ORIGIN]

# The website's nginx speaks plain HTTP to this service and says the visitor came over HTTPS.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "no-referrer"
X_FRAME_OPTIONS = "DENY"
MESSAGE_STORAGE = "django.contrib.messages.storage.session.SessionStorage"  # the admin's; no cookie
# HSTS and the redirect to HTTPS are the TLS proxy's: this service only ever sees the web nginx.
SILENCED_SYSTEM_CHECKS = ["security.W004", "security.W008"]
DATA_UPLOAD_MAX_MEMORY_SIZE = 16384

AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

# ---- allauth: headless, email by code, Discord and GitHub ----

HEADLESS_ONLY = True
HEADLESS_CLIENTS = ("browser",)
HEADLESS_SERVE_SPECIFICATION = False
# Where allauth sends the browser for its few non-API pages: back to the site's account page.
HEADLESS_FRONTEND_URLS = {
    "socialaccount_login_error": ORIGIN + "/account.html",
    "account_signup": ORIGIN + "/account.html",
}

ACCOUNT_ADAPTER = "members.adapters.AccountAdapter"
SOCIALACCOUNT_ADAPTER = "members.adapters.SocialAccountAdapter"
HEADLESS_ADAPTER = "members.adapters.HeadlessAdapter"
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*"]
ACCOUNT_USER_MODEL_USERNAME_FIELD = "username"  # the account id (members.models.User)
ACCOUNT_EMAIL_VERIFICATION = "none"  # the emailed code is the proof
ACCOUNT_UNIQUE_EMAIL = True
ACCOUNT_PREVENT_ENUMERATION = True
ACCOUNT_EMAIL_UNKNOWN_ACCOUNTS = False
ACCOUNT_LOGIN_BY_CODE_ENABLED = True
ACCOUNT_LOGIN_BY_CODE_MAX_ATTEMPTS = 5
ACCOUNT_LOGIN_BY_CODE_TIMEOUT = 600
ACCOUNT_LOGIN_BY_CODE_FORMAT = {"length": 8, "numeric": True, "dashed": False}
ACCOUNT_LOGIN_BY_CODE_SUPPORTS_RESEND = False  # a new code is a new request (members.views)
ACCOUNT_REAUTHENTICATION_TIMEOUT = 600  # "a recent sign-in" for deleting the account
ACCOUNT_DEFAULT_HTTP_PROTOCOL = "https"
ACCOUNT_SESSION_REMEMBER = True
ACCOUNT_LOGOUT_ON_GET = False

EMAIL_DAILY = int(env("FORZA_ACCOUNTS_EMAIL_DAILY", "200"))
LINKS_DAILY = int(env("FORZA_ACCOUNTS_LINKS_DAILY", "200"))
# The design's limits (community-accounts design, section 5) as allauth rate limits, which
# members.views and members.adapters consume. Rates are amount/period/per: "ip" is the visitor's
# address (X-Real-IP from the trusted nginx), "key" the email address's HMAC, or "all".
ACCOUNT_RATE_LIMITS = {
    "signin_start": "20/h/ip",                       # Discord and GitHub sign-in starts
    "new_account": "5/d/ip,1000/d/key",              # new accounts, per IP and (key "all") in all
    # Code mails: per IP and per mailbox (members.identity.mailbox_key: one for every spelling).
    "request_login_code": "5/h/ip,20/d/ip,3/h/key,5/d/key",
    # The same for a browser that signed in with the address before (members.views.KNOWN_COOKIE):
    # a budget of its own, which nobody else's requests for that address can use up.
    "request_login_code_known": "5/h/ip,20/d/ip,3/h/key,5/d/key",
    "code_failed": "20/h/ip",                        # wrong codes, per IP (5 tries per code besides)
    "login_code_mail_all": "%d/d/key" % EMAIL_DAILY,  # code mails in all, then email sign-in pauses
    # Of those, the mails to addresses that never finished a sign-in (new accounts too): half, so
    # the other half is always left for accounts that have signed in before.
    "login_code_mail_new": "%d/d/key" % max(1, EMAIL_DAILY // 2),
    # The game link (members.links). "key" is the XUID, the account, or "all".
    "game_call": "600/h/key",          # signed launcher calls per XUID (polling included)
    "link_start": "5/h/key",           # link requests per XUID
    "link_try": "10/10m/key",          # claims, and peeks that found nothing, per account
    "link_code_failed": "100/m/key",   # codes that found nothing, in all: then codes stop 10 minutes
    "link_change": "1/d/key",          # a new link, per XUID and per account
    "new_link": "%d/d/key" % LINKS_DAILY,  # new links in all
    # Likes and the player's own items (members.likes). "key" is the account.
    "like": "120/h/key,500/d/key",     # likes given or taken back
    "item_delete": "20/d/key",         # photos and designs deleted from the account page
    # The hub (members.hub). "key" is the account.
    "hub_upload": "5/d/key,20/d/ip",   # new mods and packs (drafts)
    # Their files: every PUT of a file that passes the sign-in, counted before its body is read,
    # also the ones refused later (two attempts for each of the day's 5 drafts).
    "hub_file": "10/d/key",
    "hub_report": "20/d/key",          # reports
    # allauth's password and signup forms are not routed (no passwords); closed all the same.
    "login": "20/h/ip",
    "signup": "5/d/ip",
    "login_failed": "20/h/ip,5/10m/key",
}

SOCIALACCOUNT_ONLY = False
SOCIALACCOUNT_AUTO_SIGNUP = True
SOCIALACCOUNT_EMAIL_REQUIRED = False
SOCIALACCOUNT_EMAIL_AUTHENTICATION = False   # accounts are never merged by email
SOCIALACCOUNT_EMAIL_AUTHENTICATION_AUTO_CONNECT = False
SOCIALACCOUNT_QUERY_EMAIL = False
SOCIALACCOUNT_STORE_TOKENS = False
SOCIALACCOUNT_LOGIN_ON_GET = False


def provider(name, **extra):
    client_id = env("FORZA_%s_CLIENT_ID" % name.upper())
    secret = env("FORZA_%s_CLIENT_SECRET" % name.upper())
    apps = [{"client_id": client_id, "secret": secret}] if client_id and secret else []
    return {"APPS": apps, "OAUTH_PKCE_ENABLED": True, **extra}


SOCIALACCOUNT_PROVIDERS = {
    # identify: the user's id (and name, which is not kept); no email address. prompt=none skips
    # the consent screen for a returning player.
    "discord": provider("discord", SCOPE=["identify"], AUTH_PARAMS={"prompt": "none"}),
    # No scope: public profile only, of which only the numeric id is kept.
    "github": provider("github", SCOPE=[]),
}

# ---- The sign-in mail: an authenticated SMTP relay over TLS ----

EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = env("FORZA_SMTP_HOST")
EMAIL_PORT = int(env("FORZA_SMTP_PORT", "587"))
EMAIL_HOST_USER = env("FORZA_SMTP_USER")
EMAIL_HOST_PASSWORD = env("FORZA_SMTP_PASSWORD")
EMAIL_USE_SSL = EMAIL_PORT == 465
EMAIL_USE_TLS = not EMAIL_USE_SSL
EMAIL_TIMEOUT = 20
DEFAULT_FROM_EMAIL = env("FORZA_SMTP_FROM", "signin@" + SITE_HOST)
SERVER_EMAIL = DEFAULT_FROM_EMAIL
EMAIL_SIGNIN_ENABLED = bool(EMAIL_HOST) or TESTING

# ---- The game link (members.links) ----

# The game server's data folder, mounted read-only: friends.json (the keys), players/ (gamertags
# and signed sign-ins) and banned_xuids.json. Without it, linking is off.
GAME_DATA = Path(env("FORZA_GAME_DATA")) if env("FORZA_GAME_DATA") else None
LINK_MINUTES = 10        # a link request lasts this long
LINK_CODES_OFF_MINUTES = 10  # codes stop this long after too many wrong ones (link_code_failed)

# ---- Likes and the player's own items (members.likes, members.items) ----

# The photos and designs are read from FORZA_GAME_DATA too (community.json, designs.json). A
# key's likes count in public as soon as it qualifies for its link (a result on the boards at any
# time, a speed trap is enough: members.game.played). A wait can be added: its first sign-in signed by its key
# LIKES_AFTER_HOURS old and signed sign-ins on LIKES_SIGNED_DAYS days (the game server's
# firstSigned and signedDays). Both 0, no wait, by default.
LIKES_AFTER_HOURS = int(env("FORZA_LIKES_AFTER_HOURS", "0"))
LIKES_SIGNED_DAYS = int(env("FORZA_LIKES_SIGNED_DAYS", "0"))
LIKE_COUNTS_SECONDS = 60  # the public totals are counted again at most this often (per worker)
# The likes of a photo or design that is no longer in community.json or designs.json (the operator
# deleted it, the game removed it, the screening took it down) are deleted once it has been missing
# this long (members.moderation, run by nightly), so a file that is briefly missing wipes nothing.
LIKES_PURGE_GRACE_DAYS = 7
# The game server's HTTP port, for its owner-only delete route (forza_live/content/owners.py),
# reached directly, never through the tunnel or a proxy, with its own token. Without both,
# deleting from the account page is off (503).
GAME_URL = env("FORZA_GAME_URL").rstrip("/") or None
OWNER_TOKEN = env("FORZA_OWNER_TOKEN")
GAME_TIMEOUT = 10

# ---- Photo of the Month (members.potm) ----

# The first contest month, YYYY-MM (UTC). Unset: no contest, and its routes answer 404.
POTM_FROM = env("FORZA_POTM_FROM")
if POTM_FROM and not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", POTM_FROM):
    raise RuntimeError("FORZA_POTM_FROM is a month, YYYY-MM (README.md, Photo of the Month)")
# A like counts for the contest only when the account linked to its key was at least this many
# days old when the like was given (on top of the public totals' rules). 0, no age rule, by default.
POTM_ACCOUNT_DAYS = int(env("FORZA_POTM_ACCOUNT_DAYS", "0"))
POTM_TOP = 20             # entries in the public standings
POTM_SECONDS = 60         # the standings are counted again at most this often (per worker)

# ---- The mods and texture packs hub (members.hub; hub/ beside forza_live/ for its worker) ----

# Off unless FORZA_HUB=1: every /api/hub/ route answers 404 and no upload is taken.
HUB = env_flag("FORZA_HUB")
# The folders the hub shares with its scanning worker and its download host (hub/README.md):
# incoming (this service writes uploads and jobs; the worker reads them), checked (the worker
# writes clean zips and results; this service reads and removes them) and public (this service
# copies approved zips there; the download host serves it read-only). Never inside a web root.
HUB_DIR = Path(env("FORZA_HUB_DIR", str(DATA_DIR / "hub")))
HUB_INCOMING = Path(env("FORZA_HUB_INCOMING", str(HUB_DIR / "incoming")))
HUB_CHECKED = Path(env("FORZA_HUB_CHECKED", str(HUB_DIR / "checked")))
HUB_PUBLIC = Path(env("FORZA_HUB_PUBLIC", str(HUB_DIR / "public")))
# The download host's origin, another host name than the site's: https://downloads.example
HUB_DOWNLOADS = env("FORZA_HUB_DOWNLOADS").rstrip("/")
if HUB and not HUB_DOWNLOADS.startswith("https://") and not (DEBUG or TESTING):
    raise RuntimeError("FORZA_HUB=1 needs FORZA_HUB_DOWNLOADS, the download host (https://...)")
if HUB and urlsplit(HUB_DOWNLOADS).hostname == SITE_HOST:
    raise RuntimeError("FORZA_HUB_DOWNLOADS must be another host name than the site's")
HUB_MAX_BYTES = int(env("FORZA_HUB_MAX_MB", "512")) << 20   # one upload
HUB_QUOTA_BYTES = int(env("FORZA_HUB_QUOTA_GB", "50")) << 30  # everything the hub keeps on disk
HUB_QUEUE_MAX = 100       # uploads waiting for the worker or a maintainer, in all
HUB_OPEN_MAX = 3          # an account's items waiting (draft, uploading, queued or in review)
HUB_REPORTS_HIDE = 3      # reports from keys that count that hide a live item until it is checked
HUB_SECONDS = 60          # the public list is made again at most this often (per worker)

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = False
USE_TZ = True
# The admin's static files, served by WhiteNoise; like /admin/, nginx does not pass /static/ on.
STATIC_URL = "/static/"
STATIC_ROOT = Path(env("FORZA_ACCOUNTS_STATIC", str(BASE_DIR / "static")))
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"
                    if not TESTING else "django.contrib.staticfiles.storage.StaticFilesStorage"},
}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"plain": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "plain"}},
    "root": {"handlers": ["console"], "level": "INFO"},
    # Request lines carry codes and states in their query strings: never log them.
    "loggers": {"django.request": {"level": "ERROR"}, "django.server": {"level": "ERROR"},
                # The game server's modules (members.game): their notes on each reload of
                # friends.json and on each refused signature are the game server's to log.
                "forza-live": {"level": "WARNING"}, "forza_live": {"level": "WARNING"}},
}
