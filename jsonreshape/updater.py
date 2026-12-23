"""Updates from GitHub Releases, Qt-free (docs/ARCHITECTURE.md §16.3; the questions are in ``gui/updates.py``).

Nothing here runs unless the user allowed it. The only requests are ``GET`` of the latest release of
:data:`REPO` and, for an update the user accepted, of one of its files; nothing about the user, the
files or even the installed version is sent.

The program itself still has no network code (no ``ssl`` / ``socket``, see ``tests/test_static.py``):
the system's ``curl`` does the transfer -- part of Windows 10 1803+ and macOS, usual on Linux -- with the
system's TLS and certificates, HTTPS only, also after a redirect. A download is used only when its size
and SHA-256 are the ones GitHub publishes for the file.

How an installation is updated (:func:`install_kind`):

* ``installer`` (Windows, installed with the setup program): the new setup program runs with ``/SILENT``
  for the same folder and scope (Windows asks for the administrator when it is installed for all users),
  waits for this process to end and starts the new version;
* ``portable`` (the ``.zip`` / ``.tar.gz``): the new version is unpacked into ``app_home()/updates`` and
  started from there with ``--finish-update <job file>``; :func:`finish_update` waits for this process to
  end, swaps the program's own files (the old ones are put back when anything fails) and starts the new
  version;
* ``package`` (pip, a source checkout): only reported, with the ``pip`` command.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .appdirs import app_home
from .errors import JsonReshapeError
from .tasks import CancelToken, Progress
from .tasks import check as check_cancel

log = logging.getLogger(__name__)

__all__ = ["FINISH_OPTION", "Asset", "Release", "check", "cleanup", "download", "finish_update", "install_kind",
           "launch", "newer", "prepare", "take_failure", "update_asset"]

REPO = "Erkinbek/jsonreshape"
API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
PAGE_URL = f"https://github.com/{REPO}/releases"
DOWNLOAD_URL = f"https://github.com/{REPO}/releases/download/"
PIP_COMMAND = "pip install --upgrade jsonreshape"
#: ``jsonreshape-gui --finish-update <job file>``: run by the *new* version, written by the old one, so the
#: job's keys (``pid``, ``target``, ``source``) must keep their meaning.
FINISH_OPTION = "--finish-update"
#: The uninstall key of ``packaging/installer.iss`` (its AppId).
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\{FA95975A-1001-43C5-8BE8-53ADDEF4E518}_is1"

CHECK_TIMEOUT_S = 20
MAX_REPLY_BYTES = 4 << 20
MAX_ASSET_BYTES = 1 << 30
EXIT_WAIT_S = 60.0             # how long the old process may take to end
SWAP_WAIT_S = 30.0             # how long its files may stay locked after that (scanners)
LEFTOVER_AGE_S = 24 * 3600.0
_OLD = ".old-update"
_FAILED = "failed.txt"
_EXE = ".exe" if sys.platform == "win32" else ""


@dataclass(frozen=True)
class Asset:
    name: str
    url: str
    size: int
    sha256: str


@dataclass(frozen=True)
class Release:
    version: str
    notes: str
    page: str
    assets: tuple[Asset, ...] = ()


# ----------------------------------------------------------------------------------
# the check
# ----------------------------------------------------------------------------------
def _version_key(text: str) -> tuple[int, ...] | None:
    """``"0.1.2"`` / ``"v0.1.2"`` -> ``(0, 1, 2)``; ``None`` for anything else (pre-releases)."""
    m = re.fullmatch(r"v?(\d{1,6}(?:\.\d{1,6}){0,4})", text.strip(), re.ASCII)
    if m is None:
        return None
    parts = [int(p) for p in m.group(1).split(".")]
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def newer(version: str, than: str) -> bool:
    a, b = _version_key(version), _version_key(than)
    return a is not None and b is not None and a > b


def _curl_path() -> str:
    if sys.platform == "win32":        # never a curl.exe of the PATH or of the current folder
        path = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", "curl.exe")
    else:
        path = shutil.which("curl", path="/usr/bin:/bin:/usr/local/bin") or ""
    if not path or not os.path.isfile(path):
        raise JsonReshapeError("updates.error.no_curl")
    return path


def _child_env() -> dict[str, str]:
    """The environment for a program that is not part of this frozen build: PyInstaller's library path
    undone (Linux / macOS), its own variables not inherited by another build of the program."""
    env = dict(os.environ)
    if getattr(sys, "frozen", False):
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        for name in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
            original = env.pop(name + "_ORIG", None)
            if original is not None:
                env[name] = original
            elif name in env:
                del env[name]
    return env


def _curl(url: str, target: Path, *, max_bytes: int, max_time: int | None, cancel: CancelToken | None,
          progress: Progress | None = None) -> None:
    """``GET url`` into ``target``; ``updates.error.network`` when it fails."""
    # -q: a .curlrc could turn the certificate check off
    cmd = [_curl_path(), "-q", "--silent", "--show-error", "--fail", "--location", "--proto", "=https",
           "--proto-redir", "=https", "--connect-timeout", "15", "--max-filesize", str(max_bytes),
           "--user-agent", "jsonreshape", "--output", str(target)]
    cmd += ["--max-time", str(max_time)] if max_time else ["--speed-limit", "1", "--speed-time", "60"]
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        proc = subprocess.Popen([*cmd, url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, env=_child_env(), creationflags=flags)
    except OSError as exc:
        raise JsonReshapeError("updates.error.network", detail=str(exc)) from exc
    try:
        while True:
            try:
                _out, err = proc.communicate(timeout=0.2)     # keeps reading stderr between the timeouts
                break
            except subprocess.TimeoutExpired:
                check_cancel(cancel)
                if progress is not None and target.exists():
                    progress.update(target.stat().st_size)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    if proc.returncode:
        detail = err.decode("utf-8", "replace").strip()[:300] or f"curl {proc.returncode}"
        raise JsonReshapeError("updates.error.network", detail=detail)


def _parse_release(data: Any) -> Release | None:
    """The release of an API reply; ``None`` for a draft, a pre-release or a tag that is no version."""
    if not isinstance(data, dict) or not isinstance(data.get("tag_name"), str):
        raise ValueError("not a release")
    tag = data["tag_name"]
    if data.get("draft") or data.get("prerelease") or _version_key(tag) is None:
        return None
    assets = []
    for item in data.get("assets") or []:
        name, url, size, digest = (item.get(k) for k in ("name", "browser_download_url", "size", "digest"))
        if (isinstance(name, str) and re.fullmatch(r"[\w.+-]+", name, re.ASCII) and url == f"{DOWNLOAD_URL}{tag}/{name}"
                and isinstance(size, int) and 0 < size <= MAX_ASSET_BYTES
                and isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest)):
            assets.append(Asset(name, url, size, digest[7:]))
    notes = data.get("body")
    notes = notes if isinstance(notes, str) else ""
    notes = notes.replace("\r\n", "\n").partition("\n## Installation")[0].strip()[:20000]
    return Release(tag.removeprefix("v"), notes, f"{PAGE_URL}/tag/{tag}", tuple(assets))


def check(current: str, cancel: CancelToken | None = None) -> Release | None:
    """The latest release when it is newer than ``current``, else ``None``."""
    folder = _new_folder("check")
    try:
        reply = folder / "latest.json"
        _curl(API_URL, reply, max_bytes=MAX_REPLY_BYTES, max_time=CHECK_TIMEOUT_S, cancel=cancel)
        try:
            release = _parse_release(json.loads(reply.read_bytes()))
        except (OSError, ValueError, AttributeError, RecursionError) as exc:
            raise JsonReshapeError("updates.error.reply") from exc
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    if release is None or not newer(release.version, current):
        return None
    return release


# ----------------------------------------------------------------------------------
# this installation
# ----------------------------------------------------------------------------------
def app_folder() -> Path:
    return Path(sys.executable).resolve().parent


def _installed_scope(folder: Path) -> str | None:
    """``"/CURRENTUSER"`` / ``"/ALLUSERS"`` when the setup program installed ``folder``."""
    if sys.platform != "win32":
        return None
    import winreg

    for root, scope in ((winreg.HKEY_CURRENT_USER, "/CURRENTUSER"), (winreg.HKEY_LOCAL_MACHINE, "/ALLUSERS")):
        try:
            with winreg.OpenKey(root, UNINSTALL_KEY, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
                location = str(winreg.QueryValueEx(key, "InstallLocation")[0])
        except OSError:
            continue
        if location and os.path.normcase(os.path.realpath(location)) == os.path.normcase(os.path.realpath(folder)):
            return scope
    return None


def install_kind() -> str:
    """``"installer"``, ``"portable"`` or ``"package"`` (see the module docstring)."""
    if not getattr(sys, "frozen", False):
        return "package"
    return "installer" if _installed_scope(app_folder()) else "portable"


def update_asset(release: Release, kind: str) -> Asset | None:
    """The file of ``release`` that updates this installation (``None``: only by hand)."""
    import platform

    machine = platform.machine().lower()
    x64 = machine in ("amd64", "x86_64")
    suffix = None
    if kind == "installer":
        suffix = "-setup-x64.exe"
    elif kind == "portable":
        if sys.platform == "win32":
            suffix = "-windows-x64.zip"
        elif sys.platform == "darwin":
            suffix = "-macos-arm64.tar.gz" if machine == "arm64" else None
        elif sys.platform.startswith("linux") and x64:
            suffix = "-linux-x86_64.tar.gz"
    if suffix is None:
        return None
    name = f"jsonreshape-{release.version}{suffix}"
    return next((a for a in release.assets if a.name == name), None)


def _other_processes(folder: Path) -> int:
    """How many other processes run from ``folder`` (another window, a running command); the worker
    processes of this one end with it."""
    import psutil

    own = {os.getpid()}
    try:
        own |= {p.pid for p in psutil.Process().children(recursive=True)}
    except psutil.Error:
        pass
    root = os.path.normcase(os.path.realpath(folder)) + os.sep
    count = 0
    for proc in psutil.process_iter(["pid", "exe"]):
        exe = proc.info["exe"]
        if exe and proc.info["pid"] not in own and os.path.normcase(os.path.realpath(exe)).startswith(root):
            count += 1
    return count


# ----------------------------------------------------------------------------------
# download and preparation
# ----------------------------------------------------------------------------------
def _updates_dir() -> Path:
    path = app_home() / "updates"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _new_folder(prefix: str) -> Path:
    import tempfile

    return Path(tempfile.mkdtemp(prefix=f"{prefix}-", dir=_updates_dir()))


def download(asset: Asset, folder: Path, cancel: CancelToken | None = None, progress: Progress | None = None) -> Path:
    """``asset`` in ``folder``, its size and SHA-256 checked."""
    if progress is not None:
        progress.set_total(asset.size)
    path = folder / asset.name
    _curl(asset.url, path, max_bytes=asset.size, max_time=None, cancel=cancel, progress=progress)
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            check_cancel(cancel)
            digest.update(chunk)
    if path.stat().st_size != asset.size or digest.hexdigest() != asset.sha256:
        raise JsonReshapeError("updates.error.checksum", name=asset.name)
    return path


def _unpack(archive: Path, folder: Path) -> Path:
    """The program folder inside the unpacked release archive."""
    if archive.name.endswith(".zip"):
        import zipfile

        with zipfile.ZipFile(archive) as z:
            z.extractall(folder)            # drops drive letters, absolute paths and ".."
    else:
        import tarfile

        with tarfile.open(archive, "r:gz") as tar:
            tar.extractall(folder, filter="data")
    source = folder / "jsonreshape"
    if not (source / f"jsonreshape-gui{_EXE}").is_file() or not (source / "_internal").is_dir():
        raise JsonReshapeError("updates.error.archive")
    return source


def _check_writable(folder: Path) -> None:
    probe = folder / f".jsonreshape-update-{os.getpid()}.tmp"
    try:
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as exc:
        raise JsonReshapeError("updates.error.not_writable", folder=str(folder)) from exc


def prepare(release: Release, kind: str, cancel: CancelToken | None = None,
            progress: Progress | None = None) -> list[str]:
    """Download and check the update; the command that installs it once this process ends (:func:`launch`)."""
    asset = update_asset(release, kind)
    target = app_folder()
    if asset is None:
        raise JsonReshapeError("updates.error.no_file")
    if kind == "portable":
        _check_writable(target)
    if _other_processes(target):
        raise JsonReshapeError("updates.error.running")
    folder = _new_folder("update")
    try:
        path = download(asset, folder, cancel, progress)
        if kind == "installer":
            scope = _installed_scope(target) or "/CURRENTUSER"
            return [str(path), "/SILENT", "/SP-", "/NORESTART", "/NOCLOSEAPPLICATIONS", scope, f"/DIR={target}",
                    f"/WAITPID={os.getpid()}", "/RELAUNCH=1"]
        source = _unpack(path, folder / "new")
        path.unlink()
        job = folder / "job.json"
        job.write_text(json.dumps({"pid": os.getpid(), "target": str(target), "source": str(source)}), "utf-8")
        return [str(source / f"jsonreshape-gui{_EXE}"), FINISH_OPTION, str(job)]
    except OSError as exc:
        shutil.rmtree(folder, ignore_errors=True)
        raise JsonReshapeError("updates.error.disk", detail=exc.strerror or str(exc)) from exc
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def launch(command: list[str]) -> None:
    """Start ``command`` so that it outlives this process."""
    log.info("starting %s", command)
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    # not in the program's own folder: a current folder cannot be replaced on Windows
    subprocess.Popen(command, cwd=str(_updates_dir()), env=_child_env(), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True, **kwargs)


# ----------------------------------------------------------------------------------
# the second half of a portable update (run by the new version from its temporary folder)
# ----------------------------------------------------------------------------------
def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _rename(source: Path, target: Path, deadline: float) -> None:
    """``os.rename``, tried again while a scanner or the ending process still holds a file."""
    while True:
        try:
            os.rename(source, target)
            return
        except PermissionError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.25)


def _swap(source: Path, target: Path) -> None:
    """Replace the entries of ``target`` that ``source`` has (anything else there is the user's); on an
    error the old ones are put back."""
    deadline = time.monotonic() + SWAP_WAIT_S
    names = sorted(p.name for p in source.iterdir())
    incoming = target / f".new-update-{os.getpid()}"
    moved: list[str] = []
    placed: list[str] = []
    try:
        # the slow copy first: the program is complete at any time but for the renames below
        shutil.copytree(source, incoming, symlinks=True)
        for name in names:
            old = target / name
            if os.path.lexists(old):
                backup = target / (name + _OLD)
                if os.path.lexists(backup):
                    _remove(backup)
                _rename(old, backup, deadline)
                moved.append(name)
            _rename(incoming / name, old, deadline)
            placed.append(name)
    except BaseException:
        for name in reversed(placed):
            _remove(target / name)
        for name in reversed(moved):
            _rename(target / (name + _OLD), target / name, time.monotonic() + SWAP_WAIT_S)
        shutil.rmtree(incoming, ignore_errors=True)
        raise
    shutil.rmtree(incoming, ignore_errors=True)
    for name in moved:
        try:
            _remove(target / (name + _OLD))
        except OSError:                     # still scanned: the next start removes it
            log.warning("could not remove %s", target / (name + _OLD), exc_info=True)


def finish_update(job_file: str) -> int:
    """``--finish-update``: wait for the old version to end, put the new one in its place, start it."""
    import psutil

    job_path = Path(job_file)
    job = json.loads(job_path.read_text("utf-8"))
    target, source = Path(job["target"]), Path(job["source"])
    program = target / f"jsonreshape-gui{_EXE}"
    if not program.is_file() or not (source / program.name).is_file():
        log.error("not an update job: %s", job)
        return 2
    try:
        try:
            old = psutil.Process(int(job["pid"]))
            # (a process id can be used again: only a process of the program is waited for)
            if os.path.normcase(os.path.realpath(old.exe())) == os.path.normcase(os.path.realpath(program)):
                old.wait(EXIT_WAIT_S)
        except psutil.NoSuchProcess:
            pass
        _swap(source, target)
        log.info("updated %s", target)
        code = 0
    except (OSError, psutil.Error, shutil.Error) as exc:
        log.exception("the update of %s failed", target)
        (_updates_dir() / _FAILED).write_text(str(exc)[:1000], "utf-8")
        code = 1
    (job_path.parent / "done").touch()
    launch([str(program)])
    return code


def take_failure() -> str | None:
    """Why the last portable update failed (once)."""
    path = app_home() / "updates" / _FAILED
    try:
        text = path.read_text("utf-8")
        path.unlink()
    except (OSError, ValueError):
        return None
    return text


def cleanup() -> None:
    """Remove what finished updates left behind (called at start, in the background). A folder without
    ``done`` may belong to another window that is downloading: it goes after a day."""
    updates = app_home() / "updates"
    if updates.is_dir():
        for folder in updates.iterdir():
            try:
                if folder.is_dir() and ((folder / "done").exists()
                                        or time.time() - folder.stat().st_mtime > LEFTOVER_AGE_S):
                    shutil.rmtree(folder)
            except OSError:                 # the new version may still be ending there
                log.debug("could not remove %s", folder, exc_info=True)
    if getattr(sys, "frozen", False):
        target = app_folder()
        for name in (f"jsonreshape-gui{_EXE}", f"jsonreshape{_EXE}", "_internal"):
            backup = target / (name + _OLD)
            if os.path.lexists(backup) and (target / name).exists():
                try:
                    _remove(backup)
                except OSError:
                    log.debug("could not remove %s", backup, exc_info=True)
