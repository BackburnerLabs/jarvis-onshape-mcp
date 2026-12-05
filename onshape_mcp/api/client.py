"""Onshape API client for REST API communication."""

import base64
import copy
import contextvars
import json
import os
import re
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
import httpx
from typing import Any, Dict, Optional
from pydantic import BaseModel
from loguru import logger

# [bbl-patch] Name of the MCP tool currently being served, so request counts
# can be attributed per tool. Set by the server's call_tool dispatcher.
current_tool: contextvars.ContextVar[str] = contextvars.ContextVar(
    "onshape_current_tool", default="(none)"
)

# [bbl-patch] Per-invocation request counter. The server's tool dispatcher sets
# a fresh one-item list for each tool call; _record_call increments it, so the
# count stays exact even when tool calls run concurrently.
current_call_requests: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar(
    "onshape_current_call_requests", default=None
)


# [bbl-patch] Persistent usage log ------------------------------------------
# One JSON line per Onshape REST request, appended to a local file so request
# counts survive server restarts and can be summarized over days. The path
# comes from ONSHAPE_USAGE_LOG; "0", "off", "false", "no" or "" disables it.
DEFAULT_USAGE_LOG = Path.home() / ".onshape-mcp" / "usage.jsonl"


def usage_log_path_from_env() -> Optional[Path]:
    raw = os.getenv("ONSHAPE_USAGE_LOG")
    if raw is None:
        return DEFAULT_USAGE_LOG
    raw = raw.strip()
    if raw.lower() in ("", "0", "off", "false", "no"):
        return None
    return Path(raw).expanduser()


def summarize_usage_log(path: Path, since_epoch: Optional[float] = None) -> Dict[str, Any]:
    """Tally a usage log: total, by day, by tool, by endpoint, server runs."""
    by_day: Counter = Counter()
    by_tool: Counter = Counter()
    by_endpoint: Counter = Counter()
    runs = set()
    total = 0
    first = last = None
    if path.exists():
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                    ts = float(rec["t"])
                except (ValueError, KeyError, TypeError):
                    continue
                if since_epoch is not None and ts < since_epoch:
                    continue
                total += 1
                first = ts if first is None else min(first, ts)
                last = ts if last is None else max(last, ts)
                by_day[datetime.fromtimestamp(ts).strftime("%Y-%m-%d")] += 1
                by_tool[rec.get("tool", "(none)")] += 1
                by_endpoint[f"{rec.get('method', '?')} {rec.get('endpoint', '?')}"] += 1
                runs.add(rec.get("run"))
    return {
        "total": total,
        "first_epoch": first,
        "last_epoch": last,
        "server_runs": len(runs),
        "by_day": dict(sorted(by_day.items())),
        "by_tool": dict(by_tool.most_common()),
        "by_endpoint": dict(by_endpoint.most_common()),
    }


class OnshapeCredentials(BaseModel):
    """Onshape API credentials."""

    access_key: str
    secret_key: str
    base_url: str = "https://cad.onshape.com"


# [bbl-patch] Read cache ------------------------------------------------------
_CACHEABLE_GET = re.compile(
    r"(/features|/bodydetails|/massproperties|/elements|/parts/d/\{id\}/w/\{id\}/e/\{id\}"
    r"|/assemblies/d/\{id\}/w/\{id\}/e/\{id\}|/metadata/.*)$"
)


def read_cache_ttl_from_env() -> float:
    raw = os.getenv("ONSHAPE_READ_CACHE_TTL", "120").strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 120.0


