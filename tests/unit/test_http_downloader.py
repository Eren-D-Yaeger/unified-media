"""单元测试：直链 HTTP 下载器（**全程不联网**）。

起服务的方式：标准库 ``ThreadingHTTPServer`` + 自定义 handler，绑在
``127.0.0.1`` 的 ``port=0``（系统分配随机端口），fixture 负责起停——测试结束
必然 ``shutdown`` + ``server_close``。所有响应体都由本进程现场生成，没有任何
外部地址。

覆盖：
1. 正常下载（4096 字节，字节数与内容都对得上、路径在输出目录内）；
2. 进度回调（≥2 次、单调递增、最后一次≈100%）；
3. 取消（删掉 ``.part``，最终文件也不存在）；
4. HTTP 404；
5. 200 但 0 字节；
6. ``filename_hint`` 清洗 + 按 ``Content-Type`` 补扩展名；
7. 同名避让（原文件内容不变）；
8. ``Content-Disposition`` 取名；
9. 死代理真的被用上（必然连不上，且要快）；
10. 原子落盘：成功后目录里没有 ``.part`` 残留；
11. ``Content-Range`` 的 total 被用作进度总量。
"""

from __future__ import annotations

import contextlib
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app.services.downloader.http_downloader import DirectResult, download_direct

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 本地 HTTP 服务器
# ---------------------------------------------------------------------------
@dataclass
class Route:
    """一条路由的响应模板。"""

    body: bytes = b""
    status: int = 200
    content_type: str = "video/mp4"
    headers: dict[str, str] = field(default_factory=dict)


class _Handler(BaseHTTPRequestHandler):
    """按 ``self.server.routes`` 回包；没注册的路径一律 404。"""

    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802 - stdlib 的方法命名
        routes: dict[str, Route] = getattr(self.server, "routes", {})
        route = routes.get(urlsplit(self.path).path)
        if route is None:
            payload = b"<html><body>404 Not Found</body></html>"
            self.send_response(404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            with contextlib.suppress(OSError):
                self.wfile.write(payload)
            return

        self.send_response(route.status)
        if route.content_type:
            self.send_header("Content-Type", route.content_type)
        self.send_header("Content-Length", str(len(route.body)))
        for name, value in route.headers.items():
            self.send_header(name, value)
        self.end_headers()
        # 取消测试会让客户端提前断连，写残余数据时的 EPIPE 属于预期，不要炸线程
        with contextlib.suppress(OSError):
            self.wfile.write(route.body)
        self.wfile.flush()

    def log_message(self, *args: object, **kwargs: object) -> None:
        """静音访问日志，别污染 pytest 输出。"""
        return

    def handle_error(self, request: object, client_address: object) -> None:
        """客户端提前断开（取消用例）会走这里，忽略即可。"""
        return


class _Server(ThreadingHTTPServer):
    daemon_threads = True


@pytest.fixture()
def http_server():
    """返回一个 ``start(routes) -> base_url`` 工厂；用例结束统一关服务器。"""
    started: list[tuple[_Server, threading.Thread]] = []

    def start(routes: dict[str, Route]) -> str:
        server = _Server(("127.0.0.1", 0), _Handler)
        server.routes = routes  # type: ignore[attr-defined]
        # poll_interval 调小：默认 0.5s 会让每个用例的 teardown 白等半秒
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.02},
            name="unit-http",
            daemon=True,
        )
        thread.start()
        started.append((server, thread))
        host, port = server.server_address[:2]
        return f"http://{host}:{port}"

    try:
        yield start
    finally:
        for server, thread in started:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


BODY_4096 = bytes(range(256)) * 16
assert len(BODY_4096) == 4096


# ---------------------------------------------------------------------------
# 1. 正常下载
# ---------------------------------------------------------------------------
def test_download_writes_exact_bytes(http_server, tmp_path: Path) -> None:
    base = http_server({"/media/clip.mp4": Route(body=BODY_4096)})
    out_dir = tmp_path / "dl"

    result = download_direct(base + "/media/clip.mp4", out_dir)

    assert isinstance(result, DirectResult)
    assert result.ok is True, result.error
    assert result.bytes_written == 4096
    assert result.error == ""
    final_path = Path(result.final_path)
    assert final_path.is_file()
    assert final_path.stat().st_size == 4096
    assert final_path.read_bytes() == BODY_4096
    assert final_path.resolve().is_relative_to(out_dir.resolve())


