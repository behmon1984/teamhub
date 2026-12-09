"""The message catalogue and the ``TEAMHUB_LOCALE`` setting."""

from __future__ import annotations

from string import Formatter

import pytest
from pydantic import ValidationError

from app import i18n
from app.config import Settings
from app.notifications.triggers import VOICE_ERRORS


def _fields(template: str) -> set[str]:
    return {name for _, name, _, _ in Formatter().parse(template) if name is not None}


def test_both_tables_have_the_same_keys() -> None:
    assert set(i18n.EN) == set(i18n.FA)


@pytest.mark.parametrize("key", sorted(i18n.EN))
def test_same_placeholders_and_no_empty_text(key: str) -> None:
    en, fa = i18n.EN[key], i18n.FA[key]
    assert en.strip() and fa.strip()
    assert _fields(en) == _fields(fa)


def test_every_voice_error_has_a_text() -> None:
    assert {f"voice_failed.{code}" for code in VOICE_ERRORS | {"default"}} <= set(i18n.EN)


def test_missing_persian_text_falls_back_to_english(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(i18n.FA, "notify.by")
    assert i18n.t("notify.by", "fa", who="Ann") == "by Ann"


def test_unknown_key_raises() -> None:
    with pytest.raises(KeyError):
        i18n.t("no.such.key", "en")
    with pytest.raises(KeyError):
        i18n.t("no.such.key", "fa")


def test_braces_in_user_text_are_not_expanded() -> None:
    assert i18n.t("notify.assigned.title", "en", title="{x}") == "“{x}” was assigned to you"


def test_locale_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEAMHUB_LOCALE", raising=False)
    assert Settings().locale == "en"
    monkeypatch.setenv("TEAMHUB_LOCALE", "fa")
    assert Settings().locale == "fa"
    monkeypatch.setenv("TEAMHUB_LOCALE", "de")
    with pytest.raises(ValidationError):
        Settings()
