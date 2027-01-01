"""Leech Bot - WZML-X style Telegram leech bot (direct links + yt-dlp).

Features: Aria2 / yt-dlp downloads, zip / extract / rename, auto split for the 2GB bot limit,
multi-session fast uploader, WZML-X style live status, per-user settings panel (/us) with
caption fonts, group leech with delivery to the user's PM, auto command menu.
"""
import asyncio
import html
import itertools
import inspect
import io
import json
import hashlib
import logging
import math
import mimetypes
import os
import re
import secrets
import shutil
import sys
import tempfile
import time
import urllib.parse
from glob import glob

import aiohttp
import psutil
import yt_dlp

import config as C
import db
import fastupload
import gdrive as G
import limits
import rclone as RC
import tools
import rename_utils as R
import settings as S
import statsui
import utils as U
from compat import (
    BLUE,
    GREEN,
    KB,
    LIB_LABEL,
    RED,
    B,
    Client,
    edit,
    enums,
    errors,
    filters,
    init_styles,
    reply,
    reply_kwargs,
    send,
    tg,
    types,
)

LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "log.txt")
_handlers = [logging.StreamHandler()]
try:  # same idea as WZML-X: everything is also written to log.txt, /log sends it to the owner
    from logging.handlers import RotatingFileHandler

    _handlers.append(RotatingFileHandler(LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=1, encoding="utf-8"))
except OSError:
    LOG_FILE = None
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", handlers=_handlers
)
log = logging.getLogger("leechbot")

# uvloop (if installed) gives noticeably lower overhead under heavy upload / download load
try:
    import uvloop

    loop = uvloop.new_event_loop()
except Exception:  # noqa: BLE001
    loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)


def make_client():
    db.init()
    bot_id = (C.BOT_TOKEN.split(":")[0] or "0") if C.BOT_TOKEN else "0"
    saved_session = db.kv_get(f"session_{bot_id}") if db.ENABLED else None
    wanted = {
        "api_id": C.API_ID,
        "api_hash": C.API_HASH,
        "bot_token": C.BOT_TOKEN,
        "parse_mode": enums.ParseMode.HTML,
        "in_memory": False,  # keep the auth key: a fresh key on every restart makes Telegram answer 500
        "workdir": str(limits.DATA),
        "workers": 16,
        "max_concurrent_transmissions": 8,
        "sleep_threshold": 60,
    }
    if saved_session:  # login stored in MongoDB: no new auth key on every restart, no volume needed
        wanted["session_string"] = saved_session
        wanted["in_memory"] = True
    accepted = set(inspect.signature(Client.__init__).parameters)
    return Client(f"leechbot_{bot_id}", **{k: v for k, v in wanted.items() if k in accepted})


def _fernet():
    import base64

    from cryptography.fernet import Fernet

    key = hashlib.sha256(b"ownleech-session:" + C.BOT_TOKEN.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def sess_get():
    """The string session saved from /botsettings (stored encrypted, never shown anywhere)."""
    try:
        raw = db.kv_get("user_session")
        if raw is None and (limits.DATA / "user_session.enc").is_file():
            raw = (limits.DATA / "user_session.enc").read_text()
        return _fernet().decrypt(raw.encode()).decode() if raw else ""
    except Exception as e:  # noqa: BLE001
        log.warning("saved string session could not be read: %r", e)
        return ""


def sess_put(value):
    raw = _fernet().encrypt(value.encode()).decode() if value else ""
    db.kv_set("user_session", raw or None)
    path = limits.DATA / "user_session.enc"
    try:
        if raw:
            path.write_text(raw)
        elif path.exists():
            path.unlink()
    except OSError:
        pass


def make_user_client(session=None):
    """Premium account (STRING_SESSION) used only for uploads bigger than 2 GB."""
    session = session or C.STRING_SESSION or sess_get()
    if not session:
        return None
    wanted = {
        "api_id": C.API_ID,
        "api_hash": C.API_HASH,
        "session_string": session,
        "parse_mode": enums.ParseMode.HTML,
        "in_memory": True,
        "no_updates": True,
        "workers": 4,
        "max_concurrent_transmissions": 8,
        "sleep_threshold": 60,
    }
    accepted = set(inspect.signature(Client.__init__).parameters)
    return Client("leechuser", **{k: v for k, v in wanted.items() if k in accepted})


app = make_client()
USER = make_user_client()  # started in main() only when the account is Premium
USER_ID = 0
STAGE = {}  # token -> future resolved when the bot receives the staged upload of the premium account

BOOT = time.time()
SESSION: aiohttp.ClientSession = None
BOT_USERNAME = ""
SUF = C.COMMAND_SUFFIX


def cmds(*names):
    """Command names with COMMAND_SUFFIX appended (/start is never suffixed)."""
    return [n + SUF for n in names]


TASKS = {}
PENDING = {}
STATUS = {}  # chat_id -> {"msg", "page", "text", "until", "reply_to"}
STATUS_LOCK = asyncio.Lock()
BG = set()
UA = {"User-Agent": "Wget/1.12"}  # same as WZML-X: some file hosts serve other content to browsers
ARIA_PROC = None

AUTH_DB = S.DATA / "auth.json"
try:
    _saved_auth = db.kv_get("auth") if db.ENABLED else None
    AUTH = set(_saved_auth if _saved_auth is not None else json.loads(AUTH_DB.read_text()))
except Exception:  # noqa: BLE001
    AUTH = set()


def save_auth():
    tmp = AUTH_DB.with_suffix(".tmp")
    tmp.write_text(json.dumps(sorted(AUTH)))
    os.replace(tmp, AUTH_DB)
    db.kv_set("auth", sorted(AUTH))


def _quiet_answer():
    """A button pressed on an old / already answered query raises QUERY_ID_INVALID: ignore it."""
    from pyrogram.types import CallbackQuery

    orig = CallbackQuery.answer

    async def answer(self, *args, **kwargs):
        try:
            return await orig(self, *args, **kwargs)
        except (errors.QueryIdInvalid, errors.MessageNotModified):
            return None

    CallbackQuery.answer = answer


try:
    _quiet_answer()
except Exception:  # noqa: BLE001 - stubs / old library
    pass


# ------------------------------------------------------------------ helpers
def spawn(coro):
    t = asyncio.ensure_future(coro)
    BG.add(t)
    t.add_done_callback(BG.discard)
    return t


async def run(*cmd, cwd=None, timeout=600):
    p = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, cwd=cwd, preexec_fn=low_priority
    )
    try:
        out, err = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:  # a stuck ffmpeg / ffprobe / mediainfo must never freeze a task
        p.kill()
        log.warning("%s timed out after %ss and was killed", cmd[0], timeout)
        return -9, "", "timed out"
    except asyncio.CancelledError:  # task cancelled: do not leave ffmpeg / ffprobe running
        p.kill()
        raise
    return p.returncode, out.decode(errors="ignore"), err.decode(errors="ignore")


def natural_key(path):
    """E1, E2 ... E10 order (not E1, E10, E2): digits compare as numbers, folders first-to-last."""
    return [
        [(0, int(x)) if x.isdigit() else (1, x.lower()) for x in re.split(r"(\d+)", part) if x != ""]
        for part in path.split(os.sep)
    ]


def list_files(d):
    out = []
    for root, _, fs in os.walk(d):
        for f in fs:
            if not f.endswith(".aria2"):
                out.append(os.path.join(root, f))
    return sorted(out, key=natural_key)


def authorized(m):
    uid = m.from_user.id if m.from_user else 0
    ids = C.AUTHORIZED_CHATS | AUTH
    return uid == C.OWNER_ID or uid in ids or m.chat.id in ids


def can_use(uid, chat_id):
    ids = C.AUTHORIZED_CHATS | AUTH
    return uid == C.OWNER_ID or uid in ids or chat_id in ids


async def not_yours(q):
    """WZML-X "Not Yours!": only the user who sent the command (or the owner) may press its buttons."""
    cmd = getattr(q.message, "reply_to_message", None)
    asker = getattr(getattr(cmd, "from_user", None), "id", None)
    if asker and q.from_user.id not in (asker, C.OWNER_ID):
        await q.answer("Not Yours!", show_alert=True)
        return True
    return False


def is_private(m):
    return m.chat.type == enums.ChatType.PRIVATE


# ------------------------------------------------------------------ task model
class Cancelled(Exception):
    pass


class LimitError(RuntimeError):
    pass


class DiskFull(LimitError):
    """The download does not fit on the disk right now (other tasks use it): the task waits instead of failing."""

    def __init__(self, need, free):
        self.need, self.free = need, free
        super().__init__(
            f"Not enough free disk space: this needs {U.hsize(need)} but only {U.hsize(free)} is free."
        )


def over_limit(t, total, key):
    """Raise LimitError when the task does not fit on the disk, or (non-owner) is over the engine / leech limit."""
    if total and t.status == "Download" and key != "leech":
        # only what is still to come counts: the part already written is on the disk (and not in "free")
        need = max(total - t.done, 0)
        if need:
            try:
                free = shutil.disk_usage(C.DOWNLOAD_DIR).free
            except OSError:
                free = 0
            # other downloads that are still running will take their remaining bytes as well
            free -= sum(max(x.total - x.done, 0) for x in TASKS.values() if x is not t and x.status == "Download")
            if free and need * 1.1 > free:
                raise DiskFull(need, max(free, 0))
    if t.owner or not total:
        return
    for k in (key, "leech"):
        cap = limits.gb(k)
        if cap and total > cap:
            raise LimitError(
                f"Size limit reached: {U.hsize(total)} is bigger than the {limits.DEFS[k][0]} ({limits.text(k)})."
            )


def url_name(link):
    """Last part of the link (like aria2 shows before the server tells the real name); '' when there is none."""
    try:
        if G.is_gdrive(link or ""):  # .../file/d/ID/view: "view" is not a name, the real one comes from Drive
            return ""
        p = urllib.parse.urlparse(link or "")
        base = os.path.basename(urllib.parse.unquote(p.path).rstrip("/"))
        return base if p.scheme in ("http", "https") and base else ""
    except Exception:  # noqa: BLE001
        return ""


def guess_name(link, new_name=None):
    """Name to show from the very first second (no 'Fetching info...'): the -n name, else the one in the link."""
    ext = os.path.splitext(urllib.parse.unquote(urllib.parse.urlparse(link).path))[1]
    if new_name:
        return U.named(new_name, ext)
    base = os.path.basename(urllib.parse.unquote(urllib.parse.urlparse(link).path))
    return base if os.path.splitext(base)[1] else ""


TASK_SEQ = itertools.count(1)
OUT_MODE = {"leech": "Leech", "pd": "PixelDrain", "gd": "GDrive", "rc": "RClone"}


def out_suffix(t):
    """WZML-X: ' (Zip)' / ' (Unzip)' after the Out Mode."""
    return " (Zip)" if t.zip else " (Unzip)" if t.extract else ""


class Task:
    def __init__(self, m, link, z, e, name, thumb_link, dests, mode="leech"):
        user = m.from_user
        self.id = secrets.token_hex(4)
        self.seq = next(TASK_SEQ)  # order the tasks were sent in (upload queue)
        self.finished = False
        self.stalled = False
        self.uid = user.id
        self.mention = user.mention
        self.cmd = m
        self.chat_id = m.chat.id
        self.private = is_private(m)
        try:
            self.cmd_link = m.link
        except Exception:  # noqa: BLE001
            self.cmd_link = None
        self.link = link
        self.zip = z
        self.extract = e
        self.rename_tpl = ""  # -ar: Auto Rename format for THIS task only (like -t for the thumbnail)
        self.new_name = name  # -n: the exact new name
        self.no_thumb = (thumb_link or "").lower() == "none"  # -t / -t none: upload without any thumbnail
        self.thumb_link = None if self.no_thumb else thumb_link
        self.thumb = None
        self.cover = None
        self.job = None
        self.password = None
        self.extractor = "7z"
        self.dests = dests
        self.dumps = []  # leech dump chats of the user: every uploaded file is copied there too
        self.dump_failed = []  # names of the dump chats a copy could not reach
        self.ffcmds = []  # -ff: FFmpeg command presets run on every video / audio before the upload
        self.ff_failed = []  # names of the files an FFmpeg command failed on
        self.mode = mode  # leech | pd (PixelDrain) | gd (Google Drive) | rc (rclone)
        self.tgmsg = None  # replied Telegram file to download (instead of a link)
        self.ytdl = False  # started with /ytdl or /ytdlleech: yt-dlp downloads it
        self.auth = None  # -au / -ap: (user, password) for the link
        self.headers = []  # -h: ["Key: value", ...]
        self.src_msgs = []  # source file messages to delete once downloaded (Delete Links)
        self.cmd_gone = False  # the command message was auto deleted (replies must not quote it)
        self.force = False  # -f / /fs: skip the upload queue
        self.as_doc = None  # -doc (True) / -med (False) for this task only
        self.folder = ""  # -m: folder name, all links are downloaded into one folder
        self.items = []  # -m: [(link, tgmsg), ...]
        self.sent_parts = self.sent_bytes = 0  # what the upload sent (files are deleted as they go out)
        self.gd_token = None  # token file used by the Drive upload
        self.rc = None  # (rclone.conf, remote, path) of the rclone upload
        self.dir = os.path.join(C.DOWNLOAD_DIR, self.id)
        self.status = "Download"
        self.capnames = {}
        self.fullnames = {}  # name on disk (cut for Telegram) -> full name, shown in /status
        self.partdisk = {}  # name on disk -> file name with the {part} marker (Auto Rename has {part})
        self.partcap = {}  # name on disk -> caption name with the {part} marker
        self.has_tpl = False  # an Auto Rename format was applied to this task
        self.owner = user.id == C.OWNER_ID
        self.engine = "-"
        self.name = guess_name(link, self.new_name)
        self.final_name = ""
        self.total = 0
        self.done = 0
        self.speed = 0
        self.cancel = False
        self.gid = None
        self.start = time.time()
        self.finished = False
        self._c = 0
        self._t = time.time()


# ------------------------------------------------------------------ status (WZML-X style)
VERSIONS = {}  # real versions of the tools in use, read once at start-up (like WZML-X "eng_versions")


async def load_versions():
    specs = {
        "aria2": (["aria2c", "--version"], r"aria2 version ([\d.]+)"),
        "7z": ([SEVENZ, "i"], r"7-Zip (?:\(\w\) |\[\d+\] )?([\d.]+)"),
        "ffmpeg": (["ffmpeg", "-version"], r"ffmpeg version (\S+)"),
        "python": (["python3", "--version"], r"Python ([\d.]+)"),
    }
    if RC.available():
        specs["rclone"] = (["rclone", "version"], r"rclone v([\d.]+)")
    if UNRAR:
        specs["unrar"] = ([UNRAR], r"UNRAR ([\d.]+)")
    if BSDTAR:
        specs["bsdtar"] = ([BSDTAR, "--version"], r"bsdtar ([\d.]+)")
    for key, (cmd, rx) in specs.items():
        try:
            _, out, err = await run(*cmd)
            m = re.search(rx, out + err)
            VERSIONS[key] = m.group(1) if m else "N/A"
        except Exception:  # noqa: BLE001
            VERSIONS[key] = "N/A"
    try:
        VERSIONS["yt-dlp"] = yt_dlp.version.__version__
    except Exception:  # noqa: BLE001
        VERSIONS["yt-dlp"] = "N/A"
    try:
        VERSIONS["aiohttp"] = aiohttp.__version__
    except Exception:  # noqa: BLE001
        VERSIONS["aiohttp"] = "N/A"
    log.info("Engines: %s", ", ".join(f"{k} {v}" for k, v in VERSIONS.items()))


def engine_label(t):
    """Engine of the stage the task is in right now, with its real version (WZML-X: Aria2 / 7z / ffmpeg / WzPyro)."""
    st = t.status
    if st.startswith("Download"):
        if t.engine == "GDrive":
            return "Google Drive API"
        if t.engine == "RClone":
            return f"RClone v{VERSIONS.get('rclone', 'N/A')}"
        return f"yt-dlp v{VERSIONS.get('yt-dlp', 'N/A')}" if t.engine == "yt-dlp" else f"Aria2 v{VERSIONS.get('aria2', 'N/A')}"
    if st.startswith("Extract"):
        return f"{t.extractor} v{VERSIONS.get(t.extractor, 'N/A')}"
    if st.startswith("Archive"):
        return f"7z v{VERSIONS.get('7z', 'N/A')}"
    if st.startswith(("Metadata", "Split", "FFmpeg")):
        return f"ffmpeg v{VERSIONS.get('ffmpeg', 'N/A')}"
    if t.mode != "leech" and st.startswith("Upload"):
        return {"gd": "Google Drive API", "rc": f"RClone v{VERSIONS.get('rclone', 'N/A')}"}.get(t.mode, "Uphoster")
    return LIB_LABEL


def msg_link(t):
    """Link to the command message when it was sent in a group (WZML-X shows it as [Link])."""
    try:
        if t.chat_id < 0 and getattr(t, "cmd", None) is not None:
            return t.cmd.link or ""
    except Exception:  # noqa: BLE001
        pass
    return ""


def shown_name(t):
    """-n on a Google Drive link names the whole task (download, archive) from the first second."""
    if t.new_name and t.status.startswith(("Download", "Extract", "Archive")) and G.is_gdrive(t.link or ""):
        return t.new_name
    return t.name or url_name(t.link) or "Starting..."


def render(t, n=None):
    pct = (t.done / t.total * 100) if t.total else 0
    elapsed = time.time() - t.start
    eta = ((t.total - t.done) / t.speed) if t.speed and t.total else 0
    src = msg_link(t)
    link = f' <i>[<a href="{html.escape(src, quote=True)}">Link</a>]</i>' if src else ""
    num = f"<b>{n}.</b> " if n else ""
    status, count = t.status, ""
    m = re.match(r"^(.*?) \((\d+)/(\d+)\)$", t.status)  # "Upload (2/5)" -> status + WZML-X style Count line
    if m:
        status, count = m.group(1), f"┠ <b>Count:</b> → <b>( {m.group(2)} / {m.group(3)} )</b>\n"
    return (
        f"{num}<b><i>{html.escape(shown_name(t))}</i></b>\n\n"
        f"<b>Task By {t.mention} </b> ( <code>#ID{t.uid}</code> ){link}\n"
        f"┟ [{U.bar(pct)}] <i>{pct:.2f}%</i>\n"
        f"┠ <b>Processed</b> → <i>{U.hsize(t.done)} of {U.hsize(t.total)}</i>\n"
        f"{count}"
        f"┠ <b>Status</b> → <b>{html.escape(status)}</b>"
        + (f" <i>(#{t.queue_pos} in line)</i>" if status.startswith("Queued") and getattr(t, "queue_pos", 0) else "")
        + "\n"
        f"┠ <b>Speed</b> → <i>{U.hsize(t.speed)}/s</i>\n"
        f"┠ <b>Time</b> → <i>{U.htime(eta)} of {U.htime(elapsed + eta)} ( {U.htime(elapsed)} )</i>\n"
        f"┠ <b>Engine</b> → <i>{engine_label(t)}</i>\n"
        f"┠ <b>In Mode</b> → <i>#{html.escape(t.engine)}</i>\n"
        f"┠ <b>Out Mode</b> → <i>#{OUT_MODE.get(t.mode, 'Leech')}{out_suffix(t)}</i>\n"
        + (f"┠ <b>Force Start</b> → <i>/fs{SUF}_{t.id}</i>\n" if status.startswith("Queued") and not t.force else "")
        + f"<b>┖ Stop</b> → <i>/c{SUF}_{t.id}</i>"
    )


def stats_block(n=None):
    n = len(TASKS) if n is None else n
    running = len(TASKS)
    cap = limits.get("bot_tasks")
    avail = max(cap - running, 0) if cap else "∞"
    os.makedirs(C.DOWNLOAD_DIR, exist_ok=True)
    du = shutil.disk_usage(C.DOWNLOAD_DIR)
    net = psutil.net_io_counters()
    dl = sum(t.speed for t in TASKS.values() if t.status.startswith("Download"))
    ul = sum(t.speed for t in TASKS.values() if t.status.startswith("Upload"))
    return (
        "<b>⌬ Bot Stats</b>\n"
        f"┟ <b>Tasks</b> → {n} | <b>Avail</b> → {avail}\n"
        f"┠ <b>CPU</b> → {psutil.cpu_percent()}% | <b>F</b> → {U.hsize(du.free)} [{du.free / du.total * 100:.1f}%]\n"
        f"┠ <b>RAM</b> → {psutil.virtual_memory().percent}% | <b>UP</b> → {U.htime(time.time() - BOOT)}\n"
        f"┠ <b>IN</b> → {U.hsize(net.bytes_recv)} | <b>OUT</b> → {U.hsize(net.bytes_sent)}\n"
        f"┖ <b>DL</b> → {U.hsize(dl)}/s | <b>UL</b> → {U.hsize(ul)}/s"
    )


def chat_tasks(chat_id):
    """Like WZML-X: /status in ANY chat shows the tasks of every chat (all groups and PMs)."""
    return sorted(TASKS.values(), key=lambda t: t.start)


FILTERS = {"ALL": "All", "DL": "Download", "UP": "Upload", "AR": "Archive", "EX": "Extract", "SP": "Split", "FF": "Metadata"}
VIEW = {}  # chat_id -> status filter key


def status_footer(shown, page=None, pages=1):
    os.makedirs(C.DOWNLOAD_DIR, exist_ok=True)
    du = shutil.disk_usage(C.DOWNLOAD_DIR)
    head = "⌬ <b><u>Bot Stats</u></b>\n"
    if pages > 1:
        head += f"<b>Page:</b> {page + 1}/{pages} | <b>Tasks:</b> {shown}\n"
    return (
        head
        + f"┟ <b>CPU</b> → {psutil.cpu_percent()}% | <b>F</b> → {U.hsize(du.free)} [{du.free / du.total * 100:.1f}%]\n"
        + f"┖ <b>RAM</b> → {psutil.virtual_memory().percent}% | <b>UP</b> → {U.htime(time.time() - BOOT)}"
    )


def status_view(chat_id, page):
    ts = chat_tasks(chat_id)
    if not ts:
        VIEW.pop(chat_id, None)
        return None
    key = VIEW.get(chat_id, "ALL")
    want = FILTERS[key]
    shown = [t for t in ts if key == "ALL" or t.status.startswith(("Metadata", "FFmpeg") if want == "Metadata" else want)]
    per = C.TASKS_PER_PAGE
    pages = max(1, math.ceil(len(shown) / per))
    page = page % pages  # << and >> wrap around like WZML-X
    chunk = shown[page * per : (page + 1) * per]
    if chunk:
        text = "\n\n".join(render(t, page * per + i) for i, t in enumerate(chunk, 1)) + "\n\n"
    else:
        text = f"No Active {want} Tasks!\n\n"
    text += status_footer(len(shown), page, pages)
    header = [B("📜 TStats", f"st|{chat_id}|ov", BLUE)]
    if len(shown) > per:
        header += [B("<<", f"st|{chat_id}|{page - 1}", BLUE), B(">>", f"st|{chat_id}|{page + 1}", BLUE)]
    header.append(B("♻️ Refresh", f"st|{chat_id}|{page}", BLUE))
    rows = [header]
    if key != "ALL" or len(ts) > 20:
        flt = [B(label, f"st|{chat_id}|f|{k}", GREEN) for k, label in FILTERS.items() if k != key]
        rows += [flt[i : i + 3] for i in range(0, len(flt), 3)]
    return text, rows, page


def overview_text(chat_id):
    ts = chat_tasks(chat_id)
    n = lambda *p: sum(1 for t in ts if t.status.startswith(p))  # noqa: E731
    dl = sum(t.speed for t in ts if t.status.startswith("Download"))
    ul = sum(t.speed for t in ts if t.status.startswith("Upload"))
    cap = limits.get("bot_tasks")
    avail = max(cap - len(TASKS), 0) if cap else "∞"
    return (
        "㊂ <b>Tasks Overview</b> :\n\n"
        f"┎ <b>Download:</b> {n('Download')} | <b>Upload:</b> {n('Upload')}\n"
        f"┠ <b>Archive:</b> {n('Archive')} | <b>Extract:</b> {n('Extract')}\n"
        f"┠ <b>Split:</b> {n('Split')} | <b>FFmpeg:</b> {n('Metadata', 'FFmpeg', 'Screenshot')}\n"
        f"┞ <b>Tasks:</b> {len(ts)} | <b>Avail:</b> {avail}\n"
        "│\n"
        f"┟ <b>Total Download Speed:</b> {U.hsize(dl)}/s\n"
        f"┖ <b>Total Upload Speed:</b> {U.hsize(ul)}/s"
    )


async def ensure_status(chat_id, m):
    """A new task always gets a fresh status message at the bottom (the old one is deleted)."""
    async with STATUS_LOCK:
        old = STATUS.pop(chat_id, None)
        if old:
            try:
                await old["msg"].delete()
            except Exception:  # noqa: BLE001
                pass
        view = status_view(chat_id, 0)
        if view is None:
            return
        text, rows, _ = view
        msg = await reply(m, text, rows)
        STATUS[chat_id] = {"msg": msg, "page": 0, "text": text, "until": 0, "reply_to": m}


