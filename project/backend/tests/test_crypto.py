import pytest

from app.config import get_settings
from app.crypto import decrypt, encrypt, hint


def test_encrypt_roundtrip():
    secret = "eyJhbGciOiJFUzI1NiJ9.wb-token"

    ciphertext = encrypt(secret)

    assert ciphertext != secret
    assert secret not in ciphertext
    assert decrypt(ciphertext) == secret


def test_encrypt_is_not_deterministic():
    assert encrypt("same") != encrypt("same")


def test_decrypt_with_other_secret_fails(monkeypatch):
    ciphertext = encrypt("ozon-key")
    monkeypatch.setattr(get_settings(), "app_secret", "another-secret")

    with pytest.raises(ValueError, match="APP_SECRET не совпадает"):
        decrypt(ciphertext)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("demo-gismt-sandbox-token", "…oken"),
        ("12345", "…2345"),
        ("1234", "…"),
        ("", "…"),
    ],
)
def test_hint_shows_only_last_four_symbols(value, expected):
    assert hint(value) == expected
