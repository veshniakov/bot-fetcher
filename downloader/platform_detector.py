from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

from downloader.base import InvalidUrlError, UnsupportedStoryUrlError, UnsupportedUrlError

SUPPORTED_MESSAGE = (
    "Поддерживаются: YouTube, YouTube Shorts, Instagram (Reels, посты, карусели, Stories), "
    "TikTok, Twitter (X), Reddit, Pinterest, VK Видео, "
    "а также музыка из Яндекс Музыки, Spotify, Apple Music, Shazam, SoundCloud и YouTube Music."
)


@dataclass(frozen=True)
class DetectedPlatform:
    url: str
    platform: str
    content_type: str
    domain: str
    story_username: str | None = None
    story_id: str | None = None


def detect_platform(url: str) -> DetectedPlatform:
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise InvalidUrlError("Invalid URL")

    domain = parsed.netloc.lower().removeprefix("www.")
    if _is_private_or_local(domain):
        raise UnsupportedUrlError("Local/private addresses are not supported")

    path = parsed.path.strip("/")
    path_parts = [part for part in path.split("/") if part]
    query = parse_qs(parsed.query)

    # 1. YouTube Music
    if domain == "music.youtube.com":
        if (path_parts and path_parts[0] == "playlist") or ("list" in query and "v" not in query):
            return DetectedPlatform(url, "YouTube Music", "music_playlist", domain)
        return DetectedPlatform(url, "YouTube Music", "music_track", domain)

    # 2. YouTube
    if _is_youtube_domain(domain):
        if path_parts and path_parts[0] in {"playlist", "live"}:
            raise UnsupportedUrlError("YouTube playlists and live streams are not supported")
        if "list" in query and "v" not in query and domain != "youtu.be":
            raise UnsupportedUrlError("YouTube playlists are not supported")
        content_type = "youtube_shorts" if path_parts[:1] == ["shorts"] else "youtube_video"
        return DetectedPlatform(url, "YouTube", content_type, domain)

    # 3. Spotify
    if _is_spotify_domain(domain):
        # Handle localized paths like /intl-ru/track/...
        clean_parts = [p for p in path_parts if not p.startswith("intl-")]
        kind = clean_parts[0].lower() if clean_parts else ""
        if kind in {"album", "playlist"} and len(clean_parts) >= 2:
            return DetectedPlatform(url, "Spotify", "music_playlist", domain)
        if kind == "track" and len(clean_parts) >= 2:
            return DetectedPlatform(url, "Spotify", "music_track", domain)
        if domain == "spotify.link":
            return DetectedPlatform(url, "Spotify", "music_track", domain)
        raise UnsupportedUrlError("Unsupported Spotify URL")

    # 4. Apple Music
    if domain == "music.apple.com":
        return DetectedPlatform(url, "Apple Music", "music_track", domain)

    # 4b. Shazam
    if domain in {"shazam.com", "m.shazam.com"}:
        return DetectedPlatform(url, "Shazam", "music_track", domain)

    # 4c. Yandex Music
    if _is_yandex_music_domain(domain):
        lower_parts = [p.lower() for p in path_parts]
        if "track" in lower_parts:
            return DetectedPlatform(url, "Yandex Music", "music_track", domain)
        if ("album" in lower_parts and len(path_parts) >= 2) or "playlists" in lower_parts or "playlist" in lower_parts:
            return DetectedPlatform(url, "Yandex Music", "music_playlist", domain)
        raise UnsupportedUrlError("Unsupported Yandex Music URL")

    # 5. SoundCloud
    if _is_soundcloud_domain(domain):
        if "sets" in [p.lower() for p in path_parts]:
            return DetectedPlatform(url, "SoundCloud", "music_playlist", domain)
        return DetectedPlatform(url, "SoundCloud", "music_track", domain)

    # 6. Instagram
    if _is_instagram_domain(domain):
        if not path_parts:
            raise UnsupportedUrlError("Instagram root URL is not supported")

        first_part = path_parts[0].lower()
        if first_part in {"reel", "reels"} and len(path_parts) >= 2:
            return DetectedPlatform(url, "Instagram", "instagram_reel", domain)
        if first_part in {"p", "tv"} and len(path_parts) >= 2:
            return DetectedPlatform(url, "Instagram", "instagram_post", domain)
        if first_part == "stories":
            if len(path_parts) >= 3 and path_parts[2].isdigit():
                return DetectedPlatform(
                    url=url,
                    platform="Instagram",
                    content_type="instagram_story",
                    domain=domain,
                    story_username=path_parts[1],
                    story_id=path_parts[2],
                )
            raise UnsupportedStoryUrlError("A direct Instagram Story link is required")

        raise UnsupportedUrlError("Unsupported Instagram URL")

    # 7. TikTok
    if _is_tiktok_domain(domain):
        return DetectedPlatform(url, "TikTok", "tiktok_video", domain)

    # 8. Twitter / X
    if _is_twitter_domain(domain):
        return DetectedPlatform(url, "Twitter", "twitter_video", domain)

    # 9. Reddit
    if _is_reddit_domain(domain):
        return DetectedPlatform(url, "Reddit", "reddit_video", domain)

    # 10. Pinterest
    if _is_pinterest_domain(domain):
        return DetectedPlatform(url, "Pinterest", "pinterest_video", domain)

    # 11. VK
    if _is_vk_domain(domain):
        return DetectedPlatform(url, "VK", "vk_video", domain)

    # 12. Generic web video
    return DetectedPlatform(url, "Web", "web_video", domain)


def _is_youtube_domain(domain: str) -> bool:
    return domain in {"youtube.com", "m.youtube.com", "youtu.be", "youtube-nocookie.com"}


def _is_spotify_domain(domain: str) -> bool:
    return domain in {"open.spotify.com", "play.spotify.com", "spotify.link"}


def _is_soundcloud_domain(domain: str) -> bool:
    return domain in {"soundcloud.com", "m.soundcloud.com", "on.soundcloud.com"}


def _is_yandex_music_domain(domain: str) -> bool:
    return domain in {"music.yandex.ru", "music.yandex.com", "music.yandex.by", "music.yandex.kz"}


def _is_instagram_domain(domain: str) -> bool:
    return domain in {"instagram.com", "m.instagram.com"}


def _is_tiktok_domain(domain: str) -> bool:
    return domain in {"tiktok.com", "vm.tiktok.com", "vt.tiktok.com", "m.tiktok.com"} or domain.endswith(".tiktok.com")


def _is_twitter_domain(domain: str) -> bool:
    return domain in {"twitter.com", "x.com", "mobile.twitter.com"}


def _is_reddit_domain(domain: str) -> bool:
    return domain in {"reddit.com", "redd.it", "v.redd.it", "m.reddit.com"} or domain.endswith(".reddit.com")


def _is_pinterest_domain(domain: str) -> bool:
    return domain in {"pinterest.com", "pin.it"} or domain.endswith(".pinterest.com")


def _is_vk_domain(domain: str) -> bool:
    return domain in {"vk.com", "m.vk.com", "vkvideo.ru"} or domain.endswith(".vk.com") or domain.endswith(".vkvideo.ru")


def _is_private_or_local(domain: str) -> bool:
    host = domain.split(":")[0].strip()
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback or ip.is_link_local
    except ValueError:
        return False
