"""Per-user settings: storage and the /us (user settings) panels.

Panels: main -> Universal / Mirror / Leech. Every text option opens its own small menu
(thumbnail, caption, prefix, ...), exactly like WZML-X.
"""
import html
import json
import logging
import os
import shutil
import re
import time
from pathlib import Path

from PIL import Image

import config as C
import db
import limits
import rename_utils
from compat import GREEN, RED, B
from utils import FONTS, hsize, htime, parse_pairs, parse_remove, parse_replace, parse_size, parse_words

log = logging.getLogger("leechbot.settings")

# ----------------------------------------------------------------- storage
DATA = Path(C.DATA_DIR)
try:
    DATA.mkdir(parents=True, exist_ok=True)
except OSError:  # e.g. /data is not writable when running locally
    DATA = Path("./data")
    DATA.mkdir(parents=True, exist_ok=True)
THUMBS = DATA / "thumbs"
THUMBS.mkdir(parents=True, exist_ok=True)
RCLONE = DATA / "rclone"
RCLONE.mkdir(parents=True, exist_ok=True)
GDTOKEN = DATA / "gdtoken"
COOKIES = DATA / "cookies"
COOKIES.mkdir(parents=True, exist_ok=True)
GDTOKEN.mkdir(parents=True, exist_ok=True)
DB = DATA / "users.json"
PERSISTENT = os.path.ismount(str(DATA))

try:
    USERS = json.loads(DB.read_text())
except Exception:  # noqa: BLE001
    USERS = {}

MAX_UPLOAD = C.SPLIT_SIZE  # biggest file Telegram accepts for this bot (raised to 4 GB with a Premium string session)

if db.init():  # MongoDB is the source of truth when DATABASE_URL is set
    _remote = db.users_all()
    if _remote:
        USERS = _remote
        DB.write_text(json.dumps(USERS))
    else:  # first start with MongoDB: upload what we already have
        for _uid, _data in USERS.items():
            db.user_set(_uid, _data)
    for _uid, _blob in db.files_all("thumb").items():
        (THUMBS / f"{_uid}.jpg").write_bytes(_blob)
    for _uid, _blob in db.files_all("cover").items():
        (THUMBS / f"{_uid}_hd.jpg").write_bytes(_blob)
    for _uid, _blob in db.files_all("rclone").items():
        (RCLONE / f"{_uid}.conf").write_bytes(_blob)
    for _uid, _blob in db.files_all("cookies").items():
        (COOKIES / f"{_uid}.txt").write_bytes(_blob)
    for _uid, _blob in db.files_all("gdtoken").items():
        (GDTOKEN / f"{_uid}.pickle").write_bytes(_blob)

DEFAULT = {
    "as_doc": False,  # False = Media, True = Document
    "prefix": "",
    "suffix": "",
    "remove": "",  # comma separated words
    "replace": "",  # comma separated  old:new  pairs
    "caption": "",  # template, empty = file name
    "font": "default",
    "rename": "",  # auto rename template
    "shots": 0,  # screenshots per video (0 = off)
    "split": 0,  # split size in bytes (0 = auto / max)
    "equal": False,  # equal sized split parts
    "ytopts": "",  # yt-dlp options (JSON)
    "ffcmds": "",  # FFmpeg command presets (JSON dict: key -> list of commands), used with -ff key
    "mediainfo": False,
    "dump": "",  # leech dump chats: JSON list of [chat_id, name]
    "defcookie": False,  # True: use the OWNER's cookies instead of your own (like WZML-X)
    "meta": "",  # global metadata  key=value|key=value
    "ameta": "",  # audio stream metadata
    "vmeta": "",  # video stream metadata
    "smeta": "",  # subtitle stream metadata
    "rmeta": False,  # remove ALL metadata
    "pdkey": "",  # PixelDrain API key
    "gdid": "",  # Google Drive folder id for /mirror -up gd
    "rcpath": "",  # rclone destination for /mirror -up rcl, like  gdrive:Mirror
    "updest": "",  # default upload of /mirror: gd | rc | pd ("" = first one that is set up)
}
INTERNAL = ("daily", "last_used")  # bookkeeping, never reset

SHOT_STEPS = [0, 3, 5, 7, 10]
SPLIT_OPTIONS = [
    ("Auto (Max)", 0),
    ("1.5GB", int(1.5 * 1024**3)),
    ("1GB", 1024**3),
    ("500MB", 500 * 1024**2),
]
BLOCKED_YT = {
    "outtmpl", "paths", "exec", "exec_cmd", "postprocessors", "cookiefile", "cachedir", "download_archive",
    "batchfile", "load_info_filename", "progress_hooks", "logger", "external_downloader",
    "external_downloader_args", "ffmpeg_location", "plugin_dirs",
}


def get(uid):
    return {**DEFAULT, **USERS.get(str(uid), {})}


def _save():
    tmp = DB.with_suffix(".tmp")
    tmp.write_text(json.dumps(USERS))
    os.replace(tmp, DB)


def put(uid, key, value):
    USERS.setdefault(str(uid), {})[key] = value
    _save()
    db.user_set(uid, USERS[str(uid)])


MAX_DUMPS = 5


def dumps_of(uid):
    """The user's leech dump chats as [(chat_id, name), ...]."""
    try:
        data = json.loads(get(uid)["dump"] or "[]")
        return [(int(c), str(n)) for c, n in data]
    except (ValueError, TypeError):
        return []


def _dump_save(uid, items):
    put(uid, "dump", json.dumps([[c, n] for c, n in items]) if items else "")


def dump_add(uid, chat_id, name):
    """Add (or rename) a dump chat. Returns False when the limit is reached."""
    items = [(c, n) for c, n in dumps_of(uid) if c != chat_id]
    if len(items) >= MAX_DUMPS:
        return False
    items.append((chat_id, name))
    _dump_save(uid, items)
    return True


def dump_del(uid, index):
    items = dumps_of(uid)
    if 0 <= index < len(items):
        items.pop(index)
        _dump_save(uid, items)


def has_changes(uid):
    """True when the user changed anything (decides whether the Reset button is shown)."""
    cur = USERS.get(str(uid), {})
    if any(k in DEFAULT and cur[k] != DEFAULT[k] for k in cur):
        return True
    return bool(thumb_of(uid) or rclone_of(uid) or gdtoken_of(uid))


def reset(uid):
    keep = {k: v for k, v in USERS.get(str(uid), {}).items() if k in INTERNAL}
    if keep:
        USERS[str(uid)] = keep
        db.user_set(uid, keep)
    else:
        USERS.pop(str(uid), None)
        db.user_del(uid)
    _save()
    delete_thumb(uid)
    delete_rclone(uid)
    delete_gdtoken(uid)


