from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shutil
import sys
import time
from dataclasses import dataclass

import requests

from app.config import Settings, load_settings
from downloader.instagram_post_downloader import InstagramPostDownloader
from downloader.ytdlp_downloader import YtDlpDownloader
from utils.instagram_patch import apply_instagram_patches

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("healthcheck")

TEST_YOUTUBE_URL = os.getenv(
    "HEALTHCHECK_YOUTUBE_URL", "https://www.youtube.com/watch?v=jNQXAC9IVRw"
)
TEST_INSTAGRAM_CAROUSEL = os.getenv(
    "HEALTHCHECK_IG_CAROUSEL_URL", "https://www.instagram.com/p/DfU-2gZkaZi/"
)
TEST_INSTAGRAM_REEL = os.getenv(
    "HEALTHCHECK_IG_REEL_URL", "https://www.instagram.com/reel/Dcwdr8-sfnG/"
)
MIN_FREE_DISK_GB = 2.0


@dataclass
class CheckResult:
    name: str
    ok: bool
    detail: str
    elapsed_ms: int


def _configure_env(settings: Settings) -> None:
    if settings.proxy_url:
        os.environ["http_proxy"] = settings.proxy_url
        os.environ["https_proxy"] = settings.proxy_url
        os.environ["HTTP_PROXY"] = settings.proxy_url
        os.environ["HTTPS_PROXY"] = settings.proxy_url
        os.environ["no_proxy"] = (
            "telegram-bot-api,bgutil-provider,localhost,127.0.0.1,172.16.0.0/12,192.168.0.0/16"
        )
        os.environ["NO_PROXY"] = os.environ["no_proxy"]
    apply_instagram_patches()


def _check_proxy(settings: Settings) -> CheckResult:
    t0 = time.monotonic()
    proxies = (
        {"http": settings.proxy_url, "https": settings.proxy_url}
        if settings.proxy_url
        else None
    )
    endpoints = [
        ("https://1.1.1.1/cdn-cgi/trace", "trace"),
        ("https://api.ipify.org", "plain"),
        ("https://ifconfig.me/ip", "plain"),
    ]
    last_err = "unknown"
    for url, mode in endpoints:
        try:
            resp = requests.get(url, proxies=proxies, timeout=8)
            resp.raise_for_status()
            if mode == "trace":
                ip = next(
                    (line.split("=", 1)[1].strip() for line in resp.text.splitlines() if line.startswith("ip=")),
                    "ok",
                )
            else:
                ip = resp.text.strip()
            return CheckResult("Proxy / Egress", True, f"IP {ip}", _ms(t0))
        except Exception as exc:
            last_err = f"{url}: {exc}"
    return CheckResult("Proxy / Egress", False, last_err[:180], _ms(t0))


def _check_bgutil() -> CheckResult:
    t0 = time.monotonic()
    try:
        resp = requests.get(
            "http://bgutil-provider:4416/ping",
            proxies={"http": None, "https": None},
            timeout=5,
        )
        resp.raise_for_status()
        return CheckResult("bgutil PO Token", True, f"HTTP {resp.status_code}", _ms(t0))
    except Exception as exc:
        return CheckResult("bgutil PO Token", False, str(exc)[:180], _ms(t0))


