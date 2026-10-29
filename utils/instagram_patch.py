from __future__ import annotations

import logging
from functools import partial
from typing import Any

logger = logging.getLogger(__name__)

_patched = False


def apply_instagram_patches() -> None:
    """
    Apply monkeypatches to bypass TSPU/DPI blocking of www.instagram.com.
    
    1. Patches yt-dlp to route Instagram API queries through i.instagram.com
       instead of www.instagram.com.
    2. Patches Instaloader's copy_session to preserve proxies.
    3. Patches Instaloader's get_json to route queries through i.instagram.com.
    """
    global _patched
    if _patched:
        return
    _patched = True

    try:
        import yt_dlp.extractor.instagram as ig

        # Route yt-dlp's Instagram API calls to i.instagram.com instead of www.instagram.com
        ig.InstagramBaseIE._API_BASE_URL = property(lambda self: "https://i.instagram.com/api/v1")
        logger.info("Patched yt-dlp InstagramBaseIE._API_BASE_URL -> https://i.instagram.com/api/v1")
    except Exception as exc:
        logger.warning("Failed to patch yt-dlp InstagramBaseIE: %s", exc)

    try:
        import instaloader
        import instaloader.instaloadercontext as ilc

        # 1. Fix copy_session dropping proxies in Instaloader
        orig_copy_session = ilc.copy_session

        def patched_copy_session(session: Any, request_timeout: float | None = None) -> Any:
            s = orig_copy_session(session, request_timeout)
            if getattr(session, "proxies", None):
                s.proxies = session.proxies.copy()
            return s

        ilc.copy_session = patched_copy_session

        # 2. Redirect GraphQL / API queries from www.instagram.com to i.instagram.com
        orig_get_json = ilc.InstaloaderContext.get_json

        def patched_get_json(self: Any, path: str, params: dict[str, Any], host: str = "www.instagram.com", **kwargs: Any) -> dict[str, Any]:
            if host == "www.instagram.com":
                host = "i.instagram.com"
            return orig_get_json(self, path, params, host=host, **kwargs)

        ilc.InstaloaderContext.get_json = patched_get_json

        logger.info("Patched Instaloader copy_session & get_json -> i.instagram.com")
    except Exception as exc:
        logger.warning("Failed to patch Instaloader: %s", exc)
