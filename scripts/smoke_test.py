#!/usr/bin/env python3
"""
Smoke test for the YouTube download pipeline.

Run directly in the container to diagnose issues without deploying:
    docker exec youtube-download-bot-bot-1 python3 /app/scripts/smoke_test.py

Or from the host:
    ssh your-server "docker exec youtube-download-bot-bot-1 \
        python3 /app/scripts/smoke_test.py"

It reads the bot's own settings and builds its yt-dlp options with the bot's
own code, so it checks what the bot would actually do: the proxy, the cookies
file and the socket timeout included. Only the test URL is its own.
"""

from __future__ import annotations

import importlib.metadata
import logging
import re
import shutil
import socket
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.config import Settings

# The app root, so `src` imports. The deploy pipes this file in on stdin
# (`python3 - < smoke_test.py`), where there is no __file__ and the working
# directory is the image's WORKDIR, /app.
if "__file__" in globals():
    _APP_ROOT = Path(__file__).resolve().parent.parent
else:
    _APP_ROOT = Path.cwd()
if str(_APP_ROOT) not in sys.path:
    sys.path.insert(0, str(_APP_ROOT))

# "Me at the zoo" — first YT video, always public
TEST_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"

# A smoke check must fail, not hang, on a wedged network. The bot passes
# DOWNLOAD_TIMEOUT_SECONDS here, sized for a whole download; one metadata
# request needs far less.
_SOCKET_TIMEOUT_SECONDS = 30

ICON_OK = "\033[92m✓\033[0m"
FAIL = "\033[91m✗\033[0m"
WARN = "\033[93m!\033[0m"


def check(label: str, ok: bool, detail: str = "") -> bool:
    icon = ICON_OK if ok else FAIL
    print(f"  {icon} {label}" + (f": {detail}" if detail else ""))
    return ok


_IP_CHECK_URL = "https://api.ipify.org"
_IP_CHECK_TIMEOUT = 10


def _fetch_ip_direct() -> str:
    """Fetch WAN IP without any proxy (urllib ignores PROXY_URL — it's yt-dlp only)."""
    req = urllib.request.Request(_IP_CHECK_URL, headers={"User-Agent": "curl/8"})  # noqa: S310
    with urllib.request.urlopen(req, timeout=_IP_CHECK_TIMEOUT) as resp:  # noqa: S310
        return resp.read().decode().strip()


def _fetch_ip_via_socks5(proxy_url: str) -> str:
    """Fetch WAN IP through the SOCKS5 proxy using a raw socket tunnel."""
    parsed = urllib.parse.urlparse(proxy_url)
    proxy_host = parsed.hostname or ""
    proxy_port = parsed.port or 1080

    # Open SOCKS5 tunnel to api.ipify.org:443 — but we use port 80 (plain HTTP)
    # to avoid TLS complexity in a raw socket; ipify supports both.
    target_host = "api.ipify.org"
    target_port = 80
    target_bytes = target_host.encode()

    with socket.create_connection(
        (proxy_host, proxy_port), timeout=_IP_CHECK_TIMEOUT
    ) as s:
        # Greeting
        s.sendall(b"\x05\x01\x00")
        reply = s.recv(2)
        if len(reply) < 2 or reply[1] != 0x00:
            raise OSError(f"SOCKS5 auth negotiation failed: {reply!r}")

        # CONNECT request (ATYP=3 domain name)
        s.sendall(
            b"\x05\x01\x00\x03"
            + bytes([len(target_bytes)])
            + target_bytes
            + target_port.to_bytes(2, "big")
        )
        # Read response (at least 10 bytes for IPv4 reply)
        resp = s.recv(256)
        if len(resp) < 2 or resp[1] != 0x00:
            raise OSError(f"SOCKS5 CONNECT failed: {resp!r}")

        # Send minimal HTTP/1.0 GET (no keep-alive, so server closes after response)
        s.sendall(
            (
                f"GET / HTTP/1.0\r\nHost: {target_host}\r\nUser-Agent: curl/8\r\n\r\n"
            ).encode()
        )
        raw = b""
        while chunk := s.recv(4096):
            raw += chunk

    body = raw.split(b"\r\n\r\n", 1)[-1].decode().strip()
    if not body:
        raise OSError("empty response from ipify")
    return body


