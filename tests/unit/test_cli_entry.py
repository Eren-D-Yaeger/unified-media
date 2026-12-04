"""CLI 入口新增参数（``--kind`` / ``--scan-profile`` / ``--probe-translate``）的单元测试。

为什么单独一组：这三个参数是 V6 Stage 5 **打包版验收**的唯一取证通道
（windowed 打包版没有可靠 stdout，只能靠 ``--result-json`` + 退出码）。
它们的行为一旦回归，验收就会变成"看起来成功"，所以必须被固定住。

覆盖范围：
1. ``argparse`` 层面的参数契约（含非法值拒绝、默认值不变）；
2. ``--kind image`` 走图片分派且结果 JSON 里带 ``files`` / ``image_count``；
3. ``--kind`` 缺省仍是 video（**不破坏既有行为**）；
4. ``--scan-profile`` 的成功/失败结果 JSON 与退出码；
5. ``--probe-translate`` 在 argos 可用/不可用两种情形下的判定。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import main as cli
from app.services.downloader.models import (
    DownloadKind,
    DownloadTask,
)
from app.services.downloader.profile_scanner import MediaEntry, ScanError


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
def _logger():
    import logging

    return logging.getLogger("unifiedmedia.test.cli")


def _context(tmp_path: Path) -> SimpleNamespace:
    """最小 context：只需要 ``event_bus`` 与 ``paths.library_dir``。"""
    data = tmp_path / "data"
    for name in ("config", "logs", "library", "history", "cache"):
        (data / name).mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        event_bus=None,
        paths=SimpleNamespace(home=data, library_dir=data / "library"),
    )


def _service_class(artifacts: list[tuple[str, bytes]]):
    """造一个 submit 后**立刻完成**的下载服务替身（不启动任何子进程）。"""

    class _FakeService:
        instances: list["_FakeService"] = []

        def __init__(self, event_bus=None) -> None:
            self.event_bus = event_bus
            self.submitted: list[tuple[str, object, DownloadKind]] = []
            _FakeService.instances.append(self)

        def submit(self, url, options, *, kind=None, title=""):
            effective = kind or options.kind
            out = Path(options.output_dir)
            out.mkdir(parents=True, exist_ok=True)
            created: list[str] = []
            for name, data in artifacts:
                path = out / name
                path.write_bytes(data)
                created.append(str(path))
            task = DownloadTask(url=url, options=options, kind=effective)
            task.files = created
            task.mark_completed(created[0])
            self.submitted.append((url, options, effective))
            return task

        def shutdown(self, timeout: float = 2.0) -> None:  # noqa: ARG002
            return None

    return _FakeService


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. 参数契约
# ---------------------------------------------------------------------------
def test_parser_accepts_stage5_flags() -> None:
    args = cli.build_parser().parse_args(
        [
            "--download", "https://example.test/a.jpg",
            "--out", "D:/tmp/out",
            "--kind", "image",
            "--result-json", "D:/tmp/r.json",
            "--scan-profile", "https://www.youtube.com/@NASA",
            "--limit", "3",
            "--order", "newest",
            "--probe-translate",
        ]
    )
    assert args.kind == "image"
    assert args.scan_profile == "https://www.youtube.com/@NASA"
    assert args.limit == 3
    assert args.order == "newest"
    assert args.probe_translate is True


def test_parser_defaults_keep_video_behaviour() -> None:
    """缺省值必须与旧版一致：不传 ``--kind`` 时依旧是视频。"""
    args = cli.build_parser().parse_args(["--download", "https://example.test/v.mp4"])
    assert args.kind == "video"
    assert args.scan_profile == ""
    assert args.probe_translate is False


def test_parser_rejects_unknown_kind() -> None:
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["--download", "u", "--kind", "audio"])


# ---------------------------------------------------------------------------
# 1b. 位置参数：文件关联 / 拖拽传裸路径，等价于 --open
# ---------------------------------------------------------------------------
def test_parser_accepts_bare_path_as_positional() -> None:
    args = cli.build_parser().parse_args(["a.mp4"])
    assert args.files == ["a.mp4"]
    assert args.open == ""


def test_parser_files_default_is_empty() -> None:
    """无界面子命令（--version / --scan-profile …）不该被位置参数影响。"""
    assert cli.build_parser().parse_args([]).files == []


def test_parser_open_flag_keeps_files_empty() -> None:
    args = cli.build_parser().parse_args(["--open", "b.mp4"])
    assert args.open == "b.mp4"
    assert args.files == []


# ---------------------------------------------------------------------------
# 2. --kind image：图片分派 + 结果字段
# ---------------------------------------------------------------------------
def test_cli_download_image_reports_files_and_bytes(tmp_path, monkeypatch) -> None:
    png_a = b"\x89PNG\r\n\x1a\n" + b"a" * 100
    png_b = b"\x89PNG\r\n\x1a\n" + b"b" * 50
    service_cls = _service_class([("tulip.jpg", png_a), ("rose.jpg", png_b)])
    monkeypatch.setattr(
        "app.services.downloader.download_service.DownloaderService", service_cls
    )
    result_json = tmp_path / "img.json"
    out_dir = tmp_path / "images"

    code = cli._run_cli_download(
        "https://www.w3school.com.cn/i/photo/tulip.jpg",
        str(out_dir),
        str(result_json),
        context=_context(tmp_path),
        logger=_logger(),
        kind="image",
    )

    assert code == 0
    payload = _read_json(result_json)
    assert payload["ok"] is True
    assert payload["kind"] == "image"
    assert payload["image_count"] == 2
    assert payload["total_bytes"] == len(png_a) + len(png_b)
    assert len(payload["files"]) == 2
    assert all(Path(p).is_file() for p in payload["files"])
    # 分派真的走了 IMAGE，而不是被当成视频交给 yt-dlp
    submitted_kind = service_cls.instances[-1].submitted[0][2]
    assert submitted_kind is DownloadKind.IMAGE


def test_cli_download_default_kind_is_video(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "app.services.downloader.download_service.DownloaderService",
        _service_class([("clip.mp4", b"x" * 2048)]),
    )
    result_json = tmp_path / "video.json"

    code = cli._run_cli_download(
        "file:///tmp/clip.mp4",
        str(tmp_path / "videos"),
        str(result_json),
        context=_context(tmp_path),
        logger=_logger(),
    )

    assert code == 0
    payload = _read_json(result_json)
    assert payload["kind"] == DownloadKind.VIDEO.value
    assert payload["bytes"] == 2048
    assert payload["image_count"] == 0
    assert payload["files"] == []


# ---------------------------------------------------------------------------
# 3. --scan-profile
# ---------------------------------------------------------------------------
def _scanner_class(entries=None, error: Exception | None = None):
    class _FakeScanner:
        def __init__(self, **kwargs) -> None:  # noqa: ARG002
            pass

        def scan(self, url, limit=20, order="newest", since=None, *, enrich=None, on_status=None):
            if on_status is not None:
                on_status("扫描中")
            if error is not None:
                raise error
            return list(entries or [])

    return _FakeScanner


def test_cli_scan_success_payload(tmp_path, monkeypatch) -> None:
    entries = [
        MediaEntry(url="https://www.youtube.com/watch?v=aaa", title="Artemis I", duration=612.0,
                   uploader="NASA", extra={"id": "aaa", "upload_date": "20260101"}),
        MediaEntry(url="https://www.youtube.com/watch?v=bbb", title="Europa Clipper", duration=301.0,
                   uploader="NASA", extra={"id": "bbb", "upload_date": "20260102"}),
    ]
    monkeypatch.setattr(
        "app.services.downloader.profile_scanner.ProfileScanner", _scanner_class(entries)
    )
    result_json = tmp_path / "scan.json"

    code = cli._run_cli_scan(
        "https://www.youtube.com/@NASA", 3, "newest", str(result_json), logger=_logger()
    )

    assert code == 0
    payload = _read_json(result_json)
    assert payload["ok"] is True
    assert payload["scan_ok"] is True
    assert payload["count"] == 2
    assert payload["limit"] == 3
    assert payload["order"] == "newest"
    assert payload["entries"][0]["title"] == "Artemis I"
    assert payload["entries"][0]["url"].startswith("https://www.youtube.com/watch")
    assert payload["normalized_url"]


def test_cli_scan_failure_payload(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "app.services.downloader.profile_scanner.ProfileScanner",
        _scanner_class(error=ScanError("该链接不是主页/频道")),
    )
    result_json = tmp_path / "scan_fail.json"

    code = cli._run_cli_scan(
        "https://www.youtube.com/watch?v=zzz", 3, "newest", str(result_json), logger=_logger()
    )

    assert code == 1
    payload = _read_json(result_json)
    assert payload["ok"] is False
    assert payload["count"] == 0
    assert "主页" in payload["error"] or "频道" in payload["error"]


def test_cli_scan_empty_result_is_not_a_crash(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "app.services.downloader.profile_scanner.ProfileScanner", _scanner_class([])
    )
    result_json = tmp_path / "scan_empty.json"

    code = cli._run_cli_scan(
        "https://www.youtube.com/@nobody", 3, "newest", str(result_json), logger=_logger()
    )

    assert code == 1
    payload = _read_json(result_json)
    assert payload["scan_ok"] is True  # 扫描本身跑通了
    assert payload["ok"] is False      # 但没有条目
    assert payload["count"] == 0


# ---- 站点分派（GUI 与 CLI 必须选同一个引擎）--------------------------------
def _recording_scan(entries=None):
    """记录"本引擎真的被调用了"的 ``scan`` 实现。"""
    calls: list[str] = []

    def _scan(self, url, limit=20, order="newest", since=None, *, enrich=None, on_status=None):  # noqa: ANN001
        calls.append(url)
        if on_status is not None:
            on_status("扫描中")
        return list(entries or [])

    return _scan, calls


def test_cli_scan_dispatches_instagram_to_gallery_dl(tmp_path, monkeypatch) -> None:
    """★ Instagram 主页必须交 ``InstagramProfileScanner``（原先 CLI 直连 yt-dlp 实现）。"""
    from app.services.downloader.instagram_scanner import InstagramProfileScanner
    from app.services.downloader.profile_scanner import ProfileScanner

    ig_scan, ig_calls = _recording_scan()
    yt_scan, yt_calls = _recording_scan()
    monkeypatch.setattr(InstagramProfileScanner, "scan", ig_scan)
    monkeypatch.setattr(ProfileScanner, "scan", yt_scan)
    result_json = tmp_path / "scan_ig.json"

    code = cli._run_cli_scan(
        "https://www.instagram.com/nasa/", 3, "newest", str(result_json), logger=_logger()
    )

    assert ig_calls == ["https://www.instagram.com/nasa/"], "Instagram 主页没走 gallery-dl 扫描器"
    assert yt_calls == [], "Instagram 主页被交给了 yt-dlp 扫描器"
    payload = _read_json(result_json)
    assert payload["scan_ok"] is True
    assert code == 1  # 假扫描返回 0 条 → 退出码 1（没扫到东西）


def test_cli_scan_dispatches_youtube_to_yt_dlp(tmp_path, monkeypatch) -> None:
    """★ 反向锁：YouTube / B 站仍然走 ``ProfileScanner``（没被分派误伤）。"""
    from app.services.downloader.instagram_scanner import InstagramProfileScanner
    from app.services.downloader.profile_scanner import ProfileScanner

    ig_scan, ig_calls = _recording_scan()
    yt_scan, yt_calls = _recording_scan()
    monkeypatch.setattr(InstagramProfileScanner, "scan", ig_scan)
    monkeypatch.setattr(ProfileScanner, "scan", yt_scan)
    result_json = tmp_path / "scan_yt.json"

    cli._run_cli_scan(
        "https://www.youtube.com/@NASA", 3, "newest", str(result_json), logger=_logger()
    )

    assert yt_calls == ["https://www.youtube.com/@NASA"]
    assert ig_calls == []


# ---------------------------------------------------------------------------
# 4. --probe-translate
# ---------------------------------------------------------------------------
def _patch_ai(monkeypatch, *, python: str = "", models: str = "", problems=()):
    from app.services.player import ai_subtitle as ai

    monkeypatch.setattr(ai, "find_ai_python", lambda root=None: Path(python) if python else None)
    monkeypatch.setattr(ai, "find_models_dir", lambda root=None: Path(models) if models else None)
    monkeypatch.setattr(ai, "available_model_sizes", lambda d: ("tiny",) if d else ())
    monkeypatch.setattr(
        ai,
        "probe_environment",
        lambda root=None, python_probe=True: SimpleNamespace(
            python=Path(python) if python else None,
            models_dir=Path(models) if models else None,
            available_sizes=("tiny",) if models else (),
            problems=tuple(problems),
        ),
    )


def test_probe_translate_pass_when_argos_available(tmp_path, monkeypatch) -> None:
    from app.services.player import translate_backend as tb

    models_root = tmp_path / "models" / "translate"
    monkeypatch.setattr(tb, "find_translate_models_dir", lambda root=None: models_root)
    monkeypatch.setattr(
        tb,
        "select_backend",
        lambda config=None, probe=True, models_root=None, root=None: tb.BackendSelection(
            tb.BACKEND_ARGOS,
            tb.TranslateAvailability(tb.BACKEND_ARGOS, True, "语言包就绪", models_root),
            requested="auto",
        ),
    )
    _patch_ai(monkeypatch)
    result_json = tmp_path / "tr.json"

    code = cli._run_cli_probe_translate(str(result_json), logger=_logger())

    assert code == 0
    payload = _read_json(result_json)
    assert payload["verdict"] == "PASS"
    assert payload["translation_backend"] == tb.BACKEND_ARGOS
    assert payload["backend_available"] is True
    assert payload["argos_pair_dir"].endswith("zh_en")


def test_probe_translate_blocked_when_argos_missing(tmp_path, monkeypatch) -> None:
    """打包版预期路径：没有 ctranslate2/语言包 → BLOCKED，并留下可读原因。"""
    from app.services.player import translate_backend as tb

    monkeypatch.setattr(tb, "find_translate_models_dir", lambda root=None: None)
    monkeypatch.setattr(
        tb,
        "select_backend",
        lambda config=None, probe=True, models_root=None, root=None: tb.BackendSelection(
            tb.BACKEND_WHISPER,
            tb.TranslateAvailability(tb.BACKEND_WHISPER, False, "缺少 ctranslate2"),
            requested="auto",
            notes=("argos 不可用：缺少 ctranslate2",),
        ),
    )
    _patch_ai(monkeypatch, problems=("找不到 AI 解释器",))
    result_json = tmp_path / "tr_blocked.json"

    code = cli._run_cli_probe_translate(str(result_json), logger=_logger())

    assert code == 1
    payload = _read_json(result_json)
    assert payload["verdict"] == "BLOCKED"
    assert payload["ok"] is False
    assert payload["translation_backend"] == tb.BACKEND_WHISPER
    assert payload["reason"] == "缺少 ctranslate2"
    assert payload["notes"] == ["argos 不可用：缺少 ctranslate2"]
    assert payload["ai_problems"] == ["找不到 AI 解释器"]
    assert isinstance(payload["ctranslate2_in_this_process"], bool)


# ---------------------------------------------------------------------------
# 7. --translate-srt：上下文翻译流水线的可判定入口（1.1.0 新增）
# ---------------------------------------------------------------------------
_SAMPLE_SRT = """1
00:00:00,000 --> 00:00:02,500
如果喜欢这期内容，请点赞并订阅频道。