# ---------------------------------------------------------------------------
# 2. 进度回调
# ---------------------------------------------------------------------------
def test_progress_callback_is_monotonic_and_reaches_end(http_server, tmp_path: Path) -> None:
    base = http_server({"/p.mp4": Route(body=b"x" * 4096)})
    records: list[tuple[float, int, int]] = []

    result = download_direct(
        base + "/p.mp4",
        tmp_path / "dl",
        chunk_size=512,
        on_progress=lambda pct, done, total: records.append((pct, done, total)),
    )

    assert result.ok is True, result.error
    assert len(records) >= 2, f"进度回调至少 2 次，实际 {len(records)}"
    assert records[-1][0] == pytest.approx(100.0)
    assert records[-1][1] == 4096
    assert {total for _, _, total in records} == {4096}, "总长度应来自 Content-Length"

    downloaded = [done for _, done, _ in records]
    assert all(later > earlier for earlier, later in zip(downloaded, downloaded[1:])), (
        f"downloaded 必须单调递增，实际 {downloaded}"
    )
    assert all(0.0 <= pct <= 100.0 for pct, _, _ in records)


# ---------------------------------------------------------------------------
# 3. 取消
# ---------------------------------------------------------------------------
def test_cancel_removes_partial_and_final_file(http_server, tmp_path: Path) -> None:
    base = http_server({"/c.mp4": Route(body=b"y" * 4096)})
    out_dir = tmp_path / "dl"
    seen: list[int] = []

    def on_progress(_pct: float, done: int, _total: int) -> None:
        seen.append(done)

    result = download_direct(
        base + "/c.mp4",
        out_dir,
        chunk_size=512,
        on_progress=on_progress,
        should_stop=lambda: len(seen) >= 3,  # 第 3 次回调之后被叫停
    )

    assert result.ok is False
    assert "已取消" in result.error
    assert len(seen) == 3, f"应在第 3 次回调后停下，实际回调 {len(seen)} 次"
    assert list(out_dir.glob("*.part")) == [], "取消必须删掉 .part 半成品"
    assert list(out_dir.iterdir()) == [], "取消后不应留下任何文件（含最终文件）"


# ---------------------------------------------------------------------------
# 4. HTTP 404
# ---------------------------------------------------------------------------
def test_http_404_reports_status(http_server, tmp_path: Path) -> None:
    base = http_server({})  # 不注册任何路由 → 所有路径 404

    result = download_direct(base + "/missing.mp4", tmp_path / "dl")

    assert result.ok is False
    assert "404" in result.error
    assert result.final_path == ""
    assert list((tmp_path / "dl").iterdir()) == []


# ---------------------------------------------------------------------------
# 5. 空响应
# ---------------------------------------------------------------------------
def test_empty_body_is_a_failure(http_server, tmp_path: Path) -> None:
    base = http_server({"/empty.mp4": Route(body=b"", content_type="video/mp4")})
    out_dir = tmp_path / "dl"

    result = download_direct(base + "/empty.mp4", out_dir)

    assert result.ok is False
    assert "空" in result.error
    assert result.bytes_written == 0
    assert list(out_dir.iterdir()) == []


# ---------------------------------------------------------------------------
# 6. 文件名清洗
# ---------------------------------------------------------------------------
def test_filename_hint_is_sanitised(http_server, tmp_path: Path) -> None:
    base = http_server({"/pick": Route(body=b"z" * 64, content_type="video/mp4")})
    out_dir = tmp_path / "dl"

    result = download_direct(
        base + "/pick",
        out_dir,
        filename_hint='a/b:c*d?e"f<g>h|i',
    )

    assert result.ok is True, result.error
    name = Path(result.final_path).name
    for char in '\\/:*?"<>|':
        assert char not in name, f"文件名不应含非法字符 {char!r}：{name}"
    assert name.endswith(".mp4"), f"应按 Content-Type 补 .mp4，实际 {name}"
    assert Path(result.final_path).is_file()