async def refresh_status(chat_id, force=False):
    st = STATUS.get(chat_id)
    if not st or time.time() < st["until"]:
        return
    view = status_view(chat_id, st["page"])
    if view is None:
        STATUS.pop(chat_id, None)
        try:
            await st["msg"].delete()
        except Exception:  # noqa: BLE001
            pass
        return
    text, rows, page = view
    st["page"] = page
    if text == st["text"] and not force:
        return
    try:
        await edit(st["msg"], text, rows)
        st["text"] = text
    except errors.FloodWait as e:
        st["until"] = time.time() + min(getattr(e, "value", 10), 60)
    except Exception as e:  # noqa: BLE001 - message deleted etc.
        log.info("status message lost for %s (%r) - recreating", chat_id, e)
        STATUS.pop(chat_id, None)
        try:
            msg = await reply(st["reply_to"], text, rows)
            STATUS[chat_id] = {**st, "msg": msg, "text": text, "until": 0}
        except Exception as e2:  # noqa: BLE001
            log.warning("could not recreate status message: %r", e2)


async def status_loop():
    while True:
        await asyncio.sleep(C.STATUS_INTERVAL)
        for chat_id in list(STATUS):
            try:
                await refresh_status(chat_id)
            except Exception as e:  # noqa: BLE001
                log.debug("status refresh failed: %r", e)


# ------------------------------------------------------------------ aria2
ARIA_URL = "http://127.0.0.1:6800/jsonrpc"


async def rpc(method, *params):
    payload = {"jsonrpc": "2.0", "id": "x", "method": method, "params": [f"token:{C.ARIA_SECRET}", *params]}
    async with SESSION.post(ARIA_URL, json=payload) as r:
        d = await r.json()
    if "error" in d:
        raise RuntimeError(d["error"].get("message", "aria2 error"))
    return d["result"]


async def start_aria():
    global ARIA_PROC
    ARIA_PROC = await asyncio.create_subprocess_exec(
        "aria2c",
        "--enable-rpc",
        f"--rpc-secret={C.ARIA_SECRET}",
        "--rpc-listen-port=6800",
        # same download settings as WZML-X (wzv3): its server-friendly split size and Wget user agent
        "--max-connection-per-server=10",
        "--split=10",
        "--min-split-size=10M",
        "--max-concurrent-downloads=10",
        "--optimize-concurrent-downloads=true",
        "--max-overall-download-limit=0",
        "--max-download-limit=0",
        "--file-allocation=none",
        "--allow-overwrite=true",
        "--auto-file-renaming=false",
        "--follow-torrent=false",
        "--check-certificate=false",
        "--check-integrity=true",
        "--continue=true",
        "--reuse-uri=true",
        "--http-accept-gzip=true",
        "--content-disposition-default-utf8=true",
        "--max-file-not-found=0",
        "--disk-cache=64M",
        "--max-tries=20",
        "--retry-wait=5",
        "--connect-timeout=30",
        "--timeout=30",
        "--summary-interval=0",
        "--console-log-level=error",
        "--user-agent=Wget/1.12",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    for _ in range(30):
        try:
            await rpc("aria2.getVersion")
            return
        except Exception:  # noqa: BLE001
            await asyncio.sleep(0.5)
    raise RuntimeError("aria2 did not start")


async def dl_aria(t, real_name=None, conns=None):
    t.engine = "Aria2"
    opts = {"dir": t.dir}
    if conns:  # fewer connections after the server answered 429 (too many requests)
        opts["max-connection-per-server"] = opts["split"] = str(conns)
    if t.auth:  # -au / -ap
        opts["http-user"], opts["http-passwd"] = t.auth
    if t.headers:  # -h
        opts["header"] = list(t.headers)
    if t.new_name and not t.extract and not t.zip:  # -n: the file is downloaded under the name you gave
        ext = os.path.splitext(real_name or urllib.parse.unquote(urllib.parse.urlparse(t.link).path))[1]
        opts["out"] = U.safe_filename(U.named(t.new_name, ext))
        t.name = opts["out"]
    elif real_name:  # exact name from the server (Content-Disposition): never guessed from the URL
        opts["out"] = real_name
    gid = await rpc("aria2.addUri", [t.link], opts)
    t.gid = gid
    while True:
        if t.cancel:
            try:
                await rpc("aria2.remove", gid)
            except Exception:  # noqa: BLE001
                pass
            raise Cancelled
        st = await rpc(
            "aria2.tellStatus", gid, ["status", "totalLength", "completedLength", "downloadSpeed", "errorMessage", "files"]
        )
        t.total = int(st["totalLength"])
        t.done = int(st["completedLength"])
        t.speed = int(st["downloadSpeed"])
        try:
            over_limit(t, t.total, "direct")
        except LimitError:
            try:
                await rpc("aria2.remove", gid)
            except Exception:  # noqa: BLE001
                pass
            raise
        if not t.new_name and st.get("files") and st["files"][0].get("path"):  # -n: keep YOUR name on screen
            t.name = unquote_all(os.path.basename(st["files"][0]["path"]))
        s = st["status"]
        if s == "complete":
            return
        if s == "error":
            raise RuntimeError(st.get("errorMessage", "download error"))
        if s == "removed":
            raise Cancelled
        await asyncio.sleep(2)


def ytdl_sync(t):
    def hook(d):
        if t.cancel:
            raise yt_dlp.utils.DownloadCancelled("cancel")
        if d["status"] == "downloading":
            t.total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            t.done = d.get("downloaded_bytes", 0)
            t.speed = d.get("speed") or 0
            if not t.new_name:
                t.name = os.path.basename(d.get("filename", "")) or t.name
            over_limit(t, t.total, "ytdlp")

    opts = {
        "outtmpl": f"{t.dir}/%(title).150B.%(ext)s",
        "progress_hooks": [hook],
        "noplaylist": True,
        "concurrent_fragment_downloads": 8,
        "quiet": True,
        "no_warnings": True,
        "format": "bv*+ba/b",
        "merge_output_format": "mp4",
        "retries": 5,
    }
    opts.update(S.yt_opts(t.uid))
    log.info("task %s: yt-dlp cookies: %s", t.id, opts.get("cookiefile") or "none")
    if t.headers or t.auth:
        opts["http_headers"] = {**(opts.get("http_headers") or {}), **req_headers(t)}
    opts["progress_hooks"] = [hook]
    opts["outtmpl"] = f"{t.dir}/%(title).150B.%(ext)s"
    with yt_dlp.YoutubeDL(opts) as y:
        y.download([t.link])


async def dl_ytdlp(t):
    t.engine = "yt-dlp"
    try:
        await asyncio.to_thread(ytdl_sync, t)
    except Exception as e:
        if t.cancel:
            raise Cancelled
        if "confirm you" in str(e) and "not a bot" in str(e):
            raise RuntimeError(
                "YouTube asks to sign in (bot check). Add a fresh cookies.txt: /us -> Universal Settings -> Cookies "
                "(export it from a private/incognito window with a spare account, then close that window)."
            )
        if isinstance(e, TypeError):  # a broken extractor of yt-dlp (not your link): give a readable reason
            raise RuntimeError("yt-dlp could not read this link (extractor error). Try another link or update the bot.")
        raise


def unquote_all(name):
    """%5B -> [ , also when the server encoded the name twice (%255B)."""
    for _ in range(3):
        if not re.search(r"%[0-9A-Fa-f]{2}", name):
            break
        new = urllib.parse.unquote(name)
        if new == name:
            break
        name = new
    return name


def header_name(cd):
    """File name from a Content-Disposition header (filename* wins), or None."""
    if not cd:
        return None
    m = re.search(r"filename\*\s*=\s*[^']*'[^']*'([^;]+)", cd, re.I)
    if m:
        name = unquote_all(m.group(1).strip().strip('"'))
    else:
        m = re.search(r'filename\s*=\s*"([^"]+)"', cd, re.I) or re.search(r"filename\s*=\s*([^;]+)", cd, re.I)
        if not m:
            return None
        name = m.group(1).strip().strip('"')
        name = unquote_all(name)  # some servers send the name URL-encoded (%5B = [, %20 = space)
        try:  # servers often send UTF-8 bytes as latin-1 text
            name = name.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    name = os.path.basename(name.replace("\\", "/")).strip()
    return U.safe_filename(name) if name else None


def req_headers(t):
    """User-Agent plus the -h headers of the task (and Basic auth from -au / -ap)."""
    h = dict(UA)
    for line in getattr(t, "headers", None) or []:
        k, _, v = line.partition(":")
        h[k.strip()] = v.strip()
    if getattr(t, "auth", None):
        import base64
        h["Authorization"] = "Basic " + base64.b64encode(f"{t.auth[0]}:{t.auth[1]}".encode()).decode()
    return h


async def probe(link, t=None):
    """(is_direct, real file name or None). The name comes from the server, exactly as it is."""
    try:
        hdr = dict(req_headers(t) or {})
        hdr.setdefault("Range", "bytes=0-0")  # one byte only: a signed / rate limited link is not hammered by the name check
        async with SESSION.get(link, headers=hdr, allow_redirects=True, timeout=aiohttp.ClientTimeout(total=6)) as r:
            if r.status >= 400:  # 429 / 403 / 5xx pages are errors of a real file link, not "a web page"
                return True, None
            cd = r.headers.get("Content-Disposition")
            direct = bool(cd) or not r.headers.get("Content-Type", "").lower().startswith("text/html")
            return direct, header_name(cd)
    except Exception:  # noqa: BLE001
        return True, None


async def dl_gdrive(t):
    """Google Drive link: your token.pickle -> your rclone Drive -> the bot's token -> public link."""
    t.engine = "GDrive"
    fid, hint = G.parse_link(t.link)
    check = lambda total: over_limit(t, total, "direct")  # noqa: E731
    last = None

    def clean():
        shutil.rmtree(t.dir, ignore_errors=True)
        os.makedirs(t.dir, exist_ok=True)

    tokens = S.gd_tokens(t.uid)
    confs = [p for p in (S.rclone_of(t.uid), S.global_file("rclone.conf") if C.GDRIVE_SHARED else None) if p]
    confs = [p for p in confs if RC.available() and RC.drive_remote(p)]
    try:
        # 1) public link: no account needed (file or folder)
        try:
            if hint:
                hint_name = await G.real_name(fid, tokens, [(c, RC.drive_remote(c)) for c in confs])
                if hint_name:
                    t.name = U.safe_filename(hint_name)
                await G.download_public_folder(t, fid, check, hint_name)
            else:
                await G.download_public(t, fid, check)
            return
        except G.NoAccess as e:
            last = e
            clean()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            last = RuntimeError(f"network error ({type(e).__name__})")
            clean()
        # 2) private: your token.pickle, then your rclone Drive
        for label, path in tokens:
            try:
                with open(path, "rb") as fh:
                    tok = G.Token(fh.read(), label)
                await G.download(t, tok, fid, hint, check)
                return
            except G.NoAccess as e:
                last = e
                clean()
            except (ValueError, OSError) as e:
                last = RuntimeError(f"{label}: {e}")
        for conf in confs:
            remote = RC.drive_remote(conf)
            try:
                await RC.gd_download(t, conf, remote, fid, G.Meter(t), check)
                return
            except RC.RcloneError as e:
                last = e
                clean()
    except (G.Cancelled, RC.Cancelled):
        raise Cancelled
    except G.GDError as e:
        raise RuntimeError(str(e))
    if not tokens and not confs:
        raise RuntimeError(
            "🔒 This Google Drive link is private (or its download quota is over).\n"
            "Public links need no setup. For private ones send your token.pickle or an rclone.conf "
            "with a Drive remote in /us → Mirror Settings."
        )
    raise RuntimeError(
        f"🔒 Cannot open this Google Drive link with your account ({str(last or 'no access')[:160]}).\n"
        "Check that your Drive account can open it."
    )


async def dl_rclone(t, ref):
    """remote:path or mrcc:remote:path -> download with the user's rclone.conf."""
    t.engine = "RClone"
    mrcc, remote, path = ref
    conf = S.rclone_conf(t.uid, remote, mrcc)
    if not RC.available():
        raise RuntimeError("rclone is not installed in this bot image (rebuild with the new Dockerfile).")
    if not conf or remote not in RC.remotes(conf):
        raise RuntimeError(f"RClone remote '{remote}' was not found. Send your rclone.conf in /us -> Mirror Settings.")
    try:
        await RC.download(t, conf, RC.ref_text(remote, path), G.Meter(t), lambda n: over_limit(t, n, "direct"))
    except RC.Cancelled:
        raise Cancelled
    except RC.RcloneError as e:
        raise RuntimeError(f"RClone: {e}")


TG_KINDS = ("document", "video", "audio", "voice", "video_note", "animation", "photo")


def tg_media(msg):
    """(kind, media object) of a Telegram message that carries a file, else None."""
    for kind in TG_KINDS:
        media = getattr(msg, kind, None)
        if media:
            return kind, media
    return None


async def dl_telegram(t):
    """The replied Telegram file is downloaded (like WZML-X: reply to a file with /l or /m)."""
    t.engine = "Telegram"
    msg = t.tgmsg
    kind, media = tg_media(msg)
    name = getattr(media, "file_name", None)
    if not name:
        ext = {"photo": ".jpg", "voice": ".ogg", "video_note": ".mp4"}.get(kind) or (
            mimetypes.guess_extension(getattr(media, "mime_type", "") or "") or ""
        )
        name = f"{kind}_{msg.id}{ext}"
    name = U.safe_filename(name)
    if t.new_name and not t.extract and not t.zip:  # -n: the file is saved under your name
        name = U.safe_filename(U.named(t.new_name, os.path.splitext(name)[1]))
    t.name = name
    t.total = int(getattr(media, "file_size", 0) or 0)
    over_limit(t, t.total, "direct")
    os.makedirs(t.dir, exist_ok=True)
    meter = G.Meter(t)
    seen = [0]

    async def progress(cur, _total):
        try:
            meter.add(max(cur - seen[0], 0))
        except G.Cancelled:
            return
        seen[0] = cur

    job = asyncio.ensure_future(msg.download(file_name=os.path.join(t.dir, name), progress=progress))
    while not job.done():
        if t.cancel:
            job.cancel()
            raise Cancelled
        await asyncio.wait({job}, timeout=1)
    if job.exception():
        raise RuntimeError(f"Telegram download failed: {job.exception()}")
    t.done = max(t.done, t.total)


MEGA_RE = re.compile(r"^https?://(?:www\.)?mega\.(?:nz|co\.nz|io)/", re.I)


async def dl_mega_native(t):
    """mega.nz with the built-in client: name + size at once, 8 connections, decrypted while downloading."""
    import mega as MG  # needs the 'cryptography' package (installed from requirements.txt)

    try:
        await MG.download(t, t.link, lambda total: over_limit(t, total, "direct"))
    except G.Cancelled:
        raise Cancelled
    except MG.MegaError as e:
        raise RuntimeError(f"Mega: {e}")


async def dl_mega(t):
    """mega.nz file / folder links. megatools (megadl) is the fallback when the built-in client cannot run."""
    t.engine = "Mega"
    try:
        return await dl_mega_native(t)
    except ImportError:
        log.warning("Mega: 'cryptography' is missing, using megatools (restart the bot to install requirements)")
    exe = shutil.which("megadl")
    if not exe:
        raise RuntimeError("Mega needs the 'cryptography' package or megatools: restart the bot (it installs requirements).")
    os.makedirs(t.dir, exist_ok=True)
    t.name = t.name or "Mega"
    p = await asyncio.create_subprocess_exec(
        exe, "--no-ask-password", "--path", t.dir, t.link, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out_task = asyncio.ensure_future(p.stdout.read())
    try:
        err = await RC._follow(t, p, t.dir, G.Meter(t))
    except RC.Cancelled:
        raise Cancelled
    await out_task
    if p.returncode != 0:
        lines = [x.strip() for x in err.replace("\r", "\n").splitlines() if x.strip() and "%" not in x]
        raise RuntimeError("Mega: " + (lines[-1] if lines else "download failed")[:300])
    files = [os.path.join(r, n) for r, _, ns in os.walk(t.dir) for n in ns]
    t.total = t.done = sum(os.path.getsize(f) for f in files)
    if len(files) == 1:
        t.name = os.path.basename(files[0])
        if t.new_name and not t.extract and not t.zip:
            new = U.safe_filename(U.named(t.new_name, os.path.splitext(t.name)[1]))
            os.replace(files[0], os.path.join(t.dir, new))
            t.name = new


async def download_wait(t):
    """download(), but when the disk is full because of other tasks the task waits (they free space as they
    upload and delete their files) and starts again, instead of failing."""
    waited = 0
    while True:
        try:
            return await download(t)
        except Exception as e:  # noqa: BLE001
            full = e if isinstance(e, DiskFull) else (e.__cause__ if isinstance(e.__cause__, DiskFull) else None)
            if full is None:
                raise
            if t.cancel:
                raise Cancelled
            others = any(x is not t and not x.finished for x in TASKS.values())
            if not others:  # nothing will free space: the file is simply too big for this disk
                raise LimitError(str(full) + " The disk is too small for this file.")
            shutil.rmtree(t.dir, ignore_errors=True)
            os.makedirs(t.dir, exist_ok=True)
            t.done = t.speed = 0
            t.done_items = 0
            t.status = "Waiting for Disk Space"
            while waited < 3600:  # up to one hour
                if t.cancel:
                    raise Cancelled
                try:
                    free = shutil.disk_usage(C.DOWNLOAD_DIR).free
                except OSError:
                    free = 0
                free -= sum(max(x.total - x.done, 0) for x in TASKS.values() if x is not t and x.status == "Download")
                if free > full.need * 1.1:
                    break
                await asyncio.sleep(5)
                waited += 5
            else:
                raise LimitError(str(full) + " Waited one hour for free space.")
            t.status = "Download"


PD_LINK = re.compile(r"^https?://(?:www\.)?pixeldrain\.(?:com|net|dev)/(u|l)/([A-Za-z0-9_-]+)", re.I)


async def pd_resolve(t):
    """pixeldrain.com/u/ID (file) and /l/ID (list): the real name and size come from the API, then the direct link
    is downloaded. The name shows in /status right away (like WZML-X)."""
    m = PD_LINK.match(t.link or "")
    if not m:
        return
    kind, pid = m.group(1).lower(), m.group(2)
    api = "https://pixeldrain.com/api"
    try:
        if kind == "u":
            async with SESSION.get(f"{api}/file/{pid}/info", timeout=aiohttp.ClientTimeout(total=20)) as r:
                info = await r.json(content_type=None)
            t.link = f"{api}/file/{pid}?download"
            if info.get("name") and not t.new_name:
                t.name = U.safe_filename(info["name"])
            t.total = int(info.get("size") or 0)
        else:
            async with SESSION.get(f"{api}/list/{pid}", timeout=aiohttp.ClientTimeout(total=20)) as r:
                info = await r.json(content_type=None)
            files = info.get("files") or []
            if files:
                t.items = [(f"{api}/file/{f['id']}?download", None) for f in files]
                t.folder = U.safe_filename(info.get("title") or "PixelDrain") or "PixelDrain"
                t.name = t.folder
                t.total = sum(int(f.get("size") or 0) for f in files)
    except Exception as e:  # noqa: BLE001 - the normal download path still runs
        log.warning("task %s: pixeldrain info failed: %r", t.id, e)


async def download(t):
    """One link, or with -m every link one after the other into the same folder."""
    if not t.items:
        await pd_resolve(t)
    if not t.items:
        return await download_one(t)
    left = t.items
    t.done_items = getattr(t, "done_items", 0)
    for n, (lk, tgm) in enumerate(left):
        if n < t.done_items:
            continue
        t.link, t.tgmsg = lk, tgm
        t.engine, t.total, t.done = "-", 0, 0
        await download_one(t)
        t.done_items = n + 1
        t.name = f"{t.folder} ({n + 1}/{len(left)})" if n + 1 < len(left) else t.folder
    t.name = t.folder


async def download_one(t):
    if t.tgmsg is not None:
        return await dl_telegram(t)
    if t.ytdl and t.link.lower().startswith(("http://", "https://")):  # /ytdl, /ytdlleech: yt-dlp, any site it supports
        return await dl_ytdlp(t)
    if MEGA_RE.match(t.link):
        return await dl_mega(t)
    if G.is_gdrive(t.link):
        return await dl_gdrive(t)
    ref = None if t.link.lower().startswith(("http://", "https://", "magnet:")) else RC.split_ref(t.link)
    if ref:
        return await dl_rclone(t, ref)
    direct, real = await probe(t.link, t)
    if real:
        log.info("task %s: server file name = %r", t.id, real)
        if not t.new_name:
            t.name = real
    if not direct:  # like WZML-X: /leech and /mirror download FILES with aria2, video sites are for /ytdlleech
        raise RuntimeError(
            f"This link is a web page, not a file. For YouTube and other video sites use /yl{SUF} (leech) or /y{SUF} (mirror)."
        )
    throttled = False
    for attempt, conns in enumerate((None, 4, 2, 1)):
        try:
            return await dl_aria(t, real, conns)
        except RuntimeError as e:
            msg = str(e)
            hit = "429" in msg or "Too Many" in msg or "status=503" in msg or (throttled and "not found" in msg.lower())
            if not hit or attempt == 3 or t.cancel:
                raise
            throttled = throttled or "not found" not in msg.lower()
            wait = 20 * (attempt + 1)
            log.warning("task %s: server answered %r, retrying in %ss with fewer connections", t.id, msg, wait)
            for _ in range(wait):
                if t.cancel:
                    raise Cancelled
                await asyncio.sleep(1)


# ------------------------------------------------------------------ processing
ARCH = (".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".iso")


def tick(t, done):
    """Update processed bytes and a smoothed speed (used by extract / archive / split)."""
    t.done = done
    now = time.time()
    if now - t._t >= 0.5:
        inst = max((done - t._c) / (now - t._t), 0)
        t.speed = inst if not t.speed else t.speed * 0.7 + inst * 0.3  # smooth: no jumping MB/s <-> KB/s
        t._c, t._t = done, now


def pw_arg(t):
    return [f"-p{t.password}"] if getattr(t, "password", None) else []


SEVENZ = shutil.which("7zz") or "7z"  # official 7-Zip (full RAR5 support) when the image has it
UNRAR = shutil.which("unrar")  # optional second engine for RAR archives 7-Zip cannot open
log.info("Archive tool: %s (unrar: %s)", SEVENZ, UNRAR or "not installed")


def low_priority():
    """Archive tools yield CPU to the bot when it needs it (nice), so a big extraction can not freeze the bot on a small dyno.
    When nothing else needs the CPU the extraction runs at full speed. EXTRACT_NICE=0 switches this off."""
    try:
        if C.EXTRACT_NICE:
            os.nice(C.EXTRACT_NICE)
    except OSError:
        pass


async def run_7z(t, cmd, size, base=0, cwd=None):
    """Run 7z with -bsp1 and turn its percentage output into task progress."""
    p = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        cwd=cwd, preexec_fn=low_priority,
    )
    tail = b""
    try:
        while True:
            chunk = await p.stdout.read(4096)
            if not chunk:
                break
            tail = (tail + chunk)[-30000:]
            found = re.findall(rb"(\d{1,3})%", chunk)
            if found:
                tick(t, base + int(size * min(int(found[-1]), 100) / 100))
            if t.cancel:
                p.kill()
                await p.wait()
                raise Cancelled
        rc = await p.wait()
    except asyncio.CancelledError:
        p.kill()
        raise
    text = tail.decode(errors="ignore").replace("\x08", "")  # -bsp1 draws its progress with backspaces
    lines = [x.strip() for x in re.findall(r"(?:ERROR|WARNING)[^\r\n]*", text)]
    lines += [x.strip() for x in re.findall(r"[^\r\n]*(?:Wrong password|Can not open|Unsupported Method|Data Error|CRC Failed|No space)[^\r\n]*", text)]
    lines = list(dict.fromkeys(l for l in lines if l))
    if rc != 0:
        log.warning("7z failed (rc=%s): %s", rc, " | ".join(lines[:8]) or text[-600:])
    # the real reason is often on the line AFTER "ERROR: <path>" (e.g. "Is not archive", "Unexpected end of archive")
    plain = [x.strip() for x in re.split(r"[\r\n]+", text) if x.strip()]
    plain = [x for x in plain if not re.match(r"^\d{1,3}%", x) and not x.startswith(("7-Zip", "Scanning", "Extracting archive", "Path =", "Type ="))]
    reason = " | ".join(plain[-6:])
    if rc != 0:
        log.warning("7z output (last lines): %s", " | ".join(plain[-12:]))
    msg = reason if rc != 0 and (not lines or all(l.startswith("ERROR: /") for l in lines)) else (" | ".join(lines[:3]) if lines else re.sub(r"\s+", " ", text)[-200:])
    if rc != 0 and re.search(r"Unsupported Method", text) and os.path.basename(cmd[0]) != "7zz":
        msg = "This archive needs the newer 7-Zip (7zz), which is missing in this image. Rebuild the Docker image. " + msg
    elif rc != 0 and re.search(r"Wrong password|Enter password|encrypted", text, re.I):
        msg = "The archive is password protected. Add the password: -e password (or -z password). " + msg
    return rc, msg


ARCH_MAGIC = (b"PK\x03\x04", b"Rar!", b"7z\xbc\xaf\x27\x1c", b"\x1f\x8b", b"BZh", b"\xfd7zXZ\x00")
NOT_ARCH = {"docx", "xlsx", "pptx", "odt", "ods", "odp", "apk", "jar", "epub", "cbz", "xpi", "aab", "ipa", "whl", "nupkg"}


def looks_archive(f):
    """A file with a missing / odd extension (no extension, .bin, .1 ...) is still extracted when it IS an archive."""
    ext = os.path.splitext(f)[1].lower().lstrip(".")
    if ext in U.KNOWN_EXT or ext in NOT_ARCH or ext in ("jpg", "png", "txt"):
        return False
    try:
        with open(f, "rb") as fh:
            head = fh.read(8)
    except OSError:
        return False
    return head.startswith(ARCH_MAGIC)


def archive_sets(files):
    """(first volumes in natural order, every volume that belongs to an archive).

    Handles name.part1.rar / name.7z.001 / name.zip.001 / name.r00 / name.z01: only the first volume is
    extracted (7z finds the rest by itself) and every volume is deleted afterwards.
    """
    firsts, vols = [], set()
    for f in files:
        low = f.lower()
        m = re.search(r"\.part0*(\d+)\.rar$", low)
        if m:
            vols.add(f)
            if int(m.group(1)) == 1:
                firsts.append(f)
        elif re.search(r"\.(7z|zip|rar|tar|gz|xz|bz2)\.\d{3}$", low):
            vols.add(f)
            if low.endswith(".001"):
                firsts.append(f)
        elif re.search(r"\.(r\d{2}|z\d{2})$", low):
            vols.add(f)
        elif low.endswith(ARCH) or looks_archive(f):
            vols.add(f)
            firsts.append(f)
    return sorted(firsts, key=natural_key), vols


BSDTAR = shutil.which("bsdtar")  # libarchive: third engine, reads RAR5 too


def extractor_chain(t, f, out, head):
    """Engines to try, best first. RAR archives go to unrar first (the only tool that reads every RAR variant)."""
    pw = t.password
    seven = ("7z", [SEVENZ, "x", f, f"-o{out}", "-y", "-aou", "-bsp1", "-bse1", "-xr!@PaxHeader", *pw_arg(t)])
    chain = []
    unrar = ("unrar", [UNRAR, "x", "-y", "-or", f"-p{pw}" if pw else "-p-", f, out + os.sep]) if UNRAR else None
    if unrar and head.startswith(b"Rar!"):  # RAR: unrar first. A zip / 7z never goes through unrar (no noise)
        chain.append(unrar)
    chain.append(seven)
    if unrar and not head.startswith(b"Rar!"):
        chain.append(unrar)  # last resort for odd containers (e.g. a renamed or self-extracting RAR)
    if head.startswith(b"Rar!"):
        chain.append(("7z", [SEVENZ, "x", f, f"-o{out}", "-y", "-aou", "-bsp1", "-trar", *pw_arg(t)]))
    if BSDTAR:
        os.makedirs(out, exist_ok=True)
        chain.append(("bsdtar", [BSDTAR, "-xf", f, "-C", out, *(["--passphrase", pw] if pw else [])]))
    return chain


def _clear_new(out, before):
    """Remove what a failed engine left behind so the next engine starts clean."""
    if not os.path.isdir(out):
        return
    for name in set(os.listdir(out)) - before:
        p = os.path.join(out, name)
        shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) else os.path.exists(p) and os.remove(p)


async def run_extractors(t, f, out, head, size, base):
    rc, tail = 1, ""
    before = set(os.listdir(out)) if os.path.isdir(out) else set()
    for name, cmd in extractor_chain(t, f, out, head):
        t.extractor = name
        t.done = base
        rc, tail = await run_7z(t, cmd, size, base)
        if rc == 0:
            return rc, tail
        log.warning("task %s: %s could not extract (%s)", t.id, name, tail[:200])
        if re.search(r"password", tail, re.I) and not t.password:
            return rc, tail  # no engine can open it without the password
        _clear_new(out, before)
    return rc, tail


async def extract(t):
    t.status = "Extract"
    out = os.path.join(t.dir, "extracted")
    rc = 0
    for _ in range(2):  # 2 passes handle .tar.gz
        archives, vols = archive_sets(list_files(t.dir))
        if not archives:
            break
        t.total = sum(os.path.getsize(f) for f in vols)
        t.done = t.speed = t._c = 0
        t._t = time.time()
        base = 0
        for f in archives:
            if t.cancel:
                raise Cancelled
            size = os.path.getsize(f)
            t.name = t.new_name or os.path.basename(f)  # -n: your name stays on screen
            # -aou: a file that already exists is kept and the new one gets a numbered name
            try:
                with open(f, "rb") as fh:
                    head = fh.read(8)
            except OSError:
                head = b""
            log.info("task %s: extracting %s (%s bytes, header %r)", t.id, os.path.basename(f), size, head)
            rc, tail = await run_extractors(t, f, out, head, size, base)
            if rc != 0:
                got = os.path.isdir(out) and any(os.scandir(out))
                if re.search(r"password", tail, re.I):
                    raise RuntimeError("Extract failed: " + tail)
                # Like WZML-X: when the archive cannot be extracted, deliver what came out (or the archive itself)
                log.warning("task %s: extract failed (%s) - %s", t.id, tail[:300],
                            "sending the files that were extracted" if got else "sending the original archive")
                if not got:
                    vols = set()  # keep the archive files, they are uploaded as they are
                    archives = []
                break
            base += size
            t.done = base
        for v in vols:
            if os.path.exists(v):
                os.remove(v)
        if rc != 0:
            break
    return list_files(t.dir)


async def make_zip(t, files):
    t.status = "Archive"
    base = t.new_name or (os.path.splitext(os.path.basename(files[0]))[0] if len(files) == 1 else (t.name or t.id))
    base = re.sub(r"\.zip$", "", base, flags=re.I)
    out_dir = t.dir + "_z"
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, base + ".zip")
    total = sum(os.path.getsize(f) for f in files)
    t.name, t.total = base + ".zip", total
    t.done = t.speed = t._c = 0
    t._t = time.time()
    # no extra wrapper folder: a downloaded folder (Drive link ...) is zipped from the inside, its files sit at the zip root.
    # Only -m <name> keeps its folder.
    root = t.dir
    if not t.folder:
        while True:
            ents = os.listdir(root)
            if len(ents) == 1 and os.path.isdir(os.path.join(root, ents[0])):
                root = os.path.join(root, ents[0])
            else:
                break
    rc, tail = await run_7z(t, [SEVENZ, "a", "-tzip", "-mx=1", "-bsp1", *pw_arg(t), out, "."], total, 0, cwd=root)
    if rc != 0:
        raise RuntimeError("Zip failed: " + tail[-200:])
    shutil.rmtree(t.dir, ignore_errors=True)
    t.dir = out_dir
    return [out]


