"""Stopgap for the Toyota EU gateway change of 2026-12-16.

Since then the gateway refuses every call after login unless the request
carries ``x-osname`` and announces app version 2.26.1 or newer
(pytoyoda/pytoyoda#378, fix in pytoyoda/pytoyoda#379). pytoyoda 7.0.3 sends
neither. Remove this module once a pytoyoda release with the fix is required.

The patch only touches what an unfixed pytoyoda gets wrong: a fixed release
already sends ``x-osname`` and a newer version, so it is left alone.
"""

from __future__ import annotations

import functools
import logging

from pytoyoda import const as pytoyoda_const
from pytoyoda import controller as pytoyoda_controller
from pytoyoda.utils.helpers import generate_hmac_sha256

_LOGGER = logging.getLogger(__name__)

OUTDATED_CLIENT_VERSION = "2.14.0"
CLIENT_VERSION = "2.26.1"
CLIENT_OS_NAME = "Android"

_PATCHED_FLAG = "_ha_toyota_osname_patched"


def apply() -> bool:
    """Patch pytoyoda's request headers if it is still unfixed.

    Returns True when the patch was applied (now or earlier).
    """
    controller_cls = pytoyoda_controller.Controller
    if getattr(controller_cls, _PATCHED_FLAG, False):
        return True
    if hasattr(pytoyoda_const, "CLIENT_OS_NAME"):
        return False

    bump_version = pytoyoda_controller.CLIENT_VERSION == OUTDATED_CLIENT_VERSION
    original = controller_cls._prepare_headers  # noqa: SLF001

    @functools.wraps(original)
    def _prepare_headers(
        self: pytoyoda_controller.Controller, *args: object, **kwargs: object
    ) -> dict[str, str]:
        headers = original(self, *args, **kwargs)
        headers.setdefault("x-osname", CLIENT_OS_NAME)
        if bump_version and headers.get("x-appversion") == OUTDATED_CLIENT_VERSION:
            headers["x-appversion"] = CLIENT_VERSION
            headers["x-client-ref"] = generate_hmac_sha256(CLIENT_VERSION, self._uuid)
        return headers

    controller_cls._prepare_headers = _prepare_headers  # noqa: SLF001
    setattr(controller_cls, _PATCHED_FLAG, True)
    _LOGGER.info(
        "Patched pytoyoda request headers for the Toyota gateway change "
        "(x-osname=%s, app version %s)",
        CLIENT_OS_NAME,
        CLIENT_VERSION if bump_version else pytoyoda_controller.CLIENT_VERSION,
    )
    return True
