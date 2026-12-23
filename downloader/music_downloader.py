from __future__ import annotations

import asyncio
import hashlib
import html as html_lib
import json
import logging
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import requests
from curl_cffi import requests as cffi_requests

from app.config import Settings
from downloader.base import DownloadError, MetadataError, UnsupportedUrlError
from downloader.ytdlp_downloader import _clear_poisoned_ffmpeg_cache, _youtube_extractor_args
from video.metadata import VideoMetadata

logger = logging.getLogger(__name__)

MAX_PLAYLIST_TRACKS = 15
NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)
SPOTIFY_URL_RE = re.compile(r"/(?:intl-[a-z-]+/)?(track|album|playlist)/([A-Za-z0-9]+)", re.IGNORECASE)
YM_TRACK_RE = re.compile(r"/track/(\d+)")
YM_ALBUM_RE = re.compile(r"/album/(\d+)")
YM_USER_PLAYLIST_RE = re.compile(r"/users/([^/]+)/playlists/(\d+)")
YM_UUID_PLAYLIST_RE = re.compile(r"/playlists?/([^/?#]+)")
YM_SIGN_SALT = "XGRlBW9FXlekgbPrRHuSiA"


@dataclass(frozen=True)
class MusicTrack:
    title: str
    artist: str | None
    album: str | None
    duration: float | None
    cover_url: str | None
    source_url: str
    direct_url: str | None = None  # Set for SoundCloud / YT Music; None -> ytsearch1
    yandex_track_id: str | None = None  # Set for Yandex Music direct 320k MP3 download


@dataclass(frozen=True)
class DownloadedTrack:
    audio_path: Path
    metadata: VideoMetadata
    thumbnail_path: Path | None = None


