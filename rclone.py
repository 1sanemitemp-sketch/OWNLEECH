"""rclone support: download from / upload to any remote of the user's own rclone.conf (GDrive, OneDrive, ...)."""
import asyncio
import configparser
import json
import logging
import os
import re
import shutil

import utils as U

log = logging.getLogger("leechbot.rclone")
BIN = shutil.which("rclone")


class RcloneError(RuntimeError):
    pass


class Cancelled(Exception):
    pass


def available():
    return BIN is not None


def remotes(conf):
    """{remote name: type} of an rclone.conf."""
    cp = configparser.RawConfigParser(strict=False)
    try:
        cp.read(conf, encoding="utf-8")
    except (configparser.Error, OSError, UnicodeDecodeError):
        return {}
    return {name: cp[name].get("type", "") for name in cp.sections()}


def drive_remote(conf):
    """First Google Drive remote of a config, or None."""
    for name, kind in remotes(conf).items():
        if kind == "drive":
            return name
    return None


_REF = re.compile(r"^(?P<mrcc>mrcc:)?(?P<remote>[A-Za-z0-9_][A-Za-z0-9_. -]*):(?P<path>.*)$", re.S)


def split_ref(text):
    """'mrcc:gdrive:Movies/a.mkv' -> (True, 'gdrive', 'Movies/a.mkv'); not an rclone reference -> None."""
    text = (text or "").strip()
    if re.match(r"^[a-z][a-z0-9+.-]*://", text, re.I) or text.startswith("magnet:"):
        return None
    m = _REF.match(text)
    if not m:
        return None
    return bool(m.group("mrcc")), m.group("remote"), m.group("path").strip("/")


def ref_text(remote, path):
    return f"{remote}:{path}" if path else f"{remote}:"