def rename_one(t, f):
    ext = os.path.splitext(f)[1]
    given = t.new_name
    if t.extract and os.path.splitext(given)[1].lower() in (".zip", ".rar", ".7z", ".tar", ".gz", ".xz", ".bz2"):
        given = os.path.splitext(given)[0]  # -n name.zip names the archive, the extracted file keeps its own type
    n = U.named(given, ext)
    new = os.path.join(os.path.dirname(f), U.safe_filename(n))
    if new != f:
        os.rename(f, new)
    return new


def unique_path(d, name):
    """d/name, or d/name (1).ext when it already exists."""
    stem, ext = os.path.splitext(name)
    path, i = os.path.join(d, name), 1
    while os.path.exists(path):
        path = os.path.join(d, f"{stem} ({i}){ext}")
        i += 1
    return path


async def smart_names(t, files, s, auto=True):
    """Auto rename (skipped when -n was used) -> remove / replace -> prefix / suffix (+ caption name).

    Underscores are never touched: "Name_2.mkv" stays "Name_2.mkv" and "Name 2.mkv" stays "Name 2.mkv".
    """
    out = []
    tpl = getattr(t, "rename_tpl", "") or s["rename"]  # -ar template wins over the saved Auto Rename
    counting = bool(auto and R.has_counter(tpl))
    if counting:  # {n}: files are numbered in natural order (E1, E2 ... E10), the number counts the files of the whole task
        files = sorted(files, key=natural_key)
    for k, f in enumerate(files):
        d, n = os.path.split(f)
        core = n
        marked = None
        if auto and tpl:
            t.has_tpl = True
            if R.has_part(tpl):  # {part}: render once with a marker, the number is filled in when the file is split
                marked = await R.auto_renamed(R.mark_parts(tpl), n, f, k if counting else None)
                core = R.drop_parts(marked)
            else:
                core = await R.auto_renamed(tpl, n, f, k if counting else None)
        core = U.clean_name(core, s)
        final = U.affix_name(core, s)
        if marked is not None:
            mcore = U.clean_name(marked, s)
            t.partdisk[final] = U.affix_name(mcore, s)
            t.partcap[final] = U.caption_name(mcore, s)
        if final != n:
            dst = unique_path(d, final)
            os.rename(f, dst)
            f = dst
            final = os.path.basename(dst)
        t.capnames[final] = U.caption_name(core, s)
        out.append(f)
    return out


PART_FILE = re.compile(r"^(.*)\.part(\d{3})(\.[^.]+)$")


def name_parts(t, parent, parts):
    """Playable video parts (name.part001.mkv): file name + caption of every part.

    Auto Rename with {part}   -> the part number goes where {part} is.
    Auto Rename without {part} -> no part text at all.
    No Auto Rename            -> name.part001.mkv, like before.
    The caption always carries the FULL name (the file name on Telegram is cut to 64 characters)."""
    pname = os.path.basename(parent)
    out = []
    for j, pf in enumerate(parts, 1):
        m = PART_FILE.match(os.path.basename(pf))
        if not m or len(parts) < 2:
            out.append(pf)
            continue
        if pname in t.partdisk:
            disk = R.fill_parts(t.partdisk[pname], j)
            cap = R.fill_parts(t.partcap[pname], j)
        elif t.has_tpl:
            disk, cap = pname, cap_name_of(t, pname)
        else:
            disk = os.path.basename(pf)
            stem_cap, dot, ext_cap = cap_name_of(t, pname).rpartition(".")
            cap = f"{stem_cap}.part{m.group(2)}{dot}{ext_cap}" if dot else cap_name_of(t, pname)
        stem, ext = os.path.splitext(U.safe_filename(disk))
        if len(stem + ext) > C.LONG_NAME:
            stem = cut_name(stem, ext, C.LONG_NAME - len(ext))
        dst = os.path.join(os.path.dirname(pf), f"_p{j:03}", stem + ext)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.replace(pf, dst)
        t.capnames[os.path.basename(dst)] = cap
        out.append(dst)
    return out


def cap_name_of(t, name):
    """Caption version of a file name (keeps HTML from prefix / suffix). Split parts reuse their parent."""
    if name in t.capnames:
        return t.capnames[name]
    for key, val in t.capnames.items():
        if name.startswith(key):
            return val + html.escape(name[len(key):])
    return html.escape(name)


def meta_vars(name):
    info = R.parse_name(name)
    stem = os.path.splitext(name)[0]
    return {
        "basename": stem, "filename": name, "name": info.get("name", ""), "year": info.get("year", ""),
        "season": info.get("season", ""), "episode": info.get("start", ""),
        "resolution": info.get("resolution", ""),
    }


def meta_args(text, name, spec=""):
    """['-metadata', 'k=v', ...]  (spec = '' global, or ':s:v' / ':s:a' / ':s:s' for streams)."""
    values = meta_vars(name)
    args = []
    for key, val in S.parse_meta(text).items():
        val = re.sub(r"\{(\w+)\}", lambda m: str(values.get(m.group(1), m.group(0))), val)
        args += [f"-metadata{spec}", f"{key}={val}"]
    return args


def shown(t, path):
    """Name for the status message: the FULL name even when the file on disk was cut for Telegram."""
    n = os.path.basename(path)
    if n in t.fullnames:
        return t.fullnames[n]
    m = re.match(r"^(.*)(\.\d{3})$", n)  # split part: name.mkv.001
    if m and m.group(1) in t.fullnames:
        return t.fullnames[m.group(1)] + m.group(2)
    return n


def cut_name(stem, ext, room):
    """Cut the name from the END (the extension stays), like WZML-X: name[:64 - len(ext)]."""
    return stem[:room].rstrip(" ._-([")


def fit_names(t, files, limit):
    """A file name over 64 characters is shortened to 64 (Telegram rewrites longer ones: spaces become
    underscores and [brackets] vanish). The caption keeps the FULL name. Names up to 64 are never touched."""
    out, taken = [], set()
    for f in files:
        d, n = os.path.split(f)
        taken.add(n)
        if len(n) <= C.LONG_NAME:
            out.append(f)
            continue
        stem, ext = os.path.splitext(n)
        room = C.LONG_NAME - len(ext) - (4 if os.path.getsize(f) > limit else 0)  # split parts add ".001"
        new, i = cut_name(stem, ext, room) + ext, 0
        while new in taken or os.path.exists(os.path.join(d, new)):  # same short name: "(1)" fits INSIDE the 64
            i += 1
            suffix = f" ({i})"
            new = cut_name(stem, ext, room - len(suffix)) + suffix + ext
        taken.add(new)
        dst = os.path.join(d, new)
        os.rename(f, dst)
        t.capnames[new] = t.capnames.get(n) or html.escape(n)
        t.fullnames[new] = t.fullnames.get(n, n)
        for store in (t.partdisk, t.partcap):
            if n in store:
                store[new] = store[n]
        log.info("task %s: file name cut for Telegram: %r -> %r", t.id, n, new)
        out.append(dst)
    return out


async def chapter_count(path):
    rc, out, _ = await run("ffprobe", "-v", "error", "-show_chapters", "-of", "csv=p=0", path)
    return len([x for x in out.splitlines() if x.strip()]) if rc == 0 else 0


async def run_ffmpeg_progress(t, args, cwd=None, timeout=7200, duration=0, size=0):
    """Run ffmpeg and keep the status message alive: percent, speed and ETA come from ffmpeg's -progress output.

    t.total / t.done are the bytes of the SOURCE file that were processed so far (done = size * out_time / duration).
    Returns (returncode, stderr tail).
    """
    p = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostats", "-progress", "pipe:1", "-y", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, cwd=cwd, preexec_fn=low_priority,
    )
    t.total, t.done, t.speed = size, 0, 0
    err_buf = []

    async def read_err():
        while True:
            chunk = await p.stderr.read(4096)
            if not chunk:
                break
            err_buf.append(chunk.decode(errors="ignore"))
            del err_buf[:-20]

    async def read_out():
        last_t, last_d = time.time(), 0
        while True:
            line = await p.stdout.readline()
            if not line:
                break
            k, _, v = line.decode(errors="ignore").strip().partition("=")
            if k in ("out_time_us", "out_time_ms") and v.lstrip("-").isdigit() and duration and size:
                done = min(size * (int(v) / 1_000_000) / duration, size * 0.999)
                now = time.time()
                if done > t.done:
                    if now - last_t >= 1:
                        inst = (done - last_d) / (now - last_t)
                        t.speed = inst if not t.speed else t.speed * 0.7 + inst * 0.3
                        last_t, last_d = now, done
                    t.done = done

    try:
        await asyncio.wait_for(asyncio.gather(read_out(), read_err(), p.wait()), timeout)
    except asyncio.TimeoutError:
        p.kill()
        log.warning("ffmpeg timed out after %ss and was killed", timeout)
        return -9, "", "timed out"
    except asyncio.CancelledError:
        p.kill()
        raise
    if p.returncode == 0:
        t.done = t.total
    return p.returncode, "".join(err_buf)[-500:]


async def apply_metadata(t, files, s):
    """Leech Metadata: write the user's metadata with an ffmpeg stream copy (no re-encode). Never fails the task."""
    if not (s["rmeta"] or any(s[k] for k in S.META_KEYS)):
        return files
    todo = [x for x in files if U.media_kind(x) in ("video", "audio")]
    for k, f in enumerate(todo, 1):
        if t.cancel:
            raise Cancelled
        name = os.path.basename(f)
        if s["rmeta"]:  # like WZML-X "title=": titles are cleared, languages / chapters stay
            n_ch = await chapter_count(f)
            args = ["-map_metadata:g", "-1"]
            for i in range(n_ch):
                args += [f"-map_metadata:c:{i}", "-1"]
            args += ["-metadata:s:v", "title=", "-metadata:s:a", "title=", "-metadata:s:s", "title="]
        else:
            args = (
                meta_args(s["meta"], name) + meta_args(s["vmeta"], name, ":s:v")
                + meta_args(s["ameta"], name, ":s:a") + meta_args(s["smeta"], name, ":s:s")
            )
        if not args:
            continue
        t.status, t.name = ("Metadata" if len(todo) == 1 else f"Metadata ({k}/{len(todo)})"), name
        base, ext = os.path.splitext(f)
        tmp = f"{base}.meta{ext}"
        info = await R.probe_info(f)
        rc, err = await run_ffmpeg_progress(
            t, ["-i", f, "-map", "0", "-c", "copy", *args, tmp], timeout=1800,
            duration=info.get("duration", 0), size=os.path.getsize(f),
        )
        if rc == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 0:
            os.replace(tmp, f)
        else:
            log.warning("metadata failed for %s: %s", name, err[-200:])
            if os.path.exists(tmp):
                os.remove(tmp)
    return files


def glob_escape(p):
    return re.sub(r"([\[\]\*\?])", r"[\1]", p)


async def split_video(path, limit, chunk):
    """Split a video into playable parts (name.part001.mkv ...) with ffmpeg, like WZML-X does for "Send As Media".

    Returns the sorted part paths, or None when it did not work (the caller then falls back to a plain byte split).
    """
    info = await R.probe_info(path)
    duration = info.get("duration", 0)
    if duration <= 10:
        return None
    base, ext = os.path.splitext(path)
    split_size = chunk - 3_000_000
    if split_size < 1_000_000:
        return None
    parts_wanted = math.ceil(os.path.getsize(path) / chunk)
    start, i, multi = 0, 1, True
    outs = []

    def cleanup():
        for o in outs:
            try:
                os.remove(o)
            except OSError:
                pass

    while i <= parts_wanted or start < duration - 4:
        out = f"{base}.part{i:03}{ext}"
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", str(start), "-i", path, "-fs", str(split_size)]
        if multi:
            cmd += ["-map", "0"]
        cmd += ["-map_chapters", "-1", "-async", "1", "-strict", "-2", "-c", "copy", out]
        rc, _, err = await run(*cmd, timeout=3600)
        if rc != 0 or not os.path.exists(out):
            try:
                os.remove(out)
            except OSError:
                pass
            if multi:  # -map 0 does not work for every file: try again without it
                log.warning("video split failed (%s), retrying without -map 0", (err or "")[-150:])
                multi = False
                continue
            log.warning("video split failed (%s), using the plain byte split", (err or "")[-150:])
            cleanup()
            return None
        outs.append(out)
        out_size = os.path.getsize(out)
        if out_size > limit:  # part too big for Telegram: cut it smaller
            split_size -= (out_size - limit) + 5_000_000
            outs.pop()
            os.remove(out)
            continue
        lpd = (await R.probe_info(out)).get("duration", 0)
        if lpd <= 0:
            cleanup()
            return None
        if lpd >= duration - start - 1:  # the rest of the video fitted into this part
            break
        if lpd <= 3:
            outs.pop()
            os.remove(out)
            break
        start += lpd - 3  # 3 seconds overlap, the same as WZML-X
        i += 1
    if len(outs) < 2:  # no real split happened
        cleanup()
        return None
    os.remove(path)
    return sorted(outs)


