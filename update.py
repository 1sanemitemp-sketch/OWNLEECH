"""Runs before the bot on every start / restart: pulls the newest code from your GitHub repo (like WZML-X).

Needs only the standard library. It never stops the bot: when anything fails the code that is already
in the image is used. Set UPSTREAM_REPO (owner/repo), UPSTREAM_BRANCH, and GITHUB_TOKEN for a private repo.
AUTO_UPDATE=false switches it off.
"""
import hashlib
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)


def log(msg):
    print(f"[update] {msg}", flush=True)


def git(*args, token=""):
    p = subprocess.run(
        ["git", *args], capture_output=True, text=True, timeout=180, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    )
    out = (p.stdout + p.stderr).strip()
    if token:
        out = out.replace(token, "***")
    return p.returncode, out


def file_hash(name):
    try:
        with open(name, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return ""


def version():
    try:
        ns = {}
        with open("version.py", encoding="utf-8") as f:
            exec(f.read(), ns)  # noqa: S102 - our own tiny file
        return ns.get("__version__", "unknown")
    except Exception:  # noqa: BLE001
        return "unknown"


def update(url, branch, token=""):
    """Replace the tracked files with the branch from ``url``. Files that are not in the repo (config.env) stay."""
    before_ver, before_req = version(), file_hash("requirements.txt")
    shutil.rmtree(".git", ignore_errors=True)
    for step in (
        ("init", "-q"),
        ("remote", "add", "origin", url),
        ("fetch", "--depth", "1", "origin", branch, "-q"),
        ("reset", "--hard", "FETCH_HEAD", "-q"),
    ):
        rc, out = git(*step, token=token)
        if rc != 0:
            log(f"git {step[0]} failed: {out[:300]}")
            return False
    after_ver = version()
    log(f"Updated from {branch}: {before_ver} -> {after_ver}")
    if file_hash("requirements.txt") != before_req:
        log("requirements.txt changed: installing packages")
        rc = subprocess.call([sys.executable, "-m", "pip", "install", "--no-cache-dir", "-r", "requirements.txt"])
        if rc != 0:
            log("pip install failed (the old packages are used)")
    return True


def main():
    try:
        import config as C
    except Exception as e:  # noqa: BLE001
        return log(f"config could not be loaded ({e!r}): update skipped")
    if not C.AUTO_UPDATE:
        return log("AUTO_UPDATE is off: update skipped")
    if not C.UPSTREAM_REPO:
        return log("UPSTREAM_REPO is empty: update skipped")
    if shutil.which("git") is None:
        return log("git is not installed: update skipped")
    token = C.GITHUB_TOKEN
    auth = f"{token}@" if token else ""
    update(f"https://{auth}github.com/{C.UPSTREAM_REPO}.git", C.UPSTREAM_BRANCH, token)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001 - the bot must start anyway
        log(f"update failed: {e!r}")