async def _run(conf, *args, timeout=120):
    if not BIN:
        raise RcloneError("rclone is not installed in this image (rebuild with the new Dockerfile).")
    p = await asyncio.create_subprocess_exec(
        BIN, "--config", conf, *args, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        raise RcloneError("rclone did not answer in time")
    return p.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def _err(text):
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    pick = [x for x in lines if "error" in x.lower() or "failed" in x.lower()] or lines
    if not pick:
        return "unknown error"
    msg = re.sub(r"^\d{4}/\d\d/\d\d \d\d:\d\d:\d\d\s+(ERROR|NOTICE|INFO)\s*:\s*", "", pick[-1])
    return msg[:300]


async def stat(conf, ref):
    """lsjson --stat of a path: dict, or None when it does not exist."""
    rc, out, err = await _run(conf, "lsjson", "--stat", ref)
    if rc != 0:
        if "not found" in err.lower():
            return None
        raise RcloneError(_err(err))
    try:
        return json.loads(out)
    except ValueError:
        return None


async def size(conf, ref):
    try:
        rc, out, _ = await _run(conf, "size", "--json", ref, timeout=300)
    except RcloneError:
        return 0
    if rc != 0:
        return 0
    try:
        return int(json.loads(out).get("bytes", 0))
    except (ValueError, TypeError):
        return 0


def dir_bytes(path):
    total = 0
    for root, _, names in os.walk(path):
        for n in names:
            try:
                total += os.path.getsize(os.path.join(root, n))
            except OSError:
                pass
    return total


async def _follow(t, proc, folder, meter):
    """Follow a running rclone download by the size of the folder it writes to. Returns its stderr text."""
    err_task = asyncio.ensure_future(proc.stderr.read())
    last = 0
    try:
        while proc.returncode is None:
            if t.cancel:
                proc.terminate()
                await proc.wait()
                raise Cancelled
            now = dir_bytes(folder)
            if now > last:
                meter.add(now - last)
                last = now
            try:
                await asyncio.wait_for(asyncio.shield(proc.wait()), 1)
            except asyncio.TimeoutError:
                pass
    except BaseException:
        if proc.returncode is None:
            proc.kill()
        err_task.cancel()
        raise
    now = dir_bytes(folder)
    if now > last:
        meter.add(now - last)
    return (await err_task).decode("utf-8", "replace")


async def _spawn(conf, *args):
    return await asyncio.create_subprocess_exec(
        BIN, "--config", conf, *args, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )


async def download(t, conf, ref, meter, check=None):
    """Copy ``ref`` (a file or a folder of a remote) into the task folder."""
    info = await stat(conf, ref)
    if info is None:
        raise RcloneError("Path not found on the remote.")
    name = U.safe_filename(info.get("Name") or ref.split(":", 1)[0])
    is_dir = bool(info.get("IsDir"))
    total = await size(conf, ref) if is_dir else int(info.get("Size") or 0)
    t.total = max(total, 0)
    if check and t.total:
        check(t.total)
    os.makedirs(t.dir, exist_ok=True)
    t.name = name
    p = await _spawn(conf, "copy", ref, os.path.join(t.dir, name) if is_dir else t.dir,
                     "--transfers", "4", "--checkers", "8", "--retries", "3")
    err = await _follow(t, p, t.dir, meter)
    if p.returncode != 0:
        raise RcloneError(_err(err))
    t.done = max(t.done, t.total)
    if not is_dir and t.new_name and not t.extract and not t.zip:  # -n: the file gets your name
        src = os.path.join(t.dir, name)
        new = U.safe_filename(U.named(t.new_name, os.path.splitext(name)[1]))
        if os.path.exists(src) and new != name:
            os.replace(src, os.path.join(t.dir, new))
        t.name = new


async def gd_download(t, conf, remote, fid, meter, check=None):
    """A private Google Drive link through the user's own drive remote (folder first, then a single file)."""
    folder = f"{remote},root_folder_id={fid}:"
    os.makedirs(t.dir, exist_ok=True)
    rc, _, _ = await _run(conf, "lsjson", "--max-depth", "1", folder)
    t.name = t.name or f"GDrive {fid[:8]}"
    if rc == 0:  # a folder
        t.total = await size(conf, folder)
        if check and t.total:
            check(t.total)
        p = await _spawn(conf, "copy", folder, os.path.join(t.dir, t.name), "--transfers", "4", "--retries", "3")
    else:  # a single file: copy by id
        p = await _spawn(conf, "backend", "copyid", f"{remote}:", fid, t.dir + "/")
    err = await _follow(t, p, t.dir, meter)
    if p.returncode != 0:
        raise RcloneError(_err(err))
    files = [os.path.join(r, n) for r, _, ns in os.walk(t.dir) for n in ns]
    if not files:
        raise RcloneError("Nothing was copied: your rclone drive has no access to this link.")
    t.total = max(t.total, sum(os.path.getsize(f) for f in files))
    t.done = t.total
    if len(files) == 1:
        t.name = os.path.basename(files[0])


async def link(conf, ref):
    """Public link of a path (Drive, OneDrive, Dropbox ...). '' when the remote cannot make links."""
    try:
        rc, out, _ = await _run(conf, "link", ref, timeout=60)
    except RcloneError:
        return ""
    return out.strip().splitlines()[0] if rc == 0 and out.strip() else ""


async def upload(t, conf, files, remote, path, meter):
    """Upload files below remote:path. One file -> that file; several -> a wrapper folder named like the task.
    Returns ([(name, ref)], main_ref)."""
    base = os.path.commonpath([os.path.dirname(f) for f in files]) if files else t.dir
    t.total = sum(os.path.getsize(f) for f in files)
    wrapper = len(files) > 1
    root = path
    if wrapper:
        root = f"{path}/{U.safe_filename(t.final_name or t.name or 'Mirror')[:120]}".strip("/")
    out = []
    for i, f in enumerate(files, 1):
        rel = os.path.relpath(f, base).replace(os.sep, "/")
        target = ref_text(remote, f"{root}/{rel}".strip("/"))
        t.name = os.path.basename(f)
        t.status = f"Upload ({i}/{len(files)})" if wrapper else "Upload"
        p = await asyncio.create_subprocess_exec(
            BIN, "--config", conf, "copyto", f, target, "--use-json-log", "--stats", "1s",
            "--stats-log-level", "NOTICE", "--retries", "3", stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        last, tail = 0, []

        async def pump():
            nonlocal last
            async for raw in p.stderr:
                line = raw.decode("utf-8", "replace").strip()
                try:
                    obj = json.loads(line)
                except ValueError:
                    tail.append(line)
                    continue
                st = obj.get("stats") if isinstance(obj, dict) else None
                if isinstance(st, dict) and st.get("bytes") is not None:
                    n = int(st["bytes"])
                    if n > last:
                        meter.add(n - last)
                        last = n
                elif isinstance(obj, dict) and obj.get("level") in ("error", "critical"):
                    tail.append(obj.get("msg", ""))

        pump_task = asyncio.ensure_future(pump())
        try:
            while p.returncode is None:
                if t.cancel:
                    p.terminate()
                    await p.wait()
                    raise Cancelled
                try:
                    await asyncio.wait_for(asyncio.shield(p.wait()), 1)
                except asyncio.TimeoutError:
                    pass
        except BaseException:
            if p.returncode is None:
                p.kill()
            raise
        finally:
            await asyncio.gather(pump_task, return_exceptions=True)
        if p.returncode != 0:
            raise RcloneError(_err("\n".join(tail)) if tail else "rclone upload failed")
        if last < os.path.getsize(f):
            meter.add(os.path.getsize(f) - last)
        out.append((os.path.basename(f), target))
        try:
            os.remove(f)  # free the disk as soon as the file is up
        except OSError:
            pass
    return out, (ref_text(remote, root) if wrapper else out[0][1])