async def split_big(path, limit, equal=False, t=None, media=False):
    size = os.path.getsize(path)
    if size <= limit:
        return [path]
    chunk = limit
    if equal:  # equal sized parts instead of full parts + one small leftover
        chunk = math.ceil(size / math.ceil(size / limit))
    if media:  # Send As Media + video: playable video parts
        parts = await split_video(path, limit, chunk)
        if parts:
            return parts
    pattern = glob_escape(path) + ".[0-9][0-9][0-9]"
    if t:
        t.status, t.name, t.total = "Split", shown(t, path), size
        t.done = t.speed = t._c = 0
        t._t = time.time()

    async def poll():
        while True:
            await asyncio.sleep(1)
            tick(t, sum(os.path.getsize(x) for x in glob(pattern)))

    poller = asyncio.ensure_future(poll()) if t else None
    try:
        p = await asyncio.create_subprocess_exec(
            "split", "-b", str(chunk), "-d", "--numeric-suffixes=1", "-a", "3", path, path + ".",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await p.communicate()
    finally:
        if poller:
            poller.cancel()
    if p.returncode != 0:
        raise RuntimeError("Split failed: " + err.decode(errors="ignore")[-200:])
    os.remove(path)
    return sorted(glob(pattern))


async def make_covers(path, dur, tag):
    """HD frame from the middle of a video -> (thumbnail under 200 KB, big HD cover)."""
    cover = os.path.join(C.DOWNLOAD_DIR, f"{tag}_cv.jpg")
    rc, _, _ = await run(  # native resolution, no scaling at all
        "ffmpeg", "-y", "-ss", str(max(dur // 2, 0)), "-i", path, "-frames:v", "1", "-q:v", "2", cover,
        timeout=120,
    )
    if rc != 0 or not os.path.exists(cover):
        return None, None
    if os.path.getsize(cover) > 9 * 1024 * 1024:  # Telegram's limit for a cover is 10 MB
        big = cover
        cover = os.path.join(C.DOWNLOAD_DIR, f"{tag}_cv2.jpg")
        await asyncio.to_thread(S.prep_cover, big, cover)
    thumb = os.path.join(C.DOWNLOAD_DIR, f"{tag}_th.jpg")
    try:
        await asyncio.to_thread(S.prep_thumb, cover, thumb)
    except Exception as e:  # noqa: BLE001
        log.warning("thumbnail processing failed: %r", e)
        return cover, cover
    return thumb, cover


async def make_shots(t, path, dur, n, tag):
    outs = []
    if n <= 0 or dur < 10:
        return outs
    for i in range(1, n + 1):
        out = os.path.join(C.DOWNLOAD_DIR, f"{t.id}_{tag}_ss{i}.jpg")
        rc, _, _ = await run(
            "ffmpeg", "-y", "-ss", str(int(dur * i / (n + 1))), "-i", path,
            "-frames:v", "1", "-vf", "scale=1280:-2", "-q:v", "3", out,
        )
        if rc == 0 and os.path.exists(out):
            outs.append(out)
    return outs


async def fetch_thumb(t):
    try:
        raw = os.path.join(C.DOWNLOAD_DIR, f"{t.id}_raw")
        async with SESSION.get(t.thumb_link, headers=UA, timeout=aiohttp.ClientTimeout(total=20)) as r:
            data = await r.read()
        with open(raw, "wb") as f:
            f.write(data)
        out = os.path.join(C.DOWNLOAD_DIR, f"{t.id}_thumb.jpg")
        hd = os.path.join(C.DOWNLOAD_DIR, f"{t.id}_cover.jpg")
        await asyncio.to_thread(S.prep_cover, raw, hd)  # full resolution, as downloaded
        S.prep_thumb(raw, out)
        os.remove(raw)
        t.thumb, t.cover = out, hd
    except Exception as e:  # noqa: BLE001
        log.warning("thumb link failed: %s", e)


# ------------------------------------------------------------------ upload
async def copy_to(sent, chat_id, rk):
    try:
        return await sent.copy(chat_id, **rk)
    except TypeError:
        return await sent.copy(chat_id)


def with_name(method, name):
    """No explicit file_name: the library takes the real name of the file on disk, exactly as it is.

    (An explicit file_name went through the library's own name cleaning, which turned spaces into
    underscores and dropped [brackets] in the Telegram file name.)
    """
    return {}


def sent_name(msg):
    """File name Telegram stored for a sent message (for the log)."""
    for attr in ("video", "document", "audio"):
        media = getattr(msg, attr, None)
        if media is not None:
            return getattr(media, "file_name", None)
    return None


TELEGRAPH = {"token": None}


async def telegraph_page(title, text):
    """Publish text on telegra.ph and return the page URL (None on any failure)."""
    try:
        if not TELEGRAPH["token"]:
            tok_file = S.DATA / "telegraph.json"
            try:
                TELEGRAPH["token"] = json.loads(tok_file.read_text())["token"]
            except Exception:  # noqa: BLE001
                async with SESSION.post(
                    "https://api.telegra.ph/createAccount", json={"short_name": "MediaInfo", "author_name": "MediaInfo"}
                ) as r:
                    TELEGRAPH["token"] = (await r.json())["result"]["access_token"]
                tok_file.write_text(json.dumps({"token": TELEGRAPH["token"]}))
        payload = {
            "access_token": TELEGRAPH["token"],
            "title": title[:200] or "MediaInfo",
            "author_name": "MediaInfo",
            "content": [{"tag": "pre", "children": [text[:50000]]}],
        }
        async with SESSION.post("https://api.telegra.ph/createPage", json=payload) as r:
            data = await r.json()
        return data["result"]["url"] if data.get("ok") else None
    except Exception as e:  # noqa: BLE001
        log.warning("mediainfo page failed: %r", e)
        return None


async def mediainfo_markup(path):
    """Inline button that opens the MediaInfo page of ``path`` (None when unavailable)."""
    rc, out, _ = await run("mediainfo", path)
    if rc != 0 or not out.strip():
        return None
    name = os.path.basename(path)
    link = await telegraph_page(name, out.replace(path, name))
    return KB([[B("📄 MediaInfo", url=link)]]) if link else None


LOG_WARNED = set()


async def log_call(kind, chat, fn):
    """Run a log-channel call; on a peer error resolve the chat once and retry; tell the owner the exact error once."""
    try:
        return await fn()
    except Exception as e1:  # noqa: BLE001
        err = e1
        if "PEER_ID_INVALID" in str(e1) or "Peer id invalid" in str(e1):
            try:
                await app.get_chat(chat)
                return await fn()
            except Exception as e2:  # noqa: BLE001
                err = e2
        log.warning("log channel %s (%s) failed: %r", kind, chat, err)
        if (kind, chat) not in LOG_WARNED:
            LOG_WARNED.add((kind, chat))
            try:
                await send(
                    app, C.OWNER_ID,
                    f"⚠️ <b>Log channel problem</b>\n<b>{kind.upper()}_LOG_ID</b> = <code>{chat}</code>\n"
                    f"<code>{html.escape(str(err)[:300])}</code>\n\n"
                    "Add the bot to that channel as an <b>admin</b> (post permission) and check the ID "
                    "(channel IDs look like <code>-100xxxxxxxxxx</code>).",
                )
            except Exception:  # noqa: BLE001
                pass
    return None


async def log_send(kind, text, rows=None):
    """Post a text log (never raises - a missing channel or permission must not break a task)."""
    chat = C.log_id(kind)
    if chat:
        await log_call(kind, chat, lambda: send(app, chat, text, rows))


async def mirror_done(t, text, rows):
    """Finished mirror (WZML-X): the message in the chat, the same message in your bot PM, and in the mirror log chat."""
    await notify(t, text, rows, auto=True)
    if not t.private:  # command was sent in a group
        try:
            await send(app, t.uid, text, rows)
        except Exception as e:  # noqa: BLE001 - the user never started the bot
            log.warning("mirror message to PM failed: %r", e)
    spawn(log_send("mirror", text, rows))


def mirror_text(t, total, files, place):
    """WZML-X style finished block of a mirror (GDrive / RClone / PixelDrain)."""
    many = len(files) > 1
    return (
        f"<b><i>{html.escape(t.final_name or t.name)}</i></b>\n│\n"
        f"┟ <b>Task Size</b> → {U.hsize(total)}\n"
        f"┠ <b>Time Taken</b> → {U.htime(time.time() - t.start)}\n"
        f"┠ <b>In Mode</b> → #{html.escape(t.engine if t.engine != '-' else 'Direct')}\n"
        f"┠ <b>Out Mode</b> → #{OUT_MODE.get(t.mode, 'Mirror')}{out_suffix(t)}\n"
        f"┠ <b>Type</b> → {'Folder' if many else 'File'}\n"
        + (f"┠ <b>Files</b> → {len(files)}\n" if many else "")
        + (f"┠ <b>Path</b> → {place}\n" if place else "")
        + f"┖ <b>Task By</b> → {t.mention}"
    )


async def log_copy(kind, sent):
    chat = C.log_id(kind)
    if chat:
        await log_call(kind, chat, lambda: app.copy_message(chat, sent.chat.id, sent.id))


class PdAuthError(RuntimeError):
    pass


class ProgressFile(io.BufferedReader):
    """File reader that reports every chunk it hands to the HTTP client."""

    def __init__(self, path, callback):
        super().__init__(io.FileIO(path, "rb"), buffer_size=1024 * 1024)
        self._callback = callback

    def read(self, size=-1):
        data = super().read(size)
        if data:
            self._callback(len(data))
        return data


async def pd_upload(t, files):
    """Upload files to PixelDrain with the user's API key. Returns [(name, id)] and a list id (or None)."""
    key = S.pd_key(t.uid)
    sizes = [os.path.getsize(f) for f in files]
    t.total, t.done, t.speed, t._c = sum(sizes), 0, 0, 0
    t._t = time.time()
    t.engine = t.engine if t.engine != "-" else "Direct"
    results = []
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=30)
    async with aiohttp.ClientSession(auth=aiohttp.BasicAuth("", key), timeout=timeout) as ses:
        for i, f in enumerate(files):
            name = os.path.basename(f)
            t.name = name
            t.status = f"Upload ({i + 1}/{len(files)})" if len(files) > 1 else "Upload"
            base = t.done
            last = None
            for attempt in range(3):
                t.done = base

                def progress(n):
                    if t.cancel:
                        raise Cancelled
                    t.done += n
                    tick(t, t.done)

                try:
                    with ProgressFile(f, progress) as fh:
                        async with ses.put(
                            "https://pixeldrain.com/api/file/" + urllib.parse.quote(name, safe=""), data=fh
                        ) as r:
                            body = await r.json(content_type=None)
                            if r.status in (401, 403):
                                raise PdAuthError("PixelDrain rejected the API key - check it in /us")
                            if r.status in (200, 201) and body.get("id"):
                                results.append((name, body["id"]))
                                break
                            last = RuntimeError(f"PixelDrain: {body.get('message') or body.get('value') or r.status}")
                except (Cancelled, PdAuthError):
                    raise
                except Exception as e:  # noqa: BLE001
                    if t.cancel:
                        raise Cancelled from e
                    last = e
                await asyncio.sleep(3 * (attempt + 1))
            else:
                raise RuntimeError(f"PixelDrain upload failed: {last}")
            if len(results) <= i:
                raise RuntimeError(str(last))
            t.done = base + sizes[i]
            try:
                os.remove(f)  # free the disk as soon as the file is up
            except OSError:
                pass
        list_id = None
        if len(results) > 1:
            try:
                async with ses.post(
                    "https://pixeldrain.com/api/list",
                    json={
                        "title": (t.final_name or t.name)[:100], "anonymous": False,
                        "files": [{"id": fid, "description": n} for n, fid in results],
                    },
                ) as r:
                    data = await r.json(content_type=None)
                    list_id = data.get("id") if r.status in (200, 201) else None
            except Exception as e:  # noqa: BLE001 - the single file links still work
                log.warning("pixeldrain list failed: %r", e)
    return results, list_id


async def finish_pd(t, files, results, list_id):
    total = t.total or sum(os.path.getsize(f) for f in files if os.path.exists(f))
    links = [f"https://pixeldrain.com/u/{fid}" for _, fid in results]
    main = f"https://pixeldrain.com/l/{list_id}" if list_id else links[0]
    await mirror_done(t, mirror_text(t, total, files, ""), [[B("☁️ PixelDrain Link", url=main, style=GREEN)]])


async def cloud_upload(t, files):
    """Mirror to Google Drive (mode gd) or to an rclone remote (mode rc)."""
    t.engine = t.engine if t.engine != "-" else "Direct"
    meter = G.Meter(t)
    t.done = t.speed = t._c = 0
    try:
        if t.mode == "gd":
            with open(t.gd_token, "rb") as fh:
                tok = G.Token(fh.read())
            entries, main = await G.upload(t, tok, files, S.gd_folder(t.uid))
            rows = [[B("☁️ GDrive Link", url=main, style=GREEN)]]
            lines = "\n".join(
                f'{i}. <a href="{u}">{html.escape(n)}</a>' for i, (n, u) in enumerate(entries[:10], 1)
            )
            service = "Google Drive"
        else:
            conf, remote, path = t.rc
            entries, main = await RC.upload(t, conf, files, remote, path, meter)
            url = await RC.link(conf, main)
            rows = [[B("☁️ Cloud Link", url=url, style=GREEN)]] if url.startswith("http") else None
            lines = "\n".join(f"{i}. <code>{html.escape(r)}</code>" for i, (_, r) in enumerate(entries[:10], 1))
            service = f"RClone ({remote})"
    except (G.Cancelled, RC.Cancelled):
        raise Cancelled
    except RC.RcloneError as e:
        raise RuntimeError(f"RClone: {e}")
    total = t.total or sum(os.path.getsize(f) for f in files if os.path.exists(f))
    place = html.escape(main) if t.mode == "rc" else f'<a href="{main}">Google Drive</a>'
    await mirror_done(t, mirror_text(t, total, files, place), rows)


def md5_of(path):
    h = hashlib.md5()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


VIDEO_PARAMS = set(inspect.signature(app.send_video).parameters)
COVER_PARAM = next((p for p in ("video_cover", "cover") if p in VIDEO_PARAMS), None)  # wzgram: video_cover
COVER_OK = C.USE_COVER and COVER_PARAM is not None


async def send_file(t, f, s, thumb, prog):
    """Upload one file to the first destination, then copy it (instantly) to the others."""
    name = os.path.basename(f)
    size = os.path.getsize(f)
    kind = U.media_kind(f)
    tag = secrets.token_hex(3)
    primary = t.dests[0]
    in_group = lambda cid: cid == t.chat_id and not t.private  # noqa: E731
    rk = reply_kwargs(t.cmd.id) if in_group(primary) and not t.cmd_gone else {}
    is_video = kind == "video"
    log.info("task %s: upload starts: %r (%s)", t.id, name, hsize_(size))
    info = await R.probe_info(f) if kind in ("video", "audio") else {}
    dur, w, h = info.get("duration", 0), info.get("width", 0), info.get("height", 0)
    md5 = ""
    if re.search(r"\{md5_hash\}", s["caption"] or "", re.I):
        md5 = await asyncio.to_thread(md5_of, f)
    caption = U.render_caption(s, cap_name_of(t, name), size, info, md5)
    kw = dict(chat_id=primary, caption=caption, progress=prog, **rk)
    if s["mediainfo"] and kind in ("video", "audio"):
        markup = await mediainfo_markup(f)
        if markup:
            kw["reply_markup"] = markup

    # HD cover: -t link / your thumbnail first, otherwise a frame taken from the video itself
    th = thumb
    cv = (t.cover if t.thumb else S.cover_of(t.uid)) or thumb
    if t.no_thumb:  # -t / -t none
        th = cv = None
    elif is_video and not thumb:
        th, cv = await make_covers(f, dur, f"{t.id}_{tag}")
    long_name = bool(USER) and C.NAME_VIA_USER and len(name) > C.LONG_NAME
    sent = None
    if USER and (size > C.SPLIT_SIZE or long_name):  # too big for a bot / long name -> Premium account, bot copies
        try:
            sent = await send_via_user(t, f, kind, s, caption, kw.get("reply_markup"), th, cv, info, name, prog)
        except Exception as e:  # noqa: BLE001
            if size > C.SPLIT_SIZE or t.cancel:
                raise
            log.warning("upload via the user account failed (%r) - the bot uploads it (name may be changed)", e)
    if sent is not None:
        pass
    elif not s["as_doc"] and is_video:
        extra_kw = {COVER_PARAM: cv} if (COVER_OK and cv) else {}
        sent = await app.send_video(
            video=f, duration=dur, width=w, height=h, thumb=th, supports_streaming=True,
            **extra_kw, **with_name(app.send_video, name), **kw,
        )
    elif not s["as_doc"] and kind == "audio":
        sent = await app.send_audio(
            audio=f, duration=dur, thumb=thumb, **with_name(app.send_audio, name), **kw
        )
    elif not s["as_doc"] and kind == "image" and size < 10 * 1024 * 1024:
        sent = await app.send_photo(photo=f, **kw)
    else:
        sent = await app.send_document(
            document=f, thumb=th, force_document=True, **with_name(app.send_document, name), **kw
        )

    if sent is None or t.cancel:  # the library returns None when the transfer was stopped
        raise Cancelled
    stored = sent_name(sent)
    if stored != name:
        log.warning("file name changed on upload: disk=%r telegram=%r", name, stored)
    else:
        log.info("uploaded as %r", stored)
    delivered = [(name, sent)]
    spawn(log_copy("leech", sent))
    for extra in t.dests[1:]:
        try:
            delivered.append((name, await copy_to(sent, extra, reply_kwargs(t.cmd.id) if in_group(extra) and not t.cmd_gone else {})))
        except Exception as e:  # noqa: BLE001
            log.warning("copy to %s failed: %r", extra, e)
    for dump_id, dump_name in t.dumps:  # leech dump: a copy of every file goes to the user's dump chats
        try:
            await copy_to(sent, dump_id, {})
        except Exception as e:  # noqa: BLE001
            log.warning("copy to dump %s failed: %r", dump_id, e)
            if dump_name not in t.dump_failed:
                t.dump_failed.append(dump_name)

    if is_video and s["shots"] and not t.cancel:
        await send_shots(t, f, dur, s["shots"], rk, tag)
    return delivered


async def send_via_user(t, f, kind, s, caption, markup, th, cv, info, name, prog):
    """Upload with the Premium string session (up to 4 GB) into the bot's own PM, then let the bot copy it.

    The Premium account never has to join or administer any channel: the bot simply receives the file
    in its private chat with that account and copies it to the real destination.
    """
    token = secrets.token_hex(4)
    fut = asyncio.get_running_loop().create_future()
    STAGE[token] = fut
    common = dict(chat_id=BOT_USERNAME, caption=f"#L{token}", progress=prog)
    dur, w, h = info.get("duration", 0), info.get("width", 0), info.get("height", 0)
    staged_by_user = None
    try:
        if not s["as_doc"] and kind == "video":
            extra_kw = {COVER_PARAM: cv} if (COVER_OK and cv) else {}
            staged_by_user = await USER.send_video(
                video=f, duration=dur, width=w, height=h, thumb=th, supports_streaming=True,
                **extra_kw, **with_name(USER.send_video, name), **common,
            )
        elif not s["as_doc"] and kind == "audio":
            staged_by_user = await USER.send_audio(
                audio=f, duration=dur, thumb=th, **with_name(USER.send_audio, name), **common
            )
        else:
            staged_by_user = await USER.send_document(
                document=f, thumb=th, force_document=True, **with_name(USER.send_document, name), **common
            )
        staged = await asyncio.wait_for(fut, 120)  # the same message, as received by the bot
    except asyncio.TimeoutError as e:
        raise RuntimeError(
            "The bot did not receive the file from the Premium account. Open the bot with that account "
            "and press Start once, then try again."
        ) from e
    finally:
        STAGE.pop(token, None)
    extra = {"reply_markup": markup} if markup else {}
    try:
        return await app.copy_message(t.dests[0], staged.chat.id, staged.id, caption=caption, **extra)
    finally:
        try:
            await USER.delete_messages(staged_by_user.chat.id, staged_by_user.id)
        except Exception:  # noqa: BLE001
            pass


@app.on_message(filters.private & (filters.document | filters.video | filters.audio), group=-1)
async def stage_handler(_, m):
    """Receives the staged upload sent by the Premium account (see send_via_user)."""
    if not USER_ID or not m.from_user or m.from_user.id != USER_ID:
        return
    token = re.match(r"#L([0-9a-f]{8})$", m.caption or "")
    fut = STAGE.get(token.group(1)) if token else None
    if fut and not fut.done():
        fut.set_result(m)


async def send_shots(t, f, dur, n, rk, tag):
    shots = await make_shots(t, f, dur, n, tag)
    if not shots:
        return
    try:
        first = await app.send_media_group(t.dests[0], [types.InputMediaPhoto(p) for p in shots], **rk)
        for extra in t.dests[1:]:
            try:
                await app.copy_media_group(extra, t.dests[0], first[0].id)
            except Exception as e:  # noqa: BLE001
                log.debug("screenshot copy failed: %r", e)
    except Exception as e:  # noqa: BLE001 - screenshots are optional, never fail the task
        log.warning("screenshots failed: %r", e)


SAFE_PART = 1900 * 1024 * 1024  # size of the parts used when Telegram refuses a huge file
hsize_ = U.hsize


UP_TICK = {"n": 0}  # counts upload progress of ALL tasks: a task queued behind another upload is not "stalled"


async def upload_all(t, files, s):
    """Upload every file. The status shows ONE overall progress for all files together."""
    thumb = None if t.no_thumb else (t.thumb or S.thumb_of(t.uid))
    sizes = [os.path.getsize(f) for f in files]
    n = len(files)
    limit = S.split_limit(s)
    sent = [0, 0]  # parts and bytes that went out (the files are deleted right after, so they cannot be measured later)
    t.total, t.done, t.speed, t._c = sum(sizes), 0, 0, 0
    t._t = time.time()
    t.status = f"Upload (0/{n})" if n > 1 else "Upload"
    part = {}
    finished = 0
    sem = asyncio.Semaphore(max(1, limits.get("parallel")))  # 1 = strict order (episodes stay in order)

    def make_prog(i, base=0):
        async def prog(cur, total):
            if t.cancel:
                app.stop_transmission()
                if USER:
                    USER.stop_transmission()
            part[i] = base + cur
            UP_TICK["n"] += 1
            tick(t, sum(part.values()))

        return prog

    async def one(i, f):
        nonlocal finished
        async with sem:
            if t.cancel:
                raise Cancelled
            t.name = shown(t, f)
            # split only now: the disk holds the parts of ONE file at a time, and every part is deleted once it is sent
            if os.path.getsize(f) > limit:
                t.status = "Split"  # cutting a big video takes minutes on a small dyno: do not show "Upload 0%"
            parts = await split_big(f, limit, s["equal"], None, media=not s["as_doc"] and U.media_kind(f) == "video")
            t.status = f"Upload ({finished}/{n})" if n > 1 else "Upload"
            parts = name_parts(t, f, parts)
            res, base = [], 0
            for pf in parts:
                psize = os.path.getsize(pf)
                try:
                    try:
                        res += await send_file(t, pf, s, thumb, make_prog(i, base))
                    except (errors.FilePartLengthInvalid, errors.FilePartsInvalid):
                        # Telegram refused the uploaded parts (seen after the fast uploader): send the SAME file again
                        # with the normal library uploader before giving up or splitting it
                        log.warning("task %s: Telegram refused %s, sending it again with the library uploader", t.id, os.path.basename(pf))
                        fastupload.pause(600)
                        part[i] = base
                        res += await send_file(t, pf, s, thumb, make_prog(i, base))
                except (errors.FilePartLengthInvalid, errors.FilePartsInvalid):
                    if psize <= SAFE_PART:
                        raise
                    # Telegram refused a very big file: send it again as smaller parts instead of failing the task
                    log.warning("task %s: %s too big for Telegram, resending as %s parts", t.id, os.path.basename(pf), hsize_(SAFE_PART))
                    subs = await split_big(pf, SAFE_PART, True, None, media=not s["as_doc"] and U.media_kind(pf) == "video")
                    for sp in subs:
                        res += await send_file(t, sp, s, thumb, make_prog(i, base))
                        try:
                            os.remove(sp)
                        except OSError:
                            pass
                sent[0] += 1
                sent[1] += psize
                base += psize
                part[i] = base
                try:
                    os.remove(pf)
                except OSError:
                    pass
            part[i] = sizes[i]
            finished += 1
            if n > 1:
                t.status = f"Upload ({finished}/{n})"
            tick(t, sum(part.values()))
            return res

    jobs = [asyncio.ensure_future(one(i, f)) for i, f in enumerate(files)]

    async def watchdog():
        """No byte moved for UPLOAD_STALL seconds: stop the task with a clear message instead of hanging for ever."""
        last, since = -1, time.time()
        while True:
            await asyncio.sleep(10)
            cur = (sum(part.values()), UP_TICK["n"])  # own bytes, or any other upload of this bot still moving
            if cur != last:
                last, since = cur, time.time()
            elif time.time() - since > C.UPLOAD_STALL:
                log.warning("task %s: upload stalled for %ss, stopping it", t.id, C.UPLOAD_STALL)
                t.stalled = True
                await hard_cancel(t)
                return

    dog = asyncio.ensure_future(watchdog()) if C.UPLOAD_STALL else None
    try:
        results = await asyncio.gather(*jobs)
    except BaseException:
        for j in jobs:
            j.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        raise
    finally:
        if dog:
            dog.cancel()
    t.sent_parts, t.sent_bytes = sent
    return [d for r in results for d in r]


# ------------------------------------------------------------------ task runner
async def delete_links(t, m):
    """DELETE_LINKS (like WZML-X): remove the command and the message it replies to once the task started.
    A message that is the file being leeched is removed as soon as the bot has downloaded it."""
    t.cmd_gone = True
    for target in (m, m.reply_to_message):
        if not target:
            continue
        if (t.link or "").startswith(f"tg://file/{target.chat.id}/{target.id}"):
            t.src_msgs.append(target)  # the file being leeched: deleted as soon as the bot has downloaded it
            continue
        try:
            await target.delete()
        except Exception:  # noqa: BLE001 - no delete right in the group, or already gone
            pass


def sched_delete(msg):
    """Auto Delete Files: remove a message of a group / channel a few seconds after the task ended."""
    delay = limits.get("file_del")
    if delay and msg is not None and msg.chat.type != enums.ChatType.PRIVATE:
        spawn(auto_delete(msg, delay))


async def notify(t, text, rows=None, auto=False):
    try:
        res = await reply(t.cmd, text, rows)
    except Exception:  # noqa: BLE001 - command message may have been deleted
        try:
            res = await send(app, t.chat_id, text, rows)
        except Exception as e:  # noqa: BLE001
            log.warning("could not send final message: %r", e)
            return None
    if auto:
        sched_delete(res)
    return res


def where_text(t):
    to_pm = any(d != t.chat_id for d in t.dests) or t.private
    to_chat = (t.chat_id in t.dests) and not t.private
    if t.private:
        return "PM"
    return "PM + Group" if to_pm and to_chat else ("PM" if to_pm else "Group")


async def finish_ok(t, files, delivered):
    total = t.sent_bytes or sum(os.path.getsize(f) for f in files if os.path.exists(f))
    lines = []
    for fname, msg in delivered:
        if msg.chat.type != enums.ChatType.PRIVATE:
            try:
                link = msg.link
            except Exception:  # noqa: BLE001
                link = None
            if link:
                lines.append(f'<a href="{html.escape(link, quote=True)}">{html.escape(shown(t, fname))}</a>')
    where = where_text(t)
    text = (
        "✅ <b>Leech Completed</b>\n\n"
        f"<code>{html.escape(t.final_name or t.name)}</code>\n\n"
        f"┌ <b>Size</b> : {U.hsize(total)}\n"
        f"├ <b>Files</b> : {t.sent_parts or len(files)}\n"
        f"├ <b>Time</b> : {U.htime(time.time() - t.start)}\n"
        f"├ <b>Sent To</b> : {where}\n"
        f"└ <b>By</b> : {t.mention}"
    )
    if lines:
        text += "\n\n<b>Files :</b>\n" + "\n".join(f"{i}. {l}" for i, l in enumerate(lines[:10], 1))
        if len(lines) > 10:
            text += f"\n… and {len(lines) - 10} more"
    if t.dumps and t.mode == "leech":
        ok = [n for _c, n in t.dumps if n not in t.dump_failed]
        if ok:
            text += "\n\n<b>Dump :</b> " + ", ".join(html.escape(n) for n in ok)
        if t.dump_failed:
            text += "\n⚠️ <b>Dump failed :</b> " + ", ".join(html.escape(n) for n in t.dump_failed) + " (is the bot still an admin there?)"
    if t.ff_failed:
        text += "\n⚠️ <b>FFmpeg failed on :</b> " + ", ".join(html.escape(n) for n in t.ff_failed[:5]) + (" …" if len(t.ff_failed) > 5 else "") + " (sent as it was)"
    rows = None
    if not t.private and "PM" in where and BOT_USERNAME:
        rows = [[B("📥 Open Bot PM", url=f"https://t.me/{BOT_USERNAME}", style=GREEN)]]
    await notify(t, text, rows, auto=True)
    for _n, msg in delivered:  # the leeched files in the group
        sched_delete(msg)


def stop_block(t, title, reason):
    """WZML-X style stopped / failed message."""
    total = t.total or 0
    return (
        f"〶 <b>{title}</b>\n│\n"
        f"┟ <b>Due To</b> → {html.escape(reason)}\n"
        f"┠ <b>Task Size</b> → {U.hsize(total)}\n"
        f"┠ <b>Time Taken</b> → {U.htime(time.time() - t.start)}\n"
        f"┠ <b>In Mode</b> → #{html.escape(t.engine)}\n"
        f"┠ <b>Out Mode</b> → #{OUT_MODE.get(t.mode, 'Leech')}{out_suffix(t)}\n"
        f"┖ <b>Task By</b> → {t.mention}"
    )


# ---- Upload queue: per user, in the order the tasks were SENT (task 1, then 2, then 3 ...).
# Download / extract / zip / split of all tasks run at once, only the upload waits for its turn:
# a task may upload when fewer than `Upload Queue` earlier tasks of the same user are still alive.
# (limit 0 = queue off). Finished, failed and cancelled tasks leave the line by themselves.
def up_limit(uid):
    if uid == C.OWNER_ID and not limits.get("owner_queue"):
        return 0
    return limits.get("queue")


def up_ahead(t):
    """How many earlier tasks of the same user are still alive (not finished)."""
    return sum(1 for x in TASKS.values() if x.uid == t.uid and x.seq < t.seq and not x.finished)


def up_poke():
    """Settings changed: nothing to do, waiting tasks re-read the limit every second."""


def up_release(t):
    """Nothing to give back: the line is computed from the live tasks."""


async def up_wait(t):
    """Wait for the upload turn of this task."""
    while True:
        lim = up_limit(t.uid)
        ahead = up_ahead(t) if lim else 0
        if t.force or not lim or ahead < lim:
            t.queue_pos = 0
            return
        if t.cancel:
            raise Cancelled
        t.status, t.speed, t.queue_pos = "Queued Upload", 0, ahead - lim + 1
        await asyncio.sleep(1)


def stage_word(t):
    if t.status.startswith("Queued"):
        return "Upload"
    return "Upload" if t.status.startswith("Upload") else ("Download" if t.status == "Download" else t.status)


def resolve_ff(uid, text):
    """-ff value -> (list of ffmpeg commands, error text). Keys of /us FFmpeg Cmds, or a list like ["-i mltb ... mltb"]."""
    text = (text or "").strip()
    if text.startswith("["):
        import ast

        try:
            cmds = ast.literal_eval(text)
        except (ValueError, SyntaxError):
            return [], "❌ <code>-ff</code>: the list of commands is not valid."
        if not isinstance(cmds, (list, tuple)) or not all(isinstance(c, str) for c in cmds) or not cmds:
            return [], "❌ <code>-ff</code>: send a list of command strings."
        for c in cmds:
            why = S.ff_check(c)
            if why:
                return [], f"❌ <code>-ff</code>: {why}"
        return [c.strip() for c in cmds], None
    saved = S.ffcmds_of(uid)
    keys = text.replace(",", " ").split()
    missing = [k for k in keys if k not in saved]
    if not saved:
        return [], "❌ No FFmpeg commands saved. Set them in /us → Universal Settings → FFmpeg Cmds."
    if missing:
        return [], f"❌ Unknown FFmpeg key(s): <code>{html.escape(', '.join(missing))}</code>\nSaved keys: <code>{html.escape(', '.join(saved))}</code>"
    return [c for k in keys for c in saved[k]], None


async def run_ffmpeg(t, files):
    """-ff: run the FFmpeg presets on every video / audio file (WZML-X style mltb.* names). Never fails the task."""
    import shlex

    for cmd in t.ffcmds:
        tokens = shlex.split(cmd)
        delete = "-del" in tokens
        tokens = [x for x in tokens if x not in ("-del", "-y")]
        if "-i" not in tokens:
            continue
        pos = tokens.index("-i") + 1
        spec = tokens[pos].strip().lower()
        if spec.endswith(".video"):
            want = "video"
        elif spec.endswith(".audio"):
            want = "audio"
        elif "." not in spec:
            want = "all"
        else:
            want = os.path.splitext(spec)[1]
        todo = []  # a snapshot: the outputs of this command are not processed again by it
        for f in list_files(t.dir):
            kind = U.media_kind(f)
            if kind not in ("video", "audio") or (want in ("video", "audio") and kind != want):
                continue
            if want not in ("all", "video", "audio") and not f.lower().endswith(want):
                continue
            todo.append(f)
        for k, f in enumerate(todo, 1):
            if t.cancel:
                raise Cancelled
            if not os.path.exists(f):
                continue
            d = os.path.dirname(f)
            base, fext = os.path.splitext(os.path.basename(f))
            args = list(tokens)
            args[pos] = f
            outs = []
            for j, x in enumerate(args):
                if j == pos or not x.startswith("mltb"):
                    continue
                if x == "mltb":
                    out = f"ffmpeg{j}.{base}{fext}"
                else:
                    bo, oext = os.path.splitext(x)
                    if oext:
                        out = (f"ffmpeg{j}." if bo == "mltb" and oext.lower() == fext.lower() else "") + x.replace("mltb", base)
                    else:
                        out = x.replace("mltb", base) + fext
                out = os.path.join(d, out)
                args[j] = out
                outs.append(out)
            if not outs:
                continue
            t.status, t.name = ("FFmpeg" if len(todo) == 1 else f"FFmpeg ({k}/{len(todo)})"), os.path.basename(f)
            info = await R.probe_info(f)
            rc, err = await run_ffmpeg_progress(
                t, args, cwd=d, timeout=C.FFMPEG_TIMEOUT, duration=info.get("duration", 0), size=os.path.getsize(f)
            )
            if t.cancel:
                raise Cancelled
            if rc != 0 or not all(os.path.exists(o) and os.path.getsize(o) > 0 for o in outs):
                log.warning("task %s: ffmpeg cmd failed on %s: %s", t.id, os.path.basename(f), err[-300:])
                for o in outs:
                    if os.path.exists(o):
                        os.remove(o)
                if os.path.basename(f) not in t.ff_failed:
                    t.ff_failed.append(os.path.basename(f))
                continue
            if delete:
                os.remove(f)
                for o in outs:  # ffmpeg3.name.mkv -> name.mkv (the original is gone)
                    m = re.match(r"^ffmpeg\d+\.(.+)$", os.path.basename(o))
                    if m and not os.path.exists(os.path.join(d, m.group(1))):
                        os.replace(o, os.path.join(d, m.group(1)))
    return list_files(t.dir)


async def run_task(t):
    s = S.get(t.uid)
    if t.as_doc is not None:  # -doc / -med for this task only
        s = {**s, "as_doc": t.as_doc}
    try:
        os.makedirs(t.dir, exist_ok=True)
        thumb_job = asyncio.ensure_future(fetch_thumb(t)) if t.thumb_link else None
        t.status = "Download"
        await download_wait(t)
        if thumb_job:
            await thumb_job
        if t.cancel:
            raise Cancelled
        t.speed = 0
        files = list_files(t.dir)
        if not files:
            raise RuntimeError("Nothing was downloaded")
        for src in t.src_msgs:  # Delete Links: the file is in the bot's storage now, remove it from the chat
            try:
                await src.delete()
            except Exception:  # noqa: BLE001
                pass
        t.src_msgs = []
        over_limit(t, sum(os.path.getsize(f) for f in files), "leech")
        if not t.name:
            t.name = os.path.basename(files[0])
        if t.extract:
            files = await extract(t)
        if t.ffcmds:
            files = await run_ffmpeg(t, files)
        if t.zip:  # Auto Rename (or -ar) renames the files first, then they are zipped
            files = await smart_names(t, files, s, auto=True)
            files = await make_zip(t, files)
        else:
            if t.new_name and len(files) == 1:
                files = [rename_one(t, files[0])]
            files = await smart_names(t, files, s, auto=True)  # your saved Auto Rename (or -ar) always runs, -n only names the download
        log.info("task %s: final names %s", t.id, [os.path.basename(f) for f in files][:5])
        files = await apply_metadata(t, files, s)
        if t.mode == "leech":
            files = fit_names(t, files, S.split_limit(s))
        if t.mode == "pd":  # PixelDrain has no 2 GB limit: no splitting, no Telegram upload
            t.final_name = os.path.basename(files[0]) if len(files) == 1 else t.name
            await up_wait(t)
            results, list_id = await pd_upload(t, files)
            return await finish_pd(t, files, results, list_id)
        if t.mode in ("gd", "rc"):  # Google Drive / rclone: no size limit either
            t.final_name = os.path.basename(files[0]) if len(files) == 1 else t.name
            await up_wait(t)
            return await cloud_upload(t, files)
        limit = S.split_limit(s)
        t.final_name = shown(t, files[0]) if len(files) == 1 and os.path.getsize(files[0]) <= limit else t.name  # FULL name, like /status
        await up_wait(t)
        delivered = await upload_all(t, files, s)
        await finish_ok(t, files, delivered)
    except (Cancelled, asyncio.CancelledError):
        why = f"Upload stalled: no data moved for {C.UPLOAD_STALL // 60} minutes. Send it again." if getattr(t, "stalled", False) else "Task cancelled by user"
        await notify(t, stop_block(t, f"{stage_word(t)} Stopped!", why), auto=True)
    except Exception as e:  # noqa: BLE001
        if t.cancel:
            await notify(t, stop_block(t, f"{stage_word(t)} Stopped!", "Task cancelled by user"), auto=True)
        else:
            if not isinstance(e, LimitError):
                log.exception("task failed")
            why = str(e)
            if "No space left" in why or getattr(e, "errno", None) == 28:
                why = "The disk is full. Other tasks are using it: try again when they finish."
            await notify(t, stop_block(t, f"{stage_word(t)} Failed!", why[:500]), auto=True)
    finally:
        t.finished = True
        up_release(t)
        TASKS.pop(t.id, None)
        shutil.rmtree(t.dir, ignore_errors=True)
        shutil.rmtree(t.dir + "_z", ignore_errors=True)
        for p in glob(os.path.join(C.DOWNLOAD_DIR, f"{t.id}_*")):
            try:
                os.remove(p)
            except Exception:  # noqa: BLE001
                pass
        for cid in list(STATUS):  # every chat that shows a status sees the change
            spawn(refresh_status(cid, force=True))


# ------------------------------------------------------------------ command parsing
FLAGS = {"-z", "-zip", "-e", "-n", "-t", "-pd", "-ar", "-up"}
OPT_FLAGS = {"-i", "-b", "-m", "-au", "-ap", "-h", "-doc", "-med", "-ff", "-f"}
_RANGE = re.compile(r"^\d*:\d*$|^\d+$")


def take_opts(tokens):
    """Pull the WZML-X style options (-i -b -m -au -ap -h -doc -med) out of the tokens: (opts, rest)."""
    o = {"i": 0, "b": None, "m": "", "au": "", "ap": "", "h": [], "doc": None, "ff": "", "f": False}
    rest, i = [], 0

    def stop(x):
        return x in FLAGS or x in OPT_FLAGS or x.lower().startswith(("http://", "https://", "magnet:", "mrcc:"))

    while i < len(tokens):
        tk = tokens[i]
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
        if tk == "-i":
            if nxt.isdigit():
                o["i"], i = int(nxt), i + 1
        elif tk == "-b":
            o["b"] = ""
            if nxt and _RANGE.match(nxt) and ":" in nxt or nxt.isdigit():
                o["b"], i = nxt, i + 1
        elif tk == "-m":
            parts = []
            while i + 1 < len(tokens) and not stop(tokens[i + 1]):
                parts.append(tokens[i + 1])
                i += 1
            o["m"] = U.safe_filename(" ".join(parts)).strip(". ") if parts else ""
        elif tk in ("-au", "-ap"):
            if nxt and not nxt.startswith("-"):
                o[tk[1:]], i = nxt, i + 1
        elif tk == "-h":
            cur = None
            while i + 1 < len(tokens) and not stop(tokens[i + 1]):
                x = tokens[i + 1]
                if cur is None or x.endswith(":"):
                    if ":" in x and not x.endswith(":"):
                        k, _, v = x.partition(":")
                        o["h"].append([k, v])
                    else:
                        o["h"].append([x.rstrip(":"), ""])
                    cur = o["h"][-1]
                else:
                    cur[1] = (cur[1] + " " + x).strip()
                i += 1
            o["h"] = [f"{k.strip()}: {v.strip()}" for k, v in o["h"] if k.strip() and v.strip()]
        elif tk == "-ff":  # FFmpeg preset key(s) (or a list of commands) saved in /us -> Universal Settings
            parts = []
            while i + 1 < len(tokens) and not stop(tokens[i + 1]):
                parts.append(tokens[i + 1])
                i += 1
            o["ff"] = " ".join(parts)
        elif tk == "-f":
            o["f"] = True
        elif tk == "-doc":
            o["doc"] = True
        elif tk == "-med":
            o["doc"] = False
        else:
            rest.append(tk)
        i += 1
    return o, rest



def parse(tokens):
    link = None
    z = e = pd = False
    name = thumb = pw = ar = up = None
    i = 0

    def password_after(i):
        """Optional password right after -e / -z (like WZML-X): the next token when it is not a flag or a link."""
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if nxt and not nxt.startswith("-") and not nxt.startswith(("http://", "https://", "magnet:", "mrcc:")):
            return nxt
        return None

    while i < len(tokens):
        tk = tokens[i]
        if tk in ("-z", "-zip"):
            z = True
            if p := password_after(i):
                pw, i = p, i + 1
        elif tk == "-e":
            e = True
            if p := password_after(i):
                pw, i = p, i + 1
        elif tk == "-pd":
            pd = True
        elif tk == "-n":
            parts = []
            i += 1
            while i < len(tokens) and tokens[i] not in FLAGS and not tokens[i].lower().startswith(("http://", "https://", "magnet:")):
                parts.append(tokens[i])
                i += 1
            name = U.safe_filename(" ".join(parts)) if parts else None
            continue
        elif tk == "-ar":
            parts = []
            i += 1
            while i < len(tokens) and tokens[i] not in FLAGS and not tokens[i].lower().startswith(("http://", "https://", "magnet:")):
                parts.append(tokens[i])
                i += 1
            ar = " ".join(parts) or None
            continue
        elif tk == "-up":
            i += 1
            up = tokens[i] if i < len(tokens) else ""
        elif tk == "-t":
            nxt = tokens[i + 1] if i + 1 < len(tokens) else None
            if nxt is None or (nxt.startswith("-") and not nxt.lower().startswith(("http", "tg:"))):
                thumb = "none"  # -t alone = no thumbnail (WZML-X: -t none)
            else:
                i += 1
                thumb = nxt
        elif (tk.startswith("http://") or tk.startswith("https://") or tk.startswith("magnet:")) and not link:
            link = tk
        i += 1
    return link, z, e, name, thumb, pd, pw, ar, up


def _c(name, short=None):
    return f"/{name}{SUF}" + (f" or /{short}{SUF}" if short else "")


def help_text(owner=False):
    """WZML-X style: a short NOTE and one line per command."""
    lines = [
        "<b>NOTE:</b> Try each command without any argument to see more details.\n",
        f"{_c('leech', 'l')}: Start leeching to Telegram. Args: <code>-i</code> multi, <code>-b</code> bulk, "
        "<code>-m</code> same folder, <code>-n</code> name, <code>-z</code> zip, <code>-e</code> extract, <code>-t</code> thumb, "
        "<code>-ar</code> rename, <code>-au -ap</code> login, <code>-h</code> headers, <code>-doc -med</code>, <code>-ff</code> ffmpeg, <code>-f</code> force upload.",
        f"{_c('mirror', 'm')}: Mirror a link: <code>-up gd</code> GDrive, <code>-up rcl</code> RClone, <code>-pd</code> PixelDrain.",
        f"{_c('ytdlleech', 'yl')}: Leech links of yt-dlp supported sites (YouTube and 1000+ more). Same args as /l.",
        f"{_c('ytdl', 'y')}: Mirror links of yt-dlp supported sites. Same args as /m.",
        f"{_c('usetting', 'us')}: User settings.",
        f"{_c('encinfo', 'ei')}: Reply to a video / file to get its full encoding info (codec, bitrate, x264 / x265 settings, tracks).",
        f"{_c('status', 's')}: Shows a status of all the downloads.",
        f"{_c('cancel', 'c')} [id]: Cancel a task by id (<code>/c{SUF}_ID</code> works too).",
        f"{_c('forcestart', 'fs')} [id]: Force start a queued upload now (<code>/fs{SUF}_ID</code> works too). "
        "Add <code>-f</code> to a leech / mirror to skip the queue.",
        f"{_c('cancelall', 'ca')}: Cancel all your tasks.",
        f"{_c('stats', 'st')}: Show stats of the machine where the bot is hosted in.",
        f"/ping{SUF}: Check how long it takes to Ping the Bot.",
        f"{_c('help', 'h')}: Get this message.",
    ]
    if owner:
        lines += [
            "",
            "<b>Owner only</b>",
            f"{_c('botsettings', 'bs')}: Bot settings (task limits, size limits ...).",
            f"{_c('authorize', 'a')} [id]: Authorize a chat or a user.",
            f"{_c('unauthorize', 'ua')} [id]: Unauthorize a chat or a user.",
            f"{_c('broadcast', 'bc')}: Reply to a message to send it to every PM user "
            "(<code>-f</code> forward, <code>-q</code> quiet; <code>bc_id -e</code> edit, <code>bc_id -d</code> delete).",
            f"/log{SUF}: Get the bot log file (send it to the developer when something breaks).",
        ]
    return "\n".join(lines)


USER_COMMANDS = [
    ("leech", "Leech a link to Telegram • short: /l"),
    ("mirror", "Mirror to GDrive / RClone / PixelDrain • short: /m"),
    ("ytdlleech", "Leech YouTube & yt-dlp sites • short: /yl"),
    ("ytdl", "Mirror YouTube & yt-dlp sites • short: /y"),
    ("usetting", "Open your settings • short: /us"),
    ("encinfo", "Encoding info of a replied file • short: /ei"),
    ("status", "Live task status • short: /s"),
    ("cancel", "Cancel a task • short: /c"),
    ("forcestart", "Force start a queued upload • short: /fs"),
    ("cancelall", "Cancel all your tasks • short: /ca"),
    ("stats", "Bot & server stats • short: /st"),
    ("ping", "Check bot response time"),
    ("help", "Show all commands • short: /h"),
]
OWNER_COMMANDS = USER_COMMANDS + [
    ("botsettings", "Bot limits (owner) • short: /bs"),
    ("authorize", "Authorize a user or group • short: /a"),
    ("unauthorize", "Remove authorization • short: /ua"),
    ("log", "Get the bot log file (owner)"),
    ("broadcast", "Broadcast a replied message to all PM users (owner) • short: /bc"),
    ("restart", "Restart the bot and update it from GitHub (owner) • short: /r"),
]


async def setup_commands():
    """Register the command menu automatically on every start - no BotFather setup needed."""
    def menu(items):
        return [types.BotCommand(c + SUF, d) for c, d in items]

    try:
        await app.set_bot_commands([types.BotCommand("start", "Start the bot")] + menu(USER_COMMANDS))
        log.info("Bot commands registered")
    except Exception as e:  # noqa: BLE001
        log.warning("Could not register bot commands: %r", e)
    if C.OWNER_ID:
        try:
            await app.set_bot_commands(
                [types.BotCommand("start", "Start the bot")] + menu(OWNER_COMMANDS),
                scope=types.BotCommandScopeChat(chat_id=C.OWNER_ID),
            )
        except Exception as e:  # noqa: BLE001 - owner has not started the bot yet
            log.info("Owner command menu not set (%r)", e)
        for chat in {c for c in (C.AUTHORIZED_CHATS | AUTH) if c < 0}:
            await owner_menu_in(chat)


OWNER_MENU_CHATS = set()


async def owner_menu_in(chat_id):
    """Show the owner commands in a group's command menu - for the owner only (like in the owner's PM)."""
    if not C.OWNER_ID or chat_id >= 0 or chat_id in OWNER_MENU_CHATS:
        return
    OWNER_MENU_CHATS.add(chat_id)
    try:
        await app.set_bot_commands(
            [types.BotCommand("start", "Start the bot")] + [types.BotCommand(c + SUF, d) for c, d in OWNER_COMMANDS],
            scope=types.BotCommandScopeChatMember(chat_id=chat_id, user_id=C.OWNER_ID),
        )
    except Exception as e:  # noqa: BLE001 - the bot is not in that group any more / no rights
        OWNER_MENU_CHATS.discard(chat_id)
        log.debug("owner menu not set in %s: %r", chat_id, e)


@app.on_message(filters.group & filters.regex(r"^/"), group=-5)
async def owner_menu_hook(_, m):
    """The first command the owner sends in a group adds the owner menu there."""
    if m.from_user and m.from_user.id == C.OWNER_ID:
        await owner_menu_in(m.chat.id)


# ------------------------------------------------------------------ handlers: basics
def start_rows():
    """Buttons from ST_BUTTON_1 / ST_BUTTON_2 ("TEXT:URL")."""
    row = []
    for raw in (C.ST_BUTTON_1, C.ST_BUTTON_2):
        label, sep, url = (raw or "").partition(":")
        label, url = label.strip(), url.strip()
        if sep and label and url.startswith(("http://", "https://", "tg://")):
            row.append(B(label, url=url, style=GREEN))
    return [row] if row else None


START_AUTH = (
    "This bot can leech from direct links and yt-dlp sites to Telegram.\n"
    "Type /{cmd} to get a list of available commands"
)


@app.on_message(filters.command("start"))
async def start_cmd(_, m):
    """The only command everybody can use. Authorized users get the command hint, others the PM notice."""
    if authorized(m):
        text = START_AUTH.format(cmd=f"help{SUF}")
    else:
        text = C.ST_TEXT
    await reply(m, text, start_rows())


# ------------------------------------------------------------------ force subscribe
FSUB_LINKS = {}  # chat -> (title, join url)


def fsub_chat(x):
    x = x.strip()
    return int(x) if x.lstrip("-").isdigit() else x


async def fsub_missing(uid):
    """[(title, url)] of the force-sub chats the user has NOT joined (chats the bot cannot check are skipped)."""
    if not C.FSUB_IDS or uid == C.OWNER_ID:
        return []
    missing = []
    for raw in C.FSUB_IDS:
        chat = fsub_chat(raw)
        try:
            member = await app.get_chat_member(chat, uid)
            status = str(getattr(member, "status", "")).lower()
            joined = not any(w in status for w in ("left", "banned", "restricted")) or getattr(member, "is_member", False)
        except errors.UserNotParticipant:
            joined = False
        except Exception as e:  # noqa: BLE001 - bot not admin / bad id: never lock everybody out
            log.warning("FSUB check for %s failed: %r (is the bot an admin there?)", raw, e)
            continue
        if joined:
            continue
        if chat not in FSUB_LINKS:
            try:
                info = await app.get_chat(chat)
                url = getattr(info, "invite_link", None) or (
                    f"https://t.me/{info.username}" if getattr(info, "username", None) else None
                )
                if not url:
                    url = await app.export_chat_invite_link(chat)
                FSUB_LINKS[chat] = (info.title or "Join", url)
            except Exception as e:  # noqa: BLE001
                log.warning("FSUB link for %s failed: %r", raw, e)
                FSUB_LINKS[chat] = ("Join Channel", None)
        missing.append(FSUB_LINKS[chat])
    return missing


async def bot_started(uid):
    """WZML-X check_botpm: a silent 'typing' action tells if the user has started the bot in PM."""
    try:
        await app.send_chat_action(uid, enums.ChatAction.TYPING)
        return True
    except Exception:  # noqa: BLE001 - never started / blocked the bot
        return False


async def task_checks(m):
    """WZML-X "Task Checks" before a task starts: force-sub, bot started in PM, max task limits.

    Returns (text, rows) when something blocks the task, else (None, None).
    """
    uid = m.from_user.id
    msgs, header, footer = [], [], []
    if C.FSUB_IDS and uid != C.OWNER_ID:
        for title, url in await fsub_missing(uid):
            if url:
                footer.append(B(f"Join {title}", url=url))
        if footer:
            msgs.append("┠ Channel(s) pending to be joined, Join Now!")
    if not await bot_started(uid):
        msgs.append("┠ <i>Bot isn't Started in PM or Inbox (Private)</i>")
        header.append(B("Start Bot Now", url=f"https://t.me/{BOT_USERNAME}?start=start"))
    if uid != C.OWNER_ID:
        per_user, per_bot = limits.get("user_tasks"), limits.get("bot_tasks")
        if per_bot and len(TASKS) >= per_bot:
            msgs.append(f"┠ Max Concurrent Bot's Tasks Limit exceeded.\n┃ Bot Tasks Limit : {per_bot} task")
        if per_user and sum(1 for x in TASKS.values() if x.uid == uid) >= per_user:
            msgs.append(f"┠ Max Concurrent User's Task(s) Limit exceeded! \n┃ User Task Limit : {per_user} tasks")
    if not msgs:
        return None, None
    text = "\n".join([f"⌬ <b>Task Checks :</b>\n│\n┟ <b>Name</b> → {m.from_user.mention}\n┃\n", *msgs])
    rows = ([header] if header else []) + ([footer[i:i + 8] for i in range(0, len(footer), 8)] if footer else [])
    return text, rows or None


@app.on_message(filters.command(cmds("help", "h")))
async def help_cmd(_, m):
    if authorized(m):
        await reply(m, help_text(bool(m.from_user and m.from_user.id == C.OWNER_ID)))


@app.on_message(filters.command(cmds("ping")))
async def ping_cmd(_, m):
    if not authorized(m):
        return
    t0 = time.time()
    msg = await reply(m, "🏓 Pinging...")
    await edit(msg, f"🏓 <b>Pong!</b> <code>{(time.time() - t0) * 1000:.0f} ms</code>")


# ------------------------------------------------------------------ handlers: /stats
def uploader_line():
    extra = " · 4GB ✅" if USER else ""
    if not C.FAST_UPLOAD:
        return "Library default" + extra
    return (
        f"Fast ({C.UPLOAD_SESSIONS}x{C.UPLOAD_WORKERS}) · done {fastupload.STATS['fast']}"
        f" / fallback {fastupload.STATS['fallback']}" + extra
    )


def pkgs_text():
    v = VERSIONS
    rows = [
        ("python", v.get("python")), ("aria2", v.get("aria2")), ("yt-dlp", v.get("yt-dlp")), ("ffmpeg", v.get("ffmpeg")),
        ("7z", v.get("7z")), ("Aiohttp", v.get("aiohttp")), ("WzPyro", LIB_LABEL.split(" v")[-1]),
    ]
    body = "\n".join(f"{'┟' if i == 0 else '┖' if i == len(rows) - 1 else '┠'} <b>{k}:</b> v{x or 'N/A'}" for i, (k, x) in enumerate(rows))
    return "⌬ <b><i>Packages Statistics :</i></b>\n│\n" + body


STATS_HOME = "<b><i>⌬ Bot &amp; OS Statistics!</i></b>"


def stats_rows(view):
    if view == "main":
        return [
            [B("Bot Stats", "sx|bot", GREEN), B("OS Stats", "sx|os", GREEN)],
            [B("Repo Stats", "sx|repo", GREEN), B("Pkgs Stats", "sx|pkgs", GREEN)],
            [B("Task Limits", "sx|limits", GREEN), B("Close", "sx|close", RED)],
        ]
    return [[B("Back", "sx|main", RED), B("Close", "sx|close", RED)]]


@app.on_message(filters.command(cmds("stats", "st")))
async def stats_cmd(_, m):
    if authorized(m):
        await reply(m, STATS_HOME, stats_rows("main"))


@app.on_callback_query(filters.regex(r"^sx\|"))
async def stats_cb(_, q):
    if await not_yours(q):
        return
    if not can_use(q.from_user.id, q.message.chat.id):
        return await q.answer("You are not allowed to use this.", show_alert=True)
    view = q.data.split("|")[1]
    if view == "close":
        await close_with_command(q)
        return await q.answer()
    if view == "bot":
        text = statsui.bot_stats(BOOT, uploader_line())
    elif view == "os":
        text = statsui.os_stats()
    elif view == "repo":
        text = await statsui.repo_stats(SESSION)
    elif view == "pkgs":
        text = pkgs_text()
    elif view == "limits":
        text = statsui.limits_text(len(TASKS))
    else:
        view, text = "main", STATS_HOME
    await edit(q.message, text, stats_rows(view))
    await q.answer()


# ------------------------------------------------------------------ /broadcast (owner only, like WZML-X)
PM_USERS = set()  # everybody who wrote to the bot in a private chat
try:
    PM_USERS.update(int(x) for x in (db.kv_get("pm_users", []) or []))
except Exception:  # noqa: BLE001
    pass
BC_CACHE = {}  # broadcast id -> {"msgs": [(uid, message_id)], "fwd": bool}; kept until the bot restarts

BC_STATUS = (
    "⌬  <b><i>Broadcast Stats :</i></b>\n"
    "┠ <b>Total Users:</b> <code>{t}</code>\n"
    "┠ <b>Success:</b> <code>{s}</code>\n"
    "┠ <b>Blocked Users:</b> <code>{b}</code>\n"
    "┠ <b>Deleted Accounts:</b> <code>{d}</code>\n"
    "┖ <b>Unsuccess Attempt:</b> <code>{u}</code>"
)
BC_USAGE = (
    "<b>By replying to msg to Broadcast:</b>\n/broadcast{S} bc_id -d -e -f -q\n\n"
    "<b>Forward Broadcast with Tag:</b> -f or -forward\n/bc{S} [reply_msg] -f\n\n"
    "<b>Quietly Broadcast msg:</b> -q or -quiet\n/bc{S} [reply_msg] -q -f\n\n"
    "<b>Edit Broadcast msg:</b> -e or -edit\n/bc{S} [reply_edited_msg] broadcast_id -e\n\n"
    "<b>Delete Broadcast msg:</b> -d or -delete\n/bc{S} broadcast_id -d\n\n"
    "<b>Notes:</b>\n1. Broadcast msgs can be only edited or deleted until restart.\n2. Forwarded msgs can't be Edited"
)


def pm_remember(uid):
    if uid and uid not in PM_USERS:
        PM_USERS.add(uid)
        db.kv_set("pm_users", sorted(PM_USERS))


def pm_forget(uid):
    if uid in PM_USERS:
        PM_USERS.discard(uid)
        db.kv_set("pm_users", sorted(PM_USERS))


@app.on_message(filters.private, group=-10)
async def pm_track(_, m):
    u = m.from_user
    if u and not u.is_bot:
        pm_remember(u.id)


def bc_targets():
    """PM users of this bot (+ users that have saved settings), the owner first."""
    ids = set(PM_USERS)
    try:
        ids.update(int(x) for x in db.users_all())
    except Exception:  # noqa: BLE001
        pass
    return sorted(ids, key=lambda x: (x != C.OWNER_ID, x))


async def bc_call(fn, *a, **kw):
    """One Telegram call, repeated once after a FloodWait."""
    try:
        return await fn(*a, **kw)
    except errors.FloodWait as e:
        await asyncio.sleep(getattr(e, "value", 5) * 1.1)
        return await fn(*a, **kw)


async def bc_delete(m, bc_id):
    wait = await reply(m, "<i>Deleting the Broadcasted Message! Please Wait ...</i>")
    total = ok = bad = 0
    for uid, mid in BC_CACHE[bc_id]["msgs"]:
        try:
            await bc_call(app.delete_messages, uid, mid)
            ok += 1
        except Exception as e:  # noqa: BLE001
            log.warning("broadcast delete for %s failed: %r", uid, e)
            bad += 1
        total += 1
    await edit(
        wait,
        "⌬  <b><i>Broadcast Deleted Stats :</i></b>\n"
        f"┠ <b>Total Users:</b> <code>{total}</code>\n┠ <b>Success:</b> <code>{ok}</code>\n"
        f"┖ <b>Failed Attempts:</b> <code>{bad}</code>\n\n<b>Broadcast ID:</b> <code>{bc_id}</code>",
    )


async def bc_edit(m, bc_id, rply):
    if BC_CACHE[bc_id]["fwd"]:
        return await reply(m, "<i>Forwarded Messages can't be Edited, Only can be Deleted!</i>")
    wait = await reply(m, "<i>Editing the Broadcasted Message! Please Wait ...</i>")
    total = ok = bad = 0
    for uid, mid in BC_CACHE[bc_id]["msgs"]:
        try:
            if rply.media:
                await bc_call(app.edit_message_caption, uid, mid, rply.caption or "",
                              caption_entities=rply.caption_entities, reply_markup=rply.reply_markup)
            else:
                await bc_call(app.edit_message_text, uid, mid, rply.text or "",
                              entities=rply.entities, reply_markup=rply.reply_markup)
            ok += 1
            await asyncio.sleep(0.3)
        except errors.MessageNotModified:
            ok += 1
        except Exception as e:  # noqa: BLE001
            log.warning("broadcast edit for %s failed: %r", uid, e)
            bad += 1
        total += 1
    await edit(
        wait,
        "⌬  <b><i>Broadcast Edited Stats :</i></b>\n"
        f"┠ <b>Total Users:</b> <code>{total}</code>\n┠ <b>Success:</b> <code>{ok}</code>\n"
        f"┖ <b>Failed Attempts:</b> <code>{bad}</code>\n\n<b>Broadcast ID:</b> <code>{bc_id}</code>",
    )


@app.on_message(filters.command(cmds("broadcast", "bc")))
async def broadcast_cmd(_, m):
    if not (m.from_user and m.from_user.id == C.OWNER_ID):
        return
    if not db.ENABLED:
        return await reply(m, "DATABASE_URL not provided to fetch PM Users!")
    rply = m.reply_to_message
    args = m.command[1:]
    bc_id = ""
    flags = {a.lower() for a in args if a.startswith("-")}
    ids = [a for a in args if not a.startswith("-")]
    if ids:
        bc_id = ids[0] if ids[0] in BC_CACHE else ""
        if not bc_id:
            return await reply(m, "<i>Broadcast ID not found! After Restart, you can't edit or delete broadcasted messages...</i>")
    forwarded = bool(rply) and bool(flags & {"-f", "-forward"})
    quiet = bool(rply) and bool(flags & {"-q", "-quiet"})
    if not bc_id and not rply:
        return await reply(m, BC_USAGE.replace("{S}", SUF))
    if bc_id and flags & {"-d", "-delete"}:
        return await bc_delete(m, bc_id)
    if bc_id and rply and flags & {"-e", "-edit"}:
        return await bc_edit(m, bc_id, rply)
    if not rply:
        return await reply(m, BC_USAGE.replace("{S}", SUF))

    start, upd = time.time(), time.time()
    wait = await reply(m, BC_STATUS.format(t=0, s=0, b=0, d=0, u=0))
    t = s = b = d = u = 0
    msgs = []
    for uid in bc_targets():
        sent = None
        try:
            if forwarded:
                sent = await bc_call(rply.forward, uid, disable_notification=quiet)
            else:
                sent = await bc_call(rply.copy, uid, disable_notification=quiet)
            s += 1
        except errors.UserIsBlocked:
            pm_forget(uid)
            b += 1
        except errors.InputUserDeactivated:
            pm_forget(uid)
            d += 1
        except Exception as e:  # noqa: BLE001
            log.warning("broadcast to %s failed: %r", uid, e)
            u += 1
        if sent:
            msgs.append((uid, sent.id))
        t += 1
        await asyncio.sleep(0.05)
        if time.time() - upd > 10:
            await edit(wait, BC_STATUS.format(t=t, s=s, b=b, d=d, u=u))
            upd = time.time()
    bc_hash = secrets.token_hex(5)
    BC_CACHE[bc_hash] = {"msgs": msgs, "fwd": forwarded}
    await edit(
        wait,
        f"{BC_STATUS.format(t=t, s=s, b=b, d=d, u=u)}\n\n<b>Elapsed Time:</b> <code>{U.htime(time.time() - start)}</code>\n"
        f"<b>Broadcast ID:</b> <code>{bc_hash}</code>",
    )


# ------------------------------------------------------------------ handlers: /restart (owner only)
RESTART_FILE = os.path.join(tempfile.gettempdir(), ".ownleech_restart")


@app.on_message(filters.command(cmds("restart", "r")))
async def restart_cmd(_, m):
    if not (m.from_user and m.from_user.id == C.OWNER_ID):
        return
    rows = [[B("Yes!", "rs|yes", GREEN), B("No!", "rs|no", RED)]]
    await reply(m, "<i>Are you really sure you want to restart the bot ?</i>", rows)


@app.on_callback_query(filters.regex(r"^rs\|"))
async def restart_cb(_, q):
    if q.from_user.id != C.OWNER_ID:
        return await q.answer("Only the owner can use this.", show_alert=True)
    if q.data == "rs|no":
        await q.answer("Cancelled")
        return await close_with_command(q)
    await q.answer("Restarting...")
    msg = await edit(q.message, "<i>Restarting...</i>")
    msg = msg or q.message
    try:
        with open(RESTART_FILE, "w") as f:
            f.write(f"{msg.chat.id}\n{msg.id}\n{time.time()}\n")
    except OSError:
        pass
    # remember who had running tasks: after the restart each chat gets an "Incomplete Tasks!" list (like WZML-X)
    inc = {}
    for t in list(TASKS.values()):
        try:
            link = t.link if str(t.link).startswith("http") else (t.cmd_link or "")
            inc.setdefault(str(t.chat_id), {}).setdefault(t.mention, []).append(link or "")
        except Exception:  # noqa: BLE001
            pass
    try:
        with open(RESTART_FILE + ".tasks", "w") as f:
            json.dump(inc, f)
    except OSError:
        pass
    log.info("Restart requested by the owner")
    db.flush()
    if ARIA_PROC:
        ARIA_PROC.terminate()
    # start.sh pulls the newest code from GitHub (update.py) and starts the bot again in this same container
    if os.path.exists("start.sh"):
        os.execv("/bin/bash", ["bash", "start.sh"])
    os.execv(sys.executable, [sys.executable, *sys.argv])


def _restart_header(chat_is_restart):
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo(C.TIMEZONE))
    except Exception:  # noqa: BLE001
        from datetime import datetime
        now = datetime.now()
    title = "Restarted Successfully!" if chat_is_restart else "Bot Restarted!"
    return (
        f"⌬ <b><i>{title}</i></b>\n"
        f"┟ <b>Date:</b> {now.strftime('%d/%m/%y')}\n"
        f"┠ <b>Time:</b> {now.strftime('%I:%M:%S %p')}\n"
        f"┠ <b>TimeZone:</b> {C.TIMEZONE}\n"
        f"┠ <b>Branch:</b> {C.UPSTREAM_BRANCH}\n"
        f"┖ <b>Version:</b> {C.BOT_VERSION}"
    )


async def restart_notice():
    """After a /restart: 'Restarted Successfully!' in the owner's chat and an 'Incomplete Tasks!' list in every chat that had a running task (like WZML-X)."""
    chat = mid = 0
    took = 0.0
    try:
        with open(RESTART_FILE) as f:
            c, m_, at = f.read().split()[:3]
        os.remove(RESTART_FILE)
        chat, mid, took = int(c), int(m_), max(time.time() - float(at), 0)
    except Exception:  # noqa: BLE001 - no restart pending
        pass
    inc = {}
    try:
        with open(RESTART_FILE + ".tasks") as f:
            inc = json.load(f)
        os.remove(RESTART_FILE + ".tasks")
    except Exception:  # noqa: BLE001
        pass
    for cid, users in inc.items():
        head = _restart_header(int(cid) == chat)
        msg = head + "\n\n⌬ <b><i>Incomplete Tasks!</i></b>"
        for tag, links in users.items():
            entry = f"\n➲ <b>User:</b> {tag}\n┖ <b>Tasks:</b>"
            for n, link in enumerate(links, 1):
                entry += f" {n}. <a href='{link}'>L</a> |" if link else f" {n}. L |"
            if len((msg + entry).encode()) > 4000:
                await _safe_send(int(cid), msg)
                msg = head
            msg += entry
        await _safe_send(int(cid), msg)
    if chat and mid:
        try:
            await app.edit_message_text(
                chat, mid,
                f"<b>Restarted Successfully!</b>\n┃\n┠ <b>Version:</b> <code>{C.BOT_VERSION}</code>\n┖ <b>Took:</b> <code>{U.htime(took)}</code>",
            )
        except Exception:  # noqa: BLE001
            pass


async def _safe_send(chat, text):
    try:
        await send(app, chat, text)
    except Exception as e:  # noqa: BLE001
        log.warning("restart notice to %s failed: %s", chat, e)


# ------------------------------------------------------------------ handlers: /botsettings (owner only)
def bs_panel():
    keys = list(limits.DEFS)
    lines = ["<b><u>☰ Bot Settings :</u></b>\n"]
    for i, k in enumerate(keys):
        sym = "┌" if i == 0 else ("└" if i == len(keys) - 1 else "├")
        lines.append(f"{sym} <b>{limits.DEFS[k][0]}</b> : {limits.text(k)}")
    lines.append(
        "\n<i>0 = unlimited (Upload Queue / Task Msg Delete / Auto Delete Files: 0 = off). "
        "Delete Links removes your command as soon as the task starts. The owner is never limited, "
        "but the upload queue also applies to the owner unless Owner Queue is off. Changes apply instantly.</i>"
    )
    rows = []
    for i in range(0, len(keys), 2):
        rows.append(
            [
                B(limits.DEFS[k][0], f"bs|{'opt' if k in limits.TOGGLES else 'ask'}|{k}", GREEN)
                for k in keys[i : i + 2]
            ]
        )
    where = "config" if C.STRING_SESSION else ("saved here" if sess_get() else "")
    lines.append(f"\n➲ <b>String Session</b> : {'✅ ' + where + (' (4GB uploads)' if USER else '') if where else '❌ not set'}")
    rows.append([B("🔑 String Session", "bs|sess", GREEN)])
    rows.append([B("Close", "bs|close", RED)])
    return "\n".join(lines), rows


@app.on_message(filters.command(cmds("botsettings", "bs")))
async def botsettings_cmd(_, m):
    if m.from_user and m.from_user.id == C.OWNER_ID:
        text, rows = bs_panel()
        await reply(m, text, rows)


@app.on_callback_query(filters.regex(r"^bs\|"))
async def bs_cb(_, q):
    if q.from_user.id != C.OWNER_ID:
        return await q.answer("Only the owner can use this.", show_alert=True)
    PENDING.pop(q.from_user.id, None)
    p = q.data.split("|")
    if p[1] == "close":
        await close_with_command(q)
        return await q.answer()
    if p[1] in ("opt", "set") and p[2] in limits.TOGGLES:  # On / Off buttons (like WZML-X)
        key = p[2]
        if p[1] == "set":
            limits.put(key, p[3] == "1")
            up_poke()
        now = limits.get(key)
        await edit(
            q.message,
            f"<b><u>☰ {limits.DEFS[key][0]} :</u></b>\n\n➲ <b>Current</b> : {limits.text(key)}\n\nTap On or Off.",
            [
                [B("✅ On" + (" •" if now else ""), f"bs|set|{key}|1", GREEN),
                 B("❌ Off" + ("" if now else " •"), f"bs|set|{key}|0", RED)],
                [B("⬅️ Back", "bs|go", BLUE), B("Close", "bs|close", RED)],
            ],
        )
        return await q.answer()
    if p[1] == "sess":
        pend = {"kind": "bs_sess", "msg": q.message, "chat": q.message.chat.id, "timeout": 120,
                "exp": time.time() + 120, "user": q.from_user}
        PENDING[q.from_user.id] = pend
        await edit(
            q.message,
            "<b><u>🔑 String Session :</u></b>\n\nSend the Pyrogram <b>string session</b> of a <b>Premium</b> account "
            "to upload files up to 4 GB. Your message is deleted at once and the session is saved encrypted; "
            "it is never shown again.\nSend <code>-</code> to remove the saved one.\n<b>Timeout:</b> <code>120 sec</code>",
            [[B("Stop Change", "bs|go", RED)], [B("Close", "bs|close", RED)]],
        )
        spawn(expire_prompt(q.from_user.id, pend))
        return await q.answer()
    if p[1] == "ask":
        key = p[2]
        pend = {"kind": "bs:" + key, "msg": q.message, "chat": q.message.chat.id, "timeout": 60,
                "exp": time.time() + 60, "user": q.from_user}
        PENDING[q.from_user.id] = pend
        label = limits.DEFS[key][0]
        await edit(
            q.message,
            f"<b><u>☰ {label} :</u></b>\n\n➲ <b>Current</b> : {limits.text(key)}\n\n"
            + ("Send a number (<code>0</code> = off).\n" if key in limits.OFF_AT_ZERO else
               "Send a number (<code>0</code> = unlimited).\n")
            + "<b>Timeout:</b> <code>60 sec</code>",
            [[B("Stop Change", "bs|go", RED)], [B("Close", "bs|close", RED)]],
        )
        spawn(expire_prompt(q.from_user.id, pend))
        return await q.answer()
    text, rows = bs_panel()
    await edit(q.message, text, rows)
    await q.answer()


# ------------------------------------------------------------------ handlers: leech
async def auto_delete(msg, delay):
    """Delete a short notice after ``delay`` seconds (like WZML-X auto delete)."""
    await asyncio.sleep(delay)
    try:
        await msg.delete()
    except Exception:  # noqa: BLE001
        pass


async def notify_pm(m, link):
    """Send a short PM. Doubles as the check that the user has started the bot."""
    try:
        sent = await send(
            app,
            m.from_user.id,
            "➲ <b><u>Task Started :</u></b>\n┃\n"
            + (
                f"┖ <b>Link:</b> <a href='{html.escape(link, quote=True)}'>Click Here</a>"
                if link.lower().startswith(("http://", "https://")) else f"┖ <b>Link:</b> <code>{html.escape(link)}</code>"
            ),
        )
        delay = limits.get("msg_del")
        if delay and sent is not None:
            spawn(auto_delete(sent, delay))
        return True
    except Exception as e:  # noqa: BLE001 - user never started the bot / blocked it
        log.info("cannot PM %s: %r", m.from_user.id, e)
        return False


MIRROR_HELP = (
    "<b>Choose where to mirror:</b>\n"
    "<code>-up gd</code> Google Drive (your token.pickle)\n"
    "<code>-up rcl</code> or <code>-up remote:path</code> RClone\n"
    "<code>-pd</code> PixelDrain\n\n"
    "Set them up in /us → Mirror Settings (Token Pickle, GDrive ID, RClone, RClone Path, PixelDrain)."
)


def mirror_dest(uid, up, pd):
    """Where /mirror uploads. Returns (mode, data) or (None, error text)."""
    s = S.get(uid)
    up = (up or "").strip()
    kind = path = None
    if pd or up.lower() in ("pd", "pixeldrain"):
        kind = "pd"
    elif up.lower() in ("gd", "gdrive", "drive"):
        kind = "gd"
    elif up.lower() in ("rcl", "rc", "rclone"):
        kind, path = "rc", s["rcpath"]
    elif up and RC.split_ref(up):
        kind, path = "rc", up
    elif up:
        return None, f"❌ Unknown <code>-up</code> value <code>{html.escape(up)}</code>.\n\n{MIRROR_HELP}"
    else:  # default upload from /us, else the first service that is set up
        pref = s["updest"]
        has = {
            "gd": bool(S.gd_tokens(uid)), "rc": bool(S.rclone_of(uid) or S.global_file("rclone.conf")),
            "pd": bool(S.pd_key(uid)),
        }
        kind = pref if pref and has.get(pref) else next((k for k in ("gd", "rc", "pd") if has[k]), None)
        if kind is None:
            return None, "❌ <b>No mirror destination set up.</b>\n\n" + MIRROR_HELP
        path = s["rcpath"]
    if kind == "pd":
        if not S.pd_key(uid):
            return None, "❌ No PixelDrain API key.\nSet it in /us → Mirror Settings → PixelDrain Tools → PixelDrain Key."
        return "pd", None
    if kind == "gd":
        tokens = S.gd_tokens(uid)
        if not tokens:
            return None, "❌ No Google token.\nSend your token.pickle in /us → Mirror Settings → Token Pickle."
        return "gd", tokens[0][1]
    if not RC.available():
        return None, "❌ rclone is not installed in this bot image. Rebuild it with the new Dockerfile."
    ref = RC.split_ref(path or "")
    if not ref:  # no RClone Path set: the root of the first remote of your rclone.conf
        conf = S.rclone_of(uid) or S.global_file("rclone.conf")
        names = list(RC.remotes(conf)) if conf else []
        if not names:
            return None, "❌ No rclone.conf.\nSend your rclone.conf in /us → Mirror Settings → RClone (the RClone Path is optional, without it the root of your drive is used)."
        return "rc", (conf, names[0], "")
    mrcc, remote, sub = ref
    conf = S.rclone_conf(uid, remote, mrcc)
    if not conf or remote not in RC.remotes(conf):
        return None, f"❌ RClone remote <code>{html.escape(remote)}</code> was not found. Send your rclone.conf in /us → Mirror Settings → RClone."
    return "rc", (conf, remote, sub)


def pick_dests(m, s):
    """Files always go to the user's bot PM when the command is used in a group (not changeable)."""
    return [m.chat.id] if is_private(m) else [m.from_user.id]


# ---- WZML-X style usage: ONE shared help for /leech and /mirror (like COMMAND_USAGE["mirror"])
USAGE_MAIN = (
    "<b>Send link along with command line or </b>\n\n"
    "/cmd link\n\n"
    "<b>By replying to link</b>:\n\n"
    "/cmd -n new name -e\n\n"
    "<b>NOTE:</b>\n"
    "1. /l and /m download direct links with aria2 (fast). YouTube and other video sites: /yl (leech) and /y (mirror). Torrents / magnets are not supported.\n"
    "2. In a group the files always arrive in your bot PM.\n"
    "3. Reply to a Telegram file with the command to leech / mirror that file. mega.nz links work too.\n"
    "4. Google Drive links (file or folder, also private ones with your token.pickle or rclone) and "
    "<code>remote:path</code> / <code>mrcc:remote:path</code> of your rclone.conf work too.\n"
    "5. Arguments: <b>-i</b> multi, <b>-b</b> bulk, <b>-m</b> same folder, <b>-au -ap</b> login, <b>-h</b> headers, "
    "<b>-doc -med</b>, <b>-ff</b> ffmpeg, <b>-n -z -e -t -ar</b>. Tap the buttons below for details.\n"
    "6. /mirror uploads with <b>-up gd</b> (Google Drive), <b>-up rcl</b> or <b>-up remote:path</b> (RClone) or <b>-pd</b> (PixelDrain)."
)
USAGE = {
    "New-Name": (
        "<b>New Name</b>: -n\n\n/cmd link -n new name\n/cmd link -e -n new name.zip\n"
        "Note: Your name is used for the whole task (download, extract, zip, upload, status and caption). "
        "Works for one file or one archive."
    ),
    "Auto-Rename": (
        "<b>Auto Rename for this task</b>: -ar\n\n"
        "/cmd link -e -t thumb-link (or -t / -t none = no thumbnail) -ar {name} {season}{episode} [{resolution}]{extension}\n"
        "/cmd link -e -ar {name}{extension} -n name.zip\n\n"
        "Like -t for the thumbnail, the format is used for the current task only, your saved Auto Rename in "
        "/us is not changed and not needed. It is applied to every file (also after -e / -z). "
        "-n stays the plain new name (the archive / file name), -ar renames the final files.\n"
        "Placeholders: {name} {year} {season} {episode} {audio} {quality} {resolution} {ott} {languages} "
        "{subtitles} {shortlang} {shortsub} {lib} {duration} {extension} {raw_name} {file_name}\n"
        "<code>{part}</code> = part number when a big file is split (1, 2 ... | <code>{2part}</code> = 01, 02). "
        "Without {part} the parts get no part text; the caption always keeps the full name.\n\n"
        "<b>Counter</b> (numbers the files of the task 1, 2, 3 ... in order):\n"
        "<code>{n}</code> = 1, 2, 3 ... 99, 100\n<code>{nn}</code> = 01, 02 ... 99, 100\n<code>{nnn}</code> = 001, 002 ... 100\n"
        "<code>{32n}</code> = starts at 32: 32, 33, 34 ...  <code>{05nn}</code> = starts at 05: 05, 06, 07 ...\n"
        "Example: <code>/cmd link -e -ar Naruto S01E{nn} [1080p] [Multi].mkv</code> gives "
        "Naruto S01E01 [1080p] [Multi].mkv, Naruto S01E02 ...\n\n"
        "<b>Number from the original file name</b> (no start number needed):\n"
        "<code>{an}</code> = 1, 2, 3 ... 100 | <code>{2an}</code> = 01, 02 ... 100 | <code>{3an}</code> = 001, 002 ... 100\n"
        "It reads the number of every file (E001, E01, E1, Ep 5, - 07 ...). Example: "
        "<code>/cmd link -e -ar Naruto S01E{2an} [1080p] [Multi].mkv -n Naruto S01.zip</code>; "
        "Naruto E003 becomes Naruto S01E03 [1080p] [Multi].mkv. If no number is found in a name, the file position is used."
    ),
    "Extract/Zip": (
        "<b>Extract/Zip</b>: -e -z\n\n/cmd link -e password (extract password protected)\n"
        "/cmd link -z password (zip password protected)\n/cmd link -z password -e (extract and zip password protected)\n"
        "Note: When both extract and zip added with cmd it will extract first and then zip, so always extract first"
    ),
    "Thumb": (
        "<b>Thumbnail for current task</b>: -t\n\n/cmd link -t image-url\n"
        "Supports any direct image URL (jpg, png, webp ...). It is used for this task only and is never saved."
    ),
    "PixelDrain": (
        "<b>PixelDrain</b>: -pd\n\n/cmd link -pd\n"
        "Uploads the file to PixelDrain with your API key (set it in /us). File names stay exactly as they are."
    ),
    "GDrive": (
        "<b>Google Drive</b>: -up gd\n\n/cmd link -up gd\n"
        "Uploads to your Google Drive. Send your token.pickle in /us -> Mirror Settings -> Token Pickle "
        "and (optional) the folder in GDrive ID. Drive links (also private ones) can be leeched or mirrored: "
        "your token.pickle or the Drive remote of your rclone.conf opens them."
    ),
    "RClone": (
        "<b>RClone</b>: -up rcl | -up remote:path\n\n/cmd link -up gdrive:Mirror\n"
        "/cmd mrcc:gdrive:Movies/film.mkv  (leech a path of YOUR rclone.conf)\n"
        "Send your rclone.conf in /us -> Mirror Settings -> RClone and set the RClone Path. "
        "<code>mrcc:</code> always uses your own config; without it the bot's rclone.conf is used first."
    ),
    "Multi-Link": (
        "<b>Multi links</b>: -i\n\nReply to the first link / file and send:\n/cmd -i 10 (number of links / files)\n"
        "/cmd link -i 3 -z (the link in the command + the next 2 messages)\n"
        "Every message after the replied one (a link or a Telegram file) becomes its own task with the same "
        "arguments. There is no limit on the number."
    ),
    "Bulk": (
        "<b>Bulk Download</b>: -b\n\nReply to a text message or a .txt file with one link on each line:\n"
        "link1 -n new name\nlink2 -z\nlink3 -e\n\n/cmd -b\n/cmd -b -z (arguments in the command go to every link)\n"
        "<code>-b</code> alone takes every line. Optional: <code>-b 2:5</code> (lines 3 to 5), <code>-b :5</code> (first 5) "
        "or <code>-b 3:</code> (from the 4th line); counting starts at 0, like WZML-X. Each line is its own task."
    ),
    "Same-Dir": (
        "<b>Same folder</b>: -m\n\n/cmd link -m folder name\n/cmd -i 10 -m folder name (all links in one folder)\n"
        "/cmd -b -z -m folder name (bulk: one zipped folder)\n\n"
        "All the links with the same folder name are downloaded into one folder and processed together as one task: "
        "with -z you get one archive named like the folder, with -e everything is extracted. In bulk every line may have "
        "its own folder:\nlink1 -m folder1\nlink2 -m folder1\nlink3 -m folder2"
    ),
    "Auth": (
        "<b>Link login</b>: -au -ap\n\n/cmd link -au username -ap password\n"
        "For direct links that ask for a user name and password (HTTP Basic). Used for this task only."
    ),
    "Headers": (
        "<b>Custom headers</b>: -h\n\n/cmd link -h Key: value Key2: value2\n"
        "Example: /cmd link -h Authorization: Bearer abc123 Cookie: session=xyz\n"
        "Sent with the download request of this task only. Put -h after the link."
    ),
    "FFmpeg-Cmds": (
        "<b>FFmpeg Commands</b>: -ff\n\n/cmd link -ff key\n/cmd link -ff key1 key2\n"
        "Runs your saved FFmpeg commands on every video / audio before the upload. Save them in "
        "/us → Universal Settings → FFmpeg Cmds, for example "
        "<code>{\"convert\": [\"-i mltb.audio -c:a libmp3lame -q:a 2 mltb.mp3\"]}</code> and use <code>-ff convert</code>.\n"
        "• <code>mltb</code> = the file, <code>mltb.mkv</code> = only mkv, <code>mltb.video</code> = all videos, <code>mltb.audio</code> = all audios.\n"
        "• Add <code>-del</code> to a command to delete the original file after it ran."
    ),
    "Force-Upload": (
        "<b>Force Upload</b>: -f\n\n/cmd link -f\n"
        "This task skips the upload queue and starts uploading as soon as it is downloaded. "
        "For a task that is already queued tap its Force Start link in /status or use /fs."
    ),
    "Doc/Media": (
        "<b>Upload type for this task</b>: -doc -med\n\n/cmd link -doc (send as document)\n/cmd link -med (send as media)\n"
        "Overrides /us -> Leech -> Upload type for this task only."
    ),
    "Leech-Type": (
        "<b>Leech as Document/Media</b>\n\nSet it in /us -> Leech -> Upload type. "
        "Document sends the file as it is, Media sends videos / audio / photos with a preview."
    ),
    "Split-Size": (
        "<b>Split Size</b>\n\nFiles above the Telegram limit are split automatically "
        "(2 GB, or 4 GB with a Premium session). Change the size in /us -> Leech -> Split size."
    ),
    "Metadata": (
        "<b>Metadata</b>\n\nSet title / author / language ... in /us -> Leech -> Metadata. "
        "It is written with an ffmpeg stream copy (no re-encode) to every video / audio file."
    ),
}


def usage_items(key=None):
    return dict(USAGE)


def usage_text(cmd, key="leech"):
    return USAGE_MAIN.replace("/cmd", cmd)


def usage_rows(cmd_key):
    rows, row = [], []
    for name in usage_items(cmd_key):
        row.append(B(name, f"hp|{cmd_key}|{name}", GREEN))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([B("Close", "hp|x|close", RED)])
    return rows


async def close_with_command(q):
    """Close = delete the panel AND the command message that opened it (like WZML-X)."""
    msg = q.message
    cmd = getattr(msg, "reply_to_message", None)
    for target in (msg, cmd):
        if target is None:
            continue
        try:
            await target.delete()
        except Exception:  # noqa: BLE001 - e.g. the bot may not delete user messages in a group
            pass


@app.on_callback_query(filters.regex(r"^hp\|"))
async def usage_cb(_, q):
    if await not_yours(q):
        return
    _, key, name = q.data.split("|", 2)
    if name == "close":
        await close_with_command(q)
        return await q.answer()
    cmd = f"/{'mirror' if key == 'mirror' else 'leech'}{SUF}"
    try:
        await _usage_cb(q, key, name, cmd)
    except errors.MessageIdInvalid:
        pass
    await q.answer()


async def _usage_cb(q, key, name, cmd):
    if name == "back":
        await edit(q.message, usage_text(cmd, key), usage_rows(key))
    elif name in usage_items(key):
        await edit(
            q.message, usage_items(key)[name].replace("/cmd", cmd),
            [[B("Back", f"hp|{key}|back", RED), B("Close", "hp|x|close", RED)]],
        )


async def launch(m, mode="leech", tokens=None, ytdl=False):
    """Shared start of /leech and /mirror (also -i multi, -b bulk and -m same folder)."""
    if not authorized(m):
        return
    if not m.from_user:
        return await reply(m, "\u274c Anonymous admins cannot use this command.")
    if tokens is None:
        tokens = (m.text or "").split()[1:]
        if m.reply_to_message and (m.reply_to_message.text or m.reply_to_message.caption):
            tokens += (m.reply_to_message.text or m.reply_to_message.caption).split()
    opts, tokens = take_opts(tokens)
    if opts["b"] is not None or opts["i"] > 1:
        return await launch_many(m, mode, tokens, opts, ytdl)
    await launch_one(m, mode, tokens, opts, ytdl=ytdl)


async def read_bulk(rep):
    """Lines of the replied text message or .txt file (one link per line)."""
    text = rep.text or rep.caption or ""
    doc = getattr(rep, "document", None)
    if doc and (doc.mime_type == "text/plain" or (doc.file_name or "").lower().endswith(".txt")):
        if (doc.file_size or 0) > 2 * 1024 * 1024:
            return []
        buf = await rep.download(in_memory=True)
        raw = buf.getvalue() if hasattr(buf, "getvalue") else open(buf, "rb").read()
        text = raw.decode("utf-8", "ignore")
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


async def launch_many(m, mode, tokens, opts, ytdl=False):
    """-i N: the replied (or this) message and the N-1 messages after it, -b: one link per line."""
    rep, items = m.reply_to_message, []  # item = (tokens of that link, replied Telegram message or None)
    _o, tokens = take_opts((m.text or "").split()[1:])  # only what was typed after the command
    if rep or opts["b"] is not None:  # links typed in the command are dropped, except the value of -t / -up / -n ... (thumbnail link)
        keep, prev = [], ""
        for x in tokens:
            if not x.lower().startswith(("http://", "https://", "magnet:", "mrcc:")) or prev in ("-t", "-up", "-au", "-ap"):
                keep.append(x)
            prev = x
        tokens = keep
    if opts["b"] is not None:
        if not rep:
            return await reply(m, usage_text(f"/{('ytdl' if mode == 'mirror' else 'ytdlleech') if ytdl else ('mirror' if mode == 'mirror' else 'leech')}{SUF}", "Bulk"), usage_rows("leech"))
        lines = await read_bulk(rep)
        a, _, b = (opts["b"] or "").partition(":")
        start = int(a) if a else 0
        end = int(b) if b else len(lines)
        items = [(ln.split(), None) for ln in lines[start:end]]
        if not items:
            return await reply(m, "\u274c Bulk is empty: reply to a message or a .txt file with one link on each line.")
    else:
        base = rep or m
        ids = [base.id + k for k in range(opts["i"])]
        msgs = await app.get_messages(m.chat.id, ids)
        for k, x in enumerate(msgs if isinstance(msgs, list) else [msgs]):
            if x is None or getattr(x, "empty", False):
                continue
            if x.id != base.id and (x.from_user is None or x.from_user.id != m.from_user.id or x.from_user.is_bot):
                continue  # only YOUR messages: the replies of the bot in between are skipped
            if x.id == m.id:  # the command itself: its own link is already in the tokens
                continue
            body = (x.text or x.caption or "").split()
            if x.id != base.id and body and body[0].startswith("/"):
                continue
            if body and not tg_media(x):
                items.append((body, None))
            elif tg_media(x):
                items.append(([], x))
        if rep is None and tokens:  # /cmd link -i 3: the link in the command is the first one
            items.insert(0, (tokens, None))
            tokens = []
    if C.MULTI_LIMIT and len(items) > C.MULTI_LIMIT and m.from_user.id != C.OWNER_ID:
        items = items[: C.MULTI_LIMIT]
    groups = {}  # folder name -> its items (-m)
    singles = []
    for tk, tgm in items:
        o2, rest = take_opts(tk)
        folder = o2["m"] or opts["m"]
        if folder:
            groups.setdefault(folder, []).append((rest, tgm, o2))
        else:
            singles.append((rest, tgm, o2))
    started = 0
    for rest, tgm, o2 in singles:
        merged = {**opts, **{k: v for k, v in o2.items() if v}}
        if await launch_one(m, mode, tokens + rest, merged, tgmsg_in=tgm, quiet=started > 0, ytdl=ytdl):
            started += 1
    for folder, members in groups.items():
        first_rest, first_tg, first_o = members[0]
        merged = {**opts, **{k: v for k, v in first_o.items() if v}, "m": folder}
        more = []
        for rest, tgm, _o in members[1:]:
            more.append((rest, tgm))
        if await launch_one(m, mode, tokens + first_rest, merged, tgmsg_in=first_tg, more=more, quiet=started > 0, ytdl=ytdl):
            started += 1
    if started > 1 or (started == 1 and (opts["b"] is not None)):
        try:
            sent = await reply(m, f"\u2705 <b>{started}</b> task(s) started from {'bulk' if opts['b'] is not None else 'multi'} ({len(items)} links).")
            spawn(auto_delete(sent, 20))
        except Exception:  # noqa: BLE001
            pass


async def launch_one(m, mode, tokens, opts, tgmsg_in=None, more=None, quiet=False, ytdl=False):
    """One task (or, with -m, one task that downloads several links into one folder). True when started."""
    text, rows = await task_checks(m)
    if text:  # like WZML-X: the command is removed, the check message goes away by itself
        for target in (m, m.reply_to_message):
            try:
                if target:
                    await target.delete()
            except Exception:  # noqa: BLE001
                pass
        sent = await send(app, m.chat.id, text, rows)
        if sent is not None:
            spawn(auto_delete(sent, 90))
        return False
    link, z, e, name, thumb, pd, pw, ar, up = parse(tokens)
    key = "mirror" if mode == "mirror" else "leech"
    if not link:  # remote:path / mrcc:remote:path of the user's (or the bot's) rclone.conf
        for tk in tokens:
            ref = None if tk.startswith("-") or tk in (up, thumb, name, ar) else RC.split_ref(tk)
            if ref:
                conf = S.rclone_conf(m.from_user.id, ref[1], ref[0])
                if conf and ref[1] in RC.remotes(conf):
                    link = tk
                    break
    tgmsg = tgmsg_in
    if tgmsg is not None:
        link = f"tg://file/{tgmsg.chat.id}/{tgmsg.id}"
    if not link and tgmsg is None and not opts["i"] and opts["b"] is None and m.reply_to_message and tg_media(m.reply_to_message):  # reply to a file: leech / mirror that file
        tgmsg = m.reply_to_message
        link = f"tg://file/{tgmsg.chat.id}/{tgmsg.id}"
    if not link:
        await reply(m, usage_text(f"/{('ytdl' if mode == 'mirror' else 'ytdlleech') if ytdl else ('mirror' if mode == 'mirror' else 'leech')}{SUF}", key), usage_rows(key))
        return False
    dest = None
    if mode == "mirror":
        mode, dest = mirror_dest(m.from_user.id, up, pd)
        if mode is None:
            await reply(m, dest)
            return False
    elif pd or up:
        await reply(m, f"❌ <code>-pd</code> and <code>-up</code> work with <code>/m{SUF}</code>, not with /leech.")
        return False
    if link.startswith("magnet:") or link.lower().split("?")[0].endswith(".torrent"):
        await reply(m, "❌ Torrent / magnet links are not supported.")
        return False

    uid = m.from_user.id
    if uid != C.OWNER_ID:  # the owner has no limits at all
        daily = limits.get("daily")
        if daily and S.daily_used(uid) >= daily:
            await reply(m, f"❌ Daily task limit reached ({daily} per day). Try again tomorrow.")
            return False

    s = S.get(uid)
    dests = pick_dests(m, s)
    if mode == "leech" and not is_private(m) and uid in dests and not await notify_pm(m, link):
        rows = [[B("▶️ Start Bot", url=f"https://t.me/{BOT_USERNAME}?start=leech", style=GREEN)]]
        await reply(
            m,
            f"⚠️ {m.from_user.mention}, start the bot in PM first so I can send your files, then run the command again.",
            rows,
        )
        return False

    ffcmds = []
    if opts.get("ff"):
        ffcmds, why = resolve_ff(uid, opts["ff"])
        if why:
            await reply(m, why)
            return False

    S.bump_daily(uid)
    t = Task(m, link, z, e, name, thumb, dests, mode)
    t.ffcmds = ffcmds
    if mode == "leech":
        t.dumps = S.dumps_of(uid)
    t.rename_tpl = ar or ""
    t.password = pw
    t.tgmsg = tgmsg
    t.ytdl = ytdl
    t.auth = (opts["au"], opts["ap"]) if opts["au"] else None
    t.headers = list(opts["h"])
    t.as_doc = opts["doc"]
    t.force = bool(opts.get("f"))
    if opts["m"]:  # -m: every link goes into one folder and is processed (zip / extract / upload) together
        t.folder = opts["m"]
        t.items = [(link, tgmsg)]
        for rest, tgm in more or []:
            lk = parse(rest)[0] or (f"tg://file/{tgm.chat.id}/{tgm.id}" if tgm else None)
            if not lk and rest:
                for tk in rest:
                    if RC.split_ref(tk):
                        lk = tk
                        break
            if lk and not lk.startswith("magnet:"):
                t.items.append((lk, tgm))
        t.name = t.folder
        if not (z or e):
            t.new_name = None  # one name per file would clash: files keep their own names inside the folder
        elif z and not t.new_name:
            t.new_name = t.folder
    if mode == "gd":
        t.gd_token = dest
    elif mode == "rc":
        t.rc = dest
    TASKS[t.id] = t
    started = f"{OUT_MODE[mode]} Mirror" if mode != "leech" else "Leech"
    try:
        msg_link = f"<a href='{html.escape(m.link, quote=True)}'>Click Here</a>"
    except Exception:  # noqa: BLE001
        msg_link = "N/A"
    shown = (
        f"<a href='{html.escape(link, quote=True)}'>Click Here</a>"
        if link.lower().startswith(("http://", "https://")) else f"<code>{html.escape(link)}</code>"
    )
    spawn(
        log_send(
            "mirror" if mode != "leech" else "links",
            f"➲  <b><u>{started} Started:</u></b>\n ┃\n"
            f" ┠ <b>User :</b> {m.from_user.mention} ( #ID{uid} )\n"
            f" ┠ <b>Message Link :</b> {msg_link}\n"
            f" ┗ <b>Link:</b> {shown}",
        )
    )
    if limits.get("del_links"):
        spawn(delete_links(t, m))
    t.job = spawn(run_task(t))
    await ensure_status(m.chat.id, m)
    return True


@app.on_message(filters.command(cmds("leech", "l")))
async def leech_cmd(_, m):
    await launch(m, "leech")


@app.on_message(filters.command(cmds("mirror", "m")))
async def mirror_cmd(_, m):
    await launch(m, "mirror")


@app.on_message(filters.command(cmds("ytdlleech", "yl", "ytl")))
async def ytdlleech_cmd(_, m):
    await launch(m, "leech", ytdl=True)


@app.on_message(filters.command(cmds("ytdl", "y", "yd")))
async def ytdl_cmd(_, m):
    await launch(m, "mirror", ytdl=True)


# ------------------------------------------------------------------ handlers: status & cancel
@app.on_message(filters.command(cmds("status", "s")))
async def status_cmd(_, m):
    if not authorized(m):
        return
    chat_id = m.chat.id
    view = status_view(chat_id, 0)
    if view is None:
        return await reply(m, "<b>No active tasks.</b>\n\n" + stats_block(0))
    async with STATUS_LOCK:
        old = STATUS.pop(chat_id, None)
        if old:
            try:
                await old["msg"].delete()
            except Exception:  # noqa: BLE001
                pass
        text, rows, _ = view
        msg = await reply(m, text, rows)
        STATUS[chat_id] = {"msg": msg, "page": 0, "text": text, "until": 0, "reply_to": m}


@app.on_callback_query(filters.regex(r"^st\|"))
async def status_cb(_, q):
    try:
        await _status_cb(_, q)
    except errors.MessageIdInvalid:  # an old status message was tapped
        await q.answer()


async def _status_cb(_, q):
    parts = q.data.split("|")
    chat_id = int(parts[1])
    st = STATUS.get(chat_id)
    mine = bool(st and st["msg"].id == q.message.id)
    if parts[2] == "ov":
        await edit(q.message, overview_text(chat_id), [[B("Back", f"st|{chat_id}|{st['page'] if st else 0}", BLUE)]])
        if mine:
            st["until"] = time.time() + 60  # keep the overview on screen, the refresh loop must not replace it
        return await q.answer()
    page = 0
    if parts[2] == "f":
        VIEW[chat_id] = parts[3] if parts[3] in FILTERS else "ALL"
    else:
        page = int(parts[2])
    view = status_view(chat_id, page)
    if view is None:
        STATUS.pop(chat_id, None)
        await q.answer("No active tasks.", show_alert=True)
        try:
            await q.message.delete()
        except Exception:  # noqa: BLE001
            pass
        return
    text, rows, page = view
    if mine:
        st.update(page=page, text=text, until=0)
    await edit(q.message, text, rows)
    await q.answer("Refreshed")


async def hard_cancel(t):
    """Stop a task right now, whatever it is doing (download, extract, ffmpeg, split, upload)."""
    t.cancel = True
    if t.gid:
        try:
            await rpc("aria2.remove", t.gid)
        except Exception:  # noqa: BLE001
            pass
    for client in (app, USER):
        if client:
            try:
                client.stop_transmission()
            except BaseException:  # noqa: BLE001 - raises StopTransmission by design
                pass
    if t.job and not t.job.done():
        t.job.cancel()


async def cancel_reply(m, text):
    """Error text -> reply. Success -> nothing, the command message is removed (like WZML-X)."""
    if text:
        return await reply(m, text)
    try:
        await m.delete()
    except Exception:  # noqa: BLE001
        pass


async def do_cancel(uid, tid):
    t = TASKS.get(tid)
    if not t:
        return "Task not found (maybe it already finished)."
    if uid not in (t.uid, C.OWNER_ID):
        return "This is not your task!"
    await hard_cancel(t)
    return None  # success is silent: the task itself posts the "Stopped!" block


@app.on_message(filters.command(cmds("cancel", "c")))
async def cancel_cmd(_, m):
    if not m.from_user or not authorized(m):
        return
    uid = m.from_user.id
    args = (m.text or "").split()[1:]
    if args:
        return await cancel_reply(m, await do_cancel(uid, args[0].lstrip("_")))
    mine = [t for t in TASKS.values() if t.uid == uid]
    if not mine:
        return await reply(m, "You have no running tasks.")
    if len(mine) == 1:
        return await cancel_reply(m, await do_cancel(uid, mine[0].id))
    lines = "\n".join(f"/c{SUF}_{t.id} — <code>{html.escape(t.name or t.link)}</code>" for t in mine)
    await reply(m, "You have several tasks. Tap the one to cancel:\n\n" + lines)


async def do_force(uid, tid):
    t = TASKS.get(tid)
    if not t:
        return "Task not found (maybe it already finished)."
    if uid not in (t.uid, C.OWNER_ID):
        return "This is not your task!"
    if not t.status.startswith("Queued"):
        return "This task is not queued."
    t.force = True
    return None


def queued_of(uid):
    return [t for t in TASKS.values() if (uid == C.OWNER_ID or t.uid == uid) and t.status.startswith("Queued")]


@app.on_message(filters.command(cmds("forcestart", "fs")))
async def force_cmd(_, m):
    if not m.from_user or not authorized(m):
        return
    uid = m.from_user.id
    args = (m.text or "").split()[1:]
    if args:
        return await cancel_reply(m, await do_force(uid, args[0].lstrip("_")))
    q = queued_of(uid)
    if not q:
        return await reply(m, "You have no queued tasks.")
    if len(q) == 1:
        return await cancel_reply(m, await do_force(uid, q[0].id))
    lines = "\n".join(f"/fs{SUF}_{t.id} — <code>{html.escape(t.name or t.link)}</code>" for t in q)
    await reply(m, "You have several queued tasks. Tap the one to force start:\n\n" + lines)


@app.on_message(filters.regex(rf"^/(?:forcestart|fs){SUF}_(\w+)"))
async def force_msg(_, m):
    if not m.from_user or not authorized(m):
        return
    await cancel_reply(m, await do_force(m.from_user.id, m.matches[0].group(1)))


@app.on_message(filters.regex(rf"^/(?:cancel|c){SUF}_(\w+)"))
async def cancel_msg(_, m):
    if not m.from_user or not authorized(m):
        return
    await cancel_reply(m, await do_cancel(m.from_user.id, m.matches[0].group(1)))


CA_KINDS = [
    ("Downloading", "Download"), ("Uploading", "Upload"), ("Extracting", "Extract"), ("Archiving", "Archive"),
    ("Splitting", "Split"), ("Metadata", "Metadata"), ("All", "All"),
]


def ca_scope(uid):
    return [t for t in TASKS.values() if uid == C.OWNER_ID or t.uid == uid]


def ca_menu(uid):
    rows, row = [], []
    for label, key in CA_KINDS:
        row.append(B(label, f"ca|ms|{key}|{uid}", GREEN if key == "All" else BLUE))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([B("Close", f"ca|close|x|{uid}", RED)])
    return rows


@app.on_message(filters.command(cmds("cancelall", "ca")))
async def cancelall_cmd(_, m):
    if not m.from_user or not authorized(m):
        return
    if not ca_scope(m.from_user.id):
        return await reply(m, "<b>No active tasks!</b>")
    await reply(m, "<b>Choose tasks to cancel!</b>", ca_menu(m.from_user.id))


@app.on_callback_query(filters.regex(r"^ca\|"))
async def cancelall_cb(_, q):
    _, action, key, uid = q.data.split("|")
    uid = int(uid)
    if q.from_user.id not in (uid, C.OWNER_ID):
        return await q.answer("Not Yours!", show_alert=True)
    if action == "close":
        await q.answer()
        for msg in (q.message.reply_to_message, q.message):
            try:
                if msg:
                    await msg.delete()
            except Exception:  # noqa: BLE001
                pass
        return
    if action == "back":
        await q.answer()
        return await edit(q.message, "<b>Choose tasks to cancel!</b>", ca_menu(uid))
    if action == "ms":
        await q.answer()
        label = next((a for a, b in CA_KINDS if b == key), key)
        rows = [
            [B("Yes!", f"ca|yes|{key}|{uid}", GREEN)],
            [B("Back", f"ca|back|x|{uid}", BLUE), B("Close", f"ca|close|x|{uid}", RED)],
        ]
        return await edit(q.message, f"<b>Are you sure you want to cancel all {label} tasks?</b>", rows)
    # yes: stop every matching task right now
    matches = [t for t in ca_scope(uid) if key == "All" or t.status.startswith(key)]
    if not matches:
        await q.answer(f"No matching tasks for {key}!", show_alert=True)
        return await edit(q.message, "<b>Choose tasks to cancel!</b>", ca_menu(uid))
    await q.answer(f"Cancelling {len(matches)} task(s)...")
    for t in matches:
        await hard_cancel(t)
    for msg in (q.message.reply_to_message, q.message):
        try:
            if msg:
                await msg.delete()
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------------ handlers: authorization
def target_id(m):
    args = (m.text or "").split()[1:]
    if args:
        try:
            return int(args[0])
        except ValueError:
            return None
    if m.reply_to_message and m.reply_to_message.from_user:
        return m.reply_to_message.from_user.id
    if not is_private(m):
        return m.chat.id
    return None


ENC_HEAD_MB = 24  # /encinfo reads only the first part of the file (the encoder settings and the track list are there)


def _fps(v):
    try:
        a, _, c = (v or "0/1").partition("/")
        return f"{float(a) / float(c or 1):.3f}".rstrip("0").rstrip(".")
    except (ValueError, ZeroDivisionError):
        return "?"


def encinfo_summary(info, size, tg_duration, minfo_text):
    """Short readable summary of an ffprobe json (+ x264/x265 settings lines of mediainfo)."""
    fmt = info.get("format") or {}
    try:
        duration = float(fmt.get("duration") or 0) or float(tg_duration or 0)
    except ValueError:
        duration = float(tg_duration or 0)
    lines = [f"Size: {U.hsize(size)}" + (f" | Duration: {U.htime(duration)} | Avg: {size * 8 / duration / 1000:.0f} kb/s" if duration else "")]
    for s in info.get("streams") or []:
        kind, tags = s.get("codec_type"), s.get("tags") or {}
        br = s.get("bit_rate") or tags.get("BPS") or ""
        brs = f" {int(br) // 1000} kb/s" if str(br).isdigit() else ""
        lang = tags.get("language", "")
        if kind == "video" and not (s.get("disposition") or {}).get("attached_pic"):
            bits = s.get("bits_per_raw_sample") or ("10" if "10" in str(s.get("pix_fmt")) else "8")
            lines.append(
                f"Video: {s.get('codec_name')} {s.get('profile', '')} {s.get('width')}x{s.get('height')} "
                f"{_fps(s.get('avg_frame_rate'))}fps {bits}bit {s.get('pix_fmt', '')}{brs}"
            )
        elif kind == "audio":
            lines.append(f"Audio: {s.get('codec_name')} {s.get('channels')}ch {lang}{brs}")
        elif kind == "subtitle":
            lines.append(f"Sub: {s.get('codec_name')} {lang}")
    keep = ("Writing library", "Encoding settings", "Format profile", "Bit depth")
    shown = set()
    for ln in (minfo_text or "").splitlines():
        k = ln.split(":", 1)[0].strip()
        if k in keep and k not in shown and ":" in ln:
            shown.add(k)
            lines.append(f"{k}: {ln.split(':', 1)[1].strip()[:420]}")
    return "\n".join(lines)


async def encinfo_fetch_url(url, path):
    """Download only the first ENC_HEAD_MB of a direct link (HTTP Range). Returns the full file size (0 = unknown)."""
    limit = ENC_HEAD_MB * 1024 * 1024
    timeout = aiohttp.ClientTimeout(total=300, sock_connect=30)
    async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "Mozilla/5.0", "Range": f"bytes=0-{limit - 1}"}) as ses:
        async with ses.get(url, allow_redirects=True) as r:
            if r.status not in (200, 206):
                raise RuntimeError(f"the server answered HTTP {r.status}")
            total = 0
            cr = r.headers.get("Content-Range", "")
            if "/" in cr and cr.rsplit("/", 1)[1].isdigit():
                total = int(cr.rsplit("/", 1)[1])
            elif r.headers.get("Content-Length", "").isdigit() and r.status == 200:
                total = int(r.headers["Content-Length"])
            got = 0
            with open(path, "wb") as f:
                async for chunk in r.content.iter_chunked(1 << 20):
                    f.write(chunk)
                    got += len(chunk)
                    if got >= limit:
                        break
    return total