# ----------------------------------------------------------------- files
def thumb_of(uid):
    p = THUMBS / f"{uid}.jpg"
    return str(p) if p.exists() else None


def cover_of(uid):
    """Full resolution copy of the user's thumbnail (used as the HD video cover)."""
    p = THUMBS / f"{uid}_hd.jpg"
    return str(p) if p.exists() else None


def delete_thumb(uid):
    for p in (THUMBS / f"{uid}.jpg", THUMBS / f"{uid}_hd.jpg"):
        if p.exists():
            p.unlink()
    db.file_del("thumb", uid)
    db.file_del("cover", uid)


def sync_thumb(uid):
    """Push the saved thumbnail of ``uid`` to MongoDB (no-op without DATABASE_URL)."""
    if db.ENABLED and thumb_of(uid):
        db.file_set("thumb", uid, Path(thumb_of(uid)).read_bytes())
    if db.ENABLED and cover_of(uid):
        db.file_set("cover", uid, Path(cover_of(uid)).read_bytes())


def sync_rclone(uid):
    if db.ENABLED and rclone_of(uid):
        db.file_set("rclone", uid, Path(rclone_of(uid)).read_bytes())


def prep_thumb(src, dst, max_bytes=200 * 1024):
    """Small JPEG thumbnail (under 200 KB). The HD picture is sent separately as the video cover."""
    im = Image.open(src).convert("RGB")
    side = 1280
    while True:
        small = im.copy()
        small.thumbnail((side, side))
        for quality in (92, 85, 78, 70, 62):
            small.save(dst, "JPEG", quality=quality, optimize=True)
            if os.path.getsize(dst) <= max_bytes:
                return
        if side <= 320:
            return
        side = max(320, int(side * 0.8))


def prep_cover(src, dst, max_bytes=9 * 1024 * 1024):
    """HD cover: the image at its ORIGINAL resolution (no size limit), JPEG, only kept under Telegram's 10 MB."""
    with open(src, "rb") as fh:
        head = fh.read(3)
    if head == b"\xff\xd8\xff" and os.path.getsize(src) <= max_bytes:
        shutil.copyfile(src, dst)  # already a JPEG: untouched, zero quality loss
        return
    im = Image.open(src).convert("RGB")
    for quality in (97, 92, 86, 80, 72):
        im.save(dst, "JPEG", quality=quality, optimize=True)
        if os.path.getsize(dst) <= max_bytes:
            return
    side = max(im.size)
    while os.path.getsize(dst) > max_bytes and side > 1280:  # absurdly large image: shrink only as much as needed
        side = int(side * 0.85)
        small = im.copy()
        small.thumbnail((side, side))
        small.save(dst, "JPEG", quality=85, optimize=True)


def cookies_of(uid):
    p = COOKIES / f"{uid}.txt"
    return str(p) if p.exists() else None


def delete_cookies(uid):
    p = COOKIES / f"{uid}.txt"
    if p.exists():
        p.unlink()
    db.file_del("cookies", uid)


def sync_cookies(uid):
    if db.ENABLED and cookies_of(uid):
        db.file_set("cookies", uid, Path(cookies_of(uid)).read_bytes())


def cookie_file(uid):
    """cookies.txt for yt-dlp: yours, else the owner's (default for everybody, like WZML-X), else a cookies.txt next to the bot."""
    own = None if USERS.get(str(uid), {}).get("defcookie") else cookies_of(uid)
    return own or cookies_of(C.OWNER_ID) or global_file("cookies.txt")


def rclone_of(uid):
    p = RCLONE / f"{uid}.conf"
    return str(p) if p.exists() else None


def delete_rclone(uid):
    p = RCLONE / f"{uid}.conf"
    if p.exists():
        p.unlink()
    db.file_del("rclone", uid)


def gdtoken_of(uid):
    p = GDTOKEN / f"{uid}.pickle"
    return str(p) if p.exists() else None


def delete_gdtoken(uid):
    p = GDTOKEN / f"{uid}.pickle"
    if p.exists():
        p.unlink()
    db.file_del("gdtoken", uid)


def sync_gdtoken(uid):
    if db.ENABLED and gdtoken_of(uid):
        db.file_set("gdtoken", uid, Path(gdtoken_of(uid)).read_bytes())


def global_file(name):
    """token.pickle / rclone.conf the owner put next to the bot (repo root or the data folder), like WZML-X."""
    for p in (DATA / name, Path(name), Path(__file__).resolve().parent / name):
        if p.exists():
            return str(p)
    return None


def gd_tokens(uid):
    """Google tokens to try for ``uid``: [(label, path)] - your own first, then the owner's / the bot's one."""
    out = []
    if gdtoken_of(uid):
        out.append(("your token", gdtoken_of(uid)))
    if C.GDRIVE_SHARED or uid == C.OWNER_ID:
        shared = (gdtoken_of(C.OWNER_ID) if C.OWNER_ID and uid != C.OWNER_ID else None) or global_file("token.pickle")
        if shared and shared not in [p for _, p in out]:
            out.append(("bot token", shared))
    return out


def gd_folder(uid):
    """Folder id mirrors go to: your GDrive ID, else the owner's GDRIVE_ID (bot token), else your My Drive."""
    own = (get(uid)["gdid"] or "").strip()
    if own:
        return own
    if not gdtoken_of(uid) and C.GDRIVE_ID:
        return C.GDRIVE_ID
    return "root"


def rclone_conf(uid, remote=None, mrcc=False):
    """rclone.conf to use: yours for ``mrcc:`` links, else the bot's one when it has the remote, else yours."""
    mine, shared = rclone_of(uid), global_file("rclone.conf")
    if mrcc:
        return mine
    import rclone as _r
    if shared and (remote is None or remote in _r.remotes(shared)):
        return shared
    return mine


def pd_key(uid):
    """PixelDrain API key: the user's own, else the owner's PIXELDRAIN_KEY variable."""
    return (get(uid)["pdkey"] or C.PIXELDRAIN_KEY or "").strip()


def folder_id_of(text):
    import gdrive as _g
    return _g.folder_id(text)


def _mask(key):
    key = (key or "").strip()
    if not key:
        return "None"
    return key[:4] + "•" * 8 if len(key) > 4 else "•" * len(key)


def split_limit(s):
    return min(s["split"] or MAX_UPLOAD, MAX_UPLOAD)


# ----------------------------------------------------------------- daily tasks / last used
def _today():
    return time.strftime("%Y-%m-%d", time.gmtime())


