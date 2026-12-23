"""The questions of the updates (docs/ARCHITECTURE.md §16.3); the work is in :mod:`jsonreshape.updater`.

Two permissions, never assumed:

* the first start asks whether to look for a new version on GitHub at every start (``update_check`` of the
  GUI state: ``""`` not asked yet, ``"on"``, ``"off"``; Settings > General changes it). Until the answer is
  yes nothing is sent;
* a new version is only offered: it is downloaded and installed after "Update" -- "Later" asks again at the
  next start, "Skip" not until a newer one (``update_skip``).

Help > "Check for updates" checks at once, whatever the setting says. A check at start is silent unless there
is a new version. The update closes the window like the user would (unsaved changes are asked about; Cancel
keeps the program and the prepared update) and is installed once the window is closed.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from PySide6.QtCore import QObject, Qt, QTimer
from PySide6.QtWidgets import QMessageBox

from jsonreshape import __version__, updater
from jsonreshape.errors import JsonReshapeError
from jsonreshape.gui.widgets import format_size, open_url
from jsonreshape.i18n import t

log = logging.getLogger(__name__)

__all__ = ["CHECK_KEY", "SKIP_KEY", "UpdateController"]

CHECK_KEY = "update_check"
SKIP_KEY = "update_skip"
_POLL_MS = 300


class UpdateController(QObject):
    """One per main window (``window.updates``)."""

    def __init__(self, window: Any) -> None:
        super().__init__(window)
        self.window = window
        self.command: list[str] | None = None      # the prepared update
        self.version = ""                          # ... and its version
        self._install = False                      # install when the window closes
        self._busy = False
        window.closed.connect(self._window_closed)

    # -- start -------------------------------------------------------------------------
    def at_start(self) -> str:
        """After the window is shown (``app.main``): ``"ask"``, ``"check"`` or ``"off"``."""
        self.window.app.tasks.run(lambda _ctx: (updater.cleanup(), updater.take_failure())[1],
                                  title=t("gui.updates.task.check"), kind="update", owner=self.window, silent=True,
                                  on_done=self._failure, on_error=lambda exc: log.warning("update cleanup: %r", exc))
        mode = self.window.state.get(CHECK_KEY)
        if mode == "on":
            self.check(manual=False)
            return "check"
        if mode == "off":
            return "off"
        self._box("update_permission", t("gui.updates.permission"),
                  [(t("gui.updates.permission.yes"), QMessageBox.ButtonRole.AcceptRole, lambda: self._permit(True)),
                   (t("gui.updates.permission.no"), QMessageBox.ButtonRole.RejectRole, lambda: self._permit(False))])
        return "ask"

    def _permit(self, yes: bool) -> None:
        self.window.state.set(CHECK_KEY, "on" if yes else "off")
        self.window.app.save_state()
        if yes:
            self.check(manual=False)

    def _failure(self, text: str | None) -> None:
        if text:
            self._box("update_failed", t("gui.updates.failed", detail=text), [self._page_button(updater.PAGE_URL),
                                                                             self._close_button()])

    # -- check -------------------------------------------------------------------------
    def check(self, manual: bool = True) -> Any:
        """Ask GitHub for the latest release (in the background)."""
        if self.command is not None:
            self._offer_restart()
            return None
        if self._busy:
            return None
        self._busy = True
        return self.window.app.tasks.run(
            lambda ctx: (updater.check(__version__, ctx.cancel), updater.install_kind()),
            title=t("gui.updates.task.check"), kind="update", owner=self.window, silent=not manual,
            on_done=lambda result: self._checked(*result, manual), on_cancel=self._idle,
            on_error=lambda exc: self._check_failed(exc, manual))

    def _idle(self) -> None:
        self._busy = False

    def _check_failed(self, exc: BaseException, manual: bool) -> None:
        self._idle()
        if manual:
            self.window.app.report_error(exc, self.window)
        elif isinstance(exc, JsonReshapeError):    # e.g. no connection: nothing to bother the user with
            log.info("no update check: %s", exc)
        else:
            log.warning("the update check failed", exc_info=(type(exc), exc, exc.__traceback__))

    def _checked(self, release: updater.Release | None, kind: str, manual: bool) -> None:
        self._idle()
        if release is None:
            if manual:
                self._box("update_none", t("gui.updates.none", version=__version__), [self._close_button()])
            return
        log.info("version %s is available", release.version)
        if not manual and self.window.state.get(SKIP_KEY) == release.version:
            return
        text = t("gui.updates.available", version=release.version, current=__version__)
        asset = updater.update_asset(release, kind)
        role = QMessageBox.ButtonRole
        buttons = []
        if asset is not None:
            text += "\n\n" + t("gui.updates.available.install", size=format_size(asset.size))
            buttons.append((t("gui.updates.update"), role.AcceptRole, lambda: self._prepare(release, kind)))
        elif kind == "package":
            text += "\n\n" + t("gui.updates.available.package", command=updater.PIP_COMMAND)
        else:
            text += "\n\n" + t("gui.updates.available.manual")
        buttons.append(self._page_button(release.page))
        buttons.append((t("gui.updates.skip"), role.DestructiveRole, lambda: self._skip(release.version)))
        buttons.append((t("gui.updates.later"), role.RejectRole, None))
        self._box("update_available", text, buttons, details=release.notes)

    def _skip(self, version: str) -> None:
        self.window.state.set(SKIP_KEY, version)
        self.window.app.save_state()

    # -- update ------------------------------------------------------------------------
    def _prepare(self, release: updater.Release, kind: str) -> Any:
        if self._busy:
            return None
        self._busy = True

        def ready(command: list[str]) -> None:
            self._idle()
            self.command = command
            self.version = release.version
            self._offer_restart()

        def failed(exc: BaseException) -> None:
            self._idle()
            self.window.app.report_error(exc, self.window)

        return self.window.app.tasks.run(
            lambda ctx: updater.prepare(release, kind, ctx.cancel, ctx.progress),
            title=t("gui.updates.task.download", version=release.version), kind="update", owner=self.window,
            on_done=ready, on_error=failed, on_cancel=self._idle)

    def _offer_restart(self) -> None:
        role = QMessageBox.ButtonRole
        self._box("update_ready", t("gui.updates.ready", version=self.version),
                  [(t("gui.updates.restart"), role.AcceptRole, self.restart),
                   (t("gui.updates.later"), role.RejectRole, None)])

    def restart(self) -> None:
        """Close the window -- with its usual questions -- and install the prepared update."""
        self._install = True
        if not self.window.close():
            self._watch_answers()

    def _watch_answers(self) -> None:
        """The close waits for answers about unsaved changes; after a Cancel a later close is a normal one."""
        window = self.window
        if window._closing:
            return
        if window._close_chain or window._close_confirmed:
            QTimer.singleShot(_POLL_MS, self, self._watch_answers)
            return
        self._install = False

    def _window_closed(self) -> None:
        if self._install and self.command is not None:
            command, self.command = self.command, None
            try:
                updater.launch(command)
            except OSError:
                log.exception("could not start the update")

    # -- dialogs -----------------------------------------------------------------------
    def _page_button(self, url: str) -> tuple[str, Any, Callable[[], Any]]:
        return (t("gui.updates.page"), QMessageBox.ButtonRole.ActionRole, lambda: open_url(self.window, url))

    @staticmethod
    def _close_button() -> tuple[str, Any, None]:
        return (t("gui.common.close"), QMessageBox.ButtonRole.RejectRole, None)

    def _box(self, name: str, text: str, buttons: list[tuple[str, Any, Callable[[], Any] | None]],
             details: str = "") -> QMessageBox:
        """A non-blocking message box; ``buttons``: (text, role, action), the last one is Esc."""
        box = QMessageBox(QMessageBox.Icon.Information, t("gui.updates.title"), text,
                          QMessageBox.StandardButton.NoButton, self.window)
        box.setObjectName(name)
        box.setTextFormat(Qt.TextFormat.PlainText)      # the text of a release is not ours to render
        box.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        actions = []
        for label, role, action in buttons:
            button = box.addButton(label, role)
            actions.append((button, action))
        box.setDefaultButton(actions[0][0])
        box.setEscapeButton(actions[-1][0])
        if details:
            box.setDetailedText(details)

        def finished(_code: int) -> None:
            clicked = box.clickedButton()
            for button, action in actions:
                if button is clicked and action is not None:
                    QTimer.singleShot(0, self, action)

        box.finished.connect(finished)
        box.open()
        self.window.dialogs[name] = box
        return box
