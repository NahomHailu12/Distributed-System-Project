import pytest
from django.core.exceptions import ImproperlyConfigured
from freight_auth.config import public_origin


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
