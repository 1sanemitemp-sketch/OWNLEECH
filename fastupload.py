"""Multi-session parallel uploader.

The stock Pyrogram uploader pushes a file through 3 MTProto connections. This module replaces
``Client.save_file`` for big files with a version that opens several more connections (default 8)
and keeps many 512 KB parts in flight at the same time. Everything else (send_video,
send_document, captions, thumbnails ...) keeps using the normal library methods.

Safety net: if the fast path fails for any reason other than a user cancel, the original library
uploader is used for that file, so an upload never fails just because of this optimisation.
"""
import asyncio
import contextlib
import inspect
import logging
import math
import os
import random
import time
from importlib import import_module
from pathlib import PurePath

import config as C
from compat import StopTransmission, errors, raw, tg

log = logging.getLogger("leechbot.fastupload")

def _invoke_kw(session_cls):
    """Fewer, shorter library retries per part (only when this library version supports it)."""
    try:
        params = inspect.signature(session_cls.invoke).parameters
    except (TypeError, ValueError):
        return {}
    kw = {}
    if "retries" in params:
        kw["retries"] = 2
    if "timeout" in params:
        kw["timeout"] = 15
    return kw


INVOKE_KW = {}

PART_SIZE = 512 * 1024
BIG_FILE = 10 * 1024 * 1024
MAX_FILE = 4000 * 1024 * 1024
RETRIES = 5

REQUEST_TIMEOUT = 45  # seconds for one part, including library retries

STATS = {"fast": 0, "fallback": 0}
INFLIGHT = {"sem": None}


def inflight():
    """One cap for ALL uploads together: Telegram answers too many parallel parts with FloodWait."""
    if INFLIGHT["sem"] is None:
        INFLIGHT["sem"] = asyncio.Semaphore(C.UPLOAD_SESSIONS * C.UPLOAD_WORKERS)
    return INFLIGHT["sem"]


class SessionPool:
    """Started upload connections are kept for a while and shared by all uploads (no start-up cost per file)."""

    IDLE = 120

    def __init__(self):
        self.sessions, self.users, self.lock, self.timer = [], 0, None, None

    async def acquire(self, client, session_cls, n):
        if self.lock is None:
            self.lock = asyncio.Lock()
        async with self.lock:
            if self.timer:
                self.timer.cancel()
                self.timer = None
            if len(self.sessions) < n:
                dc_id = await client.storage.dc_id()
                auth_key = await client.storage.auth_key()
                test_mode = await client.storage.test_mode()
                fresh = [session_cls(client, dc_id, auth_key, test_mode, is_media=True) for _ in range(n - len(self.sessions))]
                async def start(s):
                    await asyncio.wait_for(s.start(), 25)  # the library alone would retry for minutes

                results = await asyncio.gather(*(start(s) for s in fresh), return_exceptions=True)
                ok = [s for s, r in zip(fresh, results) if not isinstance(r, BaseException)]
                bad = [r for r in results if isinstance(r, BaseException)]
                for s, r in zip(fresh, results):
                    if isinstance(r, BaseException):
                        asyncio.ensure_future(s.stop())
                if not ok and not self.sessions:
                    raise bad[0]
                if bad:  # work with the connections that did start; try to add the rest later
                    log.warning("only %s of %s upload connections started (%r)", len(ok), len(fresh), bad[0])
                self.sessions += ok
            self.users += 1
            return list(self.sessions)

    async def release(self):
        self.users = max(0, self.users - 1)
        if self.users == 0 and self.sessions:
            loop = asyncio.get_running_loop()
            self.timer = loop.call_later(self.IDLE, lambda: asyncio.ensure_future(self._idle_stop()))

    async def _idle_stop(self):
        if self.users == 0:
            await self.drop()

    async def drop(self):
        sessions, self.sessions = self.sessions, []
        await asyncio.gather(*(s.stop() for s in sessions), return_exceptions=True)


POOL = SessionPool()

FORCE = {"until": 0.0}  # while set, every upload uses the library uploader (bot.py sets it when Telegram refuses a fast-uploaded file)


def pause(seconds=300):
    FORCE["until"] = time.monotonic() + seconds