def daily_used(uid):
    d = USERS.get(str(uid), {}).get("daily") or {}
    return int(d.get("n", 0)) if d.get("date") == _today() else 0


def bump_daily(uid):
    put(uid, "daily", {"date": _today(), "n": daily_used(uid) + 1})
    put(uid, "last_used", time.time())


def yt_opts(uid):
    """The user's yt-dlp options as a dict ({} when unset or invalid)."""
    opts, _ = parse_ytopts(USERS.get(str(uid), {}).get("ytopts", ""))
    opts = dict(opts or {})
    ck = cookie_file(uid)
    if ck:
        opts["cookiefile"] = ck
    return opts


FF_BAD = re.compile(r"^(?:pipe|file|concat|tcp|udp|rtmp|rtsp|http|https|ftp|sftp|data|subfile|async|cache|crypto|gopher|md5|rtp|srt):", re.I)


def ff_check(cmd):
    """Why a FFmpeg command preset is not allowed, or None when it is fine."""
    import shlex

    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return "has an unclosed quote"
    if "-i" not in tokens:
        return "has no <code>-i mltb...</code> input"
    for k, x in enumerate(tokens):
        if x == "-i":
            if k + 1 >= len(tokens) or not tokens[k + 1].startswith("mltb"):
                return "every input must be <code>-i mltb</code>, <code>-i mltb.mkv</code>, <code>-i mltb.video</code> ..."
        elif x.startswith(("/", "~")) or "=/" in x or "../" in x or FF_BAD.match(x):
            return f"<code>{html.escape(x[:40])}</code> is not allowed (files outside the task and network inputs are blocked)"
    last = [x for x in tokens if x != "-del"][-1]
    if not last.startswith("mltb"):
        return "the output must be <code>mltb</code> or <code>mltb.ext</code> (last argument)"
    return None


def parse_ffcmds(text):
    """FFmpeg presets text -> ({key: [commands]}, error)."""
    text = (text or "").strip()
    if not text:
        return {}, None
    try:
        data = json.loads(text)
    except ValueError:
        try:
            import ast

            data = ast.literal_eval(text)
        except (ValueError, SyntaxError):
            return None, 'Send a valid dict, e.g. <code>{"convert": ["-i mltb.audio -c:a libmp3lame -q:a 2 mltb.mp3"]}</code>'
    if not isinstance(data, dict) or not data:
        return None, "Send a dict of lists: <code>{\"key\": [\"-i mltb ... mltb\"]}</code>"
    out = {}
    for key, cmds in data.items():
        if isinstance(cmds, str):
            cmds = [cmds]
        if not isinstance(cmds, (list, tuple)) or not cmds:
            return None, f"<b>{html.escape(str(key))}</b> must be a non-empty list of commands"
        for c in cmds:
            if not isinstance(c, str) or not c.strip():
                return None, f"<b>{html.escape(str(key))}</b> has an empty command"
            why = ff_check(c)
            if why:
                return None, f"<b>{html.escape(str(key))}</b>: {why}"
        out[str(key)] = [c.strip() for c in cmds]
    return out, None


def ffcmds_of(uid):
    d, _ = parse_ffcmds(USERS.get(str(uid), {}).get("ffcmds", ""))
    return d or {}


def parse_ytopts(text):
    text = (text or "").strip()
    if not text:
        return {}, None
    try:
        data = json.loads(text)
    except ValueError:
        return None, 'Send valid JSON, e.g. <code>{"format": "bv*[height&lt;=720]+ba/b"}</code>'
    if not isinstance(data, dict):
        return None, "The options must be a JSON object { ... }"
    bad = sorted(k for k in data if k in BLOCKED_YT)
    if bad:
        return None, f"These options are not allowed: <code>{', '.join(bad)}</code>"
    return data, None


# ----------------------------------------------------------------- text helpers
def _e(x):
    return html.escape(str(x))


def _val(x, limit=400, secret=False):
    x = str(x or "").strip()
    if not x:
        return "<i>Not Exists</i>"
    x = x.replace("\n", " ")
    if secret:
        return f"<code>{_mask(x)}</code>"
    return f"<code>{_e(x if len(x) <= limit else x[: limit - 1] + '…')}</code>"


def _onoff(flag):
    return "Enabled" if flag else "Disabled"


def cb(uid, *parts):
    return "|".join(["us", str(uid), *map(str, parts)])


def _who(uid, user):
    if user is not None:
        full = " ".join(x for x in (user.first_name, getattr(user, "last_name", None)) if x)
        if full:
            return _e(full)
    return str(uid)


def _tail(uid, back):
    return [B("Back", cb(uid, "go", back), RED), B("Close", cb(uid, "close"), RED)]


# ----------------------------------------------------------------- generic option menus
RENAME_GUIDE = rename_utils.TEMPLATE_GUIDE_URL
CAPTION_GUIDE = "https://t.me/c/4291361651/33"
DEFAULT_TIMEOUT = 60


def timeout_of(kind):
    return MENUS[kind].get("timeout", DEFAULT_TIMEOUT)


META_ASK = (
    "Send metadata as <code>key=value|key2=value2</code>\n"
    "Example: <code>%s</code>\n"
    "A key with no value (<code>title=</code>) clears that tag.\n\n"
    "<b>Variables:</b> <code>{basename} {filename} {name} {year} {season} {episode} {resolution}</code>%s"
)

