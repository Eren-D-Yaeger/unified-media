"""主页扫描器单元测试（**不联网**：用假 yt-dlp 输出 JSON 夹具驱动）。

覆盖：URL 规范化 · flat 解析 · 私有条目过滤 · 去重 · 条数上限 · 排序 ·
时间过滤 · 元数据补全（B 站 flat 只有 id+url）· 失败重试 1 次 · 超时 ·
错误可读 · 单个视频链接被拒。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from app.services.downloader.process_runner import ProcessOutcome
from app.services.downloader.profile_scanner import (
    ORDER_CHOICES,
    ORDER_DURATION_ASC,
    ORDER_DURATION_DESC,
    ORDER_NEWEST,
    ORDER_OLDEST,
    ORDER_TITLE,
    MediaEntry,
    ProfileScanner,
    ScanError,
    apply_order,
    apply_since,
    build_entry,
    dedupe_entries,
    format_duration,
    friendly_scan_error,
    normalize_profile_url,
    profile_slug,
    scan,
)

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakeRunner:
    """按脚本返回 ``ProcessOutcome``（扫描器每次 ``_run`` 会新建一个实例）。"""

    script: list[ProcessOutcome] = []
    calls: list[list[str]] = []
    cancelled: bool = False
    delay: float = 0.0

    def run(self, command, on_line=None, cwd=None, env=None):  # noqa: ANN001
        type(self).calls.append(list(command))
        if self.delay:
            time.sleep(self.delay)
        if type(self).cancelled:
            return ProcessOutcome(exit_code=-1, cancelled=True)
        outcome = type(self).script.pop(0) if type(self).script else ProcessOutcome(exit_code=0, lines=[])
        if on_line is not None:
            for line in outcome.lines:
                on_line(line)
        return outcome

    def cancel(self) -> None:
        type(self).cancelled = True


@pytest.fixture()
def runner(monkeypatch: pytest.MonkeyPatch) -> type[FakeRunner]:
    FakeRunner.script = []
    FakeRunner.calls = []
    FakeRunner.cancelled = False
    FakeRunner.delay = 0.0
    return FakeRunner


def _scanner(**kwargs) -> ProfileScanner:
    params = {"runner_factory": FakeRunner, "retries": 0, "retry_delay": 0.0, "timeout": 5.0}
    params.update(kwargs)
    return ProfileScanner(**params)


def _json_outcome(payload: dict) -> ProcessOutcome:
    return ProcessOutcome(exit_code=0, lines=[json.dumps(payload, ensure_ascii=False)])


# ---------------------------------------------------------------------------
# URL 规范化 / 识别（纯函数，照旧项目移植）
# ---------------------------------------------------------------------------
def test_normalize_handle_without_scheme() -> None:
    assert normalize_profile_url("@NASA") == "https://www.youtube.com/@NASA/videos"
    assert normalize_profile_url("youtube.com/@NASA/videos") == "https://www.youtube.com/@NASA/videos"


def test_normalize_channel_and_strip_tab_suffix() -> None:
    channel = "UC" + "a" * 22
    assert normalize_profile_url(f"https://www.youtube.com/channel/{channel}/streams") == (
        f"https://www.youtube.com/channel/{channel}/videos"
    )


def test_normalize_playlist_url() -> None:
    url = "https://www.youtube.com/playlist?list=PL1234567890abcdef&index=3"
    assert normalize_profile_url(url) == "https://www.youtube.com/playlist?list=PL1234567890abcdef"


def test_normalize_rejects_single_video_links() -> None:
    for url in (
        "https://youtu.be/abcdefghijk",
        "https://www.youtube.com/watch?v=abcdefghijk",
        "https://www.youtube.com/shorts/abcdefghijk",
    ):
        with pytest.raises(ScanError) as excinfo:
            normalize_profile_url(url)
        assert "单个视频" in str(excinfo.value)


def test_normalize_keeps_other_sites_untouched() -> None:
    url = "https://space.bilibili.com/486906719/video"
    assert normalize_profile_url(url) == url
    assert normalize_profile_url("space.bilibili.com/486906719/video") == url


def test_normalize_strips_bilibili_language_prefix() -> None:
    """B 站 space 链接的语言前缀要剥掉，否则 yt-dlp 报 Unsupported URL。"""
    bare = "https://space.bilibili.com/96822050/lists/8416634?type=season"
    for prefixed in (
        "https://space.bilibili.com/zh-Hans/96822050/lists/8416634?type=season",
        "https://space.bilibili.com/zh-CN/96822050/lists/8416634?type=season",
        "space.bilibili.com/en/96822050/lists/8416634?type=season",
    ):
        assert normalize_profile_url(prefixed) == bare
    # 只剥「语言段 + 数字 mid」：普通路径不能被误伤
    assert normalize_profile_url("https://space.bilibili.com/zh-Hans/video") == (
        "https://space.bilibili.com/zh-Hans/video"
    )
    assert normalize_profile_url("https://example.com/zh-Hans/123") == (
        "https://example.com/zh-Hans/123"
    )


def test_scan_with_language_prefix_and_unlimited_limit(runner: type[FakeRunner]) -> None:
    """用户场景：/zh-Hans/ 前缀 + 最多条数=不限(0) 要能扫出来且不递归。"""
    runner.script = [_json_outcome(json.loads(_fixture_text("ytdlp_space_flat.json")))]
    scanner = _scanner(max_enrich=0)
    entries = scanner.scan(
        "https://space.bilibili.com/zh-Hans/96822050/lists/8416634?type=season",
        limit=0,
    )
    assert len(entries) == 3
    sent = runner.calls[0][-1]
    assert sent == "https://space.bilibili.com/96822050/lists/8416634?type=season"
    assert "--playlist-end" not in runner.calls[0], "limit=0 表示不限，不该下发截断参数"


def test_runner_factory_self_call_is_bounded_not_recursion_error() -> None:
    """复刻 1.5.0 的闭包晚绑定（工厂调回自己）：必须被限住，不能漏 RecursionError。"""

    def self_calling_factory():  # noqa: ANN202 - 故意自调用
        return self_calling_factory()

    scanner = ProfileScanner(
        runner_factory=self_calling_factory, retries=1, retry_delay=0.0, timeout=5.0
    )
    with pytest.raises(ScanError) as excinfo:
        scanner.scan("https://space.bilibili.com/96822050/lists/8416634?type=season", limit=0)
    assert "自调用" in str(excinfo.value)
    assert "maximum recursion" not in str(excinfo.value)


def test_profile_slug() -> None:
    assert profile_slug("https://space.bilibili.com/486906719/video") == "486906719"
    assert profile_slug("https://www.youtube.com/@NASA/videos") == "NASA"
    assert profile_slug("https://www.youtube.com/playlist?list=PL1234567890abcdef") == "list_PL1234567890abcd"


def test_friendly_scan_error_categories() -> None:
    assert "登录" in friendly_scan_error("ERROR: Sign in to confirm you're not a bot")
    assert "429" in friendly_scan_error("HTTP Error 429: Too Many Requests")
    assert "不存在" in friendly_scan_error("ERROR: 404 Not Found")
    assert "网络" in friendly_scan_error("curl: (28) Operation timed out")
    assert friendly_scan_error("奇怪的新错误") == "奇怪的新错误"


def test_friendly_scan_error_bilibili_risk_control() -> None:
    """B 站 352/412 风控必须转成中文提示，不能把英文原文抛给用户。"""
    for raw in (
        "ERROR: Request is blocked by server (412)",
        "ERROR: Request is rejected by server (352)",
    ):
        message = friendly_scan_error(raw)
        assert "风控" in message
        assert "cookies.txt" in message
        assert "blocked by server" not in message
        assert "rejected by server" not in message


def test_friendly_scan_error_unsupported_url_is_chinese() -> None:
    """「这个链接认不出来」必须转成可照做的中文指引。

    这一条是实测出来的：把带语言前缀的 B 站链接（``space.bilibili.com/zh-Hans/…``）
    当主页粘，yt-dlp 只回一句 ``Unsupported URL``；以前没这个 marker，
    它会落到函数末尾 ``return text[:400]``，用户看到英文原文、不知道该干什么。
    """
    for raw in (
        "ERROR: Unsupported URL: https://space.bilibili.com/zh-Hans/96822050",
        "ERROR: 'abc' is not a valid URL",
        "ERROR: No suitable extractor for URL 'https://space.bilibili.com/x'",
    ):
        message = friendly_scan_error(raw)
        assert "主页批量" in message, message
        assert "Unsupported URL" not in message
        assert "is not a valid URL" not in message
        assert "No suitable extractor" not in message


def test_friendly_scan_error_specific_categories_beat_unsupported() -> None:
    """专属分类优先：风控 / 登录 的报错不该被"认不出链接"这条兜底抢走。"""
    assert "风控" in friendly_scan_error(
        "ERROR: Request is blocked by server (412) — unsupported url"
    )
    assert "登录" in friendly_scan_error(
        "ERROR: Sign in to confirm you're not a bot; unsupported url"
    )


# ---------------------------------------------------------------------------
# 解析 / 过滤 / 去重 / 排序
# ---------------------------------------------------------------------------
def test_build_entry_from_flat_record() -> None:
    raw = {
        "id": "vid00000009", "title": "  多   空格  标题 ", "duration": 125.4,
        "uploader": "作者", "url": "https://www.youtube.com/watch?v=vid00000009",
        "upload_date": "20240115", "view_count": 77,
    }
    entry = build_entry(raw)
    assert entry is not None
    assert entry.title == "多 空格 标题"
    assert entry.duration == pytest.approx(125.4)
    assert entry.duration_text == "2:05"
    assert entry.upload_date == "2024-01-15"
    assert entry.extra["id"] == "vid00000009"
    assert entry.extra["view_count"] == 77


def test_build_entry_rejects_private_and_unusable() -> None:
    assert build_entry({"id": "x", "title": "[Private video]"}) is None
    assert build_entry({"id": "x", "title": "t", "availability": "subscriber_only"}) is None
    assert build_entry({"title": "没有 id 和 url"}) is None


def test_build_entry_parses_duration_string() -> None:
    entry = build_entry({"id": "vid00000003", "title": "t", "duration_string": "1:02:05",
                         "url": "https://example.com/v"})
    assert entry is not None
    assert entry.duration == pytest.approx(3725.0)


def test_dedupe_keeps_first_occurrence() -> None:
    a = MediaEntry(url="u1", title="A", extra={"id": "1"})
    b = MediaEntry(url="u2", title="B", extra={"id": "2"})
    dup = MediaEntry(url="u1-again", title="A2", extra={"id": "1"})
    unique = dedupe_entries([a, b, dup])
    assert [entry.title for entry in unique] == ["A", "B"]


def test_apply_order_all_modes() -> None:
    old = MediaEntry(url="u1", title="乙", duration=100, extra={"upload_date": "2020-01-01"})
    new = MediaEntry(url="u2", title="甲", duration=10, extra={"upload_date": "2024-05-01"})
    unknown = MediaEntry(url="u3", title="丙", duration=None)

    assert [e.url for e in apply_order([old, new, unknown], ORDER_NEWEST)] == ["u2", "u1", "u3"]
    assert [e.url for e in apply_order([old, new, unknown], ORDER_OLDEST)] == ["u1", "u2", "u3"]
    assert [e.url for e in apply_order([old, new, unknown], ORDER_DURATION_DESC)] == ["u1", "u2", "u3"]
    assert [e.url for e in apply_order([old, new, unknown], ORDER_DURATION_ASC)] == ["u2", "u1", "u3"]
    assert [e.url for e in apply_order([old, new, unknown], ORDER_TITLE)] == ["u3", "u1", "u2"]


def test_apply_since_filters_but_keeps_unknown_dates() -> None:
    old = MediaEntry(url="u1", extra={"upload_date": "2020-01-01"})
    new = MediaEntry(url="u2", extra={"upload_date": "2024-05-01"})
    unknown = MediaEntry(url="u3")

    kept = apply_since([old, new, unknown], "2023-01-01")
    assert [e.url for e in kept] == ["u2", "u3"], "日期未知的条目必须保留，否则会把整页扫成空"
    assert [e.url for e in apply_since([old, new], "")] == ["u1", "u2"]
    assert [e.url for e in apply_since([old, new], "2024/05/01")] == ["u2"], "斜杠日期也要认"


def test_format_duration() -> None:
    assert format_duration(None) == "--:--"
    assert format_duration(0) == "--:--"
    assert format_duration(59) == "0:59"
    assert format_duration(3725) == "1:02:05"


# ---------------------------------------------------------------------------
# 扫描主流程（假 runner）
# ---------------------------------------------------------------------------
def test_scan_parses_channel_fixture(runner: type[FakeRunner]) -> None:
    runner.script = [_json_outcome(json.loads(_fixture_text("ytdlp_channel_flat.json")))]

    entries = _scanner().scan("https://www.youtube.com/@testchannel", limit=0)

    assert len(entries) == 3, "重复条目与私有条目都应被剔除"
    assert {entry.extra["id"] for entry in entries} == {"vid00000001", "vid00000002", "vid00000003"}
    assert all(entry.url.startswith("https://www.youtube.com/watch?v=") for entry in entries)
    assert entries[0].upload_date == "2025-01-01", "默认最新优先"


def test_scan_passes_playlist_end_and_reverse(runner: type[FakeRunner]) -> None:
    runner.script = [_json_outcome(json.loads(_fixture_text("ytdlp_channel_flat.json")))]

    _scanner().scan("https://www.youtube.com/@testchannel", limit=7, order=ORDER_OLDEST)

    command = runner.calls[0]
    assert command[command.index("--playlist-end") + 1] == "7", "截断必须发生在站点侧"
    assert "--playlist-reverse" in command, "最早优先要反转取数方向"
    assert "--flat-playlist" in command and "--dump-single-json" in command
    assert command[-1] == "https://www.youtube.com/@testchannel/videos"


def test_scan_applies_local_limit(runner: type[FakeRunner]) -> None:
    runner.script = [_json_outcome(json.loads(_fixture_text("ytdlp_channel_flat.json")))]

    entries = _scanner().scan("https://www.youtube.com/@testchannel", limit=2)
    assert len(entries) == 2


def test_scan_enriches_when_flat_has_no_title(runner: type[FakeRunner]) -> None:
    """B 站 UP 主 flat 只有 id+url → 必须补全标题/时长/日期（实测确认）。"""
    runner.script = [
        _json_outcome(json.loads(_fixture_text("ytdlp_space_flat.json"))),
        ProcessOutcome(exit_code=0, lines=_fixture_text("ytdlp_enrich.jsonl").splitlines()),
    ]

    entries = _scanner().scan("https://space.bilibili.com/123456/video", limit=3)

    assert len(entries) == 3
    assert all(entry.title for entry in entries), "补全后标题不能为空"
    assert all(entry.duration for entry in entries), "补全后时长不能为空"
    assert entries[0].title == "合集第一条"
    assert entries[0].duration_text == "3:51"
    assert entries[0].extra["source"] == "enriched"
    assert entries[0].upload_date == "2026-11-05"
    enrich_command = runner.calls[1]
    assert "--dump-json" in enrich_command and "--skip-download" in enrich_command
    assert len([u for u in enrich_command if u.startswith("https://www.bilibili.com/video/")]) == 3, "补全必须一次批量提交"


def test_scan_survives_enrichment_failure(runner: type[FakeRunner]) -> None:
    """补全失败不应让整次扫描失败：保留 flat 结果，标题为空但条目仍在。"""
    runner.script = [
        _json_outcome(json.loads(_fixture_text("ytdlp_space_flat.json"))),
        ProcessOutcome(exit_code=1, lines=["ERROR: unavailable"]),
    ]

    entries = _scanner().scan("https://space.bilibili.com/123456/video", limit=3)
    assert len(entries) == 3
    assert entries[0].title == ""
    assert entries[0].extra["id"] == "BV1111111111"


def test_scan_since_triggers_enrichment_and_filters(runner: type[FakeRunner]) -> None:
    runner.script = [
        _json_outcome(json.loads(_fixture_text("ytdlp_space_flat.json"))),
        ProcessOutcome(exit_code=0, lines=_fixture_text("ytdlp_enrich.jsonl").splitlines()),
    ]

    entries = _scanner().scan(
        "https://space.bilibili.com/123456/video", limit=3, since="2025-01-01"
    )
    assert [entry.extra["id"] for entry in entries] == ["BV1111111111", "BV2222222222"]


def test_scan_retries_once_then_succeeds(runner: type[FakeRunner]) -> None:
    runner.script = [
        ProcessOutcome(exit_code=1, lines=["ERROR: HTTP Error 500: Internal Server Error"]),
        _json_outcome(json.loads(_fixture_text("ytdlp_channel_flat.json"))),
    ]

    entries = _scanner(retries=1).scan("https://www.youtube.com/@testchannel", limit=0)
    assert len(entries) == 3
    assert len(runner.calls) == 2, "失败后必须重试 1 次"


def test_scan_gives_up_after_retry_with_readable_error(runner: type[FakeRunner]) -> None:
    runner.script = [
        ProcessOutcome(exit_code=1, lines=["ERROR: HTTP Error 500"]),
        ProcessOutcome(exit_code=1, lines=["ERROR: HTTP Error 500"]),
    ]
    with pytest.raises(ScanError) as excinfo:
        _scanner(retries=1).scan("https://www.youtube.com/@testchannel", limit=0)
    assert "扫描失败" in str(excinfo.value)
    assert len(runner.calls) == 2


def test_scan_does_not_retry_permanent_errors(runner: type[FakeRunner]) -> None:
    """登录墙 / 404 重试也没用，不该浪费第二次请求。"""
    runner.script = [ProcessOutcome(exit_code=1, lines=["ERROR: Sign in to confirm you're not a bot"])]
    with pytest.raises(ScanError) as excinfo:
        _scanner(retries=3).scan("https://www.youtube.com/@testchannel", limit=0)
    assert "登录" in str(excinfo.value)
    assert len(runner.calls) == 1


def test_scan_timeout_is_reported(runner: type[FakeRunner]) -> None:
    runner.delay = 0.6
    with pytest.raises(ScanError) as excinfo:
        _scanner(timeout=0.1, retries=0).scan("https://www.youtube.com/@testchannel", limit=0)
    assert "超时" in str(excinfo.value)
    assert runner.cancelled is True, "超时必须终止进程树"


def test_scan_rejects_single_video_payload(runner: type[FakeRunner]) -> None:
    runner.script = [_json_outcome({"_type": "video", "id": "abcdefghijk", "title": "单个视频"})]
    with pytest.raises(ScanError) as excinfo:
        _scanner().scan("https://example.com/video/1", limit=1)
    assert "单个视频" in str(excinfo.value)


def test_scan_returns_empty_list_for_empty_channel(runner: type[FakeRunner]) -> None:
    runner.script = [_json_outcome({"_type": "playlist", "id": "UCx", "entries": []})]
    assert _scanner().scan("https://www.youtube.com/@emptychannel", limit=5) == []


def test_scan_tolerates_warning_lines_around_json(runner: type[FakeRunner]) -> None:
    payload = json.dumps(json.loads(_fixture_text("ytdlp_channel_flat.json")), ensure_ascii=False)
    runner.script = [
        ProcessOutcome(exit_code=0, lines=["WARNING: 某些格式不可用", payload, "WARNING: 尾部警告"])
    ]
    assert len(_scanner().scan("https://www.youtube.com/@testchannel", limit=0)) == 3


def test_scan_reports_status_messages(runner: type[FakeRunner]) -> None:
    runner.script = [_json_outcome(json.loads(_fixture_text("ytdlp_channel_flat.json")))]
    messages: list[str] = []
    _scanner().scan("https://www.youtube.com/@testchannel", limit=0, on_status=messages.append)
    assert any("开始扫描" in message for message in messages)
    assert any("扫描完成" in message for message in messages)


def test_module_level_scan_entrypoint(runner: type[FakeRunner]) -> None:
    runner.script = [_json_outcome(json.loads(_fixture_text("ytdlp_channel_flat.json")))]
    entries = scan("https://www.youtube.com/@testchannel", 2, ORDER_NEWEST, None,
                   runner_factory=FakeRunner, retries=0)
    assert len(entries) == 2
    assert all(isinstance(entry, MediaEntry) for entry in entries)


def test_order_choices_are_stable() -> None:
    assert ORDER_CHOICES[0] == ORDER_NEWEST
    assert set(ORDER_CHOICES) == {ORDER_NEWEST, ORDER_OLDEST, ORDER_DURATION_DESC,
                                 ORDER_DURATION_ASC, ORDER_TITLE}
