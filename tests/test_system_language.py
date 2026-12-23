"""The default interface language: the system language until one is saved (GitHub issue #1)."""

from __future__ import annotations

import json
import plistlib
import sys
from pathlib import Path

import pytest

from jsonreshape import i18n
from jsonreshape.i18n import SUPPORTED_LANGUAGES, system_language  # the real one: conftest replaces i18n.system_language
from jsonreshape.settings import Settings

LOCALE_VARIABLES = ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG")


@pytest.fixture
def system(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """``system(platform, **env)``: that platform with only these locale variables and an empty home."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    def set_up(platform: str, **env: str) -> None:
        monkeypatch.setattr(sys, "platform", platform)
        for name in LOCALE_VARIABLES:
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)

    return set_up


@pytest.mark.parametrize("langid, expected", [
    (0x0443, "uz"), (0x0843, "uz"),     # Latin, Cyrillic
    (0x0419, "ru"), (0x0819, "ru"),     # Russia, Moldova
    (0x0409, "en"), (0x0809, "en"),
    (0x0407, "en"), (0x0411, "en"), (0, "en"),      # German, Japanese, nothing: English
])
def test_windows(system, monkeypatch: pytest.MonkeyPatch, langid: int, expected: str) -> None:
    import ctypes
    from types import SimpleNamespace

    system("win32", LANG="uz_UZ.UTF-8")     # Git Bash sets LANG: it is not the Windows display language
    kernel32 = SimpleNamespace(GetUserDefaultUILanguage=lambda: langid)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel32), raising=False)
    assert system_language() == expected


@pytest.mark.parametrize("env, expected", [
    ({}, "en"),
    ({"LANG": "C.UTF-8"}, "en"),
    ({"LANG": "uz_UZ.UTF-8"}, "uz"),
    ({"LANG": "uz_UZ@cyrillic"}, "uz"),
    ({"LANG": "ru_RU.UTF-8"}, "ru"),
    ({"LANG": "de_DE.UTF-8"}, "en"),
    ({"LANG": "ru_RU.UTF-8", "LC_MESSAGES": "en_US.UTF-8"}, "en"),
    ({"LANG": "ru_RU.UTF-8", "LC_MESSAGES": "en_US.UTF-8", "LC_ALL": "uz_UZ"}, "uz"),
    ({"LANG": "en_US.UTF-8", "LANGUAGE": "de:ru:en"}, "ru"),
    ({"LANG": "C", "LANGUAGE": "ru"}, "en"),
])
def test_linux(system, env: dict[str, str], expected: str) -> None:
    system("linux", **env)
    assert system_language() == expected


@pytest.mark.parametrize("languages, expected", [
    (["uz-Latn-UZ", "en-US"], "uz"), (["ru-RU"], "ru"), (["de-DE", "ru-RU"], "ru"), (["ja-JP"], "en"),
    ([], "uz"), (None, "uz"),           # nothing there: the environment decides
])
def test_macos(system, tmp_path: Path, languages: list[str] | None, expected: str) -> None:
    system("darwin", LANG="uz_UZ.UTF-8")
    preferences = tmp_path / "Library" / "Preferences"
    preferences.mkdir(parents=True)
    data = {} if languages is None else {"AppleLanguages": languages}
    (preferences / ".GlobalPreferences.plist").write_bytes(plistlib.dumps(data, fmt=plistlib.FMT_BINARY))
    assert system_language() == expected


def test_unreadable_system_settings_never_raise(system, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    system("darwin", LANG="ru_RU.UTF-8")
    assert system_language() == "ru"    # no preferences file

    def broken() -> list[str]:
        raise OSError("no such function")

    system("win32")
    monkeypatch.setattr(i18n, "_windows_languages", broken)
    assert system_language() == "en"


def test_this_machine() -> None:
    assert system_language() in SUPPORTED_LANGUAGES


def test_a_saved_language_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    monkeypatch.setattr(i18n, "system_language", lambda: "ru")
    assert Settings.load(path).language == "ru"         # no file
    path.write_text(json.dumps({"sample_size": 5}), encoding="utf-8")
    assert Settings.load(path).language == "ru"         # no language in it
    Settings(language="uz").save(path)
    assert Settings.load(path).language == "uz"
