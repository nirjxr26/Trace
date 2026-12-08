import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

_HTTPS_PREFIX = "https://"
_HTTP_PREFIX = "http://"  # NOSONAR
_RETRYABLE_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})
_MAX_ATTEMPTS = 3
_RETRY_BACKOFF_SECONDS = 1.0
_CHUNK_BYTES = 1 << 20
_DEFAULT_DOWNLOAD_TIMEOUT_SECONDS = 30.0
_DEFAULT_MANIFEST_TIMEOUT_SECONDS = 10.0


def is_http_url(url: str) -> bool:
    """True for an http(s) URL. Single source for the scheme test (checker/cache share it)."""
    return url.startswith((_HTTPS_PREFIX, _HTTP_PREFIX))


_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
# Exact hosts, compared whole. The previous rule was
# new_host.endswith(".githubusercontent.com"), which accepts ANY host ending in that
# string — an attacker-registrable sibling domain — not the release-asset CDN.
_RELEASE_HOST = "github.com"
_ASSET_CDN_SUFFIX = ".githubusercontent.com"


def _is_release_asset_host(host: str) -> bool:
    """True only for github.com and its release-asset CDN hosts."""
    return host == _RELEASE_HOST or host.endswith(_ASSET_CDN_SUFFIX)


class ManifestSource(ABC):
    @abstractmethod
    def fetch(self, channel: str) -> bytes:
        raise NotImplementedError


class LocalManifestSource(ManifestSource):
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def fetch(self, channel: str) -> bytes:
        return self.path.read_bytes()


class _NotModified(Exception):
    pass


def _validate_redirect(old_url: str, new_url: str) -> None:
    from urllib.parse import urlparse

    from trace_core.updates.errors import UpdateError

    if old_url.startswith(_HTTPS_PREFIX) and new_url.startswith(_HTTP_PREFIX):
        raise UpdateError("refusing https-to-http redirect")
    try:
        old_host = (urlparse(old_url).hostname or "").lower()
        new_host = (urlparse(new_url).hostname or "").lower()
    except ValueError:
        raise UpdateError(f"refusing redirect to {new_url!r}") from None
    allowed_cross = _is_release_asset_host(old_host) and _is_release_asset_host(new_host)
    if old_host and new_host and old_host != new_host and not allowed_cross:
        raise UpdateError(f"refusing cross-host manifest redirect {old_host!r} -> {new_host!r}")


