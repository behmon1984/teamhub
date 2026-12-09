from pathlib import Path

import pytest

from app.config import SecretFileError, Settings


def _write(tmp_path: Path, name: str, value: str) -> str:
    p = tmp_path / name
    p.write_text(value + "\n")
    return str(p)


def test_secrets_read_from_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEAMHUB_DATABASE_URL_FILE", _write(tmp_path, "db", "postgresql://a:b@h/d"))
    monkeypatch.setenv("TEAMHUB_RESEND_API_KEY_FILE", _write(tmp_path, "r", "re_abc123"))
    s = Settings()
    assert s.database_url is not None
    assert s.database_url.get_secret_value() == "postgresql://a:b@h/d"
    assert s.resend_api_key is not None
    assert s.resend_api_key.get_secret_value() == "re_abc123"


def test_secretstr_repr_hides_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEAMHUB_JWT_SIGNING_KEY_FILE", _write(tmp_path, "j", "super-secret-value"))
    s = Settings()
    for text in (repr(s), str(s), s.model_dump_json(), str(s.model_dump())):
        assert "super-secret-value" not in text


def test_missing_optional_file_fails_without_leaking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEAMHUB_RESEND_API_KEY_FILE", str(tmp_path / "nope"))
    with pytest.raises(SecretFileError) as exc:
        Settings()
    assert "resend_api_key" in str(exc.value)


def test_production_fails_without_required_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.config.SECRETS_DIR", tmp_path / "empty")
    monkeypatch.setenv("TEAMHUB_ENV", "production")
    with pytest.raises(SecretFileError):
        Settings()


def test_production_ok_with_secret_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for n in ("database_url", "jwt_signing_key", "master_key"):
        (tmp_path / n).write_text("v-" + n)
    monkeypatch.setattr("app.config.SECRETS_DIR", tmp_path)
    monkeypatch.setenv("TEAMHUB_ENV", "production")
    s = Settings()
    assert s.is_production
    assert s.master_key is not None


def test_development_needs_no_secrets() -> None:
    s = Settings()
    assert s.database_url is None
    assert not s.is_production