# ---------------------------------------------------------------------------
# 7. 同名避让
# ---------------------------------------------------------------------------
def test_existing_file_is_avoided_not_overwritten(http_server, tmp_path: Path) -> None:
    body = b"N" * 2048
    base = http_server({"/v.mp4": Route(body=body)})
    out_dir = tmp_path / "dl"
    out_dir.mkdir(parents=True, exist_ok=True)
    original = out_dir / "video.mp4"
    original.write_bytes(b"ORIGINAL-CONTENT")

    result = download_direct(base + "/v.mp4", out_dir, filename_hint="video.mp4")

    assert result.ok is True, result.error
    new_path = Path(result.final_path)
    assert new_path.name == "video (1).mp4"
    assert original.read_bytes() == b"ORIGINAL-CONTENT", "原有文件绝不能被覆盖"
    assert new_path.stat().st_size == 2048


# ---------------------------------------------------------------------------
# 8. Content-Disposition 取名
# ---------------------------------------------------------------------------
def test_content_disposition_filename_is_used(http_server, tmp_path: Path) -> None:
    base = http_server(
        {
            "/download": Route(
                body=b"d" * 128,
                headers={"Content-Disposition": 'attachment; filename="custom.mp4"'},
            )
        }
    )
    out_dir = tmp_path / "dl"

    result = download_direct(base + "/download?id=7&t=1", out_dir, filename_hint="")

    assert result.ok is True, result.error
    assert Path(result.final_path).name == "custom.mp4"
    assert Path(result.final_path).stat().st_size == 128


# ---------------------------------------------------------------------------
# 9. 代理真的被用上（给一个必然连不上的代理）
# ---------------------------------------------------------------------------
def test_dead_proxy_is_really_used(http_server, tmp_path: Path) -> None:
    base = http_server({"/v.mp4": Route(body=b"p" * 16)})
    started = time.monotonic()

    result = download_direct(
        base + "/v.mp4",  # 目标本身可达，失败只可能是因为代理
        tmp_path / "dl",
        proxy="http://127.0.0.1:1",
        timeout=2.0,
    )

    elapsed = time.monotonic() - started
    assert result.ok is False
    assert "网络" in result.error, result.error
    assert elapsed < 20.0, f"死代理应快速失败，实际耗时 {elapsed:.1f}s"


# ---------------------------------------------------------------------------
# 10. 原子落盘：不留 .part
# ---------------------------------------------------------------------------
def test_no_part_file_left_after_success(http_server, tmp_path: Path) -> None:
    base = http_server({"/a.mp4": Route(body=b"q" * 4096)})
    out_dir = tmp_path / "dl"

    result = download_direct(base + "/a.mp4", out_dir, filename_hint="clean.mp4")

    assert result.ok is True, result.error
    assert sorted(item.name for item in out_dir.iterdir()) == ["clean.mp4"]


# ---------------------------------------------------------------------------
# 11. Content-Range 的 total 被用作进度总量
# ---------------------------------------------------------------------------
def test_content_range_total_is_used_for_progress(http_server, tmp_path: Path) -> None:
    base = http_server(
        {
            "/range.bin": Route(
                body=b"r" * 4096,
                status=206,
                content_type="application/octet-stream",
                headers={"Content-Range": "bytes 0-4095/30771712"},
            )
        }
    )
    totals: list[int] = []

    result = download_direct(
        base + "/range.bin",
        tmp_path / "dl",
        chunk_size=1024,
        on_progress=lambda _pct, _done, total: totals.append(total),
    )

    # 这里的 4096 < 总长 30771712，就是"服务端只回了一个切片"。
    # 必须判失败 —— 否则残缺文件被改名成最终名，上层只看 ok=True 会拿到
    # 一个放不出来的视频（抖音首个响应正是这种形态）。
    assert result.ok is False, "只收到切片时必须判失败"
    assert "不完整" in result.error, result.error
    assert set(totals) == {30771712}, f"总长度应取 Content-Range 的 total，实际 {set(totals)}"
    leftovers = list((tmp_path / "dl").glob("*")) if (tmp_path / "dl").is_dir() else []
    assert leftovers == [], f"残缺文件必须清理干净，实际残留 {leftovers}"