def install(client):
    """Patch ``client.save_file``. Returns True when the fast uploader is active."""
    if not C.FAST_UPLOAD:
        log.info("Fast uploader disabled (FAST_UPLOAD=0)")
        return False
    try:
        session_cls = import_module(f"{tg.__name__}.session").Session
        original = client.save_file
        INVOKE_KW.update(_invoke_kw(session_cls))
    except Exception as e:  # noqa: BLE001
        log.warning("Fast uploader not installed (%r) - using library uploader", e)
        return False

    state = {"off_until": 0.0}

    async def save_file(path, file_id=None, file_part=0, progress=None, progress_args=(), *args, **kwargs):
        eligible = (
            time.monotonic() >= state["off_until"]
            and time.monotonic() >= FORCE["until"]
            and file_id is None
            and file_part == 0
            and not args
            and not kwargs
            and isinstance(path, (str, PurePath))
            and os.path.isfile(path)
            and BIG_FILE < os.path.getsize(path) <= MAX_FILE
        )
        if not eligible:
            return await original(path, file_id, file_part, progress, progress_args, *args, **kwargs)
        semaphore = getattr(client, "save_file_semaphore", None) or contextlib.nullcontext()
        try:
            async with semaphore:
                result = await _upload(client, session_cls, str(path), progress, progress_args)
            STATS["fast"] += 1
            state["off_until"] = 0.0
            return result
        except (StopTransmission, asyncio.CancelledError):
            raise
        except Exception as e:  # noqa: BLE001
            state["off_until"] = time.monotonic() + 60  # pause the fast path for a minute, never forever
            await POOL.drop()
            STATS["fallback"] += 1
            log.warning("Fast upload failed (%r) - using library uploader for this file", e)
            return await original(path, file_id, file_part, progress, progress_args)

    client.save_file = save_file
    log.info("Fast uploader active: %d connections x %d workers", C.UPLOAD_SESSIONS, C.UPLOAD_WORKERS)
    return True


async def _call_progress(progress, args, done, total):
    res = progress(done, total, *args)
    if asyncio.iscoroutine(res) or isinstance(res, asyncio.Future):
        await res


async def _upload(client, session_cls, path, progress, progress_args):
    size = os.path.getsize(path)
    total_parts = int(math.ceil(size / PART_SIZE))
    rnd = getattr(client, "rnd_id", None)
    file_id = rnd() if callable(rnd) else random.getrandbits(62)

    n_sessions = max(1, min(C.UPLOAD_SESSIONS, total_parts))
    queue = asyncio.Queue(maxsize=n_sessions * C.UPLOAD_WORKERS * 2)
    st = {"done": 0, "error": None, "last": 0.0}
    abort = asyncio.Event()
    loop = asyncio.get_running_loop()

    async def report(force=False):
        if progress is None:
            return
        now = time.monotonic()
        if not force and now - st["last"] < 0.2:
            return
        st["last"] = now
        try:
            await _call_progress(progress, progress_args, min(st["done"], size), size)
        except Exception as e:  # noqa: BLE001 - includes StopTransmission (user cancel)
            if st["error"] is None:
                st["error"] = e
            abort.set()

    async def worker(session):
        while True:
            item = await queue.get()
            if item is None:
                return
            if abort.is_set():
                continue  # keep draining so the producer never blocks
            rpc, nbytes = item
            for attempt in range(1, RETRIES + 1):
                try:
                    async with inflight():
                        # short timeout: a dead connection must free its slot fast, not hold it for minutes
                        await asyncio.wait_for(session.invoke(rpc, **INVOKE_KW), REQUEST_TIMEOUT)
                    break
                except errors.FloodWait as e:
                    await asyncio.sleep(min(getattr(e, "value", 1) + 1, 60))
                except Exception as e:  # noqa: BLE001
                    if attempt == RETRIES:
                        if st["error"] is None:
                            st["error"] = e
                        abort.set()
                        break
                    await asyncio.sleep(min(attempt, 3))
            else:  # all attempts were flood waits
                if st["error"] is None:
                    st["error"] = RuntimeError("Telegram flood wait while uploading")
                abort.set()
            if not abort.is_set():
                st["done"] += nbytes
                await report()

    workers = []
    drained = False
    pool = await POOL.acquire(client, session_cls, n_sessions)
    try:
        workers = [loop.create_task(worker(s)) for s in pool for _ in range(C.UPLOAD_WORKERS)]

        with open(path, "rb") as fp:
            for part in range(total_parts):
                if abort.is_set():
                    break
                chunk = await loop.run_in_executor(None, fp.read, PART_SIZE)
                if not chunk:
                    break
                rpc = raw.functions.upload.SaveBigFilePart(
                    file_id=file_id, file_part=part, file_total_parts=total_parts, bytes=chunk
                )
                await queue.put((rpc, len(chunk)))
        for _ in workers:
            await queue.put(None)
        await asyncio.gather(*workers, return_exceptions=True)
        drained = True
    finally:
        if not drained:  # cancelled / crashed: stop the workers right now, none may stay behind
            abort.set()
            for w in workers:
                w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
        await POOL.release()

    if st["error"] is not None:
        raise st["error"]
    if st["done"] < size:
        raise RuntimeError(f"Upload incomplete ({st['done']}/{size} bytes)")
    await report(force=True)
    if st["error"] is not None:
        raise st["error"]
    return raw.types.InputFileBig(id=file_id, parts=total_parts, name=os.path.basename(path))
