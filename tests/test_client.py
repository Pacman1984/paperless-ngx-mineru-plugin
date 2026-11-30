"""MinerU client against a mocked HTTP API (both server generations)."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile

import httpx
import pytest

from paperless_mineru.client import MineruClient, MineruError
from paperless_mineru.config import MineruSettings


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_client(monkeypatch, handler, **env) -> tuple[MineruClient, FakeClock, list[httpx.Request]]:
    monkeypatch.setenv("PAPERLESS_MINERU_ENDPOINT", "http://mineru.test:8000")
    for k, v in env.items():
        monkeypatch.setenv(f"PAPERLESS_MINERU_{k}", v)
    seen: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    clock = FakeClock()
    client = MineruClient(
        MineruSettings.from_env(),
        transport=httpx.MockTransport(recording),
        sleep=clock.sleep,
        clock=clock,
    )
    return client, clock, seen


def multipart_fields(request: httpx.Request) -> dict[str, list[str]]:
    """Tiny multipart parser for the form fields (not the file part)."""
    body = request.read()
    boundary = request.headers["content-type"].split("boundary=")[1].encode()
    fields: dict[str, list[str]] = {}
    for part in body.split(b"--" + boundary):
        if b"name=" not in part or b"filename=" in part:
            continue
        head, _, value = part.partition(b"\r\n\r\n")
        name = head.split(b'name="')[1].split(b'"')[0].decode()
        fields.setdefault(name, []).append(value.rstrip(b"\r\n").decode())
    return fields


@pytest.fixture
def pdf(tmp_path):
    p = tmp_path / "doc.pdf"
    p.write_bytes(b"%PDF-1.4 fake")
    return p


# ----------------------------------------------------------------------
# Legacy (MinerU 2.x / 3.x)
# ----------------------------------------------------------------------


def test_legacy_async_flow(monkeypatch, pdf, legacy_result):
    polls = iter(["pending", "processing", "completed"])

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"status": "healthy", "version": "3.4.0"})
        if path == "/tasks" and request.method == "POST":
            return httpx.Response(202, json={"task_id": "t-1", "status": "pending"})
        if path == "/tasks/t-1":
            return httpx.Response(200, json={"task_id": "t-1", "status": next(polls)})
        if path == "/tasks/t-1/result":
            return httpx.Response(200, json=legacy_result)
        return httpx.Response(404)

    client, clock, seen = make_client(
        monkeypatch, handler, BACKEND="hybrid-engine", EFFORT="medium", LANG="ch"
    )
    result = client.parse(pdf)

    assert result.api == "legacy"
    assert result.server_version == "3.4.0"
    assert result.markdown.startswith("## Rechnung Nr. 2026-0815")
    assert result.middle_json["pdf_info"][0]["page_size"] == [595, 842]
    assert clock.sleeps == [2.0, 2.0]

    submit = next(r for r in seen if r.url.path == "/tasks")
    fields = multipart_fields(submit)
    assert fields["backend"] == ["hybrid-engine"]
    assert fields["effort"] == ["medium"]
    assert fields["lang_list"] == ["ch"]
    assert fields["return_middle_json"] == ["true"]
    assert fields["parse_method"] == ["auto"]
    assert b'filename="doc.pdf"' in submit.read()
    assert "authorization" not in submit.headers


def test_legacy_defaults_omit_backend(monkeypatch, pdf, legacy_result):
    def handler(request):
        if request.url.path == "/tasks":
            return httpx.Response(202, json={"task_id": "t"})
        if request.url.path == "/tasks/t":
            return httpx.Response(200, json={"status": "completed"})
        return httpx.Response(200, json=legacy_result)

    client, _, seen = make_client(monkeypatch, handler, API="legacy")
    client.parse(pdf)
    fields = multipart_fields(next(r for r in seen if r.url.path == "/tasks"))
    assert "backend" not in fields and "effort" not in fields
    assert not any(r.url.path.endswith("health") for r in seen)


def test_legacy_task_failure(monkeypatch, pdf):
    def handler(request):
        if request.url.path == "/tasks":
            return httpx.Response(202, json={"task_id": "t"})
        return httpx.Response(200, json={"status": "failed", "error": "CUDA out of memory"})

    client, _, _ = make_client(monkeypatch, handler, API="legacy")
    with pytest.raises(MineruError, match="CUDA out of memory"):
        client.parse(pdf)


def test_legacy_timeout(monkeypatch, pdf):
    def handler(request):
        if request.url.path == "/tasks":
            return httpx.Response(202, json={"task_id": "t"})
        return httpx.Response(200, json={"status": "processing"})

    client, clock, _ = make_client(monkeypatch, handler, API="legacy", TIMEOUT="10")
    with pytest.raises(MineruError, match="did not finish within 10s"):
        client.parse(pdf)
    assert clock.now >= 10


def test_legacy_sync_fallback_for_old_servers(monkeypatch, pdf, legacy_result):
    def handler(request):
        if request.url.path == "/tasks":
            return httpx.Response(404, json={"detail": "Not Found"})
        if request.url.path == "/file_parse":
            return httpx.Response(200, json=legacy_result)
        return httpx.Response(500)

    client, _, seen = make_client(monkeypatch, handler, API="legacy")
    assert client.parse(pdf).markdown
    assert [r.url.path for r in seen] == ["/tasks", "/file_parse"]


def test_submit_retries_when_busy(monkeypatch, pdf, legacy_result):
    answers = iter([httpx.Response(503), httpx.Response(202, json={"task_id": "t"})])

    def handler(request):
        if request.url.path == "/tasks":
            return next(answers)
        if request.url.path == "/tasks/t":
            return httpx.Response(200, json={"status": "completed"})
        return httpx.Response(200, json=legacy_result)

    client, clock, _ = make_client(monkeypatch, handler, API="legacy")
    client.parse(pdf)
    assert clock.sleeps[0] == 2.0


def test_poll_survives_transient_errors(monkeypatch, pdf, legacy_result):
    statuses = iter([httpx.Response(502), httpx.Response(200, json={"status": "completed"})])

    def handler(request):
        if request.url.path == "/tasks":
            return httpx.Response(202, json={"task_id": "t"})
        if request.url.path == "/tasks/t":
            return next(statuses)
        return httpx.Response(200, json=legacy_result)

    client, _, _ = make_client(monkeypatch, handler, API="legacy")
    assert client.parse(pdf).markdown


def test_api_key_sent_as_bearer(monkeypatch, pdf, legacy_result):
    def handler(request):
        if request.url.path == "/tasks":
            return httpx.Response(202, json={"task_id": "t"})
        if request.url.path == "/tasks/t":
            return httpx.Response(200, json={"status": "completed"})
        return httpx.Response(200, json=legacy_result)

    client, _, seen = make_client(monkeypatch, handler, API="legacy", API_KEY="s3cret")
    client.parse(pdf)
    assert all(r.headers["authorization"] == "Bearer s3cret" for r in seen)


def test_unreachable_server(monkeypatch, pdf):
    def handler(request):
        raise httpx.ConnectError("connection refused", request=request)

    client, _, _ = make_client(monkeypatch, handler)
    with pytest.raises(MineruError, match="unreachable"):
        client.parse(pdf)


# ----------------------------------------------------------------------
# V1 (MinerU >= 4.0)
# ----------------------------------------------------------------------


def result_zip(markdown: str | None = "# Rechnung", middle: dict | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        if markdown is not None:
            z.writestr("markdown.md", markdown)
        if middle is not None:
            z.writestr("middle_json.json", json.dumps(middle))
        z.writestr("structured_content.json", "[]")
        z.writestr("images/", "")
    return buf.getvalue()


BASE = "http://mineru.test:8000"


def v1_handler(zip_bytes: bytes, *, statuses=("running", "completed"), upload_url=None, file_extra=None):
    """Mock of the MinerU 4.1+ Tasks contract (create -> PUT -> GET -> result ZIP)."""
    states = iter(statuses)
    upload_url = upload_url or f"{BASE}/v1/tasks/job_1/uploads/file-1"

    def handler(request):
        path = request.url.path
        if path == "/health":
            return httpx.Response(404, json={"detail": "Not Found"})
        if path == "/v1/health":
            return httpx.Response(200, json={"status": "ok", "version": "4.2.3"})
        if request.method == "POST" and path == "/v1/tasks":
            return httpx.Response(
                202,
                json={
                    "task_id": "job_1",
                    "status": "waiting-file",
                    "files": [
                        {
                            "file_id": "file-1",
                            "file_name": "doc.pdf",
                            "status": "waiting-file",
                            "upload": {"url": upload_url, "headers": {"X-Up": "1"}, "expires_at": 1},
                        },
                    ],
                },
            )
        if request.method == "PUT" and request.url == httpx.URL(upload_url):
            return httpx.Response(200, json={"task_id": "job_1", "file_id": "file-1", "status": "pending"})
        if path == "/v1/tasks/job_1":
            status = next(states)
            f = {"file_id": "file-1", "file_name": "doc.pdf", "status": status}
            if status == "completed":
                f.update(
                    result_url=f"{BASE}/v1/files/file-1/content",
                    parse={"tier": "standard", "duration_ms": 5, "parser_version": "4.2.3"},
                )
            f.update(file_extra or {})
            return httpx.Response(200, json={"task_id": "job_1", "status": status, "files": [f]})
        if path == "/v1/files/file-1/content":
            return httpx.Response(200, content=zip_bytes, headers={"content-type": "application/zip"})
        if path == "/v1/tasks/job_1/cancel":
            return httpx.Response(200, json={"task_id": "job_1", "status": "canceled"})
        return httpx.Response(404, json={"detail": "Not Found"})

    return handler


def test_v1_detect_and_flow(monkeypatch, pdf, v1_middle):
    handler = v1_handler(result_zip("# Rechnung", v1_middle))
    client, _, seen = make_client(monkeypatch, handler, TIER="standard", OCR_MODE="ocr")
    result = client.parse(pdf, filename="sub/dir/Rechnung:1.pdf")

    assert result.api == "v1"
    assert result.markdown == "# Rechnung"
    assert result.middle_json["schema"] == "docvortex.middle"
    assert result.server_version == "4.2.3"

    submit = next(r for r in seen if r.method == "POST" and r.url.path == "/v1/tasks")
    assert submit.headers["content-type"] == "application/json"
    assert not submit.url.params  # all options live in the JSON body
    manifest = json.loads(submit.read())
    data = pdf.read_bytes()
    assert manifest == {
        "files": [
            {
                "file_name": "Rechnung_1.pdf",
                "bytes": len(data),
                "sha256sum": hashlib.sha256(data).hexdigest(),
            },
        ],
        "ocr_mode": "ocr",
        "output_formats": ["default"],
        "tier": "standard",
    }
    put = next(r for r in seen if r.method == "PUT")
    assert put.read() == data
    assert put.headers["X-Up"] == "1"
    assert not any(r.method == "DELETE" for r in seen)


def test_v1_cache_hit_skips_upload(monkeypatch, pdf, v1_middle):
    inner = v1_handler(result_zip("x", v1_middle))

    def handler(request):
        r = inner(request)
        if request.method == "POST" and request.url.path == "/v1/tasks":
            body = r.json()
            del body["files"][0]["upload"]
            return httpx.Response(202, json=body)
        return r

    client, _, seen = make_client(monkeypatch, handler, API="v1")
    assert client.parse(pdf).markdown == "x"
    assert not any(r.method == "PUT" for r in seen)


def test_v1_failed_task(monkeypatch, pdf):
    handler = v1_handler(
        b"",
        statuses=("failed",),
        file_extra={"error": {"code": "parse_failed", "message": "bad pdf"}},
    )
    client, _, _ = make_client(monkeypatch, handler, API="v1")
    with pytest.raises(MineruError, match="bad pdf"):
        client.parse(pdf)


def test_v1_error_envelope_on_submit(monkeypatch, pdf):
    def handler(request):
        return httpx.Response(
            400,
            json={
                "error": {
                    "code": "invalid_request",
                    "message": "POST parameters must be supplied in the JSON body",
                }
            },
        )

    client, _, _ = make_client(monkeypatch, handler, API="v1")
    with pytest.raises(MineruError, match="JSON body"):
        client.parse(pdf)


def test_v1_timeout_cancels_with_post(monkeypatch, pdf):
    handler = v1_handler(b"", statuses=("running",) * 1000)
    client, _, seen = make_client(monkeypatch, handler, API="v1", TIMEOUT="10", POLL_INTERVAL="2")
    with pytest.raises(MineruError, match="did not finish"):
        client.parse(pdf)
    cancel = [r for r in seen if r.url.path == "/v1/tasks/job_1/cancel"]
    assert len(cancel) == 1 and cancel[0].method == "POST"


def test_v1_zip_without_middle_json(monkeypatch, pdf):
    client, _, _ = make_client(monkeypatch, v1_handler(result_zip("only md", None)), API="v1")
    result = client.parse(pdf)
    assert result.markdown == "only md"
    assert result.middle_json is None


def test_v1_bad_zip(monkeypatch, pdf):
    client, _, _ = make_client(monkeypatch, v1_handler(b"not a zip"), API="v1")
    with pytest.raises(MineruError, match="not a ZIP"):
        client.parse(pdf)


def test_v1_foreign_upload_host_gets_no_api_key(monkeypatch, pdf, v1_middle):
    handler = v1_handler(result_zip("x", v1_middle), upload_url="http://storage.test/bucket/obj?sig=1")
    client, _, seen = make_client(monkeypatch, handler, API="v1", API_KEY="secret")
    client.parse(pdf)
    put = next(r for r in seen if r.method == "PUT")
    assert put.url.host == "storage.test"
    assert "authorization" not in put.headers
    submit = next(r for r in seen if r.method == "POST" and r.url.path == "/v1/tasks")
    assert submit.headers["authorization"] == "Bearer secret"


def test_v1_detected_while_models_load(monkeypatch, pdf, v1_middle):
    inner = v1_handler(result_zip("x", v1_middle))
    health = iter(
        [httpx.Response(503, json={"error": {"code": "model_preload_pending", "message": "loading"}})]
    )

    def handler(request):
        if request.url.path == "/v1/health":
            return next(health, None) or inner(request)
        return inner(request)

    client, _, _ = make_client(monkeypatch, handler)
    assert client.detect_api() == "v1"
