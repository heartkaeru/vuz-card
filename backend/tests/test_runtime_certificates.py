import os
from pathlib import Path
import ssl

import certifi
import pytest

import run


def reset_environment(monkeypatch):
    for key in ("CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE", "SSL_CERT_FILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(run.sys, "platform", "win32")


def test_windows_unicode_venv_keeps_the_same_trust_roots_in_an_ascii_path(tmp_path, monkeypatch):
    reset_environment(monkeypatch)
    original = Path(certifi.where()).read_bytes()
    source = tmp_path / "сертификаты" / "cacert.pem"
    source.parent.mkdir()
    source.write_bytes(original)
    monkeypatch.setattr(certifi, "where", lambda: str(source))

    directory = run.prepare_windows_ca_bundle()
    assert directory is not None
    target = Path(os.environ["CURL_CA_BUNDLE"])
    try:
        assert str(target).isascii() and target != source
        assert target.read_bytes() == original
        assert ssl.create_default_context(cafile=str(target)).cert_store_stats()["x509_ca"] > 0
    finally:
        directory.cleanup()
    assert not target.exists()


@pytest.mark.parametrize("key", ["CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE", "SSL_CERT_FILE"])
def test_explicit_certificate_configuration_is_preserved(monkeypatch, key):
    reset_environment(monkeypatch)
    monkeypatch.setenv(key, "C:/custom/trusted.pem")
    assert run.prepare_windows_ca_bundle() is None
    assert os.environ[key] == "C:/custom/trusted.pem"
    if key != "CURL_CA_BUNDLE":
        assert "CURL_CA_BUNDLE" not in os.environ


def test_ascii_certificate_path_needs_no_override(tmp_path, monkeypatch):
    reset_environment(monkeypatch)
    source = tmp_path / "cacert.pem"
    assert str(source).isascii()
    monkeypatch.setattr(certifi, "where", lambda: str(source))
    assert run.prepare_windows_ca_bundle() is None
    assert "CURL_CA_BUNDLE" not in os.environ


def test_other_platforms_keep_their_existing_certificate_setup(monkeypatch):
    reset_environment(monkeypatch)
    monkeypatch.setattr(run.sys, "platform", "linux")
    assert run.prepare_windows_ca_bundle() is None
    assert "CURL_CA_BUNDLE" not in os.environ


def test_unwritable_temp_directory_does_not_disable_verification_or_break_startup(tmp_path, monkeypatch, caplog):
    reset_environment(monkeypatch)
    monkeypatch.setattr(certifi, "where", lambda: str(tmp_path / "сертификаты" / "cacert.pem"))

    def denied(**kwargs):
        raise PermissionError("Cannot create a temporary directory")

    monkeypatch.setattr(run.tempfile, "TemporaryDirectory", denied)
    assert run.prepare_windows_ca_bundle() is None
    assert "CURL_CA_BUNDLE" not in os.environ
    assert "Укажите CURL_CA_BUNDLE" in caplog.text
