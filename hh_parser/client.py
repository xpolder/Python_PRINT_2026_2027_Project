"""HTTP-клиент hh.ru: пауза между запросами, повторы, кэш и разбор JSON."""

from __future__ import annotations

import gzip
import hashlib
import html
import json
import logging
import random
import re
import time
from pathlib import Path

import requests

BASE_URL = "https://hh.ru"

STATE_RE = re.compile(
    r'<template[^>]*\bid="HH-Lux-InitialState"[^>]*>(.*?)</template>',
    re.S,
)

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36 "
    "hh-salary-research/0.2"
)

log = logging.getLogger(__name__)


class HHBlockedError(RuntimeError):
    """hh.ru отвечает 403/429/5xx даже после повторов."""


class HHParseError(RuntimeError):
    """Страница не разобралась (404, капча, изменилась вёрстка)."""


def extract_state(page_html: str) -> dict:
    """Достаёт JSON из <template id="HH-Lux-InitialState">."""
    match = STATE_RE.search(page_html)
    if not match:
        raise HHParseError("На странице нет HH-Lux-InitialState (капча или новая вёрстка)")
    return json.loads(html.unescape(match.group(1)))


class HHClient:
    """Маленький клиент: GET с паузой, повторами и кэшем на диск."""

    def __init__(
        self,
        delay: float = 1.2,
        timeout: float = 30.0,
        cache_dir: str | Path | None = None,
        cache_ttl: int = 6 * 3600,
        retries: int = 5,
    ) -> None:
        self.delay = max(0.0, delay)
        self.timeout = timeout
        self.cache_ttl = cache_ttl
        self.retries = max(1, retries)
        self.cache_dir = Path(cache_dir) if cache_dir else None
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)

        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
            }
        )
        self._last_request = 0.0

    def _wait(self) -> None:
        """Держит паузу между запросами."""
        elapsed = time.monotonic() - self._last_request
        wait = self.delay + random.uniform(0, 0.3) - elapsed
        if wait > 0:
            time.sleep(wait)

    def _cache_path(self, url: str) -> Path | None:
        if not self.cache_dir:
            return None
        digest = hashlib.sha1(url.encode("utf-8")).hexdigest()
        return self.cache_dir / f"{digest}.html.gz"

    def _read_cache(self, url: str) -> str | None:
        path = self._cache_path(url)
        if not path or not path.exists():
            return None
        if self.cache_ttl and time.time() - path.stat().st_mtime > self.cache_ttl:
            return None
        try:
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                return fh.read()
        except OSError:
            return None

    def _write_cache(self, url: str, text: str) -> None:
        path = self._cache_path(url)
        if not path:
            return
        tmp = path.with_suffix(".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            fh.write(text)
        tmp.replace(path)

    def get_html(self, url: str, refresh: bool = False) -> str:
        """Скачивает HTML. При повторе возвращает его из кэша."""
        if not refresh:
            cached = self._read_cache(url)
            if cached is not None:
                return cached

        for attempt in range(1, self.retries + 1):
            self._wait()
            try:
                response = self.session.get(url, timeout=self.timeout)
            except requests.RequestException as exc:
                log.warning("сетевая ошибка: %s (попытка %s/%s)", exc, attempt, self.retries)
                time.sleep(5 * attempt)
                continue
            finally:
                self._last_request = time.monotonic()

            if response.status_code == 200:
                if "HH-Lux-InitialState" not in response.text:
                    raise HHBlockedError(f"HTTP 200 без JSON (капча?): {url}")
                self._write_cache(url, response.text)
                return response.text

            if response.status_code in (403, 429, 500, 502, 503, 504):
                pause = min(180, 15 * 2 ** (attempt - 1)) + random.uniform(0, 3)
                log.warning(
                    "HTTP %s, пауза %.0f c (попытка %s/%s)",
                    response.status_code, pause, attempt, self.retries,
                )
                time.sleep(pause)
                continue

            if response.status_code == 404:
                raise HHParseError(f"HTTP 404: {url}")
            raise HHParseError(f"HTTP {response.status_code}: {url}")

        raise HHBlockedError(f"Не удалось скачать {url}")

    def get_state(self, url: str, refresh: bool = False) -> dict:
        """Скачивает страницу и возвращает её JSON-состояние."""
        return extract_state(self.get_html(url, refresh=refresh))
