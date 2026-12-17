"""Tests for the x-osname / app-version stopgap (pytoyoda/pytoyoda#378)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from pytoyoda import const as pytoyoda_const
from pytoyoda import controller as pytoyoda_controller
from pytoyoda.controller import Controller, TokenInfo
from pytoyoda.utils.helpers import generate_hmac_sha256

from custom_components.toyota import pytoyoda_compat


def _controller() -> Controller:
    controller = Controller(username="user@example.com", password="secret")
    controller._token_info = TokenInfo(
        access_token="token",
        refresh_token="refresh",
        uuid="12345678-1234-1234-1234-123456789abc",
        expiration=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    return controller


@pytest.fixture
def unpatched(monkeypatch: pytest.MonkeyPatch):
    """Undo any earlier patch so each test starts from stock pytoyoda."""
    original = Controller.__dict__["_prepare_headers"]
    original = getattr(original, "__wrapped__", original)
    monkeypatch.setattr(Controller, "_prepare_headers", original)
    monkeypatch.delattr(Controller, pytoyoda_compat._PATCHED_FLAG, raising=False)
    return original


@pytest.mark.usefixtures("unpatched")
def test_adds_osname_and_bumps_outdated_version(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delattr(pytoyoda_const, "CLIENT_OS_NAME", raising=False)
    monkeypatch.setattr(pytoyoda_controller, "CLIENT_VERSION", "2.14.0")

    assert pytoyoda_compat.apply() is True
    controller = _controller()
    headers = controller._prepare_headers()

    assert headers["x-osname"] == "Android"
    assert headers["x-appversion"] == "2.26.1"
    assert headers["x-client-ref"] == generate_hmac_sha256("2.26.1", controller._uuid)


@pytest.mark.usefixtures("unpatched")
def test_apply_is_idempotent(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delattr(pytoyoda_const, "CLIENT_OS_NAME", raising=False)
    monkeypatch.setattr(pytoyoda_controller, "CLIENT_VERSION", "2.14.0")

    assert pytoyoda_compat.apply() is True
    patched = Controller._prepare_headers
    assert pytoyoda_compat.apply() is True
    assert Controller._prepare_headers is patched


def test_leaves_fixed_pytoyoda_alone(monkeypatch: pytest.MonkeyPatch, unpatched):
    monkeypatch.setattr(pytoyoda_const, "CLIENT_OS_NAME", "Android", raising=False)

    assert pytoyoda_compat.apply() is False
    assert Controller._prepare_headers is unpatched
