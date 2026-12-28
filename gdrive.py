"""Google Drive for the bot (no extra packages: plain REST calls with aiohttp).

* Download: file / folder links, public or private (private ones need the user's token.pickle).
* Upload (mirror): resumable upload into a folder, folders are created like on the disk.
* token.pickle / token.json are only *read as data*: the pickle is loaded with a loader that never runs code.
"""
import asyncio
import html
import json
import logging
import mimetypes
import os
import pickle
import re
import time
import urllib.parse

import aiohttp

import utils as U

log = logging.getLogger("leechbot.gdrive")

API = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER = "application/vnd.google-apps.folder"
SHORTCUT = "application/vnd.google-apps.shortcut"
FIELDS = "id,name,mimeType,size,shortcutDetails(targetId,targetMimeType)"
OFFICE = "application/vnd.openxmlformats-officedocument."
EXPORTS = {  # Google Docs files have no bytes: they are exported
    "application/vnd.google-apps.document": (OFFICE + "wordprocessingml.document", ".docx"),
    "application/vnd.google-apps.spreadsheet": (OFFICE + "spreadsheetml.sheet", ".xlsx"),
    "application/vnd.google-apps.presentation": (OFFICE + "presentationml.presentation", ".pptx"),
    "application/vnd.google-apps.drawing": ("application/pdf", ".pdf"),
}
CHUNK = 16 * 1024 * 1024  # upload chunk (must be a multiple of 256 KiB)
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"}


class GDError(RuntimeError):
    """Anything that went wrong with Google Drive (the text is shown to the user)."""


class NoAccess(GDError):
    """The file does not exist for this account / is private: the next way to get in is tried."""


class Cancelled(Exception):
    pass


# ----------------------------------------------------------------- links
_ID = r"([A-Za-z0-9_-]{10,})"


def parse_link(link):
    """(id, is_folder_hint) for a Google Drive / Docs link, or (None, False)."""
    try:
        u = urllib.parse.urlparse(link.strip())
    except ValueError:
        return None, False
    host = (u.hostname or "").lower()
    if host not in ("drive.google.com", "docs.google.com", "drive.usercontent.google.com"):
        return None, False
    if m := re.search(r"/folders/" + _ID, u.path):
        return m.group(1), True
    if m := re.search(r"/(?:file/)?d/" + _ID, u.path):
        return m.group(1), False
    q = urllib.parse.parse_qs(u.query)
    if q.get("id") and re.fullmatch(_ID, q["id"][0]):
        return q["id"][0], "folderview" in u.path or "/folders" in u.path
    return None, False


def is_gdrive(link):
    return parse_link(link)[0] is not None


def folder_id(text):
    """A folder ID typed by the user, or the ID inside a folder link. '' when it is neither."""
    text = (text or "").strip()
    if text.lower() in ("root", "my drive"):
        return "root"
    fid, _ = parse_link(text)
    if fid:
        return fid
    return text if re.fullmatch(_ID, text) else ""


def file_url(fid):
    return f"https://drive.google.com/file/d/{fid}/view"


def folder_url(fid):
    return f"https://drive.google.com/drive/folders/{fid}"


# ----------------------------------------------------------------- token.pickle / token.json
class _Any:
    """Stands in for every class inside a pickle: nothing from the file is ever executed."""

    def __init__(self, *a, **k):
        self.state = None

    def __setstate__(self, state):
        self.state = state


class _SafeLoader(pickle.Unpickler):
    def find_class(self, module, name):
        return _Any


def _flat(state):
    if isinstance(state, tuple) and state and isinstance(state[0], dict):
        state = state[0]
    return {str(k).lstrip("_"): v for k, v in state.items()} if isinstance(state, dict) else {}


