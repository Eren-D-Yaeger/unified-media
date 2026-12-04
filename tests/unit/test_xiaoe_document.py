"""小鹅通文档下载：.part / Range 续传 / 长度校验 / 超长丢弃 / 重试换新链接。

用**本地** ``ThreadingHTTPServer`` 做 mock，不访问任何真实 CDN。
真实 CDN 的 Range 行为与 ``Content-Length`` 语义仍是 BLOCKED（无真实签名链接）。
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import requests

from app.services.downloader.xiaoe_service import (
    XiaoeError,
    XiaoeErrorCode,
    XiaoeOptions,
    XiaoeService,
    fetch_document,
)

pytestmark = pytest.mark.unit

BODY = b"%PDF-1.4\n" + bytes(range(256)) * 40          # 约 10KB


class _Config:
    def __init__(self) -> None:
        self.body = BODY
        self.modes: dict[str, str] = {}
        self.default_mode = "ok"
        self.requests: list[dict[str, object]] = []

    def mode_for(self, path: str) -> str:
        return self.modes.get(path, self.default_mode)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:  # noqa: ANN002 - 静音
        pass

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        cfg: _Config = self.server.cfg  # type: ignore[attr-defined]
        cfg.requests.append(
            {
                "path": self.path,
                "range": self.headers.get("Range"),
                "referer": self.headers.get("Referer"),
                "ua": self.headers.get("User-Agent"),
            }
        )
        mode = cfg.mode_for(self.path.split("?")[0])
        body = cfg.body
        if mode == "truncate":
            # 声明完整长度，却只写一半就断开（模拟对端提前关闭）
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body[: len(body) // 2])
            self.wfile.flush()
            self.close_connection = True
            return
        range_header = self.headers.get("Range")
        if mode == "range" and range_header:
            start = int(range_header.split("=")[1].split("-")[0])
            chunk = body[start:]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)
            return
        # ok / ignore_range：一律 200 全量（服务端忽略 Range）
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def doc_server():
    cfg = _Config()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    server.cfg = cfg  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield cfg, base
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture()
def session():
    with requests.Session() as value:
        yield value


# ---------------------------------------------------------------------------
# A9 正常下载
# ---------------------------------------------------------------------------
def test_fetch_document_ok(tmp_path: Path, doc_server, session) -> None:
    cfg, base = doc_server
    target = tmp_path / "第一章" / "01.讲义.pdf"
    seen: list[float] = []

    size = fetch_document(
        f"{base}/file.pdf",
        target,
        session=session,
        referer="https://xet.example.cn/",
        on_progress=seen.append,
    )

    assert size == len(cfg.body)
    assert target.is_file() and target.stat().st_size == len(cfg.body)
    assert not target.with_name(target.name + ".part").exists()
    assert seen[-1] == pytest.approx(100.0)
    request = cfg.requests[-1]
    assert request["referer"] == "https://xet.example.cn/"
    assert "Mozilla" in str(request["ua"])          # UA 与浏览器一致（不轮换）


# ---------------------------------------------------------------------------
# A10 截断必须失败（不得产出目标文件）
# ---------------------------------------------------------------------------
def test_fetch_document_detects_truncation(tmp_path: Path, doc_server, session) -> None:
    cfg, base = doc_server
    cfg.default_mode = "truncate"
    target = tmp_path / "01.讲义.pdf"

    with pytest.raises(XiaoeError) as info:
        fetch_document(f"{base}/file.pdf", target, session=session)

    assert info.value.code is XiaoeErrorCode.NETWORK
    assert "连接提前中断" in str(info.value)
    assert not target.exists()                       # 绝不能把半截文件当成功
    # .part 保留（下次可续传）
    assert target.with_name(target.name + ".part").exists()


def test_fetch_document_detects_short_body_without_exception(tmp_path: Path, session) -> None:
    """服务端正常收尾但少给字节 → 长度校验必须拦住（Http 层不会抛异常的分支）。"""

    class _ShortResponse:
        status_code = 200
        headers = {"Content-Length": "10"}

        def iter_content(self, chunk_size=None):  # noqa: ANN001, ANN202
            yield b"12345"

        def close(self) -> None:
            pass

    class _ShortSession:
        def get(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            return _ShortResponse()

    target = tmp_path / "short.pdf"
    with pytest.raises(XiaoeError) as info:
        fetch_document("https://cdn.invalid/x.pdf", target, session=_ShortSession())
    assert "只收到 5/10" in str(info.value)
    assert not target.exists()


# ---------------------------------------------------------------------------
# A11 Range 续传
# ---------------------------------------------------------------------------
def test_fetch_document_resumes_with_range(tmp_path: Path, doc_server, session) -> None:
    cfg, base = doc_server
    cfg.default_mode = "range"
    target = tmp_path / "resume.pdf"
    part = target.with_name(target.name + ".part")
    part.write_bytes(cfg.body[:1000])

    size = fetch_document(f"{base}/file.pdf", target, session=session)

    assert size == len(cfg.body)
    assert target.read_bytes() == cfg.body            # 没有重复追加
    assert cfg.requests[-1]["range"] == "bytes=1000-"
    assert not part.exists()


# ---------------------------------------------------------------------------
# A12 服务端不支持续传（返回 200）→ 从头重写
# ---------------------------------------------------------------------------
def test_fetch_document_rewrites_when_server_ignores_range(
    tmp_path: Path, doc_server, session
) -> None:
    cfg, base = doc_server
    cfg.default_mode = "ignore_range"
    target = tmp_path / "rewrite.pdf"
    part = target.with_name(target.name + ".part")
    part.write_bytes(b"x" * 1000)                     # 半截内容（故意与真内容不同）

    size = fetch_document(f"{base}/file.pdf", target, session=session)

    assert size == len(cfg.body)
    assert target.read_bytes() == cfg.body            # 从头写，不是追加
    assert cfg.requests[-1]["range"] == "bytes=1000-"  # 仍然尝试过续传


# ---------------------------------------------------------------------------
# A13 长度超预期 → 丢弃 .part 并报错
# ---------------------------------------------------------------------------
def test_fetch_document_discards_overlong_body(tmp_path: Path, session) -> None:
    class _LongResponse:
        status_code = 200
        headers = {"Content-Length": "10"}

        def iter_content(self, chunk_size=None):  # noqa: ANN001, ANN202
            yield b"0123456789ABCDEF"                 # 16 > 10

        def close(self) -> None:
            pass

    class _LongSession:
        def get(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            return _LongResponse()

    target = tmp_path / "long.pdf"
    part = target.with_name(target.name + ".part")
    with pytest.raises(XiaoeError) as info:
        fetch_document("https://cdn.invalid/x.pdf", target, session=_LongSession())
    assert "超出预期长度" in str(info.value)
    assert not target.exists()
    assert not part.exists()                          # 脏数据必须删掉


def test_fetch_document_reports_http_error(tmp_path: Path, session) -> None:
    class _ErrorResponse:
        status_code = 403
        headers = {}

        def iter_content(self, chunk_size=None):  # noqa: ANN001, ANN202
            return iter(())

        def close(self) -> None:
            pass

    class _ErrorSession:
        def get(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            return _ErrorResponse()

    with pytest.raises(XiaoeError) as info:
        fetch_document("https://cdn.invalid/x.pdf", tmp_path / "a.pdf", session=_ErrorSession())
    assert info.value.code is XiaoeErrorCode.NETWORK
    assert "HTTP 403" in str(info.value)


# ---------------------------------------------------------------------------
# A14 重试必须换新链接（服务层）
# ---------------------------------------------------------------------------
class _ChangingUrlClient:
    """``resolve_document`` 每次返回不同 URL，模拟签名链接失效。"""

    def __init__(self, urls: list[str]) -> None:
        self.urls = urls
        self.requests = 0

    def resolve_document(self, lesson):  # noqa: ANN001, ANN202
        url = self.urls[min(self.requests, len(self.urls) - 1)]
        self.requests += 1
        return url, "讲义.pdf"


def test_document_retry_uses_new_url(tmp_path: Path, doc_server) -> None:
    cfg, base = doc_server
    cfg.modes = {"/old.pdf": "truncate", "/new.pdf": "ok"}
    client = _ChangingUrlClient([f"{base}/old.pdf", f"{base}/new.pdf"])

    service = XiaoeService(
        downloader=None,                       # 文档路径不需要下载器
        cookie_provider=lambda: "ko_token=x",
        history_path=tmp_path / "history.json",
    )
    from app.services.downloader.xiaoe_service import XiaoeCatalog, XiaoeLesson, parse_course_url

    catalog = XiaoeCatalog(
        title="测试课程",
        reference=parse_course_url("https://xet.example.cn/p/course/ecourse/course_a?app_id=app_t"),
    )
    lesson = XiaoeLesson(
        chapter_index=1,
        chapter_title="第一章",
        lesson_index=1,
        title="讲义",
        resource_id="d_1",
        resource_type=51,
    )

    result = service.download_one(catalog, lesson, XiaoeOptions(save_dir=tmp_path / "out"), client=client)

    assert result.ok, result.error
    assert result.attempts == 2
    assert client.requests == 2                       # 第 2 次重新解析，URL 不同
    assert [call["path"] for call in cfg.requests] == ["/old.pdf", "/new.pdf"]
    assert Path(result.final_path).read_bytes() == cfg.body
    assert service.history().has("d_1")


def test_document_all_attempts_fail_reports_count(tmp_path: Path, doc_server) -> None:
    cfg, base = doc_server
    cfg.default_mode = "truncate"
    client = _ChangingUrlClient([f"{base}/a.pdf"])

    service = XiaoeService(
        downloader=None,
        cookie_provider=lambda: "ko_token=x",
        history_path=tmp_path / "history.json",
    )
    from app.services.downloader.xiaoe_service import XiaoeCatalog, XiaoeLesson, parse_course_url

    catalog = XiaoeCatalog(
        title="测试课程",
        reference=parse_course_url("https://xet.example.cn/p/course/ecourse/course_a?app_id=app_t"),
    )
    lesson = XiaoeLesson(1, "第一章", 1, "讲义", "d_2", 51)

    result = service.download_one(catalog, lesson, XiaoeOptions(save_dir=tmp_path / "out"), client=client)

    assert result.ok is False
    assert result.attempts == 3
    assert "已重试 3 次" in result.error
    assert client.requests == 3
    assert not service.history().has("d_2")