class MusicDownloader:
    def __init__(self, settings: Settings, platform: str, content_type: str) -> None:
        self.settings = settings
        self.platform = platform
        self.content_type = content_type

    async def get_metadata(self, url: str) -> VideoMetadata:
        try:
            return await asyncio.to_thread(self._get_metadata_sync, url)
        except (MetadataError, UnsupportedUrlError):
            raise
        except Exception as exc:
            logger.exception("Music metadata extraction failed (%s)", self.platform)
            raise MetadataError("Failed to extract music metadata") from exc

    async def download_tracks(
        self,
        url: str,
        work_dir: Path,
        progress_hook: Callable[[dict[str, Any]], None] | None = None,
    ) -> list[DownloadedTrack]:
        work_dir.mkdir(parents=True, exist_ok=True)
        try:
            return await asyncio.to_thread(self._download_tracks_sync, url, work_dir, progress_hook)
        except DownloadError:
            raise
        except Exception as exc:
            logger.exception("Music download failed (%s)", self.platform)
            raise DownloadError("Failed to download music") from exc

    def _proxies(self) -> dict[str, str] | None:
        if self.settings.proxy_url:
            return {"http": self.settings.proxy_url, "https": self.settings.proxy_url}
        return None

    def _resolve_tracks(self, url: str) -> tuple[str, str | None, str | None, list[MusicTrack]]:
        """Return (collection_title, collection_artist, cover_url, tracks)."""
        if self.platform == "Spotify":
            return self._parse_spotify(url)
        if self.platform == "Apple Music":
            return self._parse_apple_music(url)
        if self.platform == "Shazam":
            return self._parse_shazam(url)
        if self.platform == "Yandex Music":
            return self._parse_yandex_music(url)
        return self._parse_ytdlp_music(url)

    def _get_metadata_sync(self, url: str) -> VideoMetadata:
        title, artist, cover_url, tracks = self._resolve_tracks(url)
        if not tracks:
            raise MetadataError("No tracks found")

        if len(tracks) > 1 or self.content_type == "music_playlist":
            display_title = f"🎧 Плейлист ({len(tracks)} треков): {title}"
            total_dur = sum(t.duration for t in tracks if t.duration) or None
            return VideoMetadata(
                title=display_title,
                uploader=artist,
                thumbnail=cover_url,
                duration=total_dur,
                platform=self.platform,
                content_type="music_playlist",
                webpage_url=url,
            )

        t = tracks[0]
        return VideoMetadata(
            title=t.title,
            uploader=t.artist,
            thumbnail=t.cover_url or cover_url,
            duration=t.duration,
            platform=self.platform,
            content_type="music_track",
            webpage_url=url,
        )

    def _download_tracks_sync(
        self,
        url: str,
        work_dir: Path,
        progress_hook: Callable[[dict[str, Any]], None] | None = None,
    ) -> list[DownloadedTrack]:
        _, _, collection_cover, tracks = self._resolve_tracks(url)
        if not tracks:
            raise DownloadError("No tracks found to download")

        results: list[DownloadedTrack] = []
        for idx, track in enumerate(tracks[:MAX_PLAYLIST_TRACKS]):
            track_dir = work_dir / f"track_{idx:02d}"
            track_dir.mkdir(parents=True, exist_ok=True)
            try:
                audio_path = self._download_single_track(track, track_dir, progress_hook)
                cover_url = track.cover_url or collection_cover
                thumb_path = self._download_cover_thumbnail(cover_url, track_dir) if cover_url else None
                self._tag_mp3(audio_path, track, thumb_path)
                meta = VideoMetadata(
                    title=track.title,
                    uploader=track.artist,
                    thumbnail=cover_url,
                    duration=track.duration,
                    platform=self.platform,
                    content_type="music_track",
                    webpage_url=track.source_url,
                )
                results.append(DownloadedTrack(audio_path=audio_path, metadata=meta, thumbnail_path=thumb_path))
            except Exception as exc:
                logger.warning("Failed to download track %s - %s: %s", track.artist, track.title, exc)
                if len(tracks) == 1:
                    raise DownloadError(f"Failed to download track: {exc}") from exc

        if not results:
            raise DownloadError("No tracks could be downloaded")
        return results

    def _parse_spotify(self, url: str) -> tuple[str, str | None, str | None, list[MusicTrack]]:
        session = cffi_requests.Session(impersonate="chrome", proxies=self._proxies())
        if "spotify.link" in url:
            r_redir = session.get(url, timeout=15, allow_redirects=True)
            url = str(r_redir.url)

        match = SPOTIFY_URL_RE.search(urlparse(url).path)
        if not match:
            raise UnsupportedUrlError("Could not parse Spotify URL")
        kind, item_id = match.group(1).lower(), match.group(2)

        resp = session.get(f"https://open.spotify.com/embed/{kind}/{item_id}", timeout=15)
        resp.raise_for_status()

        data_match = NEXT_DATA_RE.search(resp.text)
        if not data_match:
            raise MetadataError("Spotify embed data not found")

        payload = json.loads(data_match.group(1))
        entity = (
            (((payload.get("props") or {}).get("pageProps") or {}).get("state") or {})
            .get("data", {})
            .get("entity", {})
        )
        if not entity:
            raise MetadataError("Spotify entity missing")

        cover_url = _extract_spotify_cover(entity)
        title = entity.get("name") or entity.get("title") or "Spotify"

        if kind == "track":
            artists = ", ".join(a.get("name", "") for a in (entity.get("artists") or []) if a.get("name"))
            dur_ms = entity.get("duration") or 0
            track = MusicTrack(
                title=title,
                artist=artists or None,
                album=None,
                duration=(dur_ms / 1000.0) if dur_ms else None,
                cover_url=cover_url,
                source_url=f"https://open.spotify.com/track/{item_id}",
            )
            return title, artists or None, cover_url, [track]

        # Album or playlist
        subtitle = entity.get("subtitle") or None
        tracks: list[MusicTrack] = []
        for item in (entity.get("trackList") or [])[:MAX_PLAYLIST_TRACKS]:
            t_title = item.get("title")
            if not t_title:
                continue
            t_artist = item.get("subtitle") or subtitle
            dur_ms = item.get("duration") or 0
            tracks.append(
                MusicTrack(
                    title=t_title,
                    artist=t_artist,
                    album=title if kind == "album" else None,
                    duration=(dur_ms / 1000.0) if dur_ms else None,
                    cover_url=cover_url,
                    source_url=url,
                )
            )
        return title, subtitle, cover_url, tracks

    def _parse_apple_music(self, url: str) -> tuple[str, str | None, str | None, list[MusicTrack]]:
        session = cffi_requests.Session(impersonate="chrome", proxies=self._proxies())
        resp = session.get(url, timeout=15)
        resp.raise_for_status()
        text = resp.text

        title_m = re.search(r"<title>(.*?)</title>", text, re.S)
        og_img_m = re.search(r'property="og:image"\s+content="([^"]+)"', text)
        cover_url = og_img_m.group(1) if og_img_m else None

        raw_title = html_lib.unescape(title_m.group(1)).strip("\u200e \n\r\t") if title_m else ""
        # Format: "Never Gonna Give You Up - Song by Rick Astley - Apple Music"
        clean = re.sub(r"\s*[-–—]\s*Apple\s+Music\s*$", "", raw_title, flags=re.I)
        artist: str | None = None
        track_title = clean or "Apple Music Track"
        by_match = re.match(r"^(.*?)\s*[-–—]\s*(?:Song|Песня|Single|Album|Альбом).*?\s+(?:by|от)\s+(.+)$", clean, re.I)
        if by_match:
            track_title = by_match.group(1).strip()
            artist = by_match.group(2).strip()
        elif " — " in clean:
            parts = clean.split(" — ", 1)
            track_title, artist = parts[0].strip(), parts[1].strip()

        track = MusicTrack(
            title=track_title,
            artist=artist,
            album=None,
            duration=None,
            cover_url=cover_url,
            source_url=url,
        )
        return track_title, artist, cover_url, [track]

    def _parse_shazam(self, url: str) -> tuple[str, str | None, str | None, list[MusicTrack]]:
        session = cffi_requests.Session(impersonate="chrome", proxies=self._proxies())
        resp = session.get(url, timeout=15, allow_redirects=True)
        resp.raise_for_status()
        text = resp.text

        title_m = re.search(r"<title>(.*?)</title>", text, re.S)
        og_img_m = re.search(r'property="og:image"\s+content="([^"]+)"', text)
        cover_url = og_img_m.group(1) if og_img_m else None

        raw_title = html_lib.unescape(title_m.group(1)).strip("\u200e \n\r\t") if title_m else ""
        # Example: "Судно (Борис Рыжий) - Molchat Doma: Song Lyrics, Music Videos & Concerts"
        clean = re.sub(r":\s*Song Lyrics.*$", "", raw_title, flags=re.I)
        clean = re.sub(r"\s*[|—–-]\s*Shazam\s*$", "", clean, flags=re.I).strip()

        artist: str | None = None
        track_title = clean or "Shazam Track"
        if " - " in clean:
            parts = clean.rsplit(" - ", 1)
            track_title, artist = parts[0].strip(), parts[1].strip()
        elif " — " in clean:
            parts = clean.rsplit(" — ", 1)
            track_title, artist = parts[0].strip(), parts[1].strip()

        track = MusicTrack(
            title=track_title,
            artist=artist,
            album=None,
            duration=None,
            cover_url=cover_url,
            source_url=url,
        )
        return track_title, artist, cover_url, [track]

    def _parse_yandex_music(self, url: str) -> tuple[str, str | None, str | None, list[MusicTrack]]:
        path = urlparse(url).path
        session = cffi_requests.Session(impersonate="chrome", proxies=self._proxies())
        headers = {"Accept-Language": "ru"}

        # 1. Single track (either /album/<id>/track/<id> or /track/<id>)
        track_match = YM_TRACK_RE.search(path)
        if track_match:
            track_id = track_match.group(1)
            resp = session.get(f"https://api.music.yandex.net/tracks/{track_id}", headers=headers, timeout=15)
            resp.raise_for_status()
            items = resp.json().get("result") or []
            if not items:
                raise MetadataError("Yandex Music track not found")
            track = _ym_dict_to_track(items[0], source_url=url)
            return track.title, track.artist, track.cover_url, [track]

        # 2. Album (/album/<id>)
        album_match = YM_ALBUM_RE.search(path)
        if album_match:
            album_id = album_match.group(1)
            resp = session.get(
                f"https://api.music.yandex.net/albums/{album_id}/with-tracks",
                headers=headers,
                timeout=15,
            )
            resp.raise_for_status()
            alb = resp.json().get("result") or {}
            title = alb.get("title") or "Альбом"
            artist = ", ".join(a.get("name", "") for a in (alb.get("artists") or []) if a.get("name")) or None
            cover_url = _yandex_cover_url(alb.get("coverUri") or alb.get("ogImage"))
            tracks: list[MusicTrack] = []
            for volume in alb.get("volumes") or []:
                for raw in volume:
                    tracks.append(_ym_dict_to_track(raw, source_url=url, fallback_album=title, fallback_cover=cover_url))
                    if len(tracks) >= MAX_PLAYLIST_TRACKS:
                        break
                if len(tracks) >= MAX_PLAYLIST_TRACKS:
                    break
            return title, artist, cover_url, tracks

        # 3. Playlist (/users/<owner>/playlists/<kind> or /playlists/<uuid>)
        user_pl_match = YM_USER_PLAYLIST_RE.search(path)
        uuid_pl_match = YM_UUID_PLAYLIST_RE.search(path)
        if user_pl_match:
            owner, kind = user_pl_match.group(1), user_pl_match.group(2)
            api_url = f"https://api.music.yandex.net/users/{owner}/playlists/{kind}"
        elif uuid_pl_match:
            api_url = f"https://api.music.yandex.net/playlist/{uuid_pl_match.group(1)}"
        else:
            raise UnsupportedUrlError("Could not parse Yandex Music URL")

        resp = session.get(api_url, headers=headers, timeout=15)
        resp.raise_for_status()
        pl = resp.json().get("result") or {}
        title = pl.get("title") or "Плейлист"
        owner_name = (pl.get("owner") or {}).get("name")
        cover_obj = pl.get("cover") or {}
        cover_uri = cover_obj.get("uri") or (cover_obj.get("itemsUri") or [None])[0] or pl.get("ogImage")
        cover_url = _yandex_cover_url(cover_uri)
        tracks = []
        for entry in (pl.get("tracks") or [])[:MAX_PLAYLIST_TRACKS]:
            raw = entry.get("track") if isinstance(entry, dict) and "track" in entry else entry
            if isinstance(raw, dict) and raw.get("title"):
                tracks.append(_ym_dict_to_track(raw, source_url=url, fallback_cover=cover_url))
        return title, owner_name, cover_url, tracks

    def _parse_ytdlp_music(self, url: str) -> tuple[str, str | None, str | None, list[MusicTrack]]:
        import yt_dlp

        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": "in_playlist",
            "playlistend": MAX_PLAYLIST_TRACKS,
            "cachedir": str(self.settings.cache_dir),
            "socket_timeout": 30,
            "remote_components": ["ejs:github"],
        }
        if self.platform == "YouTube Music":
            opts["extractor_args"] = _youtube_extractor_args()
        if self.settings.proxy_url:
            opts["proxy"] = self.settings.proxy_url
        if self.settings.ytdlp_cookies_path.exists():
            opts["cookiefile"] = str(self.settings.ytdlp_cookies_path)

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if not isinstance(info, dict):
                    raise MetadataError("Unexpected yt-dlp music metadata")
        except Exception as exc:
            if self.platform == "SoundCloud":
                logger.info("SoundCloud yt-dlp extraction failed (%s); falling back to oEmbed", exc)
                return self._parse_soundcloud_oembed(url)
            raise

        if info.get("entries"):
            entries = [e for e in info["entries"] if isinstance(e, dict)][:MAX_PLAYLIST_TRACKS]
            pl_title = info.get("title") or "Плейлист"
            pl_artist = info.get("uploader") or info.get("channel")
            pl_cover = info.get("thumbnail")
            tracks: list[MusicTrack] = []
            for e in entries:
                entry_url = e.get("url") or e.get("webpage_url")
                if not entry_url:
                    continue
                if self.platform == "YouTube Music" and not entry_url.startswith("http"):
                    entry_url = f"https://music.youtube.com/watch?v={entry_url}"
                tracks.append(
                    MusicTrack(
                        title=e.get("title") or "Track",
                        artist=e.get("artist") or e.get("uploader") or pl_artist,
                        album=pl_title,
                        duration=float(e["duration"]) if e.get("duration") else None,
                        cover_url=e.get("thumbnail") or pl_cover,
                        source_url=entry_url,
                        direct_url=entry_url,
                    )
                )
            return pl_title, pl_artist, pl_cover, tracks

        t_title = info.get("track") or info.get("title") or "Track"
        t_artist = info.get("artist") or info.get("uploader") or info.get("channel")
        cover = info.get("thumbnail")
        track = MusicTrack(
            title=t_title,
            artist=t_artist,
            album=info.get("album"),
            duration=float(info["duration"]) if info.get("duration") else None,
            cover_url=cover,
            source_url=info.get("webpage_url") or url,
            direct_url=url,
        )
        return t_title, t_artist, cover, [track]

    def _parse_soundcloud_oembed(self, url: str) -> tuple[str, str | None, str | None, list[MusicTrack]]:
        session = cffi_requests.Session(impersonate="chrome", proxies=self._proxies())
        if "on.soundcloud.com" in url:
            r_redir = session.get(url, timeout=15, allow_redirects=True)
            url = str(r_redir.url)

        resp = session.get(
            "https://soundcloud.com/oembed",
            params={"format": "json", "url": url},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        raw_title = (data.get("title") or "").strip()
        artist = (data.get("author_name") or "").strip() or None
        cover_url = data.get("thumbnail_url")

        track_title = raw_title or "SoundCloud Track"
        if artist and track_title.lower().endswith(f" by {artist.lower()}"):
            track_title = track_title[: -(len(artist) + 4)].strip()

        track = MusicTrack(
            title=track_title,
            artist=artist,
            album=None,
            duration=None,
            cover_url=cover_url,
            source_url=url,
            direct_url=None,  # DRM-protected on SoundCloud -> resolve full audio via ytsearch1
        )
        return track_title, artist, cover_url, [track]

    def _search_youtube_video_url(self, query: str) -> str | None:
        try:
            session = cffi_requests.Session(impersonate="chrome", proxies=self._proxies())
            resp = session.get(
                "https://www.youtube.com/results",
                params={"search_query": query},
                cookies={"SOCS": "CAESEwgDEgk0ODE3Nzk3MjQaAmVuIAEaBgiA_LyaBg"},
                timeout=15,
            )
            resp.raise_for_status()
            ids = re.findall(r'"videoId":"([A-Za-z0-9_-]{11})"', resp.text)
            if ids:
                return f"https://www.youtube.com/watch?v={ids[0]}"
        except Exception as exc:
            logger.warning("YouTube HTML search failed for %r: %s", query, exc)
        return None

    def _download_yandex_direct(self, track_id: str, work_dir: Path) -> Path | None:
        token = self.settings.yandex_music_token
        if not token:
            return None
        try:
            session = cffi_requests.Session(impersonate="chrome", proxies=self._proxies())
            headers = {"Authorization": f"OAuth {token}", "Accept-Language": "ru"}
            r_info = session.get(
                f"https://api.music.yandex.net/tracks/{track_id}/download-info",
                headers=headers,
                timeout=15,
            )
            r_info.raise_for_status()
            variants = r_info.json().get("result") or []
            mp3_variants = [v for v in variants if v.get("codec") == "mp3" and v.get("downloadInfoUrl")]
            if not mp3_variants:
                return None
            best = max(mp3_variants, key=lambda v: int(v.get("bitrateInKbps") or 0))
            dl_info_url = best["downloadInfoUrl"]
            sep = "&" if "?" in dl_info_url else "?"
            r_dl = session.get(f"{dl_info_url}{sep}format=json", headers=headers, timeout=15)
            r_dl.raise_for_status()
            dl_data = r_dl.json()
            host = dl_data["host"]
            path = dl_data["path"]
            ts = dl_data["ts"]
            s = dl_data["s"]
            sign = hashlib.md5(f"{YM_SIGN_SALT}{path.lstrip('/')}{s}".encode("utf-8")).hexdigest()
            mp3_url = f"https://{host}/get-mp3/{sign}/{ts}{path}"

            r_audio = session.get(mp3_url, timeout=60)
            r_audio.raise_for_status()
            if len(r_audio.content) < 10_000:
                return None
            out_path = work_dir / f"ym_{track_id}.mp3"
            out_path.write_bytes(r_audio.content)
            logger.info(
                "Downloaded Yandex Music track %s directly (%s kbps, %.2f MB)",
                track_id,
                best.get("bitrateInKbps"),
                len(r_audio.content) / 1024 / 1024,
            )
            return out_path
        except Exception as exc:
            logger.warning("Direct Yandex Music download failed for %s (%s); using fallback", track_id, exc)
            return None

    def _download_single_track(
        self,
        track: MusicTrack,
        work_dir: Path,
        progress_hook: Callable[[dict[str, Any]], None] | None,
    ) -> Path:
        import yt_dlp

        _clear_poisoned_ffmpeg_cache()
        if track.yandex_track_id and self.settings.yandex_music_token:
            direct_mp3 = self._download_yandex_direct(track.yandex_track_id, work_dir)
            if direct_mp3 is not None:
                return direct_mp3

        candidates: list[tuple[str, bool]] = []
        if track.direct_url:
            candidates.append((track.direct_url, True))
        else:
            base_query = f"{track.artist or ''} - {track.title}".strip(" -")
            yt_url = self._search_youtube_video_url(f"{base_query} audio")
            if yt_url:
                candidates.append((yt_url, True))
            # SoundCloud fallback when YouTube player API returns 403 / unavailable
            candidates.append((f"scsearch1:{base_query}", False))

        last_exc: Exception | None = None
        for query_or_url, use_yt_args in candidates:
            opts: dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
                "noprogress": True,
                "noplaylist": True,
                "ffmpeg_location": "/usr/bin",
                "cachedir": str(self.settings.cache_dir),
                "retries": 2,
                "socket_timeout": 30,
                "geo_bypass": True,
                "remote_components": ["ejs:github"],
                "outtmpl": str(work_dir / "%(id)s.%(ext)s"),
                "format": "bestaudio/best",
                "postprocessors": [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    },
                ],
            }
            if use_yt_args:
                opts["extractor_args"] = _youtube_extractor_args()
                if self.settings.ytdlp_cookies_path.exists():
                    opts["cookiefile"] = str(self.settings.ytdlp_cookies_path)
            if self.settings.proxy_url:
                opts["proxy"] = self.settings.proxy_url
            if progress_hook:
                opts["progress_hooks"] = [progress_hook]

            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    ydl.extract_info(query_or_url, download=True)
                mp3s = [p for p in work_dir.iterdir() if p.is_file() and p.suffix.lower() == ".mp3"]
                if mp3s:
                    return max(mp3s, key=lambda p: p.stat().st_mtime)
            except Exception as exc:
                last_exc = exc
                logger.warning("Audio source %s failed (%s); trying next fallback", query_or_url, exc)

        raise DownloadError(f"MP3 file was not produced: {last_exc}")

    def _download_cover_thumbnail(self, cover_url: str, work_dir: Path) -> Path | None:
        raw_cover = work_dir / "cover_raw.jpg"
        thumb = work_dir / "thumb.jpg"
        try:
            resp = requests.get(cover_url, proxies=self._proxies(), timeout=15)
            resp.raise_for_status()
            raw_cover.write_bytes(resp.content)
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(raw_cover),
                    "-vf",
                    "scale=320:320:force_original_aspect_ratio=decrease",
                    "-q:v",
                    "4",
                    str(thumb),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            if thumb.exists() and thumb.stat().st_size <= 200 * 1024:
                return thumb
        except Exception:
            logger.debug("Failed to fetch/resize cover thumbnail", exc_info=True)
        return None

    @staticmethod
    def _tag_mp3(audio_path: Path, track: MusicTrack, thumb_path: Path | None) -> None:
        tagged = audio_path.with_name(f"{audio_path.stem}_tagged.mp3")
        cmd = ["ffmpeg", "-y", "-i", str(audio_path)]
        if thumb_path and thumb_path.exists():
            cmd.extend(["-i", str(thumb_path), "-map", "0:0", "-map", "1:0", "-c", "copy", "-id3v2_version", "3"])
        else:
            cmd.extend(["-c", "copy", "-id3v2_version", "3"])
        if track.title:
            cmd.extend(["-metadata", f"title={track.title}"])
        if track.artist:
            cmd.extend(["-metadata", f"artist={track.artist}"])
        if track.album:
            cmd.extend(["-metadata", f"album={track.album}"])
        cmd.append(str(tagged))
        try:
            proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20, check=False)
            if proc.returncode == 0 and tagged.exists() and tagged.stat().st_size > 0:
                tagged.replace(audio_path)
            else:
                tagged.unlink(missing_ok=True)
        except Exception:
            tagged.unlink(missing_ok=True)