MENUS = {
    "thumb": {
        "title": "Thumbnail Settings", "label": "Custom Thumbnail", "set": "Set Thumbnail", "back": "leech",
        "desc": "Custom Thumbnail to appear on the Leeched files uploaded by the bot",
        "ask": "Send a photo to save it as custom thumbnail.\nAlternatively: <code>/us [photo] -s thumb</code>",
    },
    "caption": {
        "title": "Caption Settings", "label": "Leech Filename Caption", "set": "Set Caption", "back": "leech",
        "desc": "Leech Caption is the Custom Caption on the Leech Files Uploaded by the bot",
        "ask": "Send Leech Caption. You can add HTML tags.\n"
        f'Documentation Here : <a href="{CAPTION_GUIDE}">Click Here</a>',
    },
    "prefix": {
        "title": "Prefix Settings", "label": "Leech Prefix", "set": "Set Prefix", "back": "leech",
        "desc": "Text added before the name of every leeched file",
        "ask": "Send the prefix. It supports HTML tags.\nUse <code>\\s</code> to add a space after it.\n"
        "Example: <code>@channel_name\\s</code>",
    },
    "suffix": {
        "title": "Suffix Settings", "label": "Leech Suffix", "set": "Set Suffix", "back": "leech",
        "desc": "Text added after the name of every leeched file (before the extension)",
        "ask": "Send the suffix. It supports HTML tags.\nUse <code>\\s</code> to add a space before it.\n"
        "Example: <code>\\s@channel_name</code>",
    },
    "remove": {
        "title": "Remove Settings", "label": "Remove", "set": "Set Remove", "back": "leech", "timeout": 120,
        "desc": "Remove exact words or regex patterns from leeched filenames. Rules are case-sensitive "
        "and the file extension is protected.",
        "ask": "Send Remove rules separated by <code>|</code>.\n"
        "Example: <code>Love|Power|R:www\\.example\\.com[\\s_-]*</code>\n"
        "Regex rules must start with <code>R:</code>. Use <code>\\|</code> for regex alternation.",
    },
    "replace": {
        "title": "Replace Settings", "label": "Replace", "set": "Set Replace", "back": "leech", "timeout": 120,
        "desc": "Find, replace, or delete text in leeched filenames. Rules run top to bottom and the file "
        "extension is protected.",
        "ask": "Send one Replace rule per line.\n<code>OLD|NEW|CASE|TIMES</code>\n\n"
        "<b>CASE:</b> 0 = insensitive (default), 1/I = sensitive\n"
        "<b>TIMES:</b> 0 = all (default), or a positive number\n\n<b>Examples:</b>\n"
        "<code>.| |0\nCinemas|\nHD|FullHD|1|1</code>",
    },
    "rename": {
        "title": "Auto Rename Settings", "label": "Auto Rename", "set": "Set Auto Rename", "back": "leech",
        "desc": "Rename every leeched file with a format built from the info found in the file name "
        "and in the file itself",
        "ask": f'☆ Send your Auto Rename format.\nGuide: <a href="{RENAME_GUIDE}">Click Here</a>',
    },
    "meta": {
        "title": "Leech Metadata", "label": "Global Metadata", "set": "Set Metadata", "back": "meta", "timeout": 120,
        "desc": "Metadata written into every leeched video / audio file (no re-encoding, only a fast remux)",
        "ask": META_ASK % ("title={basename}|author=@MyChannel", ""),
    },
    "vmeta": {
        "title": "Video Stream Metadata", "label": "Video Metadata", "set": "Set Video Metadata", "back": "meta",
        "timeout": 120, "desc": "Metadata applied to every video stream",
        "ask": META_ASK % ("title={basename}", ""),
    },
    "ameta": {
        "title": "Audio Stream Metadata", "label": "Audio Metadata", "set": "Set Audio Metadata", "back": "meta",
        "timeout": 120, "desc": "Metadata applied to every audio stream",
        "ask": META_ASK % ("title=My Audio", ""),
    },
    "smeta": {
        "title": "Subtitle Stream Metadata", "label": "Subtitle Metadata", "set": "Set Subtitle Metadata",
        "back": "meta", "timeout": 120, "desc": "Metadata applied to every subtitle stream",
        "ask": META_ASK % ("title=My Subs", ""),
    },
    "ffcmds": {
        "title": "FFmpeg Commands", "label": "FFMPEG_CMDS", "set": "Set FFmpeg Cmds", "back": "uni", "timeout": 120,
        "desc": "Dict of list values of ffmpeg commands. You can set multiple ffmpeg commands for all files before upload. "
        "Don't write ffmpeg at beginning, start directly with the arguments.\n"
        "<b>Examples:</b> <code>{\"subtitle\": [\"-i mltb.mkv -c copy -c:s srt mltb.mkv\", \"-i mltb.video -c copy -c:s srt mltb\"], "
        "\"convert\": [\"-i mltb.m4a -c:a libmp3lame -q:a 2 mltb.mp3\", \"-i mltb.audio -c:a libmp3lame -q:a 2 mltb.mp3\"], "
        "\"extract\": [\"-i mltb -map 0:a -c copy mltb.mka -map 0:s -c copy mltb.srt\"]}</code>\n"
        "<b>Notes:</b>\n- Add <code>-del</code> to the command you want the bot to delete the original file after it ran.\n"
        "- To run one of the lists use <code>-ff subtitle</code> or <code>-ff convert</code> (the list key) in /l or /m.\n"
        "- <code>mltb</code> is the file you work on: <code>mltb.mkv</code> = only mkv files, <code>mltb.video</code> = all videos, "
        "<code>mltb.audio</code> = all audios, <code>mltb</code> = every file.\n"
        "- The output is <code>mltb</code> (same extension) or <code>mltb.mp3</code> (new extension).",
        "ask": "Send dict of FFMPEG_CMDS Options according to format.",
    },
    "ytopts": {
        "title": "YT-DLP Options", "label": "YT-DLP Options", "set": "Set YT-DLP Options", "back": "uni",
        "desc": "Extra yt-dlp options (JSON) used when the link is downloaded with yt-dlp",
        "ask": 'Send the options as JSON.\n<code>{"format": "bv*[height&lt;=1080]+ba/b"}</code>',
    },
    "pdkey": {
        "title": "PixelDrain Settings", "label": "PixelDrain Key", "set": "Set PixelDrain Key", "back": "pixeldrain",
        "desc": "Your PixelDrain API key. Used by /mirror -pd (/m -pd) to upload files to PixelDrain",
        "ask": 'Send your PixelDrain API key.\nGet it from <a href="https://pixeldrain.com/user/api_keys">pixeldrain.com/user/api_keys</a>',
    },
    "gdtoken": {
        "title": "Google Drive Token", "label": "Token.pickle", "set": "Set Token Pickle", "back": "mirror",
        "desc": "Your Google token (token.pickle or token.json). It lets the bot download your private Drive files "
        "and mirror to your own Drive",
        "ask": "Send your <code>token.pickle</code> (or <code>token.json</code>) file.",
    },
    "gdid": {
        "title": "Google Drive Folder", "label": "GDrive ID", "set": "Set GDrive ID", "back": "mirror",
        "desc": "Folder where <code>/mirror -up gd</code> uploads. Folder ID or folder link, <code>root</code> = My Drive",
        "ask": "Send the Google Drive folder ID or the folder link.",
    },
    "rcpath": {
        "title": "RClone Path", "label": "RClone Path", "set": "Set RClone Path", "back": "mirror",
        "desc": "Where <code>/mirror -up rcl</code> uploads: remote name from your rclone.conf and a path",
        "ask": "Send the path, e.g. <code>gdrive:Mirror</code> or <code>onedrive:Movies/New</code>",
    },
    "dump": {
        "title": "Leech Dump", "label": "Dump Chats", "set": "Add Dump Chat", "back": "leech", "timeout": 90,
        "desc": "Every file you leech is also copied to your dump chats. Add the bot as an admin of the chat "
        "(post permission) and send the chat ID. The chat name is read automatically",
        "ask": "Send the chat ID (like <code>-1001234567890</code>) or the <code>@username</code> of your channel / group. "
        "To add several, send one per line. The bot must already be an admin there.",
    },
    "cookies": {
        "title": "YT-DLP Cookies", "label": "Cookies.txt", "set": "Set Cookies", "back": "uni",
        "desc": "Cookies for /ytl and /yd (YouTube sign-in or 'confirm you are not a bot', private videos, age limits). "
        "Export them from your browser in Netscape format. Without your own file the owner's cookies are used",
        "ask": "Send your <code>cookies.txt</code> file.",
    },
    "rclone": {
        "title": "RClone Settings", "label": "RClone.Conf File", "set": "Set RClone", "back": "mirror",
        "desc": "RClone is a command-line program to sync files and directories to and from different "
        "cloud storage providers like GDrive, OneDrive...",
        "ask": "Send rclone.conf.",
    },
}