class OnshapeClient:
    """Client for interacting with Onshape REST API.

    Use as an async context manager to ensure proper cleanup:
        async with OnshapeClient(credentials) as client:
            result = await client.get("/api/v9/documents")
    """

    def __init__(self, credentials: OnshapeCredentials):
        """Initialize the Onshape client.

        Args:
            credentials: Onshape API credentials (access key and secret key)
        """
        self.credentials = credentials
        self.base_url = credentials.base_url
        self._client: Optional[httpx.AsyncClient] = None
        self._own_client = False
        # [bbl-patch] Per-process tally of Onshape REST requests, keyed by
        # "METHOD /normalized/path", so a session can see where its API quota went.
        self._call_counts: Counter = Counter()
        self._tool_counts: Counter = Counter()
        self._counting_since = time.time()
        # [bbl-patch] Persistent per-request log (None = disabled).
        self.usage_log_path: Optional[Path] = usage_log_path_from_env()
        self._run_id = f"{os.getpid()}-{int(self._counting_since)}"
        # [bbl-patch] Bumped on every request that may change a model (any POST
        # except a read-only FeatureScript eval, and any DELETE). Lets callers
        # tell whether a cached read is still current.
        self.write_seq = 0
        # [bbl-patch] Read cache: GET responses for model reads (feature lists,
        # assembly definitions, body details, ...) and FeatureScript evaluations,
        # reused while no write has gone through this client and they are younger
        # than ONSHAPE_READ_CACHE_TTL seconds (default 120; 0 turns it off). The
        # TTL bounds how long an edit made in the Onshape UI can go unseen.
        self._read_cache: Dict[str, tuple] = {}
        self.read_cache_ttl = read_cache_ttl_from_env()
        self.read_cache_hits = 0

    # [bbl-patch] Request accounting ------------------------------------------
    _ID_SEGMENT = re.compile(r"/[0-9a-f]{24}(?=/|$)")
    # [bbl-patch] Feature and instance node ids end the path and may themselves
    # contain "/" or "+" (e.g. "M/oGcjeGI1ZNk99hX"), so match up to any query string.
    _FEATURE_ID = re.compile(r"/featureid/[^?]+")
    _NODE_ID = re.compile(r"/nodeid/[^?]+")

    @classmethod
    def _normalize_path(cls, path: str) -> str:
        """Collapse document/workspace/element, feature and instance ids so calls group by endpoint."""
        path = cls._ID_SEGMENT.sub("/{id}", path)
        path = cls._NODE_ID.sub("/nodeid/{nid}", path)  # [bbl-patch]
        return cls._FEATURE_ID.sub("/featureid/{fid}", path)

    def _record_call(self, method: str, path: str) -> None:
        self._call_counts[f"{method} {self._normalize_path(path)}"] += 1
        self._tool_counts[current_tool.get()] += 1
        counter = current_call_requests.get()  # [bbl-patch]
        if counter is not None:
            counter[0] += 1
        self._append_usage_log(method, path)

    def _append_usage_log(self, method: str, path: str) -> None:  # [bbl-patch]
        """Append one request to the usage log; never raise."""
        log_path = self.usage_log_path
        if log_path is None:
            return
        rec = {
            "t": round(time.time(), 3),
            "run": self._run_id,
            "tool": current_tool.get(),
            "method": method,
            "endpoint": self._normalize_path(path.split("?", 1)[0]),  # ids collapsed, query dropped
        }
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")
        except OSError as exc:
            logger.warning(f"usage log write failed ({log_path}): {exc}")

    def usage_summary(self, reset: bool = False) -> Dict[str, Any]:
        """Return {total, since_epoch, by_endpoint} for requests made so far."""
        summary = {
            "total": sum(self._call_counts.values()),
            "since_epoch": self._counting_since,
            "by_tool": dict(self._tool_counts.most_common()),
            "by_endpoint": dict(self._call_counts.most_common()),
            "cache_hits": self.read_cache_hits,  # [bbl-patch]
        }
        if reset:
            self._call_counts.clear()
            self._tool_counts.clear()
            self._counting_since = time.time()
            self.read_cache_hits = 0  # [bbl-patch]
        return summary

    async def __aenter__(self):
        """Async context manager entry."""
        self._client = httpx.AsyncClient(timeout=30.0)
        self._own_client = True
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit - ensures cleanup."""
        await self.close()
        return False

    def _ensure_client(self):
        """Ensure HTTP client is initialized."""
        if self._client is None:
            # Create client if not using context manager (backwards compatibility)
            self._client = httpx.AsyncClient(timeout=30.0)
            self._own_client = True

    def _get_auth_header(self) -> str:
        """Generate Basic Auth header from credentials.

        Returns:
            Authorization header value
        """
        auth_string = f"{self.credentials.access_key}:{self.credentials.secret_key}"
        encoded = base64.b64encode(auth_string.encode()).decode()
        return f"Basic {encoded}"

    def _sanitize_for_logging(self, data: Any, max_length: int = 200) -> str:
        """Sanitize sensitive data for logging.

        Args:
            data: Data to sanitize
            max_length: Maximum length of output string

        Returns:
            Sanitized string safe for logging
        """
        if isinstance(data, dict):
            sanitized = {}
            for k, v in data.items():
                if k.lower() in {
                    "authorization",
                    "api_key",
                    "secret",
                    "password",
                    "token",
                    "access_key",
                    "secret_key",
                }:
                    sanitized[k] = "***REDACTED***"
                else:
                    sanitized[k] = v
            return str(sanitized)[:max_length]

        result = str(data)
        if len(result) > max_length:
            return result[:max_length] + "... (truncated)"
        return result

    # [bbl-patch] Read cache helpers -------------------------------------------
    def _cache_key(self, method: str, path: str, params: Any, data: Any = None) -> Optional[str]:
        if self.read_cache_ttl <= 0:
            return None
        if method == "GET":
            normalized = self._normalize_path(path.split("?", 1)[0])
            if not _CACHEABLE_GET.search(normalized):
                return None
        elif not path.rstrip("/").endswith("/featurescript"):
            return None
        try:
            extra = json.dumps([params, data], sort_keys=True, default=str)
        except (TypeError, ValueError):
            return None
        return f"{method} {path} {extra}"

    def _cache_lookup(self, key: Optional[str]) -> Optional[Any]:
        if key is None:
            return None
        hit = self._read_cache.get(key)
        if not hit:
            return None
        seq, stamp, value = hit
        if seq != self.write_seq or time.time() - stamp > self.read_cache_ttl:
            self._read_cache.pop(key, None)
            return None
        self.read_cache_hits += 1
        return copy.deepcopy(value)

    def _cache_store(self, key: Optional[str], value: Any, seq: int) -> None:
        if key is None or seq != self.write_seq:
            return
        if len(self._read_cache) > 256:
            self._read_cache.clear()
        self._read_cache[key] = (seq, time.time(), copy.deepcopy(value))

    def clear_read_cache(self) -> None:
        self._read_cache.clear()

    async def get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Make a GET request to Onshape API.

        Args:
            path: API endpoint path (e.g., "/api/v9/documents")
            params: Query parameters

        Returns:
            JSON response data
        """
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": self._get_auth_header(),
            "Accept": "application/json;charset=UTF-8; qs=0.09",
        }

        cache_key = self._cache_key("GET", path, params)  # [bbl-patch]
        cached = self._cache_lookup(cache_key)
        if cached is not None:
            return cached
        seq = self.write_seq

        self._ensure_client()
        self._record_call("GET", path)  # [bbl-patch]
        logger.debug(f"GET {url} with params: {self._sanitize_for_logging(params)}")
        response = await self._client.get(url, params=params, headers=headers)
        response.raise_for_status()
        result = response.json()
        logger.debug(f"GET {url} response: {self._sanitize_for_logging(result, max_length=500)}")
        self._cache_store(cache_key, result, seq)  # [bbl-patch]
        return result

    async def get_raw(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        follow_redirects: bool = True,
    ) -> bytes:
        """Make a GET request that returns the raw response body.

        Used for binary payloads such as translation downloads and thumbnails
        where the response is not JSON.

        Args:
            path: API endpoint path
            params: Query parameters
            follow_redirects: Whether to follow 302s (Onshape often redirects
                external-data downloads to a signed URL)

        Returns:
            Raw response bytes
        """
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": self._get_auth_header(),
        }

        self._ensure_client()
        self._record_call("GET", path)  # [bbl-patch]
        logger.debug(f"GET (raw) {url} with params: {self._sanitize_for_logging(params)}")
        response = await self._client.get(
            url, params=params, headers=headers, follow_redirects=follow_redirects
        )
        response.raise_for_status()
        logger.debug(f"GET (raw) {url} returned {len(response.content)} bytes")
        return response.content

    async def post(
        self,
        path: str,
        data: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Make a POST request to Onshape API.

        Args:
            path: API endpoint path
            data: JSON body data
            params: Query parameters

        Returns:
            JSON response data
        """
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": self._get_auth_header(),
            "Accept": "application/json;charset=UTF-8; qs=0.09",
            "Content-Type": "application/json;charset=UTF-8; qs=0.09",
        }

        self._ensure_client()
        # Local patch: Onshape now rejects "libraryRelationType": "NONE" on feature
        # parameters (BTWeirdStringValueException). Drop the key everywhere.
        def _strip_lrt(obj):
            if isinstance(obj, dict):
                return {k: _strip_lrt(v) for k, v in obj.items() if k != "libraryRelationType"}
            if isinstance(obj, list):
                return [_strip_lrt(v) for v in obj]
            return obj
        data = _strip_lrt(data)
        # [bbl-patch] FeatureScript evaluations are reads: serve repeats from cache.
        cache_key = self._cache_key("POST", path, params, data)
        cached = self._cache_lookup(cache_key)
        if cached is not None:
            return cached
        seq = self.write_seq
        self._record_call("POST", path)  # [bbl-patch]
        if not path.rstrip("/").endswith("/featurescript"):  # [bbl-patch]
            self.write_seq += 1
        logger.debug(f"POST {url} with params: {self._sanitize_for_logging(params)}")
        logger.debug(f"POST {url} data: {self._sanitize_for_logging(data, max_length=1000)}")
        response = await self._client.post(url, json=data, params=params, headers=headers)

        # Log error details if request failed
        if response.status_code >= 400:
            try:
                error_body = response.json()
                logger.error(
                    f"POST {url} failed with status {response.status_code}: {self._sanitize_for_logging(error_body)}"
                )
            except Exception:
                logger.error(
                    f"POST {url} failed with status {response.status_code}: {response.text[:500]}"
                )
            # Local debug patch: surface Onshape's error body in the raised message.
            raise httpx.HTTPStatusError(
                f"HTTP {response.status_code} from {url}: {response.text[:2000]}",
                request=response.request,
                response=response,
            )

        response.raise_for_status()
        if not response.content:
            logger.debug(f"POST {url} returned empty body (status {response.status_code})")
            return {}
        result = response.json()
        logger.debug(f"POST {url} response: {self._sanitize_for_logging(result, max_length=500)}")
        self._cache_store(cache_key, result, seq)  # [bbl-patch]
        return result

    async def delete(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Make a DELETE request to Onshape API.

        Args:
            path: API endpoint path
            params: Query parameters

        Returns:
            JSON response data
        """
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": self._get_auth_header(),
            "Accept": "application/json;charset=UTF-8; qs=0.09",
        }

        self._ensure_client()
        self._record_call("DELETE", path)  # [bbl-patch]
        self.write_seq += 1  # [bbl-patch]
        response = await self._client.delete(url, params=params, headers=headers)
        response.raise_for_status()
        if not response.content:
            return {}
        return response.json()

    async def close(self):
        """Close the HTTP client and clean up resources."""
        if self._client and self._own_client:
            await self._client.aclose()
            self._client = None