def _extract_spotify_cover(entity: dict[str, Any]) -> str | None:
    images = (entity.get("visualIdentity") or {}).get("image") or []
    if images and isinstance(images, list):
        return images[0].get("url")
    cover_art = (entity.get("coverArt") or {}).get("sources") or []
    if cover_art and isinstance(cover_art, list):
        return cover_art[0].get("url")
    return None


def _yandex_cover_url(uri: str | None) -> str | None:
    if not uri:
        return None
    clean = uri.replace("%%", "600x600")
    if clean.startswith(("http://", "https://")):
        return clean
    return f"https://{clean.lstrip('/')}"


def _ym_dict_to_track(
    raw: dict[str, Any],
    *,
    source_url: str,
    fallback_album: str | None = None,
    fallback_cover: str | None = None,
) -> MusicTrack:
    title = raw.get("title") or "Track"
    version = raw.get("version")
    if version:
        title = f"{title} ({version})"
    artists = ", ".join(a.get("name", "") for a in (raw.get("artists") or []) if a.get("name")) or None
    albums = raw.get("albums") or []
    album = (albums[0].get("title") if albums and isinstance(albums[0], dict) else None) or fallback_album
    dur_ms = raw.get("durationMs") or 0
    cover = _yandex_cover_url(raw.get("coverUri") or raw.get("ogImage")) or fallback_cover
    return MusicTrack(
        title=title,
        artist=artists,
        album=album,
        duration=(dur_ms / 1000.0) if dur_ms else None,
        cover_url=cover,
        source_url=source_url,
        yandex_track_id=str(raw.get("id") or "") or None,
    )