def _menu_value(uid, kind, s):
    if kind == "thumb":
        return "Exists" if thumb_of(uid) else "Not Exists"
    if kind == "rclone":
        return "Exists" if rclone_of(uid) else "Not Exists"
    if kind == "dump":
        items = dumps_of(uid)
        if not items:
            return "<i>Not Exists</i>"
        return "".join(f"\n┃   {i}. <b>{_e(n)}</b> · <code>{c}</code>" for i, (c, n) in enumerate(items, 1))
    if kind == "cookies":
        return "Yours" if cookies_of(uid) else ("Owner's" if cookie_file(uid) else "Not Exists")
    if kind == "gdtoken":
        return "Exists" if gdtoken_of(uid) else "Not Exists"
    return _val(s[kind], 1500, secret=(kind == "pdkey"))


def _menu_exists(uid, kind, s):
    if kind == "thumb":
        return bool(thumb_of(uid))
    if kind == "rclone":
        return bool(rclone_of(uid))
    if kind == "dump":
        return bool(dumps_of(uid))
    if kind == "cookies":
        return bool(cookies_of(uid))
    if kind == "gdtoken":
        return bool(gdtoken_of(uid))
    return bool(s[kind])


def _menu(uid, kind, s, user):
    m = MENUS[kind]
    text = (
        f"⌬ <b>{m['title']} :</b>\n"
        "│\n"
        f"┠ <b>{m['label']}</b> → {_menu_value(uid, kind, s)}\n"
        f"┖ <b>Description</b> → <i>{m['desc']}</i>"
    )
    rows = [[B(m["set"], cb(uid, "ask", kind), GREEN)]]
    if kind == "dump":
        for i, (_c, n) in enumerate(dumps_of(uid)):
            rows.append([B(f"🗑 Remove {n}"[:40], cb(uid, "clr", f"dump:{i}"), RED)])
    elif _menu_exists(uid, kind, s):
        rows.append([B("Remove", cb(uid, "clr", kind), RED)])
    rows.append(_tail(uid, m["back"]))
    return text, rows


def prompt_text(uid, kind):
    m = MENUS[kind]
    s = get(uid)
    return (
        f"⌬ <b>{m['title']} :</b>\n"
        "│\n"
        f"┠ <b>{m['label']}</b> → {_menu_value(uid, kind, s)}\n"
        f"┖ <b>Description</b> → <i>{m['desc']}</i>\n\n"
        f"<i>{m['ask']}</i>\n"
        f"┖ <b>Time Left :</b> <code>{timeout_of(kind)} sec</code>\n"
        "<i>(In groups, reply to this message.)</i>"
    )


def prompt_rows(uid, kind):
    return [[B("Stop Change", cb(uid, "go", "m_" + kind), RED)], _tail(uid, MENUS[kind]["back"])]


def clear_value(uid, kind):
    if kind.startswith("dump:"):
        dump_del(uid, int(kind.split(":", 1)[1]))
    elif kind == "thumb":
        delete_thumb(uid)
    elif kind == "rclone":
        delete_rclone(uid)
    elif kind == "cookies":
        delete_cookies(uid)
    elif kind == "gdtoken":
        delete_gdtoken(uid)
    else:
        put(uid, kind, "")


# ----------------------------------------------------------------- panels
def panel(uid, name, user=None):
    """Return (text, rows) for panel ``name``: main | uni | mirror | leech | font | split | confirm | m_<kind>."""
    s = get(uid)
    if name.startswith("m_") and name[2:] in MENUS:
        return _menu(uid, name[2:], s, user)
    return {
        "main": _main,
        "uni": _universal,
        "mirror": _mirror,
        "leech": _leech,
        "font": _font,
        "split": _split,
        "confirm": _confirm,
        "meta": _meta,
        "pixeldrain": _pixeldrain,
    }.get(name, _main)(uid, s, user)


LANGS = {
    "en": "English", "bn": "Bengali", "hi": "Hindi", "ur": "Urdu", "ar": "Arabic", "es": "Spanish",
    "fr": "French", "de": "German", "ru": "Russian", "pt": "Portuguese", "id": "Indonesian", "tr": "Turkish",
    "it": "Italian", "ta": "Tamil", "te": "Telugu", "ml": "Malayalam", "mr": "Marathi", "ne": "Nepali",
}


def T(label, on):
    """Button label with a check mark when that setting is configured."""
    return ("✅ " if on else "") + label


def _set(s, *keys):
    return any(s[k] != DEFAULT[k] for k in keys)


def _tag(uid, user):
    return getattr(user, "mention", None) or str(uid)


def _main(uid, s, user):
    code = getattr(user, "language_code", None)
    lang = LANGS.get((code or "").split("-")[0].lower(), (code or "N/A").upper()) if code else "N/A"
    uname = f"@{user.username}" if getattr(user, "username", None) else "N/A"
    text = (
        "⌬ <b>User Settings :</b>\n"
        "│\n"
        f"┟ <b>Name</b> → {_tag(uid, user)}\n"
        f"┠ <b>UserID</b> → #ID{uid}\n"
        f"┠ <b>Username</b> → {_e(uname)}\n"
        f"┠ <b>Telegram DC</b> → {getattr(user, 'dc_id', None) or 'N/A'}\n"
        f"┖ <b>Telegram Lang</b> → {_e(lang)}"
    )
    rows = [
        [
            B(T("Universal Settings", _set(s, "ytopts", "mediainfo", "ffcmds")), cb(uid, "go", "uni"), GREEN),
            B(T("Mirror Settings", bool(s["pdkey"] or rclone_of(uid) or gdtoken_of(uid))), cb(uid, "go", "mirror"), GREEN),
        ],
        [
            B(
                T("Leech Settings", bool(thumb_of(uid)) or _set(s, "as_doc", "prefix", "suffix", "remove", "replace", "caption", "font", "rename", "shots", "split", "equal", "meta", "vmeta", "ameta", "smeta", "rmeta")),
                cb(uid, "go", "leech"),
                GREEN,
            )
        ],
    ]
    foot = []
    if has_changes(uid):
        foot.append(B("Reset All", cb(uid, "reset"), RED))
    foot.append(B("Close", cb(uid, "close"), RED))
    rows.append(foot)
    return text, rows