def parse_token(blob):
    """token.pickle / token.json bytes -> dict(refresh_token, client_id, client_secret, token_uri, token).
    Raises ValueError when the file is not a usable Google token."""
    info = None
    try:
        data = json.loads(blob.decode("utf-8"))
        if isinstance(data, dict):
            info = data
    except (UnicodeDecodeError, ValueError):
        pass
    if info is None:
        try:
            obj = _SafeLoader(__import__("io").BytesIO(blob)).load()
        except Exception as e:  # noqa: BLE001
            raise ValueError("this is not a token.pickle or token.json file") from e
        info = _flat(getattr(obj, "state", None))
    info = {k.lstrip("_"): v for k, v in info.items()}
    out = {
        "token": info.get("token") or info.get("access_token") or "",
        "refresh_token": info.get("refresh_token") or "",
        "client_id": info.get("client_id") or "",
        "client_secret": info.get("client_secret") or "",
        "token_uri": info.get("token_uri") or "https://oauth2.googleapis.com/token",
    }
    if not (out["refresh_token"] and out["client_id"] and out["client_secret"]) and not out["token"]:
        raise ValueError("no refresh token inside this file (create it again with the Drive scope)")
    return out


class Token:
    """OAuth access token that refreshes itself."""

    def __init__(self, blob, label="token"):
        self.info = parse_token(blob)
        self.label = label
        self.access = self.info["token"]
        self.exp = time.time() + 30 if self.access else 0  # an unknown token is refreshed before the first use
        self.lock = asyncio.Lock()

    async def get(self, ses, force=False):
        async with self.lock:
            if not force and self.access and time.time() < self.exp:
                return self.access
            i = self.info
            if not i["refresh_token"]:
                return self.access
            data = {
                "grant_type": "refresh_token", "refresh_token": i["refresh_token"],
                "client_id": i["client_id"], "client_secret": i["client_secret"],
            }
            async with ses.post(i["token_uri"], data=data) as r:
                body = await r.json(content_type=None)
                if r.status != 200 or "access_token" not in body:
                    why = body.get("error_description") or body.get("error") or r.status
                    raise GDError(f"Your Google token was rejected ({why}). Create a new token.pickle and send it again.")
                self.access = body["access_token"]
                self.exp = time.time() + int(body.get("expires_in", 3600)) - 120
            return self.access


def new_session():
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=120))


async def _error_text(r):
    try:
        body = await r.json(content_type=None)
        err = body.get("error", {})
        if isinstance(err, dict):
            reasons = [e.get("reason", "") for e in err.get("errors", []) if isinstance(e, dict)]
            return err.get("message") or str(r.status), reasons
        return str(err), []
    except Exception:  # noqa: BLE001
        return f"HTTP {r.status}", []


async def api(ses, tok, method, url, *, params=None, json_body=None, headers=None, data=None, ok=(200,)):
    """One authorised call with refresh-on-401 and back-off on rate limits. Returns the response JSON."""
    delay = 2
    for attempt in range(6):
        h = dict(headers or {})
        h["Authorization"] = "Bearer " + await tok.get(ses)
        try:
            async with ses.request(method, url, params=params, json=json_body, headers=h, data=data) as r:
                if r.status in ok:
                    return await r.json(content_type=None) if r.content_type == "application/json" else {}
                msg, reasons = await _error_text(r)
                if r.status == 401:
                    await tok.get(ses, force=True)
                    if attempt < 2:
                        continue
                    raise NoAccess("Google rejected the token (401). Send a fresh token.pickle.")
                if r.status in (403, 429) and any("ateLimit" in x or "quota" in x.lower() for x in reasons):
                    if "dailyLimit" in " ".join(reasons) or "storageQuota" in " ".join(reasons):
                        raise GDError(f"Google Drive: {msg}")
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 30)
                    continue
                if r.status in (403, 404):
                    raise NoAccess(f"{msg} (HTTP {r.status})")
                if r.status >= 500:
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 30)
                    continue
                raise GDError(f"Google Drive: {msg} (HTTP {r.status})")
        except (aiohttp.ClientError, asyncio.TimeoutError):
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)
    raise GDError("Google Drive did not answer (network error). Try again later.")


