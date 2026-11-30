"""HTTP client for self-hosted MinerU servers.

Two server generations are supported:

* ``legacy`` - MinerU 2.x/3.x ``mineru-api`` (``/health``, ``/tasks``,
  ``/tasks/{id}/result``, ``/file_parse``). Multipart form options such as
  ``backend``, ``parse_method`` and ``lang_list``; the result carries
  ``md_content`` and a ``middle_json`` string with line-level bboxes.
* ``v1`` - MinerU >= 4.1 ``mineru-kit api-server`` Tasks contract:
  ``POST /v1/tasks`` with a JSON manifest (``tier``, ``ocr_mode``), ``PUT``
  of the raw bytes to the returned upload URL, polling ``GET
  /v1/tasks/{id}`` and one ZIP per file from ``result_url``
  (``markdown.md``, ``middle_json.json``). ``middle_json`` is a
  ``docvortex.middle`` document with normalized block-level bboxes. The
  4.0-only multipart/query variant is not supported (4.1 removed it).

Both are driven asynchronously (submit, poll, fetch) so long documents and
the first request after a vLLM cold start do not hit HTTP read timeouts.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import mimetypes
import re
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from paperless_mineru.config import API_AUTO, API_LEGACY, API_V1, MineruSettings

logger = logging.getLogger("paperless.parsing.mineru")

_LEGACY_TERMINAL_OK = {"completed", "done", "success", "succeeded"}
_LEGACY_TERMINAL_FAIL = {"failed", "error", "canceled", "cancelled"}
_V1_TERMINAL_FAIL = {"failed", "canceled"}
_MAX_TRANSIENT_ERRORS = 5

# Cache of detected API flavour per endpoint for the lifetime of the worker.
_detected_api: dict[str, str] = {}


class MineruError(Exception):
    """Raised for any failure talking to MinerU or interpreting its answer."""


@dataclass(frozen=True, slots=True)
class MineruResult:
    markdown: str
    middle_json: dict[str, Any] | None
    api: str
    server_version: str | None = None


def _error_message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return f"HTTP {response.status_code}: {response.text[:300]}"
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and err.get("message"):
            return f"HTTP {response.status_code}: {err['message']}"
        for key in ("error", "detail", "message"):
            if body.get(key):
                return f"HTTP {response.status_code}: {body[key]}"
    return f"HTTP {response.status_code}: {str(body)[:300]}"


def _json_or_empty(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


_UNSAFE_NAME = re.compile(r"[/\\:\x00-\x1f\x7f]")


def _safe_file_name(filename: str) -> str:
    """Basename accepted by the V1 manifest (no path separators, colons or control chars)."""
    name = _UNSAFE_NAME.sub("_", filename.replace("\\", "/").rsplit("/", 1)[-1]).strip()
    return name if name not in ("", ".", "..") else "document.pdf"


def _read_result_zip(content: bytes) -> tuple[str, dict[str, Any] | None]:
    """Return ``markdown.md`` and the parsed ``middle_json.json`` of a V1 result ZIP."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as e:
        raise MineruError(f"MinerU result is not a ZIP archive: {e}") from e
    names = {n.rsplit("/", 1)[-1]: n for n in archive.namelist() if not n.endswith("/")}
    markdown = archive.read(names["markdown.md"]).decode("utf-8") if "markdown.md" in names else ""
    middle: dict[str, Any] | None = None
    if "middle_json.json" in names:
        try:
            parsed = json.loads(archive.read(names["middle_json.json"]).decode("utf-8"))
            middle = parsed if isinstance(parsed, dict) else None
        except ValueError:
            logger.warning("MinerU returned an unparsable middle_json.json, ignoring it")
    if not markdown and middle is None:
        raise MineruError(f"MinerU result ZIP has neither markdown.md nor middle_json.json: {sorted(names)}")
    return markdown, middle