def _confirm(uid, s, user):
    text = "<b>Do you want to Reset Settings ?</b>"
    rows = [
        [B("Yes", cb(uid, "resetyes"), GREEN), B("No", cb(uid, "go", "main"), RED)],
        [B("Close", cb(uid, "close"), RED)],
    ]
    return text, rows


def _universal(uid, s, user):
    limit = limits.get("daily")
    used = daily_used(uid)
    last = USERS.get(str(uid), {}).get("last_used")
    text = (
        "⌬ <b>Universal Settings :</b>\n"
        f"┟ <b>Name</b> → {_tag(uid, user)}\n"
        "┃\n"
        f"┠ <b>YT-DLP Options</b> → {_val(s['ytopts'])}\n"
        f"┠ <b>FFmpeg Cmds</b> → {_val(', '.join(ffcmds_of(uid)))}\n"
        f"┠ <b>YT-DLP Cookies</b> → {_menu_value(uid, 'cookies', s)} ({'Owner' if s['defcookie'] else 'Yours'} used)\n"
        f"┠ <b>Daily Tasks</b> → {used if limit else '∞'} / {limit or '∞'} per day\n"
        f"┠ <b>Last Bot Used</b> → {htime(time.time() - last) + ' ago' if last else 'Never'}\n"
        f"┠ <b>MediaInfo Mode</b> → {_onoff(s['mediainfo'])}\n"
        "┖ <b>User Bot PM</b> → Force Enabled"
    )
    rows = [
        [
            B(T("YT-DLP Options", bool(s["ytopts"])), cb(uid, "go", "m_ytopts"), GREEN),
            B(
                "Disable MediaInfo" if s["mediainfo"] else "Enable MediaInfo",
                cb(uid, "tog", "mediainfo", "uni"),
                RED if s["mediainfo"] else GREEN,
            ),
        ],
        [B(T("FFmpeg Cmds", bool(s["ffcmds"])), cb(uid, "go", "m_ffcmds"), GREEN)],
        [
            B(T("Cookies", bool(cookies_of(uid))), cb(uid, "go", "m_cookies"), GREEN),
            B(
                f"Use {'YOUR' if s['defcookie'] else 'OWNER'} Cookie",
                cb(uid, "tog", "defcookie", "uni"),
                GREEN,
            ),
        ],
        _tail(uid, "main"),
    ]
    return text, rows


UPDEST = {"": "Auto", "gd": "Google Drive", "rc": "RClone", "pd": "PixelDrain"}
UPDEST_ORDER = ["", "gd", "rc", "pd"]


def _mirror(uid, s, user):
    text = (
        "⌬ <b>Mirror/Clone Settings :</b>\n"
        f"┟ <b>Name</b> → {_tag(uid, user)}\n"
        "┃\n"
        f"┠ <b>Default Upload</b> → {UPDEST.get(s['updest'], 'Auto')}\n"
        f"┠ <b>Token Pickle</b> → {'Exists' if gdtoken_of(uid) else ('Bot token' if gd_tokens(uid) else 'Not Exists')}\n"
        f"┠ <b>GDrive ID</b> → {_val(s['gdid'] or (C.GDRIVE_ID if not gdtoken_of(uid) else ''))}\n"
        f"┠ <b>RClone Config</b> → {'Exists' if rclone_of(uid) else 'Not Exists'}\n"
        f"┠ <b>RClone Path</b> → {_val(s['rcpath'])}\n"
        f"┖ <b>PixelDrain Key</b> → {_val(s['pdkey'] or C.PIXELDRAIN_KEY, secret=True)}"
    )
    rows = [
        [
            B(T("Token Pickle", bool(gdtoken_of(uid))), cb(uid, "go", "m_gdtoken"), GREEN),
            B(T("GDrive ID", bool(s["gdid"])), cb(uid, "go", "m_gdid"), GREEN),
        ],
        [
            B(T("RClone", bool(rclone_of(uid))), cb(uid, "go", "m_rclone"), GREEN),
            B(T("RClone Path", bool(s["rcpath"])), cb(uid, "go", "m_rcpath"), GREEN),
        ],
        [
            B(T("PixelDrain Tools", bool(s["pdkey"])), cb(uid, "go", "pixeldrain"), GREEN),
            B(f"Default: {UPDEST.get(s['updest'], 'Auto')}", cb(uid, "cyc", "updest", "mirror"), GREEN),
        ],
        _tail(uid, "main"),
    ]
    return text, rows


def _pixeldrain(uid, s, user):
    key = s["pdkey"] or C.PIXELDRAIN_KEY
    text = (
        "⌬ <b>PixelDrain Settings :</b>\n"
        f"┟ <b>Name</b> → {_tag(uid, user)}\n"
        "┃\n"
        f"┖ <b>PixelDrain Key</b> → {_val(key, secret=True)}"
        + ("" if s["pdkey"] or not C.PIXELDRAIN_KEY else " <i>(owner's key)</i>")
    )
    rows = [[B(T("PixelDrain Key", bool(s["pdkey"])), cb(uid, "go", "m_pdkey"), GREEN)], _tail(uid, "mirror")]
    return text, rows