class _HttpsRedirectGuard(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        _validate_redirect(req.full_url, newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@lru_cache(maxsize=1)
def _opener_for(builder: Callable[..., urllib.request.OpenerDirector]) -> urllib.request.OpenerDirector:
    return builder(_HttpsRedirectGuard)


def _opener() -> urllib.request.OpenerDirector:
    return _opener_for(urllib.request.build_opener)


def _validate_https_url(url: str) -> None:
    from urllib.parse import urlparse

    from trace_core.updates.errors import UpdatePolicyBlockedError

    if url.startswith(_HTTPS_PREFIX):
        return
    try:
        host = urlparse(url).hostname or ""
    except ValueError:
        host = ""
    if url.startswith(_HTTP_PREFIX) and host.lower() in _LOOPBACK_HOSTS:
        return
    raise UpdatePolicyBlockedError(f"refusing non-https url {url!r}")


_JSON_SUFFIX = ".json"


def has_json_suffix(url: str) -> bool:
    """Single source for manifest-path check. Uses parsed path so query strings do not confuse it."""
    from urllib.parse import urlparse

    try:
        return urlparse(url).path.endswith(_JSON_SUFFIX)
    except ValueError:
        return url.endswith(_JSON_SUFFIX)


def _is_retryable_url_error(e: urllib.error.URLError) -> bool:
    return not isinstance(e, urllib.error.HTTPError) or getattr(e, "code", 0) in _RETRYABLE_HTTP_CODES


def _read_manifest_response(response: Any, max_bytes: int) -> tuple[bytes, str | None]:
    from trace_core.updates.errors import UpdateResponseRefused

    if response.status == 304:
        raise _NotModified()
    content_type = response.headers.get("Content-Type", "").lower()
    # ponytail: content-type is a hint, not trust — GitHub serves
    # release assets as octet-stream; signature+schema decide.
    # TLS is transport-only; Ed25519 is trust.
    if "json" not in content_type and "octet-stream" not in content_type:
        raise UpdateResponseRefused(f"the manifest URL returned {content_type or 'no content type'}, not JSON")
    data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        # A refusal, not a transport fault. Retrying cannot shrink the response, and the
        # remedy for UpdateNetworkError is to check connectivity.
        raise UpdateResponseRefused(f"manifest response exceeded {max_bytes} bytes")
    return data, response.headers.get("ETag")


def _handle_url_error(e: urllib.error.URLError, attempt: int) -> None:
    import time

    from trace_core.updates.errors import UpdateNetworkError

    if isinstance(e, urllib.error.HTTPError) and e.code == 304:
        raise _NotModified() from None
    if _is_retryable_url_error(e) and attempt < _MAX_ATTEMPTS:
        time.sleep(attempt * _RETRY_BACKOFF_SECONDS)
        return
    raise UpdateNetworkError(f"manifest download failed: {e}") from e


def _with_retries[T](op: Callable[[], T]) -> T:
    """Single source for URL retry loop. Shared by manifest and artifact fetches."""
    attempt = 0
    while True:
        attempt += 1
        try:
            return op()
        except _NotModified:
            raise
        except urllib.error.URLError as e:
            _handle_url_error(e, attempt)


def _write_artifact_stream(
    response: Any,
    dest: Path,
    max_bytes: int,
    on_bytes: Callable[[int], None] | None,
) -> None:
    from trace_core.updates.errors import UpdateResponseRefused

    written = 0
    with dest.open("wb") as fout:
        while True:
            chunk = response.read(_CHUNK_BYTES)
            if not chunk:
                break
            written += len(chunk)
            if written > max_bytes:
                raise UpdateResponseRefused(f"artifact exceeded {max_bytes} bytes")
            fout.write(chunk)
            if on_bytes is not None:
                on_bytes(written)


def stream_artifact_to_file(
    base_url: str,
    filename: str,
    dest_tmp: Path,
    max_bytes: int,
    timeout: float = _DEFAULT_DOWNLOAD_TIMEOUT_SECONDS,
    on_bytes: Callable[[int], None] | None = None,
) -> Path:
    """Single source for artifact download. Streams in 1 MB chunks, never holds full bytes in RAM."""
    from trace_core.updates.verifier import assert_safe_filename

    assert_safe_filename(filename)
    base = base_url.rstrip("/")
    url = f"{base}/{filename}"
    _validate_https_url(url)
    opener = _opener()
    request = urllib.request.Request(url, headers={"Accept": "application/octet-stream"})

    def _stream() -> Path:
        with opener.open(request, timeout=timeout) as response:
            _write_artifact_stream(response, dest_tmp, max_bytes, on_bytes)
        return dest_tmp

    def _download() -> Path:
        try:
            return _stream()
        except BaseException:
            # The next run reused this exact path, so every size-cap or network failure
            # left a partial file that accumulated across retries with no GC.
            dest_tmp.unlink(missing_ok=True)
            raise

    return _with_retries(_download)


class HttpManifestSource(ManifestSource):
    def __init__(
        self,
        base_url: str,
        timeout: float = _DEFAULT_MANIFEST_TIMEOUT_SECONDS,
        max_bytes: int | None = None,
    ):
        from trace_core.updates.manifest import MAX_MANIFEST_BYTES

        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_bytes = max_bytes if max_bytes is not None else MAX_MANIFEST_BYTES

    def fetch_with_etag(self, channel: str, etag: str | None = None) -> tuple[bytes, str | None]:
        url = f"{self.base_url}/{channel}{_JSON_SUFFIX}"
        _validate_https_url(url)

        opener = _opener()
        headers = {"Accept": "application/json"}
        if etag:
            headers["If-None-Match"] = etag
        request = urllib.request.Request(url, headers=headers)

        def _fetch() -> tuple[bytes, str | None]:
            with opener.open(request, timeout=self.timeout) as response:
                return _read_manifest_response(response, self.max_bytes)

        return _with_retries(_fetch)

    def fetch_conditional(self, channel: str, etag: str | None = None) -> tuple[bytes, str | None] | None:
        try:
            return self.fetch_with_etag(channel, etag)
        except _NotModified:
            return None

    def fetch(self, channel: str) -> bytes:
        data, _ = self.fetch_with_etag(channel)
        return data


def normalize_manifest_url(url: str) -> str:
    """Single source for cache keys. Strips query/fragment, preserves scheme+host+path."""
    from urllib.parse import urlparse, urlunparse

    try:
        parts = urlparse(url)
        return urlunparse((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", "", ""))
    except ValueError:
        return url


def split_manifest_url(url: str) -> tuple[str, str]:
    """Single source for base/channel split. Handles query strings and .json suffix."""
    from urllib.parse import urlparse

    try:
        path = urlparse(url).path
        base_path = url.rsplit("?", 1)[0].rsplit("#", 1)[0]
        if path.endswith(_JSON_SUFFIX):
            stem = path.rsplit("/", 1)[-1].removesuffix(_JSON_SUFFIX)
            base = base_path.rsplit("/", 1)[0]
            return base, stem or "stable"
    except ValueError:
        pass
    if url.endswith(_JSON_SUFFIX):
        return url.rsplit("/", 1)[0], url.rsplit("/", 1)[-1].removesuffix(_JSON_SUFFIX).split("?", 1)[0]
    return url, "stable"