# ----------------------------------------------------------------- read: metadata / folders
async def meta(ses, tok, fid):
    m = await api(ses, tok, "GET", f"{API}/files/{fid}", params={"fields": FIELDS, "supportsAllDrives": "true"})
    if m.get("mimeType") == SHORTCUT and m.get("shortcutDetails"):  # follow the shortcut to the real file
        m = await api(
            ses, tok, "GET", f"{API}/files/{m['shortcutDetails']['targetId']}",
            params={"fields": FIELDS, "supportsAllDrives": "true"},
        )
    return m


async def list_folder(ses, tok, fid):
    items, page = [], None
    while True:
        params = {
            "q": f"'{fid}' in parents and trashed=false", "fields": f"nextPageToken,files({FIELDS})",
            "pageSize": "1000", "supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
        }
        if page:
            params["pageToken"] = page
        r = await api(ses, tok, "GET", f"{API}/files", params=params)
        items += r.get("files", [])
        page = r.get("nextPageToken")
        if not page:
            return items


async def walk(ses, tok, item, rel="", depth=0):
    """Every file below ``item`` as dicts (id, rel path, size, mime). Folders are followed, shortcuts resolved."""
    if item.get("mimeType") == SHORTCUT and item.get("shortcutDetails"):
        item = await meta(ses, tok, item["shortcutDetails"]["targetId"])
    name = U.safe_filename(item["name"])
    if item["mimeType"] != FOLDER:
        return [{"id": item["id"], "rel": os.path.join(rel, name), "size": int(item.get("size") or 0), "mime": item["mimeType"]}]
    if depth > 30:
        return []
    out = []
    for child in await list_folder(ses, tok, item["id"]):
        out += await walk(ses, tok, child, os.path.join(rel, name), depth + 1)
    return out


def export_of(mime):
    return EXPORTS.get(mime)


# ----------------------------------------------------------------- download
class Meter:
    """Progress + smoothed speed written into the task."""

    def __init__(self, t, check=None):
        self.t, self.check = t, check
        t.done = t.speed = t._c = 0
        t._t = time.time()

    def add(self, n):
        t = self.t
        if t.cancel:
            raise Cancelled
        t.done += n
        now = time.time()
        if now - t._t >= 0.7:
            inst = max((t.done - t._c) / (now - t._t), 0)
            t.speed = inst if not t.speed else t.speed * 0.7 + inst * 0.3
            t._c, t._t = t.done, now


async def _stream(ses, url, params, headers, dest, meter, resume=True, tok=None):
    for attempt in range(5):
        have = os.path.getsize(dest) if resume and os.path.exists(dest) else 0
        h = dict(headers)
        if tok is not None:
            h["Authorization"] = "Bearer " + await tok.get(ses)
        if have:
            h["Range"] = f"bytes={have}-"
        try:
            async with ses.get(url, params=params, headers=h) as r:
                if r.status == 416:  # nothing left to fetch
                    return
                if r.status not in (200, 206):
                    msg, reasons = await _error_text(r)
                    if "cannotDownloadAbusiveFile" in reasons and params is not None and "acknowledgeAbuse" not in params:
                        params = {**params, "acknowledgeAbuse": "true"}
                        continue
                    if r.status in (401, 403, 404):
                        raise NoAccess(f"{msg} (HTTP {r.status})")
                    raise GDError(f"Google Drive: {msg} (HTTP {r.status})")
                if (r.headers.get("Content-Type") or "").lower().startswith("text/html"):
                    raise NoAccess("Google returned a web page instead of the file (private file or quota exceeded).")
                mode = "ab"
                if have and r.status == 200:  # the server ignored Range: start again
                    mode, have = "wb", 0
                    meter.t.done = max(meter.t.done - os.path.getsize(dest), 0)
                with open(dest, mode) as fh:
                    async for chunk in r.content.iter_chunked(1024 * 1024):
                        await asyncio.to_thread(fh.write, chunk)  # never block the bot on a slow disk
                        meter.add(len(chunk))
                return
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            log.warning("gdrive download interrupted (%r), retry %d", e, attempt + 1)
            await asyncio.sleep(3 * (attempt + 1))
    raise GDError("Google Drive download kept failing (network). Try again later.")


