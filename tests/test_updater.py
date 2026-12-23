"""Updates from GitHub (jsonreshape/updater.py): the reply, the checks of a download, the swap of a portable folder.
No test touches the network: ``_curl`` is replaced, or a fake ``curl`` program runs."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from jsonreshape import updater
from jsonreshape.errors import Cancelled, JsonReshapeError
from jsonreshape.tasks import CancelToken, Progress

EXE = updater._EXE
GUI = f"jsonreshape-gui{EXE}"


def reply(version: str = "9.1.0", **changes) -> dict:
    names = [f"jsonreshape-{version}{s}" for s in ("-setup-x64.exe", "-windows-x64.zip", "-linux-x86_64.tar.gz",
                                                   "-macos-arm64.tar.gz")]
    data = {"tag_name": f"v{version}", "draft": False, "prerelease": False,
            "body": "# jsonreshape\r\n\r\n- new\r\n\r\n## Installation\r\n\r\nlong",
            "assets": [{"name": n, "size": 10, "digest": "sha256:" + "a" * 64,
                        "browser_download_url": f"{updater.DOWNLOAD_URL}v{version}/{n}"} for n in names]}
    data.update(changes)
    return data


def serve(monkeypatch: pytest.MonkeyPatch, content: bytes) -> list[str]:
    urls: list[str] = []

    def curl(url, target, **_kw):
        urls.append(url)
        Path(target).write_bytes(content)

    monkeypatch.setattr(updater, "_curl", curl)
    return urls


def code(info) -> str:
    return info.value.key


@pytest.mark.parametrize("version, than, expected", [
    ("0.1.2", "0.1.1", True), ("0.1.10", "0.1.9", True), ("0.2", "0.1.9", True), ("1.0.0", "1.0", False),
    ("0.1.1", "0.1.1", False), ("0.1.0", "0.1.1", False), ("0.2.0rc1", "0.1.1", False), ("0.2.0", "0.1.dev1", False),
])
def test_newer(version: str, than: str, expected: bool) -> None:
    assert updater.newer(version, than) is expected


def test_check(monkeypatch: pytest.MonkeyPatch) -> None:
    urls = serve(monkeypatch, json.dumps(reply()).encode())
    release = updater.check("0.1.1")
    assert urls == ["https://api.github.com/repos/Erkinbek/jsonreshape/releases/latest"]
    assert release.version == "9.1.0" and release.notes == "# jsonreshape\n\n- new" and len(release.assets) == 4
    assert release.page == "https://github.com/Erkinbek/jsonreshape/releases/tag/v9.1.0"
    assert updater.check("9.1.0") is None and updater.check("10.0") is None
    assert not list(updater._updates_dir().iterdir())


@pytest.mark.parametrize("changes", [{"draft": True}, {"prerelease": True}, {"tag_name": "v9.1.0rc1"},
                                     {"tag_name": "nightly"}])
def test_unfinished_releases_are_not_offered(monkeypatch: pytest.MonkeyPatch, changes: dict) -> None:
    serve(monkeypatch, json.dumps(reply(**changes)).encode())
    assert updater.check("0.1.1") is None


@pytest.mark.parametrize("content", [b"", b"<html>", b"[]", b"{}", b'{"tag_name": "v9.0", "assets": [1]}'])
def test_a_bad_reply(monkeypatch: pytest.MonkeyPatch, content: bytes) -> None:
    serve(monkeypatch, content)
    with pytest.raises(JsonReshapeError) as info:
        updater.check("0.1.1")
    assert code(info) == "updates.error.reply"


@pytest.mark.parametrize("field, value", [
    ("browser_download_url", "https://example.com/jsonreshape-9.1.0-setup-x64.exe"), ("digest", None),
    ("digest", "md5:00"), ("size", 0), ("size", 1 << 40), ("name", "../evil.exe"),
])
def test_an_asset_that_cannot_be_checked_is_ignored(field: str, value) -> None:
    data = reply()
    data["assets"][0][field] = value
    assert len(updater._parse_release(data).assets) == 3


@pytest.mark.parametrize("platform, machine, kind, suffix", [
    ("win32", "AMD64", "installer", "-setup-x64.exe"), ("win32", "ARM64", "portable", "-windows-x64.zip"),
    ("linux", "x86_64", "portable", "-linux-x86_64.tar.gz"), ("linux", "aarch64", "portable", None),
    ("darwin", "arm64", "portable", "-macos-arm64.tar.gz"), ("darwin", "x86_64", "portable", None),
    ("win32", "AMD64", "package", None),
])
def test_the_file_for_this_installation(monkeypatch, platform, machine, kind, suffix) -> None:
    release = updater._parse_release(reply())
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr("platform.machine", lambda: machine)
    asset = updater.update_asset(release, kind)
    assert (asset.name if asset else None) == (f"jsonreshape-9.1.0{suffix}" if suffix else None)


def test_a_source_checkout_is_a_package() -> None:
    assert updater.install_kind() == "package"


# ----------------------------------------------------------------------------------
# the download
# ----------------------------------------------------------------------------------
def asset_of(content: bytes, name: str = "a.zip", **changes) -> updater.Asset:
    values = {"name": name, "url": updater.DOWNLOAD_URL + "v9/" + name, "size": len(content),
              "sha256": hashlib.sha256(content).hexdigest(), **changes}
    return updater.Asset(**values)


def test_only_the_published_bytes_are_accepted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    serve(monkeypatch, b"program")
    assert updater.download(asset_of(b"program"), tmp_path).read_bytes() == b"program"
    for bad in (asset_of(b"PROGRAM"), asset_of(b"program", size=8)):
        with pytest.raises(JsonReshapeError) as info:
            updater.download(bad, tmp_path)
        assert code(info) == "updates.error.checksum"


@pytest.fixture
def fake_curl(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """``curl`` is a Python script that gets the same arguments."""
    def install(source: str) -> None:
        script = tmp_path / "curl.py"
        script.write_text("import sys, time\nargs = sys.argv[1:]\nout = args[args.index('--output') + 1]\n" + source)
        real = updater.subprocess.Popen
        monkeypatch.setattr(updater, "_curl_path", lambda: "curl")
        monkeypatch.setattr(updater.subprocess, "Popen",
                            lambda cmd, **kw: real([sys.executable, str(script), *cmd[1:]], **kw))
    return install


def test_the_curl_command(fake_curl, tmp_path: Path) -> None:
    fake_curl("open(out, 'w', encoding='utf-8').write('\\n'.join(args))")
    target = tmp_path / "reply"
    updater._curl("https://example.org/x", target, max_bytes=5, max_time=20, cancel=None)
    args = target.read_text("utf-8").splitlines()
    assert args[0] == "-q" and args[-1] == "https://example.org/x"
    for option, value in (("--proto", "=https"), ("--proto-redir", "=https"), ("--max-filesize", "5"),
                          ("--max-time", "20"), ("--user-agent", "jsonreshape")):
        assert args[args.index(option) + 1] == value
    assert "--insecure" not in args and "-k" not in args and "--fail" in args


def test_a_failing_and_a_cancelled_transfer(fake_curl, tmp_path: Path) -> None:
    fake_curl("sys.stderr.write('could not resolve host'); sys.exit(6)")
    with pytest.raises(JsonReshapeError, match="could not resolve host") as info:
        updater._curl("https://example.org", tmp_path / "x", max_bytes=5, max_time=None, cancel=None)
    assert code(info) == "updates.error.network"
    fake_curl("time.sleep(60)")
    token = CancelToken()
    token.cancel()
    with pytest.raises(Cancelled):
        updater._curl("https://example.org", tmp_path / "x", max_bytes=5, max_time=None, cancel=token,
                      progress=Progress())


# ----------------------------------------------------------------------------------
# a portable folder
# ----------------------------------------------------------------------------------
def program(folder: Path, text: str) -> Path:
    (folder / "_internal" / "sub").mkdir(parents=True)
    (folder / GUI).write_text(text)
    (folder / f"jsonreshape{EXE}").write_text(text)
    (folder / "_internal" / "sub" / f"{text}.txt").write_text(text)
    return folder


def content(folder: Path) -> dict[str, str]:
    return {p.relative_to(folder).as_posix(): p.read_text() for p in sorted(folder.rglob("*")) if p.is_file()}


@pytest.mark.parametrize("kind", ["zip", "tar.gz"])
def test_prepare_a_portable_update(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str) -> None:
    new = program(tmp_path / "build" / "jsonreshape", "new")
    archive = tmp_path / f"release.{kind}"
    if kind == "zip":
        with zipfile.ZipFile(archive, "w") as z:
            for p in new.rglob("*"):
                z.write(p, p.relative_to(new.parent))
    else:
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(new, "jsonreshape")
    data = archive.read_bytes()
    old = program(tmp_path / "app", "old")
    serve(monkeypatch, data)
    monkeypatch.setattr(updater, "app_folder", lambda: old)
    monkeypatch.setattr(updater, "update_asset", lambda _r, _k: asset_of(data, f"x.{kind}"))
    command = updater.prepare(updater.Release("9.1.0", "", ""), "portable")
    source = Path(command[0]).parent
    assert command[1] == updater.FINISH_OPTION and content(source) == content(new)
    assert json.loads(Path(command[2]).read_text("utf-8")) == {"pid": os.getpid(), "target": str(old),
                                                               "source": str(source)}
    assert content(old)[GUI] == "old"           # nothing is installed yet

    monkeypatch.setattr(updater, "_other_processes", lambda _folder: 1)
    with pytest.raises(JsonReshapeError) as info:
        updater.prepare(updater.Release("9.1.0", "", ""), "portable")
    assert code(info) == "updates.error.running"


def test_an_archive_cannot_write_outside_its_folder(tmp_path: Path) -> None:
    archive = tmp_path / "x.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("../../evil.txt", "x")
    with pytest.raises(JsonReshapeError) as info:
        updater._unpack(archive, tmp_path / "a" / "b")
    assert code(info) == "updates.error.archive" and not (tmp_path / "evil.txt").exists()


def test_prepare_the_installer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    serve(monkeypatch, b"setup")
    monkeypatch.setattr(updater, "app_folder", lambda: tmp_path)
    monkeypatch.setattr(updater, "_installed_scope", lambda _folder: "/ALLUSERS")
    monkeypatch.setattr(updater, "update_asset", lambda _r, _k: asset_of(b"setup", "setup.exe"))
    command = updater.prepare(updater.Release("9.1.0", "", ""), "installer")
    assert Path(command[0]).read_bytes() == b"setup"
    assert {"/SILENT", "/ALLUSERS", f"/DIR={tmp_path}", f"/WAITPID={os.getpid()}", "/RELAUNCH=1"} <= set(command)
    iss = (Path(__file__).parents[1] / "packaging" / "installer.iss").read_text("ascii")
    assert "{param:WAITPID|0}" in iss and "{param:RELAUNCH|0}" in iss
    assert "Check: RelaunchRequested" in iss and updater.UNINSTALL_KEY.split("{")[1].split("}")[0] in iss


@pytest.fixture
def job(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """``(target, job file, started commands)`` of a prepared update; the old process has ended."""
    target = program(tmp_path / "app", "old")
    (target / "mine.json").write_text("the user's")
    folder = updater._new_folder("update")
    source = program(folder / "new" / "jsonreshape", "new")
    path = folder / "job.json"
    path.write_text(json.dumps({"pid": 2 ** 31 - 5, "target": str(target), "source": str(source)}), "utf-8")
    started: list[list[str]] = []
    monkeypatch.setattr(updater, "launch", started.append)
    return target, path, started


def test_finish_update(job) -> None:
    target, path, started = job
    assert updater.finish_update(str(path)) == 0
    assert content(target) == {GUI: "new", f"jsonreshape{EXE}": "new", "_internal/sub/new.txt": "new",
                               "mine.json": "the user's"}
    assert started == [[str(target / GUI)]] and updater.take_failure() is None
    assert path.parent.exists()
    updater.cleanup()
    assert not path.parent.exists()


@pytest.mark.parametrize("fail_at", range(1, 7))
def test_a_failed_update_keeps_the_old_version(job, monkeypatch: pytest.MonkeyPatch, fail_at: int) -> None:
    target, path, started = job
    before = content(target)
    real = os.rename
    calls = []

    def rename(a, b):
        calls.append(a)
        if len(calls) == fail_at:
            raise OSError(28, "No space left")
        real(a, b)

    monkeypatch.setattr(updater.os, "rename", rename)
    assert updater.finish_update(str(path)) == 1
    assert content(target) == before and started == [[str(target / GUI)]]
    assert "No space left" in updater.take_failure() and updater.take_failure() is None


def test_a_job_for_another_folder_is_refused(job, tmp_path: Path) -> None:
    _target, path, started = job
    other = tmp_path / "documents"
    other.mkdir()
    data = json.loads(path.read_text("utf-8"))
    path.write_text(json.dumps({**data, "target": str(other)}), "utf-8")
    assert updater.finish_update(str(path)) == 2
    assert not started and not list(other.iterdir())


def test_cleanup_keeps_a_running_download() -> None:
    running, old = updater._new_folder("update"), updater._new_folder("update")
    os.utime(old, (1, 1))
    updater.cleanup()
    assert running.exists() and not old.exists()