@app.on_message(filters.command(cmds("encinfo", "ei")))
async def encinfo_cmd(_, m):
    """Reply to a video / file: full encoding info (codec, bitrate, x264 / x265 settings, tracks) as a text file."""
    if not authorized(m):
        return
    rep = m.reply_to_message
    media = rep and (rep.video or rep.document or rep.audio)
    url = None
    if not media:
        pool = " ".join((m.command or [])[1:]) + " " + ((rep.text or rep.caption or "") if rep else "")
        found = re.search(r"https?://\S+", pool)
        url = found.group(0) if found else None
    if not media and not url:
        return await reply(
            m, "Reply to a video / file with <code>/encinfo</code> to get its full encoding info.\n"
            "A direct download link works too: <code>/encinfo https://site/file.mkv</code>"
        )
    if url:
        from urllib.parse import unquote, urlparse

        name = unquote(os.path.basename(urlparse(url).path)) or "file.mkv"
        size = 0
    else:
        name = getattr(media, "file_name", None) or f"file_{rep.id}.mkv"
        size = getattr(media, "file_size", 0) or 0
    wait = await reply(m, "<i>Reading encoding info ...</i>")
    work = os.path.join(C.DOWNLOAD_DIR, f"encinfo_{m.chat.id}_{m.id}")
    os.makedirs(work, exist_ok=True)
    path = os.path.join(work, re.sub(r"[^\w.\- ]", "_", name)[-120:])
    try:
        info, partial = {}, True
        try:
            if url:
                size = await encinfo_fetch_url(url, path)
            else:
                with open(path, "wb") as f:
                    async for chunk in app.stream_media(rep, limit=ENC_HEAD_MB):
                        f.write(chunk)
        except Exception as e:  # noqa: BLE001
            log.warning("encinfo: head read failed: %r", e)
            if url:
                return await edit(wait, f"❌ Could not read the link: <code>{html.escape(str(e)[:200])}</code>")
            partial = False
        for attempt in (0, 1):
            if os.path.exists(path) and os.path.getsize(path) > 0:
                rc, out, _ = await run("ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", path, timeout=120)
                try:
                    info = json.loads(out) if rc == 0 else {}
                except ValueError:
                    info = {}
            got_dur = float((info.get("format") or {}).get("duration") or 0) > 0 or getattr(media, "duration", 0)
            if (info.get("streams") and got_dur) or attempt or size > 1_500_000_000:
                break
            if url:  # moov / cues at the end: let ffprobe seek on the link itself
                rc, out, _ = await run("ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", url, timeout=180)
                try:
                    info = json.loads(out) if rc == 0 else info
                except ValueError:
                    pass
                break
            await edit(wait, "<i>Reading the whole file (the track list is at the end of this file) ...</i>")
            await app.download_media(rep, file_name=path)
            partial = False
        if not info.get("streams"):
            return await edit(wait, "❌ Could not read the media info of this file.")
        rc, minfo, _ = await run("mediainfo", path, timeout=120)
        if rc != 0:
            minfo = "(mediainfo is not available)"
        summary = encinfo_summary(info, size, getattr(media, "duration", 0), minfo)
        report = (
            f"File: {name}\n{'Link' if url else 'Telegram'} size: {size} bytes ({U.hsize(size)})\n"
            + ("Note: only the first part of the file was read; size/duration below may be partial.\n" if partial else "")
            + "\n=== SUMMARY ===\n" + summary + "\n\n=== MEDIAINFO ===\n" + minfo
            + "\n\n=== FFPROBE ===\n" + json.dumps(info, indent=1)
        )
        out_path = os.path.join(work, "encinfo.txt")
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(report)
        await app.send_document(
            m.chat.id, out_path, caption=f"<b>{html.escape(name[:120])}</b>\n<pre>{html.escape(summary[:850])}</pre>",
            file_name=re.sub(r"[^\w.\- ]", "_", os.path.splitext(name)[0])[:80] + "_encinfo.txt", **reply_kwargs(m.id),
        )
        await wait.delete()
    except Exception as e:  # noqa: BLE001
        log.warning("encinfo failed: %r", e)
        await edit(wait, f"❌ Failed: <code>{html.escape(str(e)[:300])}</code>")
    finally:
        shutil.rmtree(work, ignore_errors=True)


