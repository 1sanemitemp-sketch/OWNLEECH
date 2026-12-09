"""Installs rclone and megatools at start-up when the Docker image does not have them (old image / cached build)."""
import asyncio
import io
import logging
import os
import platform
import shutil
import stat
import zipfile

import aiohttp

import rclone as RC

log = logging.getLogger("leechbot.tools")


async def _rclone():
    if RC.available():
        return
    arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower())
    if not arch:
        return
    url = f"https://downloads.rclone.org/rclone-current-linux-{arch}.zip"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as ses:
            async with ses.get(url) as r:
                if r.status != 200:
                    raise RuntimeError(f"HTTP {r.status}")
                data = await r.read()
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            member = next(n for n in z.namelist() if n.endswith("/rclone"))
            dest = "/usr/local/bin/rclone"
            with z.open(member) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
        os.chmod(dest, os.stat(dest).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
        RC.BIN = shutil.which("rclone") or dest
        log.info("rclone installed at start-up (%s)", RC.BIN)
    except Exception as e:  # noqa: BLE001
        log.warning("rclone could not be installed at start-up: %r", e)


async def _megatools():
    if shutil.which("megadl"):
        return
    if os.geteuid() != 0 or not shutil.which("apt-get"):
        return
    try:
        p = await asyncio.create_subprocess_shell(
            "rm -f /etc/apt/sources.list.d/nonfree.list; apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends megatools",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(p.communicate(), 300)
        if p.returncode == 0 and shutil.which("megadl"):
            log.info("megatools installed at start-up")
        else:
            log.warning("megatools could not be installed at start-up: %s", err.decode("utf-8", "replace")[-200:])
    except Exception as e:  # noqa: BLE001
        log.warning("megatools could not be installed at start-up: %r", e)


async def ensure():
    """Runs in the background after the bot started; the bot works while this installs."""
    await asyncio.gather(_rclone(), _megatools())
