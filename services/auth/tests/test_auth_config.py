import pytest
from django.core.exceptions import ImproperlyConfigured
from freight_auth.config import public_origin, secret


@pytest.mark.req("T04")
def test_private_secret_file(monkeypatch, tmp_path):
    path = tmp_path / "auth.secret"
    path.write_text("test-value\n")
    path.chmod(0o600)
    monkeypatch.setenv("AUTH_DB_PASSWORD_FILE", str(path))
    assert secret("AUTH_DB_PASSWORD_FILE") == "test-value"
    path.write_bytes(b"invalid\x00value")
    with pytest.raises(ImproperlyConfigured, match="AUTH_DB_PASSWORD_FILE"):
        secret("AUTH_DB_PASSWORD_FILE")


@pytest.mark.req("T04")
@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost",
        "https://user@localhost",
        "https://localhost/path",
        "https://localhost?x=1",
        "https://localhost#fragment",
        "https://localhost:bad",
    ],
)
def test_reject_bad_public_origin(monkeypatch, origin):
    monkeypatch.setenv("AUTH_PUBLIC_ORIGIN", origin)
    with pytest.raises(ImproperlyConfigured, match="AUTH_PUBLIC_ORIGIN"):
        public_origin()