@app.on_message(filters.command(cmds("log")))
async def log_cmd(_, m):
    """Owner only: send log.txt (like WZML-X). Errors, tracebacks and task info are all in it."""
    if not m.from_user or m.from_user.id != C.OWNER_ID:
        return
    for h in logging.getLogger().handlers:
        try:
            h.flush()
        except Exception:  # noqa: BLE001
            pass
    if not LOG_FILE or not os.path.isfile(LOG_FILE) or os.path.getsize(LOG_FILE) == 0:
        return await reply(m, "❌ The log file is empty or missing.")
    try:
        await app.send_document(
            m.chat.id, LOG_FILE, caption=f"<b>Bot log</b> • {C.BOT_VERSION} • {U.hsize(os.path.getsize(LOG_FILE))}",
            file_name="log.txt", **reply_kwargs(m.id),
        )
    except TypeError:
        await app.send_document(m.chat.id, LOG_FILE, caption="Bot log")
    except Exception as e:  # noqa: BLE001
        await reply(m, f"❌ Could not send the log: <code>{html.escape(str(e)[:300])}</code>")


@app.on_message(filters.command(cmds("authorize", "a")))
async def auth_cmd(_, m):
    if not m.from_user or m.from_user.id != C.OWNER_ID:
        return
    tid = target_id(m)
    if tid is None:
        return await reply(m, "Give ID or Reply To message of whom you want to Authorize.")
    if tid in AUTH or tid in C.AUTHORIZED_CHATS or tid == C.OWNER_ID:
        return await reply(m, "Already Authorized!")
    AUTH.add(tid)
    save_auth()
    await reply(m, "Authorized")