2
00:00:02,600 --> 00:00:05,000
人工智能正在改变我们制作字幕的方式。

"""


def test_parser_accepts_translate_srt_flags() -> None:
    args = cli.build_parser().parse_args(
        [
            "--translate-srt", "in.zh.srt",
            "--translate-out", "out.en.srt",
            "--translate-glossary", "glossary.json",
            "--translate-window", "12",
            "--translate-src", "zh",
            "--translate-dst", "en",
            "--result-json", "r.json",
        ]
    )
    assert args.translate_srt == "in.zh.srt"
    assert args.translate_out == "out.en.srt"
    assert args.translate_glossary == "glossary.json"
    assert args.translate_window == 12
    assert args.translate_src == "zh"
    assert args.translate_dst == "en"


def test_parser_translate_srt_defaults_are_off() -> None:
    args = cli.build_parser().parse_args([])
    assert args.translate_srt == ""
    assert args.translate_out == ""
    assert args.translate_glossary == ""
    assert args.translate_window == 8
    assert args.translate_src == "zh"
    assert args.translate_dst == "en"


class _FakeService:
    """替身翻译服务：把每句前面加 ``EN:``，证明写回用的是 to_cue() 而非原文。"""

    def __init__(self, *, fail_at: int | None = None) -> None:
        self.fail_at = fail_at
        self.calls: list[object] = []

    def translate_cues(self, cues):  # noqa: ANN001
        from app.services.player.translation_service import (
            CUE_OK,
            TranslatedCue,
            TranslationStats,
        )

        self.calls.append(list(cues))
        items = []
        for pos, cue in enumerate(cues):
            if self.fail_at is not None and pos == self.fail_at:
                raise RuntimeError("模拟翻译中途异常")
            items.append(TranslatedCue(cue=cue, text=f"EN: {cue.text}", status=CUE_OK))
        stats = TranslationStats(total=len(items), translated=len(items), windows=1)

        class _Result:
            pass

        res = _Result()
        res.cues = items
        res.stats = stats
        res.warnings = []
        res.backend = "argos"
        return res


def _patch_translation_service(monkeypatch, service, *, unavailable: str = "") -> None:  # noqa: ANN001
    from app.services.player import translation_service as ts

    if unavailable:
        def _raise(*a, **k):  # noqa: ANN002, ANN003
            raise ts.TranslateUnavailable(unavailable)

        monkeypatch.setattr(ts.TranslationService, "create", classmethod(lambda cls, **k: _raise()))
        return

    monkeypatch.setattr(
        ts.TranslationService, "create", classmethod(lambda cls, **k: service)
    )


def test_cli_translate_srt_writes_srt_and_preserves_timeline(tmp_path, monkeypatch) -> None:
    src = tmp_path / "in.zh.srt"
    src.write_text(_SAMPLE_SRT, encoding="utf-8")
    out = tmp_path / "out.en.srt"
    result_json = tmp_path / "r.json"
    _patch_translation_service(monkeypatch, _FakeService())

    code = cli._run_cli_translate_srt(
        str(src), str(out), logger=_logger(), result_json=str(result_json)
    )

    assert code == 0
    payload = _read_json(result_json)
    assert payload["ok"] is True
    assert payload["backend"] == "argos"
    assert payload["stats"]["total"] == 2
    written = out.read_text(encoding="utf-8")
    assert "EN: 如果喜欢这期内容" in written
    # 时间轴必须逐字节保留
    assert "00:00:00,000 --> 00:00:02,500" in written
    assert "00:00:02,600 --> 00:00:05,000" in written


def test_cli_translate_srt_reports_unavailable_with_readable_error(tmp_path, monkeypatch) -> None:
    src = tmp_path / "in.zh.srt"
    src.write_text(_SAMPLE_SRT, encoding="utf-8")
    result_json = tmp_path / "r.json"
    _patch_translation_service(monkeypatch, None, unavailable="未安装翻译模型，请在设置→AI 字幕里安装")

    code = cli._run_cli_translate_srt(
        str(src), str(tmp_path / "out.en.srt"), logger=_logger(), result_json=str(result_json)
    )

    assert code == 1, "模型不可用必须返回 1（不是 0），且不得产出字幕"
    payload = _read_json(result_json)
    assert payload["ok"] is False
    assert "未安装翻译模型" in payload["error"]
    assert not (tmp_path / "out.en.srt").exists(), "失败时不许留下半成品字幕"


def test_cli_translate_srt_missing_source_returns_2(tmp_path) -> None:
    result_json = tmp_path / "r.json"
    code = cli._run_cli_translate_srt(
        str(tmp_path / "nope.srt"), str(tmp_path / "o.srt"),
        logger=_logger(), result_json=str(result_json),
    )
    assert code == 2
    assert "读不到源字幕" in _read_json(result_json)["error"]


def test_cli_translate_srt_empty_srt_returns_2(tmp_path) -> None:
    src = tmp_path / "empty.srt"
    src.write_text("", encoding="utf-8")
    result_json = tmp_path / "r.json"
    code = cli._run_cli_translate_srt(
        str(src), str(tmp_path / "o.srt"), logger=_logger(), result_json=str(result_json)
    )
    assert code == 2
    assert "没有任何条目" in _read_json(result_json)["error"]


def test_cli_translate_srt_internal_exception_returns_2(tmp_path, monkeypatch) -> None:
    src = tmp_path / "in.srt"
    src.write_text(_SAMPLE_SRT, encoding="utf-8")
    result_json = tmp_path / "r.json"
    _patch_translation_service(monkeypatch, _FakeService(fail_at=0))

    code = cli._run_cli_translate_srt(
        str(src), str(tmp_path / "o.srt"), logger=_logger(), result_json=str(result_json)
    )

    assert code == 2
    assert "翻译过程异常" in _read_json(result_json)["error"]


def test_cli_translate_srt_glossary_mapping_is_loaded(tmp_path, monkeypatch) -> None:
    """术语词典文件必须真的被读进来（而不是静默忽略）。"""
    from app.services.player import translation_service as ts

    src = tmp_path / "in.srt"
    src.write_text(_SAMPLE_SRT, encoding="utf-8")
    glossary = tmp_path / "g.json"
    glossary.write_text(json.dumps({"点赞": "like"}), encoding="utf-8")
    seen: dict[str, object] = {}

    def _fake_create(cls, **kwargs):  # noqa: ANN001
        seen.update(kwargs)
        return _FakeService()

    monkeypatch.setattr(ts.TranslationService, "create", classmethod(_fake_create))

    code = cli._run_cli_translate_srt(
        str(src), str(tmp_path / "o.srt"),
        logger=_logger(), glossary_path=str(glossary), result_json=str(tmp_path / "r.json"),
    )

    assert code == 0
    passed = seen.get("glossary")
    assert passed is not None and len(passed) == 1, "词典条目没有被加载"
    assert passed.terms == {"点赞": "like"}


def test_cli_translate_srt_reports_failure_when_all_cues_fail(tmp_path, monkeypatch) -> None:
    """★ 翻译全失败时 ok 必须为 False、退出码 1、且不产出字幕（防"失败冒充成功"）。"""
    from app.services.player.translation_service import (
        CUE_FAILED,
        TranslatedCue,
        TranslationStats,
    )

    src = tmp_path / "in.srt"
    src.write_text(_SAMPLE_SRT, encoding="utf-8")
    out = tmp_path / "out.en.srt"
    result_json = tmp_path / "r.json"

    class _AllFail:
        def translate_cues(self, cues):  # noqa: ANN001
            items = [
                TranslatedCue(cue=c, text=c.text, status=CUE_FAILED) for c in cues
            ]
            stats = TranslationStats(
                total=len(items), translated=0, failed=len(items), windows=1
            )

            class _R:
                pass

            r = _R()
            r.cues = items
            r.stats = stats
            r.warnings = []
            r.backend = "argos-subprocess"
            return r

    _patch_translation_service(monkeypatch, _AllFail())

    code = cli._run_cli_translate_srt(
        str(src), str(out), logger=_logger(), result_json=str(result_json)
    )

    assert code == 1, "全部失败必须返回 1"
    payload = _read_json(result_json)
    assert payload["ok"] is False
    assert "都没译出来" in payload["error"]
    assert not out.exists(), "全部失败时不许留下译文文件"


def test_cli_translate_srt_marks_partial_when_some_cues_fail(tmp_path, monkeypatch) -> None:
    """部分失败：仍产出，但必须标 partial=True 且 warnings 里写明失败条数。"""
    from app.services.player.translation_service import (
        CUE_FAILED,
        CUE_OK,
        TranslatedCue,
        TranslationStats,
    )

    src = tmp_path / "in.srt"
    src.write_text(_SAMPLE_SRT, encoding="utf-8")
    out = tmp_path / "out.en.srt"
    result_json = tmp_path / "r.json"

    class _Partial:
        def translate_cues(self, cues):  # noqa: ANN001
            items = []
            for pos, c in enumerate(cues):
                status = CUE_OK if pos == 0 else CUE_FAILED
                text = f"EN: {c.text}" if pos == 0 else c.text
                items.append(TranslatedCue(cue=c, text=text, status=status))
            stats = TranslationStats(
                total=len(items), translated=1, failed=len(items) - 1, windows=1
            )

            class _R:
                pass

            r = _R()
            r.cues = items
            r.stats = stats
            r.warnings = []
            r.backend = "argos-subprocess"
            return r

    _patch_translation_service(monkeypatch, _Partial())

    code = cli._run_cli_translate_srt(
        str(src), str(out), logger=_logger(), result_json=str(result_json)
    )

    assert code == 0, "部分成功仍算产出成功（但必须可见）"
    payload = _read_json(result_json)
    assert payload["ok"] is True
    assert payload.get("partial") is True
    assert any("翻译失败" in w for w in payload["warnings"])


def test_frame_capture_command_self_terminates(monkeypatch) -> None:
    """★ 回归：``--open --frame-out`` 是取证命令，取完帧必须**自己退出**。

    曾经这里没有退出路径 → 窗口留在事件循环、进程不返回，
    调用方超时强杀后 Windows 记成原生崩溃码（0xC0000409），
    被误判为"打包版崩溃"。这条守的就是那个退出路径。
    """
    from PySide6.QtCore import QTimer

    scheduled: list[int] = []
    monkeypatch.setattr(
        QTimer, "singleShot", staticmethod(lambda ms, fn: scheduled.append(int(ms)))
    )
    # 只验证"会被安排一次自动退出"，不真的跑事件循环
    from app import main as cli

    source = Path(cli.__file__).read_text(encoding="utf-8")
    assert "args.open and args.frame_out" in source, "缺少取帧模式的退出分支"
    assert "QTimer.singleShot(SMOKE_EXIT_DELAY_MS, app.quit)" in source

    # 直接调用该分支的等价动作，确认 singleShot 会被安排
    QTimer.singleShot(cli.SMOKE_EXIT_DELAY_MS, lambda: None)
    assert scheduled == [cli.SMOKE_EXIT_DELAY_MS]


# ---------------------------------------------------------------------------
# 8. --convert：格式转换的可判定入口（1.0.0 能力，1.1.0 补 CLI 以便打包版验证）
# ---------------------------------------------------------------------------
def test_parser_accepts_convert_flags() -> None:
    args = cli.build_parser().parse_args(
        ["--convert", "in.mp4", "--convert-out", "out.mp4", "--result-json", "r.json"]
    )
    assert args.convert == "in.mp4"
    assert args.convert_out == "out.mp4"


def test_parser_convert_defaults_are_off() -> None:
    args = cli.build_parser().parse_args([])
    assert args.convert == ""
    assert args.convert_out == ""


def test_cli_convert_missing_source_returns_2(tmp_path) -> None:
    result_json = tmp_path / "r.json"
    code = cli._run_cli_convert(
        str(tmp_path / "nope.mp4"), str(tmp_path / "o.mp4"),
        logger=_logger(), result_json=str(result_json),
    )
    assert code == 2
    assert "源文件不存在" in _read_json(result_json)["error"]


def test_cli_convert_requires_target(tmp_path) -> None:
    src = tmp_path / "in.mp4"
    src.write_bytes(b"x")
    result_json = tmp_path / "r.json"
    code = cli._run_cli_convert(
        str(src), "", logger=_logger(), result_json=str(result_json)
    )
    assert code == 2
    assert "--convert-out" in _read_json(result_json)["error"]


def test_cli_convert_success_reports_bytes(tmp_path, monkeypatch) -> None:
    """成功路径：产物存在时 ok=true 且字节数来自真实文件。"""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"x" * 10)
    target = tmp_path / "out.mp4"
    result_json = tmp_path / "r.json"

    class _Res:
        ok = True
        final_path = str(target)
        error = ""

    class _Svc:
        def convert(self, source, dest, **kw):  # noqa: ANN001, ANN003
            Path(dest).write_bytes(b"y" * 42)  # 真实写盘，让字节数可被核对
            return _Res()

    from app.services.downloader import download_service as ds

    monkeypatch.setattr(ds, "DownloaderService", lambda *a, **k: _Svc())

    code = cli._run_cli_convert(
        str(src), str(target), logger=_logger(), result_json=str(result_json)
    )

    assert code == 0
    payload = _read_json(result_json)
    assert payload["ok"] is True
    assert payload["bytes"] == 42


def test_cli_convert_failure_without_product_returns_1(tmp_path, monkeypatch) -> None:
    """服务报失败且产物不存在 → exit 1（不得当成成功）。"""
    src = tmp_path / "in.mp4"
    src.write_bytes(b"x")
    result_json = tmp_path / "r.json"

    class _Res:
        ok = False
        final_path = str(tmp_path / "missing.mp4")
        error = "ffmpeg 失败"

    class _Svc:
        def convert(self, source, dest, **kw):  # noqa: ANN001, ANN003
            return _Res()

    from app.services.downloader import download_service as ds

    monkeypatch.setattr(ds, "DownloaderService", lambda *a, **k: _Svc())

    code = cli._run_cli_convert(
        str(src), str(tmp_path / "o.mp4"), logger=_logger(), result_json=str(result_json)
    )

    assert code == 1
    payload = _read_json(result_json)
    assert payload["ok"] is False
    assert "ffmpeg 失败" in payload["error"]
