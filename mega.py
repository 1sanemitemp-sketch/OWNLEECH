"""mega.nz public links (file and folder), without the MEGA SDK.

The name and the size come from the Mega API before anything is downloaded, and the file is fetched in
8 MiB pieces over several connections at the same time (decrypted on the fly), which is what makes it fast.
"""
import asyncio
import base64
import itertools
import json
import logging
import os
import re
import struct

import aiohttp
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import gdrive as G
import utils as U

log = logging.getLogger("leechbot.mega")

API = "https://g.api.mega.co.nz/cs"
SEG = 8 * 1024 * 1024  # download piece (a multiple of 16 bytes: AES-CTR blocks)
CONN = 8  # connections at the same time
ERRORS = {
    -2: "invalid arguments", -9: "the file or folder was not found (deleted or wrong link)",
    -8: "the link has expired", -11: "access denied", -14: "decryption failed (wrong key in the link)",
    -16: "the link was blocked (terms of service violation)",
    -17: "Mega transfer quota exceeded, try again later",
    -18: "the file is temporarily unavailable, try again later",
}
_SEQ = itertools.count(1)
LINK = re.compile(
    r"^https?://(?:www\.)?mega\.(?:nz|co\.nz|io)/(?:"
    r"(?P<kind>file|folder)/(?P<id>[\w-]{8})#(?P<key>[\w-]+)|"
    r"#(?P<old>F?)!(?P<oid>[\w-]{8})!(?P<okey>[\w-]+))",
    re.I,
)


class MegaError(RuntimeError):
    pass


def b64d(s):
    s = s.replace("-", "+").replace("_", "/").replace(",", "")
    return base64.b64decode(s + "=" * (-len(s) % 4))


def parse_link(url):
    """('file' | 'folder', node id, key bytes) or None."""
    m = LINK.match(url.strip())
    if not m:
        return None
    if m.group("kind"):
        return m.group("kind").lower(), m.group("id"), b64d(m.group("key"))
    return ("folder" if m.group("old") else "file"), m.group("oid"), b64d(m.group("okey"))


# ----------------------------------------------------------------- crypto
def _ecb(key, data, decrypt=True):
    c = Cipher(algorithms.AES(key), modes.ECB())
    op = c.decryptor() if decrypt else c.encryptor()
    return op.update(data) + op.finalize()


def _cbc_decrypt(key, data):
    d = Cipher(algorithms.AES(key), modes.CBC(b"\0" * 16)).decryptor()
    return d.update(data) + d.finalize()


