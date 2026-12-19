"""Central configuration.

Values come from (highest priority first):
  1. Railway / Docker environment variables
  2. config.env  (next to this file; copy config.envx -> config.env and edit it)
  3. the defaults below
"""
import os
from pathlib import Path

from version import __version__


def _load_env_file():
    for name in ("config.env",):
        path = Path(__file__).resolve().with_name(name)
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if key and key not in os.environ:  # real environment variables always win
                os.environ[key] = value


_load_env_file()


def _int(name, default):
    try:
        return int(float(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return int(default)


def _float(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return float(default)


def _bool(name, default=True):
    v = os.environ.get(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _str(name, default=""):
    v = os.environ.get(name)
    return default if v is None or v.strip() == "" else v.strip()


# --- Telegram credentials -------------------------------------------------
API_ID = _int("API_ID", 0)
API_HASH = os.environ.get("API_HASH", "")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
OWNER_ID = _int("OWNER_ID", 0)

# Premium account string session -> uploads up to 4 GB (a normal bot is limited to 2 GB).
# The premium account does NOT need to join / administer any channel.
STRING_SESSION = _str("STRING_SESSION")

# MongoDB connection string. Keeps settings, thumbnails, authorized users, limits and the bot login
# between restarts without any volume (handy on Railway). Without it /data (volume) is used.
DATABASE_URL = _str("DATABASE_URL")

# Comma separated user IDs / group IDs that may use the bot (owner is always allowed)
AUTHORIZED_CHATS = {
    int(x)
    for x in os.environ.get("AUTHORIZED_CHATS", "").replace(" ", "").split(",")
    if x.lstrip("-").isdigit()
}

# Telegram rewrites file names longer than 64 characters (spaces -> underscores, brackets dropped, cut).
# The bot therefore shortens long names to 64 characters (title shortened, S01E05 part kept; the caption keeps the full name).
# Optional: NAME_VIA_USER=1 uploads long names with the STRING_SESSION account instead (experimental).
NAME_VIA_USER = _bool("NAME_VIA_USER", False)
LONG_NAME = 60  # Telegram rewrites some names even at 64 characters, so stay a little below

# --- Force subscribe (WZML-X style) -----------------------------------------
# Channels / groups a user must join before using the bot. IDs (-100...) or @usernames, space or comma separated.
# The bot must be an admin there. The owner is never checked. Empty = off.
FSUB_IDS = [x for x in os.environ.get("FSUB_IDS", "").replace(",", " ").split() if x]

# --- Log channels (the bot must be admin there; nothing else is needed) ----
# ALL_LOG_ID is the default for the three below. Set a specific one to send that log somewhere else.
ALL_LOG_ID = _int("ALL_LOG_ID", 0)
LINKS_LOG_ID = _int("LINKS_LOG_ID", 0)  # every leech link + who started it
LEECH_LOG_ID = _int("LEECH_LOG_ID", 0)  # a copy of every leeched file
MIRROR_LOG_ID = _int("MIRROR_LOG_ID", 0)  # reserved for mirror tasks (this bot only leeches)


def log_id(kind):
    """Chat id for log ``kind`` ("links" | "leech" | "mirror"), 0 when logging is off."""
    return {"links": LINKS_LOG_ID, "leech": LEECH_LOG_ID, "mirror": MIRROR_LOG_ID}[kind] or ALL_LOG_ID


# --- Commands / start message ----------------------------------------------
# COMMAND_SUFFIX=1  ->  /leech1 /l1 /usetting1 /us1 /status1 ... (/start never changes)
COMMAND_SUFFIX = _str("COMMAND_SUFFIX", "")
ST_TEXT = _str("ST_TEXT", "Now, This bot will send all your files and links here. Start Using ...")
ST_BUTTON_1 = _str("ST_BUTTON_1", "OWNER:https://t.me/sanemi111")
ST_BUTTON_2 = _str("ST_BUTTON_2", "UPDATES:https://t.me/+RubcD9bIv8tlY2I1")

# --- Tasks ----------------------------------------------------------------
# Limits below can be changed live by the owner with /botsettings. 0 = unlimited.
# The owner is never limited.
BOT_MAX_TASKS = _int("BOT_MAX_TASKS", _int("MAX_CONCURRENT", 0))  # 0 = unlimited
USER_MAX_TASKS = _int("USER_MAX_TASKS", 0)  # 0 = unlimited
LEECH_LIMIT = _float("LEECH_LIMIT", 0)  # GB per task
DIRECT_LIMIT = _float("DIRECT_LIMIT", 0)  # GB, direct links (aria2)
YTDLP_LIMIT = _float("YTDLP_LIMIT", 0)  # GB, yt-dlp links
DAILY_TASK_LIMIT = _int("DAILY_TASK_LIMIT", 0)  # tasks per user per day
# Upload queue: how many tasks of ONE user may upload at the same time. The others finish download / extract /
# zip first and then wait in line (first come, first served). 0 = queue off.
UPLOAD_QUEUE = _int("UPLOAD_QUEUE", 1)
OWNER_UPLOAD_QUEUE = _bool("OWNER_UPLOAD_QUEUE", True)  # False = the owner is never queued
# The "Task Started" PM is deleted after this many seconds (0 = keep it).
TASK_MSG_DELETE = _int("TASK_MSG_DELETE", 20)
# Seconds after a task ended until the leeched files and the task messages are deleted from the GROUP (0 = keep).
# Copies in your PM and dump chats are never touched.
AUTO_DELETE_FILES = max(0, _int("AUTO_DELETE_FILES", 0))
DELETE_LINKS = _bool("DELETE_LINKS", False)  # like WZML-X: delete the command (and the message it replies to) when the task starts
EXTRACT_NICE = max(0, min(_int("EXTRACT_NICE", 10), 19))  # 0 = off; only gives CPU to the bot when it asks for it, the extraction is not slower otherwise
UPLOAD_STALL = max(0, _int("UPLOAD_STALL", 600))  # seconds without any uploaded byte before a task is stopped (0 = off)
UPLOAD_PARALLEL = max(1, _int("UPLOAD_PARALLEL", 1))  # files of one task uploaded at the same time

DOWNLOAD_DIR = os.environ.get("DOWNLOAD_DIR", "/app/downloads")
# Telegram bot upload limit is 2000 MiB per file; bigger files are split automatically.
SPLIT_SIZE = _int("SPLIT_SIZE", 2097152000)
MULTI_LIMIT = _int("MULTI_LIMIT", 0)  # most links one -i / -b command may start (0 = no limit, like WZML-X)
PREMIUM_SPLIT = max(1000, min(_int("PREMIUM_SPLIT_MB", 4000), 4000)) * 1024 * 1024  # like WZML-X: 4000 MiB parts with a Premium STRING_SESSION; lower PREMIUM_SPLIT_MB if Telegram ever refuses a part
ARIA_SECRET = os.environ.get("ARIA_SECRET", "leechsecret")

# --- Uphoster (PixelDrain) -----------------------------------------------
# Default PixelDrain API key for everybody. Users can set their own in /us -> Mirror Settings.
PIXELDRAIN_KEY = _str("PIXELDRAIN_KEY")

# --- Google Drive / rclone (/mirror, GDrive links) -------------------------
# Put token.pickle and rclone.conf next to the bot (repo root or the data folder) or send them with /us.
# Default Drive folder id for mirrors of users who have no token of their own.
GDRIVE_ID = _str("GDRIVE_ID")
# True: the owner's token.pickle (or the bot's token.pickle) is also used for everybody who has no token of their own.
GDRIVE_SHARED = _bool("GDRIVE_SHARED", True)

# --- Thumbnails ------------------------------------------------------------
# Longest side of the HD thumbnail in pixels (it is also kept under 200 KB).
THUMB_MAX = max(160, min(_int("THUMB_MAX", 1280), 2000))
# Send a full-size HD cover too when the Telegram library supports it.
USE_COVER = _bool("USE_COVER", True)

# --- Status message -------------------------------------------------------
STATUS_INTERVAL = max(3, _int("STATUS_INTERVAL", 6))  # seconds between live status edits
TASKS_PER_PAGE = max(1, _int("TASKS_PER_PAGE", 5))

# --- Upload speed ---------------------------------------------------------
# Multi-session parallel uploader. Falls back to the library uploader if anything goes wrong.
FAST_UPLOAD = _bool("FAST_UPLOAD", True)
UPLOAD_SESSIONS = max(1, min(_int("UPLOAD_SESSIONS", 8), 20))  # parallel MTProto connections per file
UPLOAD_WORKERS = max(1, min(_int("UPLOAD_WORKERS", 2), 8))  # in-flight requests per connection

# --- Repo stats (/stats -> Repo Stats) -------------------------------------
BOT_VERSION = _str("BOT_VERSION", __version__)
UPSTREAM_REPO = (
    _str("UPSTREAM_REPO", "1sanemitemp-sketch/OWNLEECH")  # "owner/repo" or the full GitHub URL
    .replace("https://github.com/", "").replace("http://github.com/", "").removesuffix("/").removesuffix(".git")
)
UPSTREAM_BRANCH = _str("UPSTREAM_BRANCH", "main")
FFMPEG_TIMEOUT = _int("FFMPEG_TIMEOUT", 7200)  # seconds one -ff FFmpeg command may run on one file
TIMEZONE = _str("TIMEZONE", "Asia/Dhaka")  # shown in the restart message
AUTO_UPDATE = _bool("AUTO_UPDATE", True)  # start.sh / /restart pull the newest code from UPSTREAM_REPO first
GITHUB_TOKEN = _str("GITHUB_TOKEN")  # only for a private UPSTREAM_REPO

# --- Persistent data (settings, thumbnails, auth list) --------------------
# On Railway: attach a Volume. RAILWAY_VOLUME_MOUNT_PATH is set automatically.
DATA_DIR = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") or os.environ.get("DATA_DIR") or "/data"