def _check_egress_differs(proxy_url: str) -> int:
    """Return 0 (pass) if proxy egress IP differs from direct IP, 1 (fail) otherwise."""
    direct_ip = ""
    proxy_ip = ""
    try:
        direct_ip = _fetch_ip_direct()
    except Exception as exc:
        check("egress IP check", False, f"direct fetch failed: {exc}")
        return 1

    try:
        proxy_ip = _fetch_ip_via_socks5(proxy_url)
    except Exception as exc:
        check("egress IP check", False, f"proxy fetch failed: {exc}")
        return 1

    if direct_ip == proxy_ip:
        check(
            "egress IP differs from direct",
            False,
            "proxy egress matches direct egress — not routing through a different path",
        )
        return 1

    check("egress IP differs from direct", True, "proxy routes through a different IP")
    return 0


def _required_ejs_version() -> str | None:
    """The exact yt-dlp-ejs version this yt-dlp release pins, from its metadata.

    yt-dlp only uses solver scripts whose version matches the one it was
    released with, and its ``default`` extra pins that version exactly.
    """
    for req in importlib.metadata.requires("yt-dlp") or []:
        m = re.match(r"yt-dlp-ejs\s*==\s*([^\s;]+)", req)
        if m:
            return m.group(1)
    return None


def check_js_challenge_solver(
    js_runtimes: dict[str, dict[str, str]] | None = None,
) -> int:
    """Return the number of failed checks for YouTube's JS challenge solving.

    Both halves are properties of the image alone (no network): a JS runtime
    yt-dlp reports as supported, and the yt-dlp-ejs solver scripts at the
    version yt-dlp expects. Without either, yt-dlp only warns and YouTube
    extraction degrades, so this is where a broken image gets caught.

    *js_runtimes* defaults to the bot's own, so the check cannot drift from
    what the bot asks yt-dlp for.
    """
    import yt_dlp

    from src.downloader.client import _js_runtimes

    if js_runtimes is None:
        js_runtimes = _js_runtimes()
    failures = 0

    runtime_ok = False
    runtime_detail = "none of: " + ", ".join(js_runtimes)
    try:
        with yt_dlp.YoutubeDL({"quiet": True, "js_runtimes": dict(js_runtimes)}) as ydl:
            # yt-dlp's own detection, the same one behind "JS runtimes:" in
            # `yt-dlp -v`. Private attribute: if a yt-dlp release renames it,
            # this check fails and says so rather than passing blindly.
            runtimes = ydl._js_runtimes
        found = []
        for name, runtime in runtimes.items():
            info = runtime.info if runtime is not None else None
            if info is None:
                found.append(f"{name} not found")
                continue
            label = f"{info.name}-{info.version} at {info.path}"
            if info.supported:
                runtime_ok = True
                found.append(label)
            else:
                found.append(f"{label} (unsupported)")
        runtime_detail = "; ".join(found) or runtime_detail
    except Exception as exc:
        runtime_detail = f"could not query yt-dlp: {exc!r}"
    if not check("JS runtime supported by yt-dlp", runtime_ok, runtime_detail):
        failures += 1

    try:
        wanted = _required_ejs_version()
    except importlib.metadata.PackageNotFoundError:
        check("yt-dlp-ejs solver scripts", False, "no yt-dlp package metadata")
        return failures + 1
    try:
        installed = importlib.metadata.version("yt-dlp-ejs")
    except importlib.metadata.PackageNotFoundError:
        check("yt-dlp-ejs solver scripts", False, "yt-dlp-ejs not installed")
        return failures + 1
    if wanted is None:
        ejs_ok = False
        ejs_detail = f"{installed} installed, but yt-dlp declares no yt-dlp-ejs pin"
    else:
        ejs_ok = installed == wanted
        ejs_detail = f"{installed} installed, yt-dlp wants {wanted}"
    if not check("yt-dlp-ejs solver scripts", ejs_ok, ejs_detail):
        failures += 1
    return failures


def load_settings() -> Settings | None:
    """The bot's settings, the same way the bot loads them, or None.

    Through get_settings() rather than os.environ, so run outside the
    container it still sees what .env configures. A setting the bot would
    refuse to start with fails here too, named but without its value.
    """
    from pydantic import ValidationError

    from src.config import describe_validation_error, get_settings

    try:
        settings = get_settings()
    except ValidationError as exc:
        check("settings load", False, describe_validation_error(exc))
        return None
    check("settings load", True)
    return settings


def metadata_options(settings: Settings) -> dict[str, Any]:
    """The options the bot uses for a metadata-only call, from *settings*.

    Built by the bot's own _ydl_options, so proxy, cookiefile and
    socket_timeout are the ones a real request would use. The one change:
    warnings stay on, since they are what explains a degraded extraction.
    They go through the bot's redacting yt-dlp logger, as its errors do: this
    runs in the deploy log.
    """
    from src.downloader.client import _Purpose, _ydl_options

    return _ydl_options(
        _Purpose.METADATA,
        proxy_url=settings.PROXY_URL,
        cookies_file=settings.COOKIES_FILE,
        socket_timeout=_SOCKET_TIMEOUT_SECONDS,
        show_warnings=True,
    )