@app.on_message(filters.command(cmds("unauthorize", "ua")))
async def unauth_cmd(_, m):
    if not m.from_user or m.from_user.id != C.OWNER_ID:
        return
    tid = target_id(m)
    if tid is None:
        return await reply(m, "Give ID or Reply To message of whom you want to Unauthorize.")
    if tid in AUTH:
        AUTH.discard(tid)
        save_auth()
        return await reply(m, "Unauthorized")
    if tid in C.AUTHORIZED_CHATS:
        return await reply(m, "This ID comes from the AUTHORIZED_CHATS variable - remove it there.")
    await reply(m, "Already Unauthorized!")


# ------------------------------------------------------------------ handlers: /us settings
def is_image_msg(m):
    return bool(m and (m.photo or (m.document and (m.document.mime_type or "").startswith("image"))))


async def save_thumb_from(m, uid):
    raw = await m.download(file_name=str(S.THUMBS / f"{uid}_raw"))
    try:
        S.prep_cover(raw, S.THUMBS / f"{uid}_hd.jpg")
        S.prep_thumb(raw, S.THUMBS / f"{uid}.jpg")
    finally:
        if os.path.exists(raw):
            os.remove(raw)
    S.sync_thumb(uid)


@app.on_message(filters.command(cmds("usetting", "us")))
async def usetting_cmd(_, m):
    if not authorized(m):
        return
    if not m.from_user:
        return
    uid = m.from_user.id
    parts = (m.text or m.caption or "").split(maxsplit=3)
    if len(parts) >= 2 and parts[1].lower() in ("-s", "-set"):
        if len(parts) < 3:
            return await reply(m, S.SET_USAGE)
        key = parts[2]
        value = parts[3] if len(parts) > 3 else ""
        if key.lower() == "thumb":
            src = m if is_image_msg(m) else m.reply_to_message
            if is_image_msg(src):
                await save_thumb_from(src, uid)
                return await reply(m, "✅ <b>Thumbnail</b> saved. Open /us to review.")
            if value.strip() in ("-", "none", "None"):
                S.delete_thumb(uid)
                return await reply(m, "✅ <b>Thumbnail</b> removed.")
            return await reply(m, S.SET_USAGE)
        return await reply(m, S.set_direct(uid, key, value))
    text, rows = S.panel(uid, "main", m.from_user)
    await reply(m, text, rows)


