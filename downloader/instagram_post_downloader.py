from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import requests
from curl_cffi import requests as cffi_requests

from app.config import Settings
from downloader.base import DownloadError, InstagramAuthError, MetadataError, UnsupportedUrlError
from video.metadata import VideoMetadata

logger = logging.getLogger(__name__)

SHORTCODE_RE = re.compile(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", re.IGNORECASE)
CONTEXT_JSON_RE = re.compile(r'"contextJSON":"((?:\\.|[^"\\])*)"')


@dataclass(frozen=True)
class _MediaItem:
    url: str
    is_video: bool


@dataclass(frozen=True)
class _ParsedPost:
    shortcode: str
    typename: str
    owner_username: str | None
    caption: str | None
    thumbnail_url: str | None
    video_duration: float | None
    items: list[_MediaItem]

    @property
    def is_carousel(self) -> bool:
        return self.typename == "GraphSidecar" or len(self.items) > 1

    @property
    def is_video(self) -> bool:
        return len(self.items) == 1 and self.items[0].is_video


class InstagramPostDownloader:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        if self.settings.proxy_url:
            os.environ["http_proxy"] = self.settings.proxy_url
            os.environ["https_proxy"] = self.settings.proxy_url
            os.environ["HTTP_PROXY"] = self.settings.proxy_url
            os.environ["HTTPS_PROXY"] = self.settings.proxy_url
            os.environ["no_proxy"] = "telegram-bot-api,bgutil-provider,localhost,127.0.0.1,172.16.0.0/12,192.168.0.0/16"
            os.environ["NO_PROXY"] = "telegram-bot-api,bgutil-provider,localhost,127.0.0.1,172.16.0.0/12,192.168.0.0/16"

    async def get_metadata(self, url: str) -> VideoMetadata:
        try:
            return await asyncio.to_thread(self._get_metadata_sync, url)
        except (InstagramAuthError, MetadataError, UnsupportedUrlError):
            raise
        except Exception as exc:
            logger.exception("Instagram Post metadata extraction failed")
            raise MetadataError("Failed to extract Instagram Post metadata") from exc

    async def download(
        self,
        url: str,
        work_dir: Path,
        progress_hook: Callable[[dict[str, Any]], None] | None = None,
    ) -> list[Path]:
        work_dir.mkdir(parents=True, exist_ok=True)
        try:
            return await asyncio.to_thread(self._download_sync, url, work_dir, progress_hook)
        except (InstagramAuthError, DownloadError):
            raise
        except Exception as exc:
            logger.exception("Instagram Post download failed")
            raise DownloadError("Failed to download Instagram Post") from exc

    def _get_metadata_sync(self, url: str) -> VideoMetadata:
        shortcode = _extract_shortcode(url)
        post = self._fetch_post(shortcode)

        media_count = len(post.items)
        caption_preview = (post.caption or "").strip().replace("\n", " ")
        if len(caption_preview) > 80:
            caption_preview = caption_preview[:77] + "..."

        if post.is_carousel:
            title = (
                f"📸 Альбом ({media_count} медиа): {caption_preview}"
                if caption_preview
                else f"📸 Альбом ({media_count} медиа)"
            )
        elif post.is_video:
            title = f"🎬 Видео: {caption_preview}" if caption_preview else "🎬 Видео"
        else:
            title = f"🖼️ Фото: {caption_preview}" if caption_preview else "🖼️ Фото"

        content_type = "instagram_reel" if post.is_video else "instagram_post"

        return VideoMetadata(
            title=title,
            description=post.caption,
            thumbnail=post.thumbnail_url,
            duration=post.video_duration,
            uploader=f"@{post.owner_username}" if post.owner_username else None,
            platform="Instagram",
            content_type=content_type,
            webpage_url=f"https://www.instagram.com/p/{shortcode}/",
        )

    def _download_sync(
        self,
        url: str,
        work_dir: Path,
        progress_hook: Callable[[dict[str, Any]], None] | None = None,
    ) -> list[Path]:
        shortcode = _extract_shortcode(url)
        try:
            post = self._fetch_post(shortcode)
        except MetadataError as exc:
            raise DownloadError("Failed to fetch Instagram Post") from exc

        proxies = self._proxies()
        downloaded: list[Path] = []

        for idx, item in enumerate(post.items[:10]):  # Telegram media group limit is 10
            ext = ".mp4" if item.is_video else ".jpg"
            target_file = work_dir / f"{idx:02d}{ext}"
            _download_file(item.url, target_file, proxies, progress_hook)
            downloaded.append(target_file)

        if not downloaded:
            raise DownloadError("No media files were downloaded")

        return downloaded

    def _proxies(self) -> dict[str, str] | None:
        if self.settings.proxy_url:
            return {"http": self.settings.proxy_url, "https": self.settings.proxy_url}
        return None

    def _fetch_post(self, shortcode: str) -> _ParsedPost:
        # 1. Primary: embed/captioned endpoint via curl_cffi (immune to GraphQL rate limits on WARP/VPS IPs)
        try:
            return self._fetch_via_embed(shortcode)
        except Exception as embed_exc:
            logger.warning("Instagram embed extraction failed for %s (%s), falling back to Instaloader", shortcode, embed_exc)

        # 2. Fallback: Instaloader GraphQL
        try:
            return self._fetch_via_instaloader(shortcode)
        except Exception as il_exc:
            logger.warning("Instaloader failed to fetch post %s: %s", shortcode, il_exc)
            raise MetadataError("Failed to fetch Instagram Post") from il_exc

    def _fetch_via_embed(self, shortcode: str) -> _ParsedPost:
        session = cffi_requests.Session(impersonate="chrome", proxies=self._proxies())
        resp = session.get(
            f"https://www.instagram.com/p/{shortcode}/embed/captioned/",
            timeout=15,
        )
        resp.raise_for_status()

        match = CONTEXT_JSON_RE.search(resp.text)
        if not match:
            raise MetadataError("Instagram embed contextJSON not found")

        raw_json_str = json.loads('"' + match.group(1) + '"')
        data = json.loads(raw_json_str)
        gql = (data.get("gql_data") or {}).get("shortcode_media") or {}
        if not gql:
            raise MetadataError("Instagram embed gql_data.shortcode_media is empty")

        typename = gql.get("__typename") or "GraphImage"
        owner = (gql.get("owner") or {}).get("username")
        caption_edges = ((gql.get("edge_media_to_caption") or {}).get("edges")) or []
        caption = caption_edges[0]["node"].get("text") if caption_edges else None
        thumbnail_url = gql.get("display_url")
        raw_duration = gql.get("video_duration")
        duration = float(raw_duration) if raw_duration else None

        items: list[_MediaItem] = []
        if typename == "GraphSidecar":
            for edge in ((gql.get("edge_sidecar_to_children") or {}).get("edges") or []):
                node = edge.get("node") or {}
                is_video = bool(node.get("is_video"))
                media_url = node.get("video_url") if is_video else node.get("display_url")
                if media_url:
                    items.append(_MediaItem(url=media_url, is_video=is_video))
        else:
            is_video = bool(gql.get("is_video"))
            media_url = gql.get("video_url") if is_video else gql.get("display_url")
            if media_url:
                items.append(_MediaItem(url=media_url, is_video=is_video))

        if not items:
            raise MetadataError("No media items found in Instagram embed data")

        logger.info(
            "Instagram embed extracted shortcode=%s type=%s items=%d owner=%s",
            shortcode,
            typename,
            len(items),
            owner,
        )
        return _ParsedPost(
            shortcode=shortcode,
            typename=typename,
            owner_username=owner,
            caption=caption,
            thumbnail_url=thumbnail_url,
            video_duration=duration,
            items=items,
        )

    def _fetch_via_instaloader(self, shortcode: str) -> _ParsedPost:
        import instaloader

        loader = self._init_loader()
        post = instaloader.Post.from_shortcode(loader.context, shortcode)

        items: list[_MediaItem] = []
        if post.typename == "GraphSidecar":
            for node in post.get_sidecar_nodes():
                media_url = node.video_url if node.is_video else node.display_url
                if media_url:
                    items.append(_MediaItem(url=media_url, is_video=bool(node.is_video)))
        elif post.is_video and post.video_url:
            items.append(_MediaItem(url=post.video_url, is_video=True))
        elif post.url:
            items.append(_MediaItem(url=post.url, is_video=False))

        if not items:
            raise MetadataError("No media items found via Instaloader")

        raw_duration = getattr(post, "video_duration", None)
        return _ParsedPost(
            shortcode=shortcode,
            typename=post.typename,
            owner_username=post.owner_username,
            caption=post.caption,
            thumbnail_url=post.url,
            video_duration=float(raw_duration) if raw_duration else None,
            items=items,
        )

    def _init_loader(self):
        import instaloader
        from utils.instagram_patch import apply_instagram_patches

        apply_instagram_patches()

        loader = instaloader.Instaloader(
            quiet=True,
            download_pictures=False,
            download_videos=False,
            download_comments=False,
            save_metadata=False,
            compress_json=False,
            sleep=False,
        )
        proxies = self._proxies()
        if proxies:
            loader.context._session.proxies = proxies

        session_loaded = False
        if self.settings.instagram_session_path.exists():
            username = self.settings.instagram_username or "session"
            try:
                loader.load_session_from_file(username, str(self.settings.instagram_session_path))
                session_loaded = True
            except Exception:
                logger.warning("Could not load Instagram session file")

        if not session_loaded and getattr(self.settings, "ytdlp_cookies_path", None) and self.settings.ytdlp_cookies_path.exists():
            try:
                import http.cookiejar
                cj = http.cookiejar.MozillaCookieJar(str(self.settings.ytdlp_cookies_path))
                cj.load(ignore_discard=True, ignore_expires=True)
                loader.context._session.cookies.update(cj)
                logger.info("Loaded Instagram cookies from %s into Instaloader", self.settings.ytdlp_cookies_path)
            except Exception as exc:
                logger.warning("Failed to load cookies into Instaloader: %s", exc)

        return loader


def _extract_shortcode(url: str) -> str:
    parsed = urlparse(url)
    match = SHORTCODE_RE.search(parsed.path)
    if not match:
        raise UnsupportedUrlError("Could not extract shortcode from Instagram URL")
    return match.group(1)


def _download_file(
    url: str,
    target: Path,
    proxies: dict[str, str] | None,
    progress_hook: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Referer": "https://www.instagram.com/",
    }
    with requests.get(url, headers=headers, proxies=proxies, stream=True, timeout=30) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get("content-length") or 0)
        downloaded = 0
        t0 = time.time()
        with open(target, "wb") as f:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    f.write(chunk)
                    downloaded += len(chunk)
                    if progress_hook:
                        elapsed = time.time() - t0
                        speed = downloaded / elapsed if elapsed > 0 else None
                        eta = int((total - downloaded) / speed) if (speed and total > downloaded) else None
                        progress_hook({
                            "status": "downloading",
                            "downloaded_bytes": downloaded,
                            "total_bytes": total,
                            "speed": speed,
                            "eta": eta,
                        })
    if progress_hook:
        progress_hook({"status": "finished"})
