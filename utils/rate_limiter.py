"""Cliente HTTP compartido con rate limiting, jitter y reintentos.

Los scrapers de v2.2 hacian requests sin control. Este modulo centraliza:
- token bucket global (thread-safe),
- reintentos con backoff exponencial + jitter,
- logging de status_code / longitud / body_head en fallos,
- un unico punto para cambiar de transporte (curl_cffi -> requests).
"""

from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any, Optional

import config

logger = logging.getLogger(__name__)

try:  # curl_cffi es el transporte principal (impersona Chrome)
    from curl_cffi import requests as _curl_requests  # type: ignore
except Exception:  # pragma: no cover - fallback para entornos sin curl_cffi
    _curl_requests = None

try:  # requests queda como fallback de tests / entornos minimos
    import requests as _requests  # type: ignore
except Exception:  # pragma: no cover
    _requests = None


class ScraperError(RuntimeError):
    """Error de red/HTTP con contexto util para diagnostico."""

    def __init__(self, message: str, *, status_code: Optional[int] = None, body_len: int = 0, url: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.body_len = body_len
        self.url = url


class TokenBucket:
    """Token bucket simple, thread-safe, sin dependencias externas."""

    def __init__(self, rate_per_second: float, capacity: int):
        if rate_per_second <= 0:
            raise ValueError("rate_per_second debe ser > 0")
        self.rate = float(rate_per_second)
        self.capacity = max(1.0, float(capacity))
        self._tokens = self.capacity
        self._updated = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, tokens: float = 1.0) -> float:
        """Bloquea hasta obtener tokens. Devuelve segundos esperados."""
        tokens = max(0.0, float(tokens))
        waited = 0.0
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = now - self._updated
                self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
                self._updated = now
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return waited
                deficit = tokens - self._tokens
                sleep_for = deficit / self.rate
            # Jitter para no sincronizar hilos.
            jitter = random.uniform(0.0, 0.08)
            time.sleep(max(0.001, sleep_for + jitter))
            waited += sleep_for + jitter

    def try_acquire(self, tokens: float = 1.0) -> bool:
        with self._lock:
            now = time.monotonic()
            elapsed = now - self._updated
            self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
            self._updated = now
            if self._tokens >= tokens:
                self._tokens -= tokens
                return True
            return False


GLOBAL_LIMITER = TokenBucket(config.SCRAPER_REQUESTS_PER_SECOND, config.SCRAPER_BURST)


def _sleep_backoff(attempt: int, retry_after: Optional[float] = None) -> float:
    if retry_after is not None:
        delay = max(0.0, retry_after)
    else:
        delay = config.SCRAPER_BACKOFF_BASE * (2 ** attempt)
    delay = min(15.0, delay)
    return delay + random.uniform(0.0, 0.35)


def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        dt = parsedate_to_datetime(value)
        return max(0.0, dt.timestamp() - time.time())
    except Exception:
        return None


def _is_retryable_status(status: int) -> bool:
    return status in (408, 425, 429) or status >= 500


def _transport_get(url: str, *, timeout: float, headers: dict[str, str], impersonate: str = "chrome", session: Any = None):
    if _curl_requests is not None:
        if session is not None:
            return session.get(url, timeout=timeout, headers=headers)
        return _curl_requests.get(url, timeout=timeout, headers=headers, impersonate=impersonate)
    if _requests is not None:
        sess = session or _requests.Session()
        return sess.get(url, timeout=timeout, headers=headers)
    raise ScraperError("No hay transporte HTTP instalado (curl_cffi/requests)", url=url)


def http_get(
    url: str,
    *,
    headers: Optional[dict[str, str]] = None,
    timeout: float = config.SCRAPER_TIMEOUT,
    retries: int = config.SCRAPER_MAX_RETRIES,
    session: Any = None,
    impersonate: str = "chrome",
    limiter: Optional[TokenBucket] = None,
    expected_status: Optional[set[int]] = None,
) -> Any:
    """GET con rate limit y reintentos. Lanza ``ScraperError`` tras agotar."""
    limiter = limiter or GLOBAL_LIMITER
    headers = headers or {}
    last_error: Optional[Exception] = None

    for attempt in range(max(0, retries) + 1):
        limiter.acquire()
        try:
            response = _transport_get(
                url,
                timeout=timeout,
                headers=headers,
                impersonate=impersonate,
                session=session,
            )
        except Exception as exc:
            last_error = exc
            if attempt >= retries:
                break
            delay = _sleep_backoff(attempt)
            logger.warning("[HTTP] error %s en %s (intento %s/%s), reintento en %.1fs", exc, url, attempt + 1, retries + 1, delay)
            time.sleep(delay)
            continue

        status = int(getattr(response, "status_code", 0) or 0)
        if 200 <= status < 300:
            return response

        body = getattr(response, "text", "") or ""
        body_len = len(body)
        if _is_retryable_status(status) and attempt < retries:
            delay = _sleep_backoff(attempt, _parse_retry_after(getattr(response, "headers", {}).get("Retry-After")))
            logger.warning(
                "[HTTP] status %s len=%s en %s (intento %s/%s), reintento en %.1fs",
                status,
                body_len,
                url,
                attempt + 1,
                retries + 1,
                delay,
            )
            time.sleep(delay)
            continue

        if status in (expected_status or set()):
            logger.info("[HTTP] status esperado %s len=%s url=%s", status, body_len, url)
        else:
            logger.error(
                "[HTTP] fallo definitivo status=%s len=%s url=%s body_head=%r",
                status,
                body_len,
                url,
                body[:220],
            )
        raise ScraperError(
            f"HTTP {status} para {url}",
            status_code=status,
            body_len=body_len,
            url=url,
        )

    raise ScraperError(f"Error de red para {url}: {last_error}", url=url)


@dataclass
class JsonResponse:
    data: Any
    status_code: int
    body_len: int
    url: str


def http_get_json(
    url: str,
    *,
    headers: Optional[dict[str, str]] = None,
    timeout: float = config.SCRAPER_TIMEOUT,
    retries: int = config.SCRAPER_MAX_RETRIES,
    session: Any = None,
    impersonate: str = "chrome",
    limiter: Optional[TokenBucket] = None,
    expected_status: Optional[set[int]] = None,
) -> JsonResponse:
    response = http_get(
        url,
        headers=headers,
        timeout=timeout,
        retries=retries,
        session=session,
        impersonate=impersonate,
        limiter=limiter,
        expected_status=expected_status,
    )
    body = getattr(response, "text", "") or ""
    try:
        payload = response.json()
    except Exception as exc:
        logger.error("[HTTP] JSON invalido status=%s len=%s url=%s body_head=%r", getattr(response, "status_code", 0), len(body), url, body[:220])
        raise ScraperError(
            f"JSON invalido en {url}: {exc}",
            status_code=int(getattr(response, "status_code", 0) or 0),
            body_len=len(body),
            url=url,
        ) from exc
    return JsonResponse(payload, int(getattr(response, "status_code", 0) or 0), len(body), url)