async def expire_prompt(uid, p):
    """After the timeout the prompt turns back into the menu (like WZML-X)."""
    await asyncio.sleep(p["timeout"])
    if PENDING.get(uid) is p:
        PENDING.pop(uid, None)
        try:
            if p["kind"].startswith(("bs:", "bs_")):
                text, rows = bs_panel()
            else:
                text, rows = S.panel(uid, "m_" + p["kind"], p["user"])
            await edit(p["msg"], text, rows)
        except Exception:  # noqa: BLE001
            pass


@app.on_callback_query(filters.regex(r"^us\|"))
async def us_cb(_, q):
    try:
        await _us_cb(_, q)
    except errors.MessageIdInvalid:  # an old /us message was tapped: nothing to edit
        await q.answer()


async def _us_cb(_, q):
    p = q.data.split("|")
    try:
        uid = int(p[1])
    except (IndexError, ValueError):
        return await q.answer()
    act, args = p[2], p[3:]
    if q.from_user.id != uid:
        return await q.answer("This is not your settings menu!", show_alert=True)
    PENDING.pop(uid, None)
    msg = q.message
    target, note = "main", None

    if act == "close":
        await close_with_command(q)
        return await q.answer()
    if act == "go":
        target = args[0]
    elif act == "tog":
        key, target = args
        S.put(uid, key, not S.get(uid)[key])
    elif act == "cyc":
        key, target = args
        cur = S.get(uid)[key]
        if key == "updest":  # Mirror default: Auto -> GDrive -> RClone -> PixelDrain
            order = S.UPDEST_ORDER
            S.put(uid, key, order[(order.index(cur) + 1) % len(order)] if cur in order else "")
        else:
            idx = S.SHOT_STEPS.index(cur) if cur in S.SHOT_STEPS else 0
            S.put(uid, key, S.SHOT_STEPS[(idx + 1) % len(S.SHOT_STEPS)])
    elif act == "set":
        key, value, target = args
        if key == "font" and value in U.FONTS:
            S.put(uid, "font", value)
        elif key == "split" and value.isdigit():
            S.put(uid, "split", int(value))
        note = "Saved ✅"
    elif act == "clr":
        kind = args[0]
        S.clear_value(uid, kind)
        target, note = "m_" + kind.split(":")[0], "Removed"
    elif act == "reset":
        target = "confirm"
    elif act == "resetyes":
        S.reset(uid)
        note = "All settings were reset"
    elif act == "ask":
        kind = args[0]
        wait = S.timeout_of(kind)
        pend = {"kind": kind, "msg": msg, "chat": msg.chat.id, "timeout": wait, "exp": time.time() + wait,
                "user": q.from_user}
        PENDING[uid] = pend
        await edit(msg, S.prompt_text(uid, kind), S.prompt_rows(uid, kind))
        spawn(expire_prompt(uid, pend))
        return await q.answer()

    text, rows = S.panel(uid, target, q.from_user)
    await edit(msg, text, rows)
    await q.answer(note or "")


async def _pending(_, __, m):
    if not m.from_user:
        return False
    p = PENDING.get(m.from_user.id)
    if not p or p["chat"] != m.chat.id:
        return False
    if time.time() > p["exp"]:
        PENDING.pop(m.from_user.id, None)
        return False
    return True


@app.on_message(filters.create(_pending) & ~filters.regex(r"^/"))
async def pending_h(_, m):
    uid = m.from_user.id
    p = PENDING.pop(uid)
    kind = p["kind"]
    if kind == "bs_sess":  # owner: string session from /botsettings
        raw = (m.text or "").strip()
        try:
            await m.delete()  # the session must not stay in the chat
        except Exception:  # noqa: BLE001
            pass
        if raw == "-":
            sess_put("")
            note = "Removed. Restart the bot to go back to the 2 GB limit."
        elif len(raw) < 100 or " " in raw:
            PENDING[uid] = p
            return await send(app, m.chat.id, "❌ That is not a string session. Send it again (or <code>-</code> to remove).")
        else:
            ok, info = await start_user(raw)
            if ok:
                sess_put(raw)
                note = f"✅ Active ({html.escape(str(info))}): uploads up to 4 GB."
            else:
                note = f"❌ {html.escape(str(info))}"
        text, rows = bs_panel()
        await edit(p["msg"], text + f"\n\n{note}", rows)
        return
    if kind.startswith("bs:"):  # owner: /botsettings value
        key = kind[3:]
        raw = (m.text or "").strip().replace(",", ".")
        try:
            value = float(raw)
            if value < 0:
                raise ValueError
        except ValueError:
            PENDING[uid] = p
            return await reply(m, "❌ Send a number, e.g. <code>2</code> (0 = unlimited).")
        limits.put(key, value)
        up_poke()
        try:
            await m.delete()
        except Exception:  # noqa: BLE001
            pass
        text, rows = bs_panel()
        return await edit(p["msg"], text, rows)
    if kind == "thumb":
        if is_image_msg(m):
            await save_thumb_from(m, uid)
        elif (m.text or "").strip() == "-":
            S.delete_thumb(uid)
        else:
            PENDING[uid] = p
            return await reply(m, "❌ Please send a photo (or <code>-</code> to delete the thumbnail).")
    elif kind == "rclone":
        if not m.document:
            PENDING[uid] = p
            return await reply(m, "❌ Please send the <code>rclone.conf</code> file.")
        path = str(S.RCLONE / f"{uid}.conf")
        await m.download(file_name=path)
        try:
            ok = "[" in open(path, encoding="utf-8", errors="ignore").read(200000)
        except OSError:
            ok = False
        if ok:
            S.sync_rclone(uid)
        if not ok:
            S.delete_rclone(uid)
            PENDING[uid] = p
            return await reply(m, "❌ That does not look like an rclone.conf (no <code>[remote]</code> section).")
    elif kind == "cookies":
        if not m.document:
            PENDING[uid] = p
            return await reply(m, "❌ Please send the <code>cookies.txt</code> file (Netscape format).")
        path = str(S.COOKIES / f"{uid}.txt")
        await m.download(file_name=path)
        try:
            head = open(path, encoding="utf-8", errors="ignore").read(200000)
            ok = "Netscape" in head[:300] or head.count("\t") >= 6
        except OSError:
            ok = False
        if not ok:
            S.delete_cookies(uid)
            PENDING[uid] = p
            return await reply(m, "❌ That does not look like a cookies.txt (Netscape format, tab separated).")
        S.sync_cookies(uid)
    elif kind == "dump":
        tokens = [x for x in re.split(r"[\s,]+", (m.text or "").strip()) if x]
        if not tokens:
            PENDING[uid] = p
            return await reply(m, "❌ Send the chat ID like <code>-1001234567890</code> or <code>@channelname</code>.")
        added, errors = [], []
        for tok in tokens[:S.MAX_DUMPS]:
            tok = re.sub(r"^https?://t\.me/", "@", tok)
            ref = int(tok) if re.fullmatch(r"-?\d+", tok) else tok
            try:
                chat = await app.get_chat(ref)
                if chat.type not in (enums.ChatType.CHANNEL, enums.ChatType.SUPERGROUP, enums.ChatType.GROUP):
                    errors.append(f"<code>{html.escape(tok)}</code>: it must be a channel or a group")
                    continue
                me = await app.get_chat_member(chat.id, "me")
                if me.status not in (enums.ChatMemberStatus.ADMINISTRATOR, enums.ChatMemberStatus.OWNER):
                    errors.append(f"<b>{html.escape(chat.title or tok)}</b>: make the bot an admin there first")
                    continue
                if not S.dump_add(uid, chat.id, chat.title or str(chat.id)):
                    errors.append(f"limit reached: only {S.MAX_DUMPS} dump chats are allowed")
                    break
                added.append(chat.title or str(chat.id))
            except Exception as e:  # noqa: BLE001
                err = str(e)
                why = "chat not found, or the bot is not a member of it" if ("PEER_ID" in err or "CHANNEL_INVALID" in err or "USERNAME" in err or "not found" in err.lower()) else type(e).__name__
                errors.append(f"<code>{html.escape(tok)}</code>: {why}")
        if errors:
            await reply(m, ("✅ Added: " + ", ".join(html.escape(x) for x in added) + "\n" if added else "")
                        + "❌ " + "\n❌ ".join(errors))
            if not added:
                PENDING[uid] = p
                return
    elif kind == "gdtoken":
        if not m.document:
            PENDING[uid] = p
            return await reply(m, "❌ Please send the <code>token.pickle</code> (or <code>token.json</code>) file.")
        path = str(S.GDTOKEN / f"{uid}.pickle")
        await m.download(file_name=path)
        try:
            with open(path, "rb") as fh:
                G.parse_token(fh.read())
            bad = None
        except (ValueError, OSError) as e:
            bad = str(e)
        if bad:
            S.delete_gdtoken(uid)
            PENDING[uid] = p
            return await reply(m, f"❌ That token cannot be used: {html.escape(bad)}.")
        S.sync_gdtoken(uid)
    else:
        result = S.set_direct(uid, kind, (m.text or "").strip())
        if result.startswith("❌"):
            PENDING[uid] = p
            return await reply(m, result)
    try:
        await m.delete()
    except Exception:  # noqa: BLE001 - bot is not an admin in this group
        pass
    text, rows = S.panel(uid, "m_" + kind, p["user"])
    await edit(p["msg"], text, rows)


# ------------------------------------------------------------------ main
async def start_user(session):
    """Start the Premium account from a string session and switch the bot to 4 GB uploads right now."""
    global USER, USER_ID
    c = make_user_client(session)
    try:
        await c.start()
        me = await c.get_me()
    except Exception as e:  # noqa: BLE001
        return False, f"The session could not start ({type(e).__name__})."
    if not getattr(me, "is_premium", False):
        await c.stop()
        return False, "This account is not Premium."
    old, USER, USER_ID = USER, c, me.id
    S.MAX_UPLOAD = C.PREMIUM_SPLIT
    fastupload.install(c)
    if old is not None:
        try:
            await old.stop()
        except Exception:  # noqa: BLE001
            pass
    return True, me.first_name


async def main():
    global SESSION, BOT_USERNAME, USER, USER_ID
    shutil.rmtree(C.DOWNLOAD_DIR, ignore_errors=True)
    os.makedirs(C.DOWNLOAD_DIR, exist_ok=True)
    if not (C.API_ID and C.API_HASH and C.BOT_TOKEN):
        raise SystemExit("API_ID, API_HASH and BOT_TOKEN must be set in config.env (or as variables).")
    SESSION = aiohttp.ClientSession()
    await start_aria()
    try:
        await app.start()
        os.environ.pop("LEECH_LOGIN_RETRY", None)
    except Exception as e:  # noqa: BLE001
        if (
            type(e).__name__ in ("AuthKeyDuplicated", "AuthKeyUnregistered", "AuthKeyInvalid", "SessionRevoked", "SessionExpired")
            and db.ENABLED and os.environ.get("LEECH_LOGIN_RETRY") != "1"
        ):
            # the login stored in MongoDB is not accepted any more (same key used twice, or revoked):
            # forget it and start again, the next start logs in with BOT_TOKEN and stores a fresh one
            bid = (C.BOT_TOKEN.split(":")[0] or "0")
            log.warning("Stored bot login rejected (%s): dropping it and logging in again", type(e).__name__)
            db.kv_del(f"session_{bid}")
            try:
                os.remove(os.path.join(str(limits.DATA), f"leechbot_{bid}.session"))
            except OSError:
                pass
            os.environ["LEECH_LOGIN_RETRY"] = "1"
            os.execv(sys.executable, [sys.executable] + sys.argv)
        log.error(
            "Telegram login failed: %r\nCheck API_ID / API_HASH (my.telegram.org) and BOT_TOKEN (@BotFather): "
            "no spaces or quotes, token must be the newest one.", e,
        )
        raise
    me = await app.get_me()
    BOT_USERNAME = me.username or ""
    if db.ENABLED:  # remember the bot login so the next start (even on a fresh container) reuses it
        key = f"session_{me.id}"
        try:
            if db.kv_get(key) is None:
                db.kv_set(key, await app.export_session_string())
        except Exception as e:  # noqa: BLE001
            log.debug("could not store the bot session: %r", e)
    if USER:
        try:
            await USER.start()
            user_me = await USER.get_me()
            if getattr(user_me, "is_premium", False):
                USER_ID = user_me.id
                S.MAX_UPLOAD = C.PREMIUM_SPLIT
                fastupload.install(USER)
                log.info("Premium string session active (%s): uploads up to 4GB", user_me.first_name)
            else:
                log.warning("STRING_SESSION account is not Premium - staying on the 2GB bot limit")
                await USER.stop()
                USER = None
        except Exception as e:  # noqa: BLE001
            log.error("STRING_SESSION could not start (%r) - staying on the 2GB bot limit", e)
            USER = None
    await load_versions()
    await init_styles(app)
    fastupload.install(app)
    await setup_commands()
    await restart_notice()
    psutil.cpu_percent()  # prime the counter so the first reading is meaningful
    spawn(status_loop())
    spawn(tools.ensure())  # rclone / megatools when the image was built without them
    if db.ENABLED:
        log.info("Data is stored in MongoDB")
    elif S.PERSISTENT:
        log.info("Persistent volume mounted at %s", S.DATA)
    else:
        log.warning("No volume mounted at %s - settings and thumbnails are lost on redeploy!", S.DATA)
    log.info("Bot started as @%s using %s", BOT_USERNAME, LIB_LABEL)
    await tg.idle()
    db.flush()
    if USER:
        try:
            await USER.stop()
        except Exception:  # noqa: BLE001
            pass
    await app.stop()
    if ARIA_PROC:
        ARIA_PROC.terminate()


if __name__ == "__main__":
    loop.run_until_complete(main())
