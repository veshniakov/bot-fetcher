from __future__ import annotations

import http.client
import logging
from typing import Any

# Prevent http.client.HTTPException: got more than 100 headers on Instagram responses
http.client._MAXHEADERS = 1000

logger = logging.getLogger(__name__)

_patched = False


def apply_instagram_patches() -> None:
    """
    Apply compatibility patches for Instagram downloads through HTTP proxy.

    1. Increases http.client._MAXHEADERS to avoid header overflow errors.
    2. Patches Instaloader:
       - Preserves proxies in copy_session().
       - Disables unnecessary artificial rate-limiting sleeps.
    """
    global _patched
    if _patched:
        return
    _patched = True

    try:
        import instaloader.instaloadercontext as ilc

        orig_copy_session = ilc.copy_session

        def patched_copy_session(session: Any, request_timeout: float | None = None) -> Any:
            s = orig_copy_session(session, request_timeout)
            if getattr(session, "proxies", None):
                s.proxies = session.proxies.copy()
            return s

        ilc.copy_session = patched_copy_session
        ilc.InstaloaderContext.do_sleep = lambda self: None

        logger.info("Patched Instaloader copy_session (proxy preservation) & sleeps")
    except Exception as exc:
        logger.warning("Failed to patch Instaloader: %s", exc)
