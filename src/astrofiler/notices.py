"""Event notices. AstroFiler has no floating notices, so they go to the log."""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

INFO = "info"
SUCCESS = "success"
WARNING = "warning"


def notices_enabled() -> bool:
    return True


def post_notice(kind: str, title: str, message: str = "", severity: str = INFO, **_extra) -> None:
    logger.log(logging.WARNING if severity == WARNING else logging.INFO, "%s: %s", title, message)
