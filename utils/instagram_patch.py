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
    Apply monkeypatches to bypass TSPU/DPI blocking of www.instagram.com.
    
    1. Patches yt-dlp to route Instagram API queries through i.instagram.com
       and avoids hanging on _real_initialize() downloading www.instagram.com.
    2. Patches Instaloader:
       - Preserves proxies in copy_session().
       - Redirects GraphQL / API queries to i.instagram.com.
       - Disables fetching www.instagram.com start page for _web_api_tokens and _csrf_token.
       - Disables unnecessary artificial rate-limiting sleeps.
    """
    global _patched
    if _patched:
        return
    _patched = True

    try:
        import yt_dlp.extractor.instagram as ig

        # Route yt-dlp's Instagram API calls to i.instagram.com instead of www.instagram.com
        ig.InstagramBaseIE._API_BASE_URL = property(lambda self: "https://i.instagram.com/api/v1")

        # Bypass downloading www.instagram.com/ in _real_initialize which times out on TSPU
        orig_real_init = ig.InstagramIE._real_initialize

        def patched_real_initialize(self: Any) -> None:
            if getattr(self, "_is_logged_in", False):
                self.write_debug("Found Instagram account cookies")
                return
            if not getattr(self, "_lsd_token", None):
                self._lsd_token = "dummy_lsd_token"
                self.write_debug("Set bypass lsd_token to avoid www.instagram.com timeout")

        ig.InstagramIE._real_initialize = patched_real_initialize

        logger.info("Patched yt-dlp InstagramBaseIE & InstagramIE -> i.instagram.com bypass")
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

        def patched_get_json(
            self: Any,
            path: str,
            params: dict[str, Any],
            host: str = "www.instagram.com",
            **kwargs: Any,
        ) -> dict[str, Any]:
            if host == "www.instagram.com":
                host = "i.instagram.com"
            return orig_get_json(self, path, params, host=host, **kwargs)

        ilc.InstaloaderContext.get_json = patched_get_json

        # 3. Bypass _web_api_tokens: i.instagram.com/api/graphql does not require LSD or start page
        ilc.InstaloaderContext._web_api_tokens = lambda self: {}

        # 4. Bypass _csrf_token fetching www.instagram.com start page on timeout
        def patched_csrf_token(self: Any) -> str:
            for c in getattr(self, "_session", []).cookies:
                if c.name == "csrftoken" and c.value:
                    return c.value
            return ""

        ilc.InstaloaderContext._csrf_token = patched_csrf_token

        # 5. Disable artificial randomized delay in Instaloader
        ilc.InstaloaderContext.do_sleep = lambda self: None

        logger.info("Patched Instaloader copy_session, get_json, tokens & sleeps -> i.instagram.com")
    except Exception as exc:
        logger.warning("Failed to patch Instaloader: %s", exc)