def _leech(uid, s, user):
    shots = s["shots"]
    text = (
        "⌬ <b>Leech Settings :</b>\n"
        f"┟ <b>Name</b> → {_tag(uid, user)}\n"
        "┃\n"
        f"┠ <b>Leech Type</b> → {'Document' if s['as_doc'] else 'Media'}\n"
        f"┠ <b>Leech Thumbnail</b> → {'Exists' if thumb_of(uid) else 'Not Exists'}\n"
        f"┠ <b>Leech Split Size</b> → {'Auto' if not s['split'] else hsize(s['split'])} "
        f"(max {hsize(split_limit(s))})\n"
        f"┠ <b>Equal Splits</b> → {_onoff(s['equal'])}\n"
        f"┠ <b>Leech Prefix</b> → {_val(s['prefix'])}\n"
        f"┠ <b>Leech Suffix</b> → {_val(s['suffix'])}\n"
        f"┠ <b>Leech Remove</b> → {_val(s['remove'])}\n"
        f"┠ <b>Leech Replace</b> → {_val(s['replace'])}\n"
        f"┠ <b>Leech Caption</b> → {_val(s['caption'], 900)}\n"
        f"┠ <b>Caption Font</b> → {FONTS[s['font']][0]}\n"
        f"┠ <b>Auto Rename</b> → {_val(s['rename'])}\n"
        f"┠ <b>Leech Dump</b> → {', '.join(_e(n) for _c, n in dumps_of(uid)) or '<i>Not Exists</i>'}\n"
        f"┠ <b>Leech Metadata</b> → {'Remove All' if s['rmeta'] else _val(s['meta'])}\n"
        f"┖ <b>Screenshots</b> → {shots if shots else 'Disabled'}"
    )
    rows = [
        [B(T("Thumbnail Settings", bool(thumb_of(uid))), cb(uid, "go", "m_thumb"), GREEN)],
        [
            B("Send As Media" if s["as_doc"] else "Send As Document", cb(uid, "tog", "as_doc", "leech"), GREEN),
            B(T("Leech Split Size", bool(s["split"])), cb(uid, "go", "split"), GREEN),
        ],
        [
            B(
                "Disable Equal Splits" if s["equal"] else "Enable Equal Splits",
                cb(uid, "tog", "equal", "leech"),
                RED if s["equal"] else GREEN,
            ),
            B(T(f"Screenshot: {shots if shots else 'OFF'}", bool(shots)), cb(uid, "cyc", "shots", "leech"), GREEN),
        ],
        [
            B(T("Leech Prefix", bool(s["prefix"])), cb(uid, "go", "m_prefix"), GREEN),
            B(T("Leech Suffix", bool(s["suffix"])), cb(uid, "go", "m_suffix"), GREEN),
        ],
        [
            B(T("Leech Remove", bool(s["remove"])), cb(uid, "go", "m_remove"), GREEN),
            B(T("Leech Replace", bool(s["replace"])), cb(uid, "go", "m_replace"), GREEN),
        ],
        [
            B(T("Leech Caption", bool(s["caption"])), cb(uid, "go", "m_caption"), GREEN),
            B(T("Caption Font", s["font"] != DEFAULT["font"]), cb(uid, "go", "font"), GREEN),
        ],
        [
            B(T("Auto Rename", bool(s["rename"])), cb(uid, "go", "m_rename"), GREEN),
            B(T("Leech Metadata", _set(s, "meta", "vmeta", "ameta", "smeta", "rmeta")), cb(uid, "go", "meta"), GREEN),
        ],
        [B(T("Leech Dump", bool(dumps_of(uid))), cb(uid, "go", "m_dump"), GREEN)],
        _tail(uid, "main"),
    ]
    return text, rows


META_KEYS = ("meta", "vmeta", "ameta", "smeta")


def parse_meta(text):
    """'title=Foo|author=Bar' -> {'title': 'Foo', 'author': 'Bar'} ({} when empty / invalid)."""
    out = {}
    for part in (text or "").split("|"):
        key, sep, val = part.partition("=")
        key = key.strip().lower()
        if sep and re.fullmatch(r"[a-z0-9_]{1,30}", key):
            out[key] = val.strip()  # an empty value clears that tag
    return out


def _meta(uid, s, user):
    text = (
        "⌬ <b>Leech Metadata :</b>\n"
        f"┟ <b>Name</b> → {_tag(uid, user)}\n"
        "┃\n"
        f"┠ <b>Global Metadata</b> → {_val(s['meta'])}\n"
        f"┠ <b>Video Metadata</b> → {_val(s['vmeta'])}\n"
        f"┠ <b>Audio Metadata</b> → {_val(s['ameta'])}\n"
        f"┠ <b>Subtitle Metadata</b> → {_val(s['smeta'])}\n"
        f"┖ <b>Remove Metadata</b> → {_onoff(s['rmeta'])}"
        + ("\n\n<i>Remove Metadata is ON: every tag is stripped and the values above are ignored.</i>" if s["rmeta"] else "")
    )
    rows = [
        [
            B(T("Metadata", bool(s["meta"])), cb(uid, "go", "m_meta"), GREEN),
            B(T("Video Metadata", bool(s["vmeta"])), cb(uid, "go", "m_vmeta"), GREEN),
        ],
        [
            B(T("Audio Metadata", bool(s["ameta"])), cb(uid, "go", "m_ameta"), GREEN),
            B(T("Subtitle Metadata", bool(s["smeta"])), cb(uid, "go", "m_smeta"), GREEN),
        ],
        [
            B(
                "Disable Remove Metadata" if s["rmeta"] else "Enable Remove Metadata",
                cb(uid, "tog", "rmeta", "meta"),
                RED if s["rmeta"] else GREEN,
            )
        ],
        _tail(uid, "leech"),
    ]
    return text, rows


def _font(uid, s, user):
    text = (
        "<b><u>☰ Caption Font Settings :</u></b>\n\n"
        f"➲ <b>Current Font</b> : <i>{FONTS[s['font']][0]}</i>\n\n"
        "The selected Telegram font is applied to the full upload caption."
    )
    keys = list(FONTS)
    rows = []
    for i in range(0, len(keys), 2):
        rows.append(
            [
                B(("✅ " if s["font"] == k else "") + FONTS[k][0], cb(uid, "set", "font", k, "font"), GREEN)
                for k in keys[i : i + 2]
            ]
        )
    rows.append(_tail(uid, "leech"))
    return text, rows


def _split(uid, s, user):
    text = (
        "<b><u>☰ Leech Split Size :</u></b>\n\n"
        f"➲ <b>Current</b> : <i>{'Auto' if not s['split'] else hsize(s['split'])}</i>\n"
        f"➲ <b>Telegram limit</b> : <i>{hsize(MAX_UPLOAD)} per file</i>\n\n"
        "Files bigger than the selected size are split into parts."
    )
    rows, row = [], []
    for label, size in SPLIT_OPTIONS:
        row.append(B(("✅ " if s["split"] == size else "") + label, cb(uid, "set", "split", size, "split"), GREEN))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(_tail(uid, "leech"))
    return text, rows


# ----------------------------------------------------------------- direct set: /us -s key value
KEYS_HELP = (
    "thumb, prefix, suffix, remove, replace, caption, font, rename, mode, split, equal, shots, "
    "mediainfo, ytopts, ffcmds, meta, vmeta, ameta, smeta, rmeta, pdkey, gdid, rcpath, updest, reset"
)