def _check_bot_api(settings: Settings) -> CheckResult:
    t0 = time.monotonic()
    base = (settings.telegram_api_base_url or "https://api.telegram.org").rstrip("/")
    proxies = {"http": None, "https": None} if "telegram-bot-api" in base else (
        {"http": settings.proxy_url, "https": settings.proxy_url} if settings.proxy_url else None
    )
    try:
        # 1. Verify Bot API responds to getMe
        resp = requests.get(
            f"{base}/bot{settings.bot_token}/getMe",
            proxies=proxies,
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        if not data.get("ok"):
            return CheckResult("Telegram Bot API", False, f"getMe ok=false: {data}", _ms(t0))
        username = (data.get("result") or {}).get("username", "unknown")

        # 2. Verify live connection to Telegram DC (getMe is cached locally by TDLib!)
        if settings.admin_user_id:
            live = requests.post(
                f"{base}/bot{settings.bot_token}/sendChatAction",
                json={"chat_id": settings.admin_user_id, "action": "typing"},
                proxies=proxies,
                timeout=10,
            )
            live.raise_for_status()
            live_data = live.json()
            if not live_data.get("ok"):
                return CheckResult("Telegram Bot API", False, f"DC check failed: {live_data}", _ms(t0))

        return CheckResult("Telegram Bot API", True, f"@{username} (DC live)", _ms(t0))
    except Exception as exc:
        return CheckResult("Telegram Bot API", False, str(exc)[:180], _ms(t0))


def _check_disk(settings: Settings) -> CheckResult:
    t0 = time.monotonic()
    try:
        usage = shutil.disk_usage(settings.workdir)
        free_gb = usage.free / (1024**3)
        ok = free_gb >= MIN_FREE_DISK_GB
        return CheckResult(
            "Disk space",
            ok,
            f"{free_gb:.1f} GB free (min {MIN_FREE_DISK_GB:.0f} GB)",
            _ms(t0),
        )
    except Exception as exc:
        return CheckResult("Disk space", False, str(exc)[:180], _ms(t0))


async def _check_youtube(settings: Settings) -> CheckResult:
    t0 = time.monotonic()
    try:
        dl = YtDlpDownloader(settings, "YouTube", "youtube_video")
        meta = await dl.get_metadata(TEST_YOUTUBE_URL)
        title = (meta.title or "")[:45]
        return CheckResult("YouTube", True, f"ok ({title})", _ms(t0))
    except Exception as exc:
        return CheckResult("YouTube", False, str(exc)[:180], _ms(t0))


async def _check_instagram_carousel(settings: Settings) -> CheckResult:
    t0 = time.monotonic()
    try:
        dl = InstagramPostDownloader(settings)
        meta = await dl.get_metadata(TEST_INSTAGRAM_CAROUSEL)
        title = (meta.title or "")[:45]
        return CheckResult("Instagram Carousel", True, f"ok ({title})", _ms(t0))
    except Exception as exc:
        return CheckResult("Instagram Carousel", False, str(exc)[:180], _ms(t0))


async def _check_instagram_reel(settings: Settings) -> CheckResult:
    t0 = time.monotonic()
    try:
        dl = YtDlpDownloader(settings, "Instagram", "instagram_reel")
        try:
            meta = await dl.get_metadata(TEST_INSTAGRAM_REEL)
            via = "yt-dlp"
        except Exception:
            post_dl = InstagramPostDownloader(settings)
            meta = await post_dl.get_metadata(TEST_INSTAGRAM_REEL)
            via = "embed"
        title = (meta.title or "")[:40]
        return CheckResult("Instagram Reel", True, f"ok via {via} ({title})", _ms(t0))
    except Exception as exc:
        return CheckResult("Instagram Reel", False, str(exc)[:180], _ms(t0))


def _send_telegram_alert(settings: Settings, text: str) -> bool:
    if not settings.bot_token or not settings.admin_user_id:
        logger.warning("BOT_TOKEN or ADMIN_USER_ID missing, skipping Telegram alert")
        return False

    bases = []
    if settings.telegram_api_base_url:
        bases.append((settings.telegram_api_base_url.rstrip("/"), {"http": None, "https": None}))
    proxies = (
        {"http": settings.proxy_url, "https": settings.proxy_url}
        if settings.proxy_url
        else None
    )
    bases.append(("https://api.telegram.org", proxies))

    for base, req_proxies in bases:
        try:
            resp = requests.post(
                f"{base}/bot{settings.bot_token}/sendMessage",
                json={
                    "chat_id": settings.admin_user_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                proxies=req_proxies,
                timeout=15,
            )
            if resp.ok:
                return True
            logger.warning("Telegram alert failed via %s: %s %s", base, resp.status_code, resp.text[:200])
        except Exception as exc:
            logger.warning("Telegram alert exception via %s: %s", base, exc)
    return False


def _format_report(results: list[CheckResult], has_failures: bool, quick: bool = False) -> str:
    mode = "watchdog" if quick else "ночная диагностика"
    header = (
        f"🚨 <b>Bot Fetcher ({mode}) — обнаружены проблемы!</b>"
        if has_failures
        else f"✅ <b>Bot Fetcher ({mode}) — ОК</b>"
    )
    lines = [header, ""]
    for r in results:
        icon = "✅" if r.ok else "❌"
        lines.append(f"{icon} <b>{r.name}</b> ({r.elapsed_ms} ms): <code>{_escape_html(r.detail)}</code>")
    return "\n".join(lines)


def _escape_html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _ms(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


async def run_healthcheck(always_notify: bool = False, quick: bool = False, no_notify: bool = False) -> int:
    settings = load_settings()
    _configure_env(settings)

    results: list[CheckResult] = [
        _check_bot_api(settings),
        _check_proxy(settings),
        _check_bgutil(),
        _check_disk(settings),
    ]
    if not quick:
        results.append(await _check_youtube(settings))
        results.append(await _check_instagram_carousel(settings))
        results.append(await _check_instagram_reel(settings))

    failed = [r for r in results if not r.ok]
    for r in results:
        level = logging.INFO if r.ok else logging.ERROR
        logger.log(level, "[%s] %s (%d ms): %s", "OK" if r.ok else "FAIL", r.name, r.elapsed_ms, r.detail)

    if not no_notify and (failed or always_notify):
        report = _format_report(results, has_failures=bool(failed), quick=quick)
        sent = _send_telegram_alert(settings, report)
        logger.info("Telegram notification sent=%s (failures=%d)", sent, len(failed))

    return 1 if failed else 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Bot-downloader healthcheck")
    parser.add_argument(
        "--always-notify",
        action="store_true",
        help="Send Telegram report even when all checks pass",
    )
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Only run fast infrastructure + live Telegram DC checks (skip YouTube/Instagram)",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="Do not send Telegram notifications (caller handles alerts/restarts)",
    )
    args = parser.parse_args()
    exit_code = asyncio.run(
        run_healthcheck(
            always_notify=args.always_notify,
            quick=args.quick,
            no_notify=args.no_notify,
        )
    )
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
