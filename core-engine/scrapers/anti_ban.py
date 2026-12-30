from __future__ import annotations

import asyncio
import ipaddress
import random
import socket
import time
import urllib.robotparser
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import AsyncIterator
from urllib.parse import urlparse


class UnsafeURLError(ValueError):
    """Raised when a remote URL targets a disallowed scheme or private address."""


@dataclass(frozen=True)
class BrowserProfile:
    user_agent: str
    sec_ch_ua: str
    sec_ch_ua_platform: str
    accept_language: str
    viewport_width: int
    viewport_height: int

    def as_headers(self) -> dict[str, str]:
        return {
            "User-Agent": self.user_agent,
            "Sec-CH-UA": self.sec_ch_ua,
            "Sec-CH-UA-Mobile": "?0",
            "Sec-CH-UA-Platform": self.sec_ch_ua_platform,
            "Accept-Language": self.accept_language,
            "Upgrade-Insecure-Requests": "1",
        }


PROFILES: tuple[BrowserProfile, ...] = (
    BrowserProfile(
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        sec_ch_ua='"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        sec_ch_ua_platform='"Windows"',
        accept_language="en-US,en;q=0.9,it;q=0.8",
        viewport_width=1440,
        viewport_height=900,
    ),
    BrowserProfile(
        user_agent=(
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        sec_ch_ua='"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        sec_ch_ua_platform='"macOS"',
        accept_language="it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7",
        viewport_width=1512,
        viewport_height=982,
    ),
    BrowserProfile(
        user_agent=(
            "Mozilla/5.0 (X11; Linux x86_64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
        ),
        sec_ch_ua='"Chromium";v="130", "Google Chrome";v="130", "Not_A Brand";v="99"',
        sec_ch_ua_platform='"Linux"',
        accept_language="en-GB,en;q=0.9,de;q=0.7",
        viewport_width=1366,
        viewport_height=768,
    ),
)

BLOCKED_RESOURCE_TYPES: frozenset[str] = frozenset({"image", "media", "font"})


def extract_domain(url: str) -> str:
    parsed = urlparse(url if "://" in url else f"https://{url}")
    host = (parsed.hostname or "").strip().lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_remote_url(url: str, *, resolve_dns: bool = True) -> str:
    """Validate an untrusted external URL before fetching to mitigate SSRF."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"}:
        raise UnsafeURLError(f"Unsupported URL scheme: {parsed.scheme!r}")
    if not parsed.hostname:
        raise UnsafeURLError("URL is missing a hostname")
    if parsed.username or parsed.password:
        raise UnsafeURLError("Embedded credentials in URL are not allowed")

    host = parsed.hostname.strip().lower()
    if host in {"localhost", "ip6-localhost"} or host.endswith((".local", ".internal", ".localhost")):
        raise UnsafeURLError(f"Blocked internal hostname: {host}")

    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_disallowed_ip(literal_ip):
            raise UnsafeURLError(f"Blocked non-public IP address: {host}")
        return url.strip()

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, parsed.port or 80, proto=socket.IPPROTO_TCP)
        except socket.gaierror as exc:
            raise UnsafeURLError(f"Could not resolve hostname: {host}") from exc
        for info in infos:
            ip_str = info[4][0]
            try:
                resolved_ip = ipaddress.ip_address(ip_str)
            except ValueError:
                continue
            if _is_disallowed_ip(resolved_ip):
                raise UnsafeURLError(f"Hostname {host} resolves to disallowed IP {ip_str}")

    return url.strip()


def pick_profile(seed: str | None = None) -> BrowserProfile:
    if seed:
        idx = abs(hash(seed)) % len(PROFILES)
        return PROFILES[idx]
    return random.choice(PROFILES)


@dataclass
class _DomainState:
    lock: asyncio.Lock
    last_finished: float = 0.0
    backoff_until: float = 0.0
    failure_count: int = 0


class AntiBanRateLimiter:
    """Two-tier limiter: per-domain polite spacing/backoff + global browser semaphore."""

    def __init__(
        self,
        *,
        max_concurrent: int = 2,
        min_domain_delay_sec: float = 20.0,
        max_domain_delay_sec: float = 45.0,
        backoff_base_sec: float = 30.0,
        max_backoff_sec: float = 900.0,
        sleep_fn=asyncio.sleep,
        clock_fn=time.monotonic,
        rng: random.Random | None = None,
    ) -> None:
        self._global_sem = asyncio.Semaphore(max(1, max_concurrent))
        self.min_domain_delay_sec = max(0.0, min_domain_delay_sec)
        self.max_domain_delay_sec = max(self.min_domain_delay_sec, max_domain_delay_sec)
        self.backoff_base_sec = max(0.0, backoff_base_sec)
        self.max_backoff_sec = max(self.backoff_base_sec, max_backoff_sec)
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._rng = rng or random.Random()
        self._domains: dict[str, _DomainState] = {}
        self._guard = asyncio.Lock()

    async def _get_state(self, domain: str) -> _DomainState:
        key = extract_domain(domain)
        async with self._guard:
            state = self._domains.get(key)
            if state is None:
                state = _DomainState(lock=asyncio.Lock())
                self._domains[key] = state
            return state

    @asynccontextmanager
    async def acquire(self, domain: str, *, min_delay_sec: float | None = None) -> AsyncIterator[BrowserProfile]:
        state = await self._get_state(domain)
        async with state.lock:
            now = self._clock()
            wait_for = 0.0

            if state.backoff_until > now:
                wait_for = max(wait_for, state.backoff_until - now)

            if state.last_finished > 0.0:
                if min_delay_sec is not None:
                    jitter_delay = max(min_delay_sec, self.min_domain_delay_sec)
                elif self.max_domain_delay_sec > 0.0:
                    jitter_delay = self._rng.uniform(self.min_domain_delay_sec, self.max_domain_delay_sec)
                else:
                    jitter_delay = 0.0
                elapsed = now - state.last_finished
                if elapsed < jitter_delay:
                    wait_for = max(wait_for, jitter_delay - elapsed)

            if wait_for > 0.0:
                await self._sleep(wait_for)

            async with self._global_sem:
                try:
                    yield pick_profile(domain)
                finally:
                    state.last_finished = self._clock()

    @asynccontextmanager
    async def http_acquire(self, domain: str, *, min_delay_sec: float | None = None) -> AsyncIterator[None]:
        """Per-domain lock/backoff for plain HTTP fetches without holding a browser slot."""
        state = await self._get_state(domain)
        async with state.lock:
            now = self._clock()
            wait_for = 0.0
            if state.backoff_until > now:
                wait_for = max(wait_for, state.backoff_until - now)
            if state.last_finished > 0.0:
                if min_delay_sec is not None:
                    jitter_delay = max(min_delay_sec, self.min_domain_delay_sec)
                elif self.max_domain_delay_sec > 0.0:
                    jitter_delay = self._rng.uniform(self.min_domain_delay_sec, self.max_domain_delay_sec)
                else:
                    jitter_delay = 0.0
                elapsed = now - state.last_finished
                if elapsed < jitter_delay:
                    wait_for = max(wait_for, jitter_delay - elapsed)
            if wait_for > 0.0:
                await self._sleep(wait_for)
            try:
                yield
            finally:
                state.last_finished = self._clock()

    async def record_block(self, domain: str, status_code: int) -> float:
        """Apply exponential backoff when a site responds with 403, 429 or 503 bot challenge."""
        if status_code not in {403, 429, 503}:
            return 0.0
        state = await self._get_state(domain)
        state.failure_count += 1
        exponent = min(state.failure_count - 1, 6)
        raw_backoff = self.backoff_base_sec * (2 ** exponent)
        jitter = self._rng.uniform(0.0, max(1.0, raw_backoff * 0.25)) if raw_backoff > 0 else 0.0
        delay = min(self.max_backoff_sec, raw_backoff + jitter)
        state.backoff_until = self._clock() + delay
        return delay

    async def record_success(self, domain: str) -> None:
        state = await self._get_state(domain)
        state.failure_count = 0
        state.backoff_until = 0.0

    def compute_retry_delay(self, attempt: int) -> float:
        base = self.backoff_base_sec * (2 ** max(0, attempt - 1))
        jitter = self._rng.uniform(0.0, max(1.0, base * 0.2)) if base > 0 else 0.0
        return min(self.max_backoff_sec, base + jitter)


_ROBOTS_AGENT = "PriceArbiter"
_LOCAL_SUBRESOURCE_HOSTS = frozenset(
    {"localhost", "ip6-localhost", "core-engine", "searxng", "browserless", "host.docker.internal"}
)


def is_safe_subresource_url(url: str) -> bool:
    """Fast synchronous guard to stop browser subresources hitting internal services."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme in {"data:", "blob:", "about:"} or url.startswith(("data:", "blob:", "about:")):
        return True
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in _LOCAL_SUBRESOURCE_HOSTS or host.endswith((".local", ".internal", ".localhost")):
        return False
    try:
        ip = ipaddress.ip_address(host)
        return not _is_disallowed_ip(ip)
    except ValueError:
        return True


@dataclass
class _RobotsEntry:
    parser: urllib.robotparser.RobotFileParser | None
    checked_at: float
    ttl_sec: float
    crawl_delay: float | None


class RobotsPolicy:
    """RFC 9309 robots.txt policy cached per origin in memory (24h on success, shorter on 5xx)."""

    def __init__(self, *, cache_ttl_sec: float = 86_400.0, clock_fn=time.monotonic) -> None:
        self.cache_ttl_sec = cache_ttl_sec
        self._clock = clock_fn
        self._cache: dict[str, _RobotsEntry] = {}

    @staticmethod
    def _origin(url: str) -> str:
        p = urlparse(url)
        return f"{p.scheme}://{p.netloc.lower()}"

    async def check(self, url: str, *, enabled: bool = True) -> tuple[bool, float | None]:
        """Return (allowed, crawl_delay_sec). User-driven/extension captures bypass this at API level."""
        if not enabled:
            return True, None
        origin = self._origin(url)
        now = self._clock()
        entry = self._cache.get(origin)
        if entry is None or (now - entry.checked_at) >= entry.ttl_sec:
            entry = await self._fetch(origin)
            self._cache[origin] = entry
        allowed = True
        if entry.parser is not None:
            allowed = bool(entry.parser.can_fetch(_ROBOTS_AGENT, url))
        return allowed, entry.crawl_delay

    async def _fetch(self, origin: str) -> _RobotsEntry:
        import httpx

        now = self._clock()
        robots_url = f"{origin}/robots.txt"
        rp = urllib.robotparser.RobotFileParser()
        try:
            async with httpx.AsyncClient(timeout=8.0, follow_redirects=False, headers={"User-Agent": f"{_ROBOTS_AGENT}/1.1"}) as client:
                # Manual redirect hops with SSRF revalidation.
                cur = robots_url
                resp = None
                for _ in range(3):
                    validate_remote_url(cur, resolve_dns=True)
                    resp = await client.get(cur)
                    if resp.status_code in {301, 302, 303, 307, 308} and resp.headers.get("location"):
                        from urllib.parse import urljoin

                        cur = urljoin(cur, resp.headers["location"])
                        continue
                    break
                if resp is None:
                    return _RobotsEntry(None, now, 300.0, None)
                if resp.status_code == 404 or (400 <= resp.status_code < 500 and resp.status_code not in {401, 403, 429}):
                    # RFC 9309: 4xx means no robots restrictions available.
                    return _RobotsEntry(None, now, self.cache_ttl_sec, None)
                if resp.status_code in {401, 403}:
                    # Explicit access restriction on robots.txt -> conservative disallow.
                    rp.parse(["User-agent: *", "Disallow: /"])
                    return _RobotsEntry(rp, now, 3600.0, None)
                if resp.status_code >= 500 or resp.status_code == 429:
                    rp.parse(["User-agent: *", "Disallow: /"])
                    return _RobotsEntry(rp, now, 600.0, None)
                text = resp.text[:512_000]
                rp.parse(text.splitlines())
                delay = rp.crawl_delay(_ROBOTS_AGENT)
                if delay is None:
                    delay = rp.crawl_delay("*")
                delay_f = min(float(delay), 300.0) if delay is not None else None
                return _RobotsEntry(rp, now, self.cache_ttl_sec, delay_f)
        except Exception:
            rp.parse(["User-agent: *", "Disallow: /"])
            return _RobotsEntry(rp, now, 300.0, None)