def ctr_decrypt(key, nonce8, offset, data):
    """AES-CTR from byte ``offset`` (a multiple of 16) of the file."""
    counter = nonce8 + (offset // 16).to_bytes(8, "big")
    d = Cipher(algorithms.AES(key), modes.CTR(counter)).decryptor()
    return d.update(data) + d.finalize()


def split_key(raw):
    """Node key -> (AES key, CTR nonce). A file key has 32 bytes (xor of both halves), a folder key 16."""
    if len(raw) >= 32:
        a, b = struct.unpack(">4I", raw[:16]), struct.unpack(">4I", raw[16:32])
        return struct.pack(">4I", *(x ^ y for x, y in zip(a, b))), raw[16:24]
    return raw[:16], b""


def attrs(at_b64, key16):
    """Decrypt the attribute block of a node ({"n": name})."""
    raw = b64d(at_b64)
    raw = raw[: len(raw) - len(raw) % 16]
    text = _cbc_decrypt(key16, raw)
    if not text.startswith(b"MEGA"):
        raise MegaError("could not decrypt the file name (wrong key in the link)")
    return json.loads(text[4:].rstrip(b"\0").decode("utf-8", "replace"))


# ----------------------------------------------------------------- API
async def call(ses, req, node=None):
    params = {"id": str(next(_SEQ))}
    if node:
        params["n"] = node
    delay = 1
    for _ in range(6):
        try:
            async with ses.post(API, params=params, json=[req], timeout=aiohttp.ClientTimeout(total=60)) as r:
                data = await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            data = -3
        if isinstance(data, list):
            data = data[0]
        if data == -3:  # EAGAIN: try again
            await asyncio.sleep(delay)
            delay = min(delay * 2, 8)
            continue
        if isinstance(data, int):
            raise MegaError(ERRORS.get(data, f"Mega error {data}"))
        return data
    raise MegaError("Mega did not answer, try again later")


async def file_info(ses, link):
    """{'name', 'size', 'files': [{'h','rel','size','key','nonce'}]} of a public link, nothing downloaded yet."""
    kind, nid, raw = link
    if kind == "file":
        d = await call(ses, {"a": "g", "g": 1, "ssl": 1, "p": nid})
        key, nonce = split_key(raw)
        name = U.safe_filename(attrs(d["at"], key).get("n") or nid)
        size = int(d["s"])
        return {"name": name, "size": size, "folder": False,
                "files": [{"h": nid, "rel": name, "size": size, "key": key, "nonce": nonce, "url": d["g"]}]}
    master = raw[:16]
    d = await call(ses, {"a": "f", "c": 1, "r": 1, "ca": 1}, node=nid)
    nodes = {}
    for n in d.get("f", []):
        try:
            enc = n["k"].split("/")[0].split(":")[-1]
            nk = b"".join(_ecb(master, b64d(enc)[i:i + 16]) for i in range(0, len(b64d(enc)), 16))
            key, nonce = split_key(nk)
            nodes[n["h"]] = {"p": n.get("p"), "t": n.get("t"), "size": int(n.get("s") or 0), "key": key,
                             "nonce": nonce, "name": U.safe_filename(attrs(n["a"], key).get("n") or n["h"])}
        except (KeyError, MegaError, ValueError):
            continue

    def rel(h):
        parts, seen = [], set()
        while h in nodes and h not in seen:
            seen.add(h)
            parts.append(nodes[h]["name"])
            h = nodes[h]["p"]
        return os.path.join(*reversed(parts)) if parts else ""

    files = [{"h": h, "rel": rel(h), "size": n["size"], "key": n["key"], "nonce": n["nonce"], "url": None}
             for h, n in nodes.items() if n["t"] == 0]
    if not files:
        raise MegaError("this Mega folder is empty")
    top = nodes.get(nid, {}).get("name") or U.safe_filename(nid)
    # paths start with the folder name when the root node is part of the list
    return {"name": top, "size": sum(f["size"] for f in files), "folder": True, "files": files, "root": nid}


async def _url_of(ses, f, folder_id):
    if f["url"]:
        return f["url"]
    d = await call(ses, {"a": "g", "g": 1, "ssl": 1, "n": f["h"]}, node=folder_id)
    return d["g"]


# ----------------------------------------------------------------- download
async def _get_file(ses, url, f, dest, meter):
    size = f["size"]
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    with open(dest, "wb") as fh:
        fh.truncate(size)
    if size == 0:
        return
    fd = os.open(dest, os.O_WRONLY)
    queue = asyncio.Queue()
    for off in range(0, size, SEG):
        queue.put_nowait((off, min(SEG, size - off)))

    async def worker():
        while True:
            try:
                off, ln = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            for attempt in range(6):
                added = 0
                try:
                    async with ses.get(f"{url}/{off}-{off + ln - 1}", timeout=aiohttp.ClientTimeout(total=300, sock_read=60)) as r:
                        if r.status == 509:
                            raise MegaError(ERRORS[-17])
                        if r.status != 200:
                            raise aiohttp.ClientError(f"HTTP {r.status}")
                        chunks = []
                        async for part in r.content.iter_chunked(256 * 1024):
                            chunks.append(part)
                            added += len(part)
                            meter.add(len(part))
                    data = b"".join(chunks)
                    if len(data) != ln:
                        raise aiohttp.ClientError("short read")
                    plain = await asyncio.to_thread(ctr_decrypt, f["key"], f["nonce"], off, data)
                    await asyncio.to_thread(os.pwrite, fd, plain, off)
                    break
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    meter.t.done = max(meter.t.done - added, 0)
                    if attempt == 5:
                        raise MegaError("the Mega connection kept failing, try again later")
                    await asyncio.sleep(2 * (attempt + 1))

    tasks = [asyncio.ensure_future(worker()) for _ in range(min(CONN, queue.qsize()))]
    try:
        await asyncio.gather(*tasks)
    finally:
        for tk in tasks:
            tk.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        os.close(fd)


async def info(url):
    """Name and size of a link (for the status message), without downloading."""
    link = parse_link(url)
    if not link:
        raise MegaError("this is not a Mega link")
    async with G.new_session() as ses:
        return await file_info(ses, link)


async def download(t, url, check=None):
    """Download a Mega file / folder into ``t.dir``. Sets t.name and t.total as soon as they are known."""
    link = parse_link(url)
    if not link:
        raise MegaError("this is not a Mega link")
    async with G.new_session() as ses:
        meta = await file_info(ses, link)
        t.name, t.total = meta["name"], meta["size"]
        if check:
            check(t.total)
        meter = G.Meter(t)
        single = not meta["folder"]
        for f in meta["files"]:
            rel = f["rel"]
            if single and t.new_name and not t.extract and not t.zip:  # -n: the file is saved under your name
                ext = os.path.splitext(t.new_name)[1] or os.path.splitext(rel)[1]
                rel = U.safe_filename(t.new_name if os.path.splitext(t.new_name)[1] else t.new_name + ext)
                t.name = rel
            url_ = await _url_of(ses, f, link[1] if meta["folder"] else None)
            await _get_file(ses, url_, f, os.path.join(t.dir, rel), meter)
    t.done = max(t.done, t.total)