async def download(t, tok, fid, hint, check=None):
    """Download a file or folder with an account token into ``t.dir``. Sets t.name / t.total."""
    async with new_session() as ses:
        item = await meta(ses, tok, fid)
        t.name = U.safe_filename(item["name"])  # shown at once, listing a big folder takes a while
        files = await walk(ses, tok, item)
        if not files:
            raise GDError("This Google Drive folder is empty.")
        total = sum(f["size"] for f in files)
        t.total = total
        if check:
            check(total)
        top = U.safe_filename(item["name"])
        single = len(files) == 1 and item["mimeType"] != FOLDER
        t.name = top
        meter = Meter(t)
        for f in files:
            rel = f["rel"]
            exp = export_of(f["mime"])
            if single and t.new_name and not t.extract and not t.zip:  # -n: the file is saved under your name
                rel = U.safe_filename(U.named(t.new_name, os.path.splitext(rel)[1] or (exp[1] if exp else "")))
                t.name = rel
            elif exp and not rel.lower().endswith(exp[1]):
                rel += exp[1]
            dest = os.path.join(t.dir, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            if exp:
                if os.path.exists(dest):
                    os.remove(dest)
                url, params, resume = f"{API}/files/{f['id']}/export", {"mimeType": exp[0]}, False
            else:
                url, params, resume = f"{API}/files/{f['id']}", {"alt": "media", "supportsAllDrives": "true"}, True
            await _stream(ses, url, params, UA, dest, meter, resume=resume, tok=tok)
        t.done = max(t.done, t.total)


PUBLIC_DL = "https://drive.usercontent.google.com/download"


async def _public_get(ses, t, fid, dest_dir, hint_name, meter, check, total_box):
    """One public file without any account into dest_dir. Returns the saved path."""
    params = {"id": fid, "export": "download", "confirm": "t"}
    async with ses.get(PUBLIC_DL, params=params, headers=UA) as r:
        ctype = (r.headers.get("Content-Type") or "").lower()
        if r.status != 200 or ctype.startswith("text/html"):
            raise NoAccess("This Google Drive link is private, or its download quota is exceeded.")
        cd = r.headers.get("Content-Disposition") or ""
        m = re.search(r"filename\*\s*=\s*[^']*'[^']*'([^;]+)", cd, re.I) or re.search(r'filename="([^"]+)"', cd, re.I)
        name = urllib.parse.unquote(m.group(1)) if m else (hint_name or fid)
        name = U.safe_filename(os.path.basename(name))
        if dest_dir == t.dir:
            t.name = name  # single file: the real name is shown from the first second
        length = int(r.headers.get("Content-Length") or 0)
        total_box[0] += length
        t.total = max(t.total or 0, total_box[0])
        if check:
            check(total_box[0])
        os.makedirs(dest_dir, exist_ok=True)
        path = os.path.join(dest_dir, name)
        with open(path, "wb") as fh:
            async for chunk in r.content.iter_chunked(1024 * 1024):
                await asyncio.to_thread(fh.write, chunk)
                meter.add(len(chunk))
    return path


async def download_public(t, fid, check=None):
    """A public *file* link without any account."""
    async with new_session() as ses:
        meter = Meter(t)
        box = [0]
        path = await _public_get(ses, t, fid, t.dir, "", meter, check, box)
        name = os.path.basename(path)
        if t.new_name and not t.extract and not t.zip:
            new = U.safe_filename(U.named(t.new_name, os.path.splitext(name)[1]))
            os.replace(path, os.path.join(t.dir, new))
            name = new
        t.name = name
        t.done = max(t.done, t.total)


BAD_TITLES = ("google drive", "sign in", "sign-in", "google drive: sign-in", "google accounts", "google docs", "error", "")


def _clean_title(raw):
    name = html.unescape(raw or "").strip()
    name = re.sub(r"\s*-\s*Google Drive\s*$", "", name).strip()
    return "" if name.lower() in BAD_TITLES or "sign-in" in name.lower() or "sign in" in name.lower() else name


BROWSER = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _page_name(page):
    """Folder / file name out of a Drive page: og:title first, then <title>."""
    for pat in (r'<meta[^>]+property="og:title"[^>]+content="([^"]*)"', r'<meta[^>]+content="([^"]*)"[^>]+property="og:title"',
                r"<title>(.*?)</title>"):
        m = re.search(pat, page, re.S)
        name = _clean_title(m.group(1)) if m else ""
        if name:
            return name
    return ""


async def public_title(ses, fid):
    """Name of a public folder, '' when it cannot be read (never a Google 'Sign-in' page title)."""
    for url, params in ((folder_url(fid), None), ("https://drive.google.com/embeddedfolderview", {"id": fid}),
                        (folder_url(fid) + "?usp=sharing", None)):
        try:
            async with ses.get(url, params=params, headers=BROWSER) as r:
                if r.status != 200:
                    continue
                page = await r.text(errors="replace")
        except (aiohttp.ClientError, asyncio.TimeoutError):
            continue
        name = _page_name(page)
        if name:
            return name
    return ""


def token_from_conf(conf, remote):
    """A Token built from the OAuth login inside an rclone.conf Drive remote (None when it has none)."""
    import configparser

    cp = configparser.RawConfigParser(strict=False)
    try:
        cp.read(conf, encoding="utf-8")
        sec = cp[remote]
        tk = json.loads(sec.get("token", ""))
    except (configparser.Error, KeyError, ValueError, OSError):
        return None
    if not isinstance(tk, dict) or not tk.get("refresh_token"):
        return None
    blob = json.dumps({
        "token": tk.get("access_token", ""), "refresh_token": tk["refresh_token"],
        # rclone's own public client when the remote has none of its own
        "client_id": sec.get("client_id") or "202264815644.apps.googleusercontent.com",
        "client_secret": sec.get("client_secret") or "X4Z3ca8xfWDb1Voo-F9a7ZxJ",
    }).encode()
    try:
        return Token(blob, "rclone")
    except ValueError:
        return None


async def real_name(fid, tokens=(), confs=()):
    """The real Drive name of a file / folder: your token.pickle, your rclone login, then the public page. '' if unknown."""
    async with new_session() as ses:
        toks = []
        for label, path in tokens:
            try:
                with open(path, "rb") as fh:
                    toks.append(Token(fh.read(), label))
            except (OSError, ValueError):
                pass
        for conf, remote in confs:
            tk = token_from_conf(conf, remote)
            if tk:
                toks.append(tk)
        for tk in toks:
            try:
                return (await asyncio.wait_for(meta(ses, tk, fid), 25))["name"]
            except Exception:  # noqa: BLE001
                continue
        try:
            return await asyncio.wait_for(public_title(ses, fid), 25)
        except Exception:  # noqa: BLE001
            return ""


async def public_list(ses, fid):
    """[(id, name, is_folder)] of a public folder (the page Google builds for 'embed folder')."""
    async with ses.get("https://drive.google.com/embeddedfolderview", params={"id": fid}, headers=UA) as r:
        if r.status != 200:
            raise NoAccess("This Google Drive folder is private or does not exist.")
        page = await r.text(errors="replace")
    out = []
    blocks = re.split(r'<div class="flip-entry"', page)[1:]
    for b in blocks:
        mid = re.search(r'id="entry-([A-Za-z0-9_-]+)"', b)
        if not mid:
            continue
        title = re.search(r'class="flip-entry-title">([^<]*)<', b)
        out.append((mid.group(1), html.unescape(title.group(1)).strip() if title else mid.group(1), "/folders/" in b))
    return out


async def public_walk(ses, fid, rel="", depth=0):
    files = []
    for cid, name, is_folder in await public_list(ses, fid):
        name = U.safe_filename(name)
        if is_folder:
            if depth < 15:
                files += await public_walk(ses, cid, os.path.join(rel, name), depth + 1)
        else:
            files.append((cid, rel, name))
    return files


async def download_public_folder(t, fid, check=None, name_hint=""):
    """A public folder without any account."""
    async with new_session() as ses:
        top = U.safe_filename(name_hint or await public_title(ses, fid) or f"GDrive_{fid[:8]}")
        t.name = top  # the folder name is shown at once
        files = await public_walk(ses, fid)
        if not files:
            raise NoAccess("This Google Drive folder is private, empty, or too big to list without an account.")
        meter = Meter(t)
        box = [0]
        for cid, rel, name in files:
            if t.cancel:
                raise Cancelled
            await _public_get(ses, t, cid, os.path.join(t.dir, top, rel), name, meter, check, box)
        t.done = max(t.done, t.total)


# ----------------------------------------------------------------- upload (mirror)
async def make_folder(ses, tok, name, parent):
    r = await api(
        ses, tok, "POST", f"{API}/files", params={"supportsAllDrives": "true", "fields": "id"},
        json_body={"name": name, "mimeType": FOLDER, "parents": [parent]},
    )
    return r["id"]


async def upload_file(ses, tok, path, name, parent, meter):
    size = os.path.getsize(path)
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    delay = 3
    for attempt in range(4):
        start = meter.t.done
        try:
            h = {
                "Authorization": "Bearer " + await tok.get(ses), "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(size),
            }
            async with ses.post(
                UPLOAD, params={"uploadType": "resumable", "supportsAllDrives": "true", "fields": "id"},
                json={"name": name, "parents": [parent]}, headers=h,
            ) as r:
                if r.status != 200:
                    msg, _ = await _error_text(r)
                    if r.status in (401, 403, 404):
                        raise GDError(f"Google Drive refused the upload: {msg}. Check the GDrive ID and the token.")
                    raise RuntimeError(f"start HTTP {r.status}: {msg}")
                session = r.headers["Location"]
            sent = 0
            with open(path, "rb") as fh:
                while True:
                    chunk = fh.read(CHUNK)
                    end = sent + len(chunk)
                    if size == 0:
                        rng = "bytes */0"
                    else:
                        rng = f"bytes {sent}-{end - 1}/{size}"
                    async with ses.put(
                        session, data=chunk, headers={"Content-Range": rng, "Content-Length": str(len(chunk))}
                    ) as r:
                        if r.status in (200, 201):
                            body = await r.json(content_type=None)
                            meter.add(len(chunk))
                            return body["id"]
                        if r.status != 308:
                            msg, _ = await _error_text(r)
                            raise RuntimeError(f"upload HTTP {r.status}: {msg}")
                    meter.add(len(chunk))
                    sent = end
        except (GDError, Cancelled):
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("gdrive upload retry %d for %s: %r", attempt + 1, name, e)
            meter.t.done = start  # the file starts again
            await asyncio.sleep(delay)
            delay *= 2
    raise GDError(f"Google Drive upload of {name} failed after several tries.")


async def upload(t, tok, files, parent):
    """Upload ``files`` (absolute paths) below folder id ``parent``. Returns ([(name, url)], main_url).
    One file -> its link. Several files / folders -> one wrapper folder with the task name."""
    base = os.path.commonpath([os.path.dirname(f) for f in files]) if files else t.dir
    t.total = sum(os.path.getsize(f) for f in files)
    meter = Meter(t)
    out = []
    async with new_session() as ses:
        top = parent
        wrapper = None
        if len(files) > 1:
            wrapper = await make_folder(ses, tok, U.safe_filename(t.final_name or t.name or "Mirror")[:120], parent)
            top = wrapper
        cache = {"": top}
        for i, f in enumerate(files, 1):
            rel = os.path.relpath(f, base)
            parts = rel.split(os.sep)
            cur = ""
            for part in parts[:-1]:  # folders of the disk are created on Drive
                key = os.path.join(cur, part)
                if key not in cache:
                    cache[key] = await make_folder(ses, tok, part, cache[cur])
                cur = key
            t.name = parts[-1]
            t.status = f"Upload ({i}/{len(files)})" if len(files) > 1 else "Upload"
            fid = await upload_file(ses, tok, f, parts[-1], cache[cur], meter)
            out.append((parts[-1], file_url(fid)))
            try:
                os.remove(f)  # free the disk as soon as the file is up
            except OSError:
                pass
    main = folder_url(wrapper) if wrapper else out[0][1]
    return out, main