class MineruClient:
    def __init__(
        self,
        settings: MineruSettings,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not settings.endpoint:
            raise MineruError("PAPERLESS_MINERU_ENDPOINT is not configured")
        self.settings = settings
        self._sleep = sleep
        self._clock = clock
        headers = {"Accept": "application/json"}
        if settings.api_key:
            headers["Authorization"] = f"Bearer {settings.api_key}"
        self._http = httpx.Client(
            base_url=settings.endpoint,
            headers=headers,
            timeout=httpx.Timeout(min(settings.timeout, 120.0), connect=settings.connect_timeout),
            verify=settings.verify_ssl,
            transport=transport,
            # Never follow redirects with credentials to other hosts.
            follow_redirects=False,
        )
        self._foreign = httpx.Client(
            timeout=httpx.Timeout(min(settings.timeout, 120.0), connect=settings.connect_timeout),
            verify=settings.verify_ssl,
            transport=transport,
            follow_redirects=False,
        )

    def close(self) -> None:
        self._http.close()
        self._foreign.close()

    def __enter__(self) -> MineruClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def detect_api(self) -> str:
        """Return ``legacy`` or ``v1``; honours an explicit setting."""
        if self.settings.api != API_AUTO:
            return self.settings.api
        cached = _detected_api.get(self.settings.endpoint or "")
        if cached:
            return cached
        api = self._probe_api()
        _detected_api[self.settings.endpoint or ""] = api
        logger.info("MinerU server at %s speaks the %s API.", self.settings.endpoint, api)
        return api

    def parse(self, path: Path, *, filename: str | None = None) -> MineruResult:
        api = self.detect_api()
        filename = filename or path.name
        try:
            if api == API_V1:
                return self._parse_v1(path, filename)
            return self._parse_legacy(path, filename)
        except httpx.HTTPError as e:
            raise MineruError(f"MinerU request failed: {e.__class__.__name__}: {e}") from e

    # ------------------------------------------------------------------
    # Detection
    # ------------------------------------------------------------------

    def _probe_api(self) -> str:
        try:
            r = self._http.get("/health")
            if r.status_code == 200:
                version = str(r.json().get("version", ""))
                if version[:2] in ("2.", "3."):
                    return API_LEGACY
            r = self._http.get("/v1/health")
            # 503 with an error envelope = a V1 server that is still loading its models.
            if r.status_code == 200 or (r.status_code == 503 and "error" in _json_or_empty(r)):
                return API_V1
            r = self._http.get("/health")
            if r.status_code == 200:
                return API_LEGACY
        except (httpx.HTTPError, ValueError) as e:
            raise MineruError(f"MinerU server at {self.settings.endpoint} unreachable: {e}") from e
        raise MineruError(
            f"Could not detect MinerU API at {self.settings.endpoint} "
            "(neither /health nor /v1/health answered 200)",
        )

    # ------------------------------------------------------------------
    # Legacy (MinerU 2.x / 3.x)
    # ------------------------------------------------------------------

    def _legacy_form(self) -> dict[str, Any]:
        s = self.settings
        form: dict[str, Any] = {
            "lang_list": s.lang,
            "parse_method": s.ocr_mode,
            "formula_enable": str(s.formula_enable).lower(),
            "table_enable": str(s.table_enable).lower(),
            "return_md": "true",
            "return_middle_json": "true",
            "return_content_list": "false",
            "return_images": "false",
            "return_model_output": "false",
            "response_format_zip": "false",
        }
        if s.backend:
            form["backend"] = s.backend
        if s.effort:
            form["effort"] = s.effort
        return form

    def _files(self, path: Path, filename: str) -> dict[str, Any]:
        mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        return {"files": (filename, path.read_bytes(), mime)}

    def _parse_legacy(self, path: Path, filename: str) -> MineruResult:
        deadline = self._clock() + self.settings.timeout
        r = self._post_with_retry("/tasks", data=self._legacy_form(), files=self._files(path, filename))
        if r.status_code == 404:
            # Very old 2.x servers only have the synchronous endpoint.
            logger.debug("MinerU has no /tasks endpoint, using synchronous /file_parse")
            r = self._http.post(
                "/file_parse",
                data=self._legacy_form(),
                files=self._files(path, filename),
                timeout=httpx.Timeout(self.settings.timeout, connect=self.settings.connect_timeout),
            )
            if r.status_code != 200:
                raise MineruError(f"MinerU /file_parse failed: {_error_message(r)}")
            return self._legacy_result(r.json())
        if r.status_code not in (200, 202):
            raise MineruError(f"MinerU task submission failed: {_error_message(r)}")
        task_id = r.json().get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise MineruError(f"MinerU returned no task_id: {r.text[:300]}")
        logger.debug("MinerU task %s submitted", task_id)

        self._wait_legacy(task_id, deadline)

        r = self._get_tolerant(f"/tasks/{task_id}/result", deadline)
        if r.status_code != 200:
            raise MineruError(f"MinerU task {task_id} result failed: {_error_message(r)}")
        return self._legacy_result(r.json())

    def _wait_legacy(self, task_id: str, deadline: float) -> None:
        while True:
            r = self._get_tolerant(f"/tasks/{task_id}", deadline)
            if r.status_code != 200:
                raise MineruError(f"MinerU task {task_id} status failed: {_error_message(r)}")
            body = r.json()
            status = str(body.get("status", "")).lower()
            if status in _LEGACY_TERMINAL_OK:
                return
            if status in _LEGACY_TERMINAL_FAIL:
                raise MineruError(f"MinerU task {task_id} {status}: {body.get('error') or body}")
            if self._clock() >= deadline:
                raise MineruError(
                    f"MinerU task {task_id} did not finish within "
                    f"{self.settings.timeout:.0f}s (last status: {status or 'unknown'})",
                )
            self._sleep(self.settings.poll_interval)

    @staticmethod
    def _legacy_result(body: dict[str, Any]) -> MineruResult:
        results = body.get("results")
        if not isinstance(results, dict) or not results:
            raise MineruError(f"MinerU result contains no documents: {str(body)[:300]}")
        doc = next(iter(results.values()))
        markdown = doc.get("md_content") or ""
        middle = doc.get("middle_json")
        if isinstance(middle, str):
            try:
                middle = json.loads(middle) if middle.strip() else None
            except ValueError:
                logger.warning("MinerU returned an unparsable middle_json, ignoring it")
                middle = None
        return MineruResult(
            markdown=markdown,
            middle_json=middle if isinstance(middle, dict) else None,
            api=API_LEGACY,
            server_version=body.get("version"),
        )

    # ------------------------------------------------------------------
    # V1 (MinerU >= 4.0)
    # ------------------------------------------------------------------

    def _parse_v1(self, path: Path, filename: str) -> MineruResult:
        """MinerU >= 4.1 Tasks contract: JSON manifest, PUT upload, poll, per-file ZIP."""
        deadline = self._clock() + self.settings.timeout
        data = path.read_bytes()
        manifest: dict[str, Any] = {
            "files": [
                {
                    "file_name": _safe_file_name(filename),
                    "bytes": len(data),
                    "sha256sum": hashlib.sha256(data).hexdigest(),
                },
            ],
            "ocr_mode": self.settings.ocr_mode,
            "output_formats": ["default"],
        }
        if self.settings.tier:
            manifest["tier"] = self.settings.tier
        r = self._post_with_retry("/v1/tasks", json=manifest)
        if r.status_code not in (200, 202):
            raise MineruError(f"MinerU task submission failed: {_error_message(r)}")
        body = r.json()
        task_id = body.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise MineruError(f"MinerU returned no task_id: {r.text[:300]}")
        logger.debug("MinerU task %s submitted", task_id)

        # No upload object means the server already holds these bytes (hash cache hit).
        upload = ((body.get("files") or [{}])[0] or {}).get("upload")
        if isinstance(upload, dict) and upload.get("url"):
            self._v1_upload(task_id, upload, data)

        while True:
            r = self._get_tolerant(f"/v1/tasks/{quote(task_id, safe='')}", deadline)
            if r.status_code != 200:
                raise MineruError(f"MinerU task {task_id} status failed: {_error_message(r)}")
            body = r.json()
            status = str(body.get("status", ""))
            if status == "completed":
                return self._v1_result(task_id, body)
            if status in _V1_TERMINAL_FAIL:
                raise MineruError(
                    f"MinerU task {task_id} {status}: {self._v1_file_error(body) or ''}".rstrip(": "),
                )
            if self._clock() >= deadline:
                self._v1_cancel(task_id)
                raise MineruError(
                    f"MinerU task {task_id} did not finish within "
                    f"{self.settings.timeout:.0f}s (last status: {status or 'unknown'})",
                )
            self._sleep(self.settings.poll_interval)

    def _v1_upload(self, task_id: str, upload: dict[str, Any], data: bytes) -> None:
        headers = {str(k): str(v) for k, v in (upload.get("headers") or {}).items()}
        r = self._request_url(
            "PUT",
            str(upload["url"]),
            content=data,
            headers=headers,
            timeout=httpx.Timeout(self.settings.timeout, connect=self.settings.connect_timeout),
        )
        if not 200 <= r.status_code < 300:
            raise MineruError(f"MinerU upload for task {task_id} failed: {_error_message(r)}")

    def _v1_cancel(self, task_id: str) -> None:
        try:
            self._http.post(f"/v1/tasks/{quote(task_id, safe='')}/cancel")
        except httpx.HTTPError as e:  # best effort; the timeout error is what matters
            logger.warning("Could not cancel MinerU task %s: %s", task_id, e)

    @staticmethod
    def _v1_file_error(body: dict[str, Any]) -> str | None:
        for f in body.get("files") or []:
            if f.get("error"):
                err = f["error"]
                return err.get("message") if isinstance(err, dict) else str(err)
        err = body.get("error")
        if isinstance(err, dict):
            return err.get("message")
        return str(err) if err else None

    def _v1_result(self, task_id: str, body: dict[str, Any]) -> MineruResult:
        files = body.get("files") or []
        if not files:
            raise MineruError(f"MinerU result contains no files: {str(body)[:300]}")
        f = files[0]
        if f.get("status") != "completed" or not f.get("result_url"):
            raise MineruError(f"MinerU could not parse the document: {self._v1_file_error(body)}")
        r = self._request_url(
            "GET",
            str(f["result_url"]),
            timeout=httpx.Timeout(self.settings.timeout, connect=self.settings.connect_timeout),
        )
        if r.status_code != 200:
            raise MineruError(f"MinerU result download for task {task_id} failed: {_error_message(r)}")
        markdown, middle = _read_result_zip(r.content)
        parse = f.get("parse") or {}
        producer = ((middle or {}).get("metadata") or {}).get("producer") or {}
        return MineruResult(
            markdown=markdown,
            middle_json=middle,
            api=API_V1,
            server_version=parse.get("parser_version") or producer.get("version"),
        )

    def _request_url(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Request a server-supplied URL; send our credentials only to the configured origin."""
        target = httpx.URL(url)
        if not target.is_absolute_url:
            return self._http.request(method, url, **kwargs)
        base = self._http.base_url
        if (target.scheme, target.host, target.port) == (base.scheme, base.host, base.port):
            return self._http.request(method, target, **kwargs)
        # Foreign host (e.g. object storage behind a Router): client without Authorization header.
        return self._foreign.request(method, target, **kwargs)

    # ------------------------------------------------------------------
    # Transport helpers
    # ------------------------------------------------------------------

    def _post_with_retry(self, url: str, **kwargs: Any) -> httpx.Response:
        """Submit with a few retries for connection errors and 502/503/429."""
        delay = 2.0
        for attempt in range(3):
            try:
                r = self._http.post(url, **kwargs)
            except (httpx.ConnectError, httpx.RemoteProtocolError) as e:
                if attempt == 2:
                    raise
                logger.warning("MinerU submit failed (%s), retrying in %.0fs", e, delay)
            else:
                if r.status_code not in (429, 502, 503) or attempt == 2:
                    return r
                logger.warning("MinerU busy (HTTP %d), retrying in %.0fs", r.status_code, delay)
            self._sleep(delay)
            delay *= 2
        raise AssertionError("unreachable")  # pragma: no cover

    def _get_tolerant(self, url: str, deadline: float) -> httpx.Response:
        """GET that rides out short network hiccups while polling."""
        errors = 0
        while True:
            try:
                r = self._http.get(url)
            except httpx.TransportError as e:
                errors += 1
                if errors >= _MAX_TRANSIENT_ERRORS or self._clock() >= deadline:
                    raise
                logger.warning("MinerU poll failed (%s), retrying", e)
            else:
                if r.status_code not in (502, 503, 504):
                    return r
                errors += 1
                if errors >= _MAX_TRANSIENT_ERRORS or self._clock() >= deadline:
                    return r
            self._sleep(self.settings.poll_interval)