SET_USAGE = (
    "⌬ <b>Set Settings Directly :</b>\n"
    "│\n"
    "┟ <b>Usage</b> → <code>/us -s key value</code>\n"
    "┃\n"
    "┠ <b>thumb</b> → reply to a photo (<code>-</code> removes it)\n"
    "┠ <b>prefix</b> / <b>suffix</b> → text, <code>\\s</code> = space\n"
    "┠ <b>remove</b> → <code>word1, word2</code>\n"
    "┠ <b>replace</b> → <code>old|new, old2|new2</code>\n"
    "┠ <b>caption</b> → text with HTML tags and variables\n"
    "┠ <b>rename</b> → auto rename format\n"
    "┠ <b>font</b> → default bold italic underline strike mono spoiler pre\n"
    "┠ <b>mode</b> → media | document\n"
    "┠ <b>split</b> → auto | 1gb | 500mb\n"
    "┠ <b>equal</b> / <b>mediainfo</b> / <b>rmeta</b> → on | off\n"
    "┠ <b>shots</b> → 0 to 10\n"
    "┠ <b>meta</b> / <b>vmeta</b> / <b>ameta</b> / <b>smeta</b> → <code>key=value|key2=value2</code>\n"
    "┠ <b>ytopts</b> → yt-dlp options\n"
    "┠ <b>ffcmds</b> → FFmpeg command presets (dict), used with <code>-ff key</code>\n"
    "┠ <b>pdkey</b> → PixelDrain API key\n"
    "┠ <b>gdid</b> → Google Drive folder id / link for mirrors\n"
    "┠ <b>rcpath</b> → rclone destination like <code>gdrive:Mirror</code>\n"
    "┠ <b>updest</b> → default mirror upload: gd | rc | pd | auto\n"
    "┖ <b>reset</b> → reset everything\n\n"
    "<b>Examples</b>\n"
    "<code>/us -s font bold</code>\n"
    "<code>/us -s prefix [GRP]\\s</code>\n"
    "<code>/us -s meta title=Name|author=@me</code>\n"
    "Send <code>-</code> as the value to clear a setting."
)


def key_usage(key):
    """/us -s <key> without a value: show the usage instead of clearing anything."""
    if key in ("thumb",):
        return SET_USAGE
    return f"❌ Give a value: <code>/us -s {_e(key)} value</code>\nSend <code>-</code> to clear it.\n\n" + SET_USAGE


def set_direct(uid, key, value):
    """Apply ``/us -s key value``. Returns a user-facing HTML message (starts with ❌ on error)."""
    key = (key or "").lower()
    value = (value or "").strip()
    clear = value in ("-", "none", "None")
    if not value and key != "reset":
        return key_usage(key)
    if key == "reset":
        reset(uid)
        return "✅ All settings were reset."
    if key in ("prefix", "suffix", "caption", "rename"):
        put(uid, key, "" if clear else value)
    elif key in ("remove", "replace"):
        if not clear:
            try:
                (parse_remove if key == "remove" else parse_replace)(value)
            except ValueError as e:
                return f"❌ {e}"
        put(uid, key, "" if clear else value)
    elif key == "pdkey":
        put(uid, "pdkey", "" if clear else value)
    elif key == "gdid":
        fid = "" if clear else folder_id_of(value)
        if not clear and not fid:
            return "❌ Send a Google Drive folder ID or folder link (or <code>root</code>)."
        put(uid, "gdid", fid)
    elif key == "rcpath":
        if not clear and not re.match(r"^[A-Za-z0-9_][A-Za-z0-9_. -]*:", value):
            return "❌ Use <code>remote:path</code>, e.g. <code>gdrive:Mirror</code>"
        put(uid, "rcpath", "" if clear else value.strip())
    elif key == "updest":
        if not clear and value.lower() not in ("gd", "rc", "pd", "auto"):
            return "❌ Use <code>gd</code>, <code>rc</code>, <code>pd</code> or <code>auto</code>"
        put(uid, "updest", "" if clear or value.lower() == "auto" else value.lower())
    elif key == "rmeta":
        if value.lower() not in ("on", "off", "true", "false", "1", "0"):
            return "❌ Use <code>on</code> or <code>off</code>"
        put(uid, "rmeta", value.lower() in ("on", "true", "1"))
    elif key in META_KEYS:
        if not clear and not parse_meta(value):
            return "❌ Use <code>key=value|key2=value2</code>, e.g. <code>title={basename}|author=@MyChannel</code>"
        put(uid, key, "" if clear else value)
    elif key == "ffcmds":
        if not clear:
            _, err = parse_ffcmds(value)
            if err:
                return "❌ " + err
        put(uid, key, "" if clear else value)
    elif key == "ytopts":
        if not clear:
            _, err = parse_ytopts(value)
            if err:
                return "❌ " + err
        put(uid, key, "" if clear else value)
    elif key == "font":
        alias = {
            "strikethrough": "strike", "code": "mono", "mono/code": "mono", "monospace": "mono",
            "preformatted": "pre",
        }
        k = alias.get(value.lower(), value.lower()) if not clear else "default"
        if k not in FONTS:
            return f"❌ Font must be one of: <code>{', '.join(FONTS)}</code>"
        put(uid, "font", k)
    elif key in ("shots", "screenshot", "screenshots"):
        if not value.isdigit() or not 0 <= int(value) <= 10:
            return "❌ Screenshots must be a number from 0 to 10."
        put(uid, "shots", int(value))
    elif key == "split":
        if value.lower() in ("auto", "max", "0") or clear:
            put(uid, "split", 0)
        else:
            size = parse_size(value)
            if not size or size < 50 * 1024**2:
                return "❌ Use a size like <code>1gb</code>, <code>500mb</code> or <code>auto</code> (min 50MB)."
            put(uid, "split", min(size, MAX_UPLOAD))
    elif key == "mode":
        if value.lower() not in ("media", "document", "doc"):
            return "❌ Mode must be <code>media</code> or <code>document</code>"
        put(uid, "as_doc", value.lower() != "media")
    elif key in ("equal", "equalsplits", "mediainfo"):
        if value.lower() not in ("on", "off", "true", "false", "1", "0"):
            return "❌ Use <code>on</code> or <code>off</code>"
        put(uid, "mediainfo" if key == "mediainfo" else "equal", value.lower() in ("on", "true", "1"))
    else:
        return f"❌ Unknown key. Available: <code>{KEYS_HELP}</code>"
    return f"✅ <b>{_e(key)}</b> updated. Open /us to review."
