"""Optional MongoDB storage (DATABASE_URL). Everything also works without it (local files / volume).

Reads happen once at start-up; writes go through a background thread so the bot never waits for the database.
"""
import logging
import queue
import threading

import hashlib

import config as C

log = logging.getLogger("leechbot.db")
ENABLED = False
_db = None
PART = ""  # per-bot prefix: bots that share one MongoDB keep separate settings (like WZML-X's bot partition)
_q = queue.Queue()
_started = False


def init():
    """Connect once. Returns True when MongoDB is ready."""
    global _db, ENABLED, _started, PART
    if _started or not C.DATABASE_URL:
        return ENABLED
    _started = True
    try:
        import pymongo

        client = pymongo.MongoClient(C.DATABASE_URL, serverSelectionTimeoutMS=8000)
        client.admin.command("ping")
        _db = client.get_default_database(default="leechbot")
        bot_id = C.BOT_TOKEN.split(":", 1)[0]
        PART = "p_" + hashlib.sha256(b"ownleech:" + bot_id.encode()).hexdigest()[:12]
        ENABLED = True
        _migrate_legacy()
        threading.Thread(target=_worker, daemon=True, name="mongo-writer").start()
        log.info("MongoDB connected (database: %s)", _db.name)
    except Exception as e:  # noqa: BLE001
        log.error("MongoDB connection failed - using local files instead: %r", e)
    return ENABLED


def col(name):
    """This bot's own collection: <partition>_<name>."""
    return _db[f"{PART}_{name}"]


def _migrate_legacy():
    """Settings saved before v1.9 lived in shared collections (users / kv / files). Each bot copies them once,
    then every bot keeps its own settings, so two bots on one database no longer show the same panels."""
    try:
        if col("kv").find_one({"_id": "_legacy_copied"}):
            return
        n = 0
        for name in ("kv", "users", "files"):
            old = _db[name]
            for doc in old.find():
                col(name).replace_one({"_id": doc["_id"]}, doc, upsert=True)
                n += 1
        col("kv").replace_one({"_id": "_legacy_copied"}, {"_id": "_legacy_copied", "v": n}, upsert=True)
        log.info("MongoDB: bot partition %s ready (copied %d legacy documents once)", PART, n)
    except Exception as e:  # noqa: BLE001
        log.warning("MongoDB legacy copy skipped: %r", e)


def _worker():
    while True:
        fn, args = _q.get()
        try:
            fn(*args)
        except Exception as e:  # noqa: BLE001
            log.warning("MongoDB write failed: %r", e)
        finally:
            _q.task_done()


def flush(timeout=8):
    """Wait (a little) for pending writes - called on shutdown."""
    if ENABLED:
        t = threading.Thread(target=_q.join, daemon=True)
        t.start()
        t.join(timeout)


# ---- key / value (auth list, bot limits, telegram session ...)
def kv_get(key, default=None):
    if not ENABLED:
        return default
    try:
        doc = col("kv").find_one({"_id": key})
        return doc["v"] if doc else default
    except Exception as e:  # noqa: BLE001
        log.warning("MongoDB read failed: %r", e)
        return default


def kv_set(key, value):
    if ENABLED:
        _q.put((lambda: col("kv").replace_one({"_id": key}, {"_id": key, "v": value}, upsert=True), ()))


def kv_del(key):
    """Delete a key right now (used to drop a stored Telegram login that Telegram no longer accepts)."""
    if not ENABLED:
        return
    try:
        col("kv").delete_one({"_id": key})
    except Exception as e:  # noqa: BLE001
        log.warning("MongoDB delete failed: %r", e)


# ---- users (per-user settings)
def users_all():
    try:
        return {d["_id"]: d["d"] for d in col("users").find()} if ENABLED else {}
    except Exception as e:  # noqa: BLE001
        log.warning("MongoDB read failed: %r", e)
        return {}


def user_set(uid, data):
    if ENABLED:
        _q.put((lambda: col("users").replace_one({"_id": str(uid)}, {"_id": str(uid), "d": data}, upsert=True), ()))


def user_del(uid):
    if ENABLED:
        _q.put((lambda: col("users").delete_one({"_id": str(uid)}), ()))


# ---- small binary files (thumbnails, rclone.conf)
def files_all(kind):
    try:
        return {d["uid"]: bytes(d["b"]) for d in col("files").find({"kind": kind})} if ENABLED else {}
    except Exception as e:  # noqa: BLE001
        log.warning("MongoDB read failed: %r", e)
        return {}


def file_set(kind, uid, blob):
    if ENABLED:
        _id = f"{kind}:{uid}"
        _q.put((lambda: col("files").replace_one({"_id": _id}, {"_id": _id, "kind": kind, "uid": str(uid), "b": blob}, upsert=True), ()))


def file_del(kind, uid):
    if ENABLED:
        _q.put((lambda: col("files").delete_one({"_id": f"{kind}:{uid}"}), ()))
