"""The questions of the updates (jsonreshape/gui/updates.py): nothing is checked, downloaded or installed unasked."""

from __future__ import annotations

import pytest
from guishell_helpers import TIMEOUT, make_app
from PySide6.QtWidgets import QMessageBox

from jsonreshape import __version__, updater
from jsonreshape.errors import JsonReshapeError
from jsonreshape.gui.mainwindow import MainWindow
from jsonreshape.i18n import t

pytestmark = pytest.mark.gui

RELEASE = updater.Release("99.0", "- better", updater.PAGE_URL + "/tag/v99.0",
                          (updater.Asset("jsonreshape-99.0-setup-x64.exe", "u", 5 << 20, "0" * 64),))


class Backend:
    def __init__(self) -> None:
        self.release: updater.Release | None = RELEASE
        self.kind = "installer"
        self.error: Exception | None = None
        self.checks = 0
        self.prepared: list[str] = []
        self.launched: list[list[str]] = []

    def check(self, current, _cancel=None):
        assert current == __version__
        self.checks += 1
        if self.error is not None:
            raise self.error
        return self.release

    def prepare(self, release, kind, _cancel=None, _progress=None):
        self.prepared.append(f"{release.version} {kind}")
        return ["setup"]


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> Backend:
    b = Backend()
    monkeypatch.setattr(updater, "check", b.check)
    monkeypatch.setattr(updater, "prepare", b.prepare)
    monkeypatch.setattr(updater, "install_kind", lambda: b.kind)
    monkeypatch.setattr(updater, "launch", b.launched.append)
    monkeypatch.setattr(updater, "cleanup", lambda: None)
    return b


@pytest.fixture
def window(qtbot, backend, lang_en, tmp_path):
    app = make_app(tmp_path)
    w = MainWindow(app)
    w.show()
    yield w
    w.close_without_questions()
    assert app.tasks.wait_idle(30)


def box(qtbot, window, name: str) -> QMessageBox:
    def there() -> bool:
        b = window.dialogs.get(name)
        return b is not None and b.isVisible()
    qtbot.waitUntil(there, timeout=TIMEOUT)
    return window.dialogs.pop(name)


def press(b: QMessageBox, key: str) -> None:
    next(x for x in b.buttons() if x.text() == t(key)).click()


def idle(qtbot, window) -> None:
    assert window.app.tasks.wait_idle(30)
    qtbot.wait(20)


def test_nothing_is_checked_before_the_permission(qtbot, window, backend) -> None:
    assert window.updates.at_start() == "ask"
    press(box(qtbot, window, "update_permission"), "gui.updates.permission.no")
    idle(qtbot, window)
    assert backend.checks == 0 and window.state.get("update_check") == "off"
    assert window.updates.at_start() == "off"
    idle(qtbot, window)
    assert backend.checks == 0


def test_escape_is_a_no(qtbot, window, backend) -> None:
    window.updates.at_start()
    box(qtbot, window, "update_permission").reject()
    idle(qtbot, window)
    assert backend.checks == 0 and window.state.get("update_check") != "on"


def test_the_whole_update(qtbot, window, backend) -> None:
    window.updates.at_start()
    press(box(qtbot, window, "update_permission"), "gui.updates.permission.yes")
    offer = box(qtbot, window, "update_available")
    assert window.state.get("update_check") == "on"
    assert "99.0" in offer.text() and __version__ in offer.text() and offer.detailedText() == "- better"
    assert not backend.prepared                 # nothing is downloaded before "Update"
    press(offer, "gui.updates.update")
    ready = box(qtbot, window, "update_ready")
    assert backend.prepared == ["99.0 installer"] and not backend.launched
    press(ready, "gui.updates.restart")
    qtbot.waitUntil(lambda: bool(backend.launched), timeout=TIMEOUT)
    assert backend.launched == [["setup"]] and window._closing


def test_later_does_not_install_when_the_window_closes(qtbot, window, backend) -> None:
    window.updates._prepare(RELEASE, "installer")
    press(box(qtbot, window, "update_ready"), "gui.updates.later")
    idle(qtbot, window)
    window.updates.check()                      # offered again without another download
    press(box(qtbot, window, "update_ready"), "gui.updates.later")
    idle(qtbot, window)
    window.close()
    assert window._closing and not backend.launched and len(backend.prepared) == 1


def test_a_cancelled_close_does_not_install_later(qtbot, window, backend, monkeypatch) -> None:
    window.updates.command = ["setup"]
    monkeypatch.setattr(window, "_running_exports", lambda: 1)
    monkeypatch.setattr(window, "_ask_yes_no", lambda *_a: False)
    window.app.headless = False
    window.updates.restart()
    assert not window._closing and not window.updates._install
    window.app.headless = True
    window.close()
    assert window._closing and not backend.launched


def test_skip_a_version(qtbot, window, backend) -> None:
    window.state.set("update_check", "on")
    window.updates.at_start()
    press(box(qtbot, window, "update_available"), "gui.updates.skip")
    qtbot.waitUntil(lambda: window.state.get("update_skip") == "99.0", timeout=TIMEOUT)
    window.updates.at_start()
    idle(qtbot, window)
    assert "update_available" not in window.dialogs and backend.checks == 2
    window.updates.check()                      # asked by hand: shown
    box(qtbot, window, "update_available").reject()


def test_a_failed_check_is_silent_at_start_only(qtbot, window, backend) -> None:
    backend.error = JsonReshapeError("updates.error.network", detail="x")
    seen = []
    window.app.error_reported.connect(seen.append)
    window.updates.check(manual=False)
    idle(qtbot, window)
    assert not seen
    window.updates.check()
    qtbot.waitUntil(lambda: seen == [backend.error], timeout=TIMEOUT)


def test_no_new_version(qtbot, window, backend) -> None:
    backend.release = None
    window.updates.check(manual=False)
    idle(qtbot, window)
    assert not window.dialogs
    window.acts["check_updates"].trigger()
    none = box(qtbot, window, "update_none")
    assert __version__ in none.text()
    none.reject()


def test_a_package_is_told_the_command(qtbot, window, backend) -> None:
    backend.kind = "package"
    window.updates.check()
    offer = box(qtbot, window, "update_available")
    assert updater.PIP_COMMAND in offer.text()
    assert t("gui.updates.update") not in [b.text() for b in offer.buttons()]
    offer.reject()


def test_a_failed_update_is_reported_at_the_next_start(qtbot, window, monkeypatch) -> None:
    window.state.set("update_check", "off")
    monkeypatch.setattr(updater, "take_failure", lambda: "disk full")
    window.updates.at_start()
    failed = box(qtbot, window, "update_failed")
    assert "disk full" in failed.text()
    failed.reject()


def test_the_settings_row(qtbot, window) -> None:
    from jsonreshape.gui.settingsdialog import SettingsDialog

    def dialog() -> SettingsDialog:
        dlg = SettingsDialog(window.app, window)
        qtbot.addWidget(dlg)
        return dlg

    dlg = dialog()
    assert not dlg.update_check.isChecked() and dlg.save()
    assert not window.state.get("update_check")             # not an answer: the next start asks
    dlg = dialog()
    dlg.update_check.setChecked(True)
    assert dlg.save() and window.state.get("update_check") == "on"
    dlg = dialog()
    assert dlg.update_check.isChecked()
    dlg.update_check.setChecked(False)
    assert dlg.save() and window.state.get("update_check") == "off"