def check_extraction(settings: Settings) -> int:
    """Return 1 if yt-dlp cannot read TEST_URL's metadata as the bot would."""
    import yt_dlp

    print("\n  Testing yt-dlp extract (no download)...")
    try:
        with yt_dlp.YoutubeDL(metadata_options(settings)) as ydl:
            info = ydl.extract_info(TEST_URL, download=False)

        title = info.get("title", "unknown")
        fmts = [f for f in info.get("formats", []) if f.get("vcodec") == "none"]
        check("metadata extraction", True, f'"{title}"')
        check("audio formats available", len(fmts) > 0, f"{len(fmts)} formats")
    except Exception as e:
        msg = str(e)[:120]
        if "Sign in to confirm" in msg:
            check("metadata extraction", False, "bot detection")
            if not settings.PROXY_URL:
                print(f"  {WARN} Set PROXY_URL to a residential proxy in .env")
            else:
                print(f"  {WARN} Proxy may also be a datacenter IP. Use residential.")
        else:
            check("metadata extraction", False, msg)
        return 1
    return 0


def _summary(failures: int) -> int:
    print()
    if failures == 0:
        print(f"{ICON_OK} All checks passed — bot should be working.\n")
    else:
        print(f"{FAIL} {failures} check(s) failed — see above.\n")
    return failures


def main() -> int:
    print("\n=== tg-audio-dl smoke test ===\n")
    # yt-dlp's warnings arrive through the bot's logger (see
    # metadata_options); this is where they are printed.
    logging.basicConfig(level=logging.WARNING, format=f"  {WARN} %(message)s")
    failures = 0

    # --- 1. ffmpeg available ---
    ffmpeg = shutil.which("ffmpeg")
    if not check("ffmpeg installed", ffmpeg is not None, ffmpeg or "not found"):
        failures += 1

    # --- 2. yt-dlp importable ---
    try:
        import yt_dlp

        check("yt-dlp importable", True, yt_dlp.version.__version__)
    except ImportError as e:
        check("yt-dlp importable", False, str(e))
        failures += 1
        print("\nCannot continue without yt-dlp.\n")
        return failures

    # --- 3. JS challenge solving (runtime + solver scripts) ---
    failures += check_js_challenge_solver()

    # --- 4. Settings ---
    settings = load_settings()
    if settings is None:
        print("\n  Cannot check the network path without valid settings.")
        return _summary(failures + 1)

    # --- 5. Proxy ---
    proxy_url = settings.PROXY_URL or ""
    if proxy_url:
        check("PROXY_URL configured", True, proxy_url.split("@")[-1])
    else:
        check("PROXY_URL configured", False, "not set")
        print(f"  {WARN} Datacenter IPs need a proxy. Set PROXY_URL in .env")

    # --- 5a. SOCKS5 handshake (only for socks5:// proxies) ---
    if proxy_url and urllib.parse.urlparse(proxy_url).scheme in (
        "socks5",
        "socks5h",
    ):
        parsed = urllib.parse.urlparse(proxy_url)
        proxy_host = parsed.hostname or ""
        proxy_port = parsed.port or 1080
        socks5_ok = False
        socks5_detail = ""
        try:
            with socket.create_connection((proxy_host, proxy_port), timeout=5) as sock:
                # SOCKS5 greeting: VER=5, NMETHODS=1, METHOD=0 (no auth)
                sock.sendall(b"\x05\x01\x00")
                reply = sock.recv(2)
                if len(reply) < 2:
                    socks5_detail = f"short reply ({reply!r})"
                elif reply[0] != 0x05:
                    socks5_detail = f"unexpected VER byte: 0x{reply[0]:02x}"
                elif reply[1] != 0x00:
                    socks5_detail = (
                        f"server chose auth method 0x{reply[1]:02x}, expected 0x00"
                    )
                else:
                    socks5_ok = True
                    socks5_detail = f"{proxy_host}:{proxy_port} accepted no-auth"
        except OSError as exc:
            socks5_detail = str(exc)
        if not check("SOCKS5 handshake", socks5_ok, socks5_detail):
            failures += 1

    # --- 5b. Egress IP differs from direct IP ---
    if proxy_url and urllib.parse.urlparse(proxy_url).scheme in ("socks5", "socks5h"):
        failures += _check_egress_differs(proxy_url)

    # --- 6. Extraction check (no download) ---
    failures += check_extraction(settings)

    return _summary(failures)


if __name__ == "__main__":
    sys.exit(main())
