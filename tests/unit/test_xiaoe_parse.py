"""小鹅通课程：URL 解析 / 文件名 / 速度档位 / 进度聚合 / 目录解析（纯逻辑，无网络）。

夹具来源：``docs/design/XIAOE_MIGRATION.md`` §20.1（旧项目 ``test_xiaoe_downloader.py:217-228``
的目录夹具，作者实测），此处按同一份 JSON 结构落成 Python 常量。
真实接口响应结构**未被观测**（无账号），因此所有断言只覆盖"我们这一侧的逻辑"。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services.downloader.xiaoe_service import (
    DEFAULT_SPEED_LABEL,
    RESOURCE_TYPE_DOCUMENT,
    RESOURCE_TYPE_VIDEO,
    XiaoeCatalog,
    XiaoeError,
    XiaoeErrorCode,
    _ProgressBoard,
    build_lesson_paths,
    parse_course_url,
    resolve_speed_preset,
    sanitize_name,
)

pytestmark = pytest.mark.unit

HOST = "https://xet.example.cn"
APP_ID = "app_test"
COURSE_ID = "course_31VRaUrI1QNRBV60UmANBgQW7v6"
COURSE_URL = f"{HOST}/p/course/ecourse/{COURSE_ID}?app_id={APP_ID}&sub_course_list_mode=0"


# ---------------------------------------------------------------------------
# A1 URL 解析 7 种形态
# ---------------------------------------------------------------------------
def test_parse_full_url() -> None:
    ref = parse_course_url(COURSE_URL)
    assert ref.host == HOST
    assert ref.course_id == COURSE_ID
    assert ref.app_id == APP_ID
    # source_url 去掉 query（用于回显/入库来源）
    assert ref.source_url == f"{HOST}/p/course/ecourse/{COURSE_ID}"


def test_parse_url_without_scheme() -> None:
    ref = parse_course_url(f"xet.example.cn/p/course/ecourse/{COURSE_ID}", default_app_id=APP_ID)
    assert ref.host == HOST
    assert ref.app_id == APP_ID


def test_parse_column_url_falls_back_to_default_app_id() -> None:
    ref = parse_course_url(
        f"{HOST}/p/course/column/{COURSE_ID}", default_app_id="app_default"
    )
    assert ref.course_id == COURSE_ID
    assert ref.app_id == "app_default"


def test_parse_bare_course_segment() -> None:
    ref = parse_course_url(f"{HOST}/p/course/{COURSE_ID}?app_id={APP_ID}")
    assert ref.course_id == COURSE_ID


def test_parse_empty_raises_bad_url() -> None:
    with pytest.raises(XiaoeError) as info:
        parse_course_url("   ")
    assert info.value.code is XiaoeErrorCode.BAD_URL
    assert "课程链接为空" in str(info.value)


def test_parse_without_course_id_raises_bad_url() -> None:
    with pytest.raises(XiaoeError) as info:
        parse_course_url(f"{HOST}/p/course/ecourse/nothing", default_app_id=APP_ID)
    assert info.value.code is XiaoeErrorCode.BAD_URL
    assert "找不到课程 ID" in str(info.value)


def test_parse_course_id_in_query() -> None:
    ref = parse_course_url(
        f"{HOST}/p/course/ecourse/detail?course={COURSE_ID}&app_id={APP_ID}"
    )
    assert ref.course_id == COURSE_ID


def test_parse_without_app_id_and_default_raises() -> None:
    """没有 app_id 也没有配置默认值时明确报错（不硬编码租户身份）。"""
    with pytest.raises(XiaoeError) as info:
        parse_course_url(f"{HOST}/p/course/ecourse/{COURSE_ID}")
    assert info.value.code is XiaoeErrorCode.BAD_URL
    assert "app_id" in str(info.value)


def test_course_url_and_cdn_referer() -> None:
    ref = parse_course_url(COURSE_URL)
    assert ref.course_url == (
        f"{HOST}/p/course/ecourse/{COURSE_ID}?app_id={APP_ID}&sub_course_list_mode=0"
    )
    # 接口用课程页做 Referer，CDN 用 host 根
    assert ref.cdn_referer == f"{HOST}/"


# ---------------------------------------------------------------------------
# A15 文件名清洗 / A16 重名让路
# ---------------------------------------------------------------------------
def test_sanitize_name_replaces_illegal_chars() -> None:
    assert sanitize_name('a/b\\c:d*e?f"g<h>i|j') == "a_b_c_d_e_f_g_h_i_j"


def test_sanitize_name_placeholder_only() -> None:
    assert sanitize_name("///") == "未命名"
    assert sanitize_name("   ") == "未命名"


def test_sanitize_name_truncates_to_80() -> None:
    cleaned = sanitize_name("字" * 200)
    assert len(cleaned) == 80


def _lesson(**kwargs):  # noqa: ANN003, ANN202
    from app.services.downloader.xiaoe_service import XiaoeLesson

    data = {
        "chapter_index": 1,
        "chapter_title": "第一章",
        "lesson_index": 3,
        "title": "第3讲",
        "resource_id": "v_1",
        "resource_type": RESOURCE_TYPE_VIDEO,
    }
    data.update(kwargs)
    return XiaoeLesson(**data)


def test_build_lesson_paths_layout(tmp_path: Path) -> None:
    target = build_lesson_paths(tmp_path, "测试课程", _lesson())
    assert target == tmp_path / "测试课程" / "第一章" / "03.第3讲.mp4"


def test_build_lesson_paths_document_extension(tmp_path: Path) -> None:
    lesson = _lesson(resource_type=RESOURCE_TYPE_DOCUMENT)
    target = build_lesson_paths(tmp_path, "测试课程", lesson, extension=".pdf")
    assert target.suffix == ".pdf"


def test_build_lesson_paths_avoid_overwrite(tmp_path: Path) -> None:
    first = build_lesson_paths(tmp_path, "测试课程", _lesson())
    first.parent.mkdir(parents=True, exist_ok=True)
    first.write_bytes(b"x")
    second = build_lesson_paths(tmp_path, "测试课程", _lesson())
    assert second.name == "03.第3讲（2）.mp4"      # 全角括号
    second.write_bytes(b"x")
    third = build_lesson_paths(tmp_path, "测试课程", _lesson())
    assert third.name == "03.第3讲（3）.mp4"


# ---------------------------------------------------------------------------
# A19 速度预设
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("label", "parallel", "fragments", "interval"),
    [
        ("稳妥", 1, 4, 1.2),
        ("标准（推荐）", 3, 8, 0.6),
        ("快速", 5, 12, 0.4),
    ],
)
def test_speed_presets(
    label: str, parallel: int, fragments: int, interval: float
) -> None:
    preset = resolve_speed_preset(label)
    assert (preset.parallel_lessons, preset.concurrent_fragments) == (parallel, fragments)
    assert preset.api_min_interval == pytest.approx(interval)
    # 合规：任何档位都不得低于 0.4s
    assert preset.api_min_interval >= 0.4


def test_speed_preset_fallback_for_unknown_label() -> None:
    assert resolve_speed_preset("疯狂提速") == resolve_speed_preset(DEFAULT_SPEED_LABEL)
    assert resolve_speed_preset("") == resolve_speed_preset(DEFAULT_SPEED_LABEL)


# ---------------------------------------------------------------------------
# A18 进度只前进不回退
# ---------------------------------------------------------------------------
def test_progress_board_never_goes_backwards() -> None:
    board = _ProgressBoard(4)
    assert board.update("a", 50.0) == pytest.approx(12.5)
    assert board.update("a", 30.0) == pytest.approx(12.5)   # 回退被吞掉
    assert board.update("a", 80.0) == pytest.approx(20.0)
    board.mark_done("b")
    assert board.value == pytest.approx(45.0)
    board.mark_done("c")
    board.mark_done("d")
    # a 停在 80（回退被吞），其余三个 100 → 380/4 = 95
    assert board.value == pytest.approx(95.0)
    board.update("a", 100.0)
    assert board.value == pytest.approx(100.0)


def test_progress_board_zero_total_is_safe() -> None:
    board = _ProgressBoard(0)
    assert board.update("a", 50.0) == 0.0
    assert board.mark_done("a") == 0.0


# ---------------------------------------------------------------------------
# §20.1 目录夹具（直接照抄勘察文档里的固定 JSON 结构）
# ---------------------------------------------------------------------------
FIXTURE_CHAPTERS = [
    {"chapter_title": "第一章", "resource_id": "chap_1"},
    {"chapter_title": "第二章", "resource_id": "chap_2"},
    {"chapter_title": "空章节", "resource_id": "chap_3"},
]
FIXTURE_LESSONS = {
    "chap_1": [
        {"resource_title": "第1讲", "resource_id": "v_1", "resource_type": 3, "video_length": 60},
        {"resource_title": "讲义", "resource_id": "d_1", "resource_type": 51},
        {"resource_title": "直播回放", "resource_id": "l_1", "resource_type": 7},
    ],
    "chap_2": [
        {"resource_title": "第2讲", "resource_id": "v_2", "resource_type": 3},
    ],
    "chap_3": [],
}


def test_catalog_dataclass_helpers() -> None:
    ref = parse_course_url(COURSE_URL)
    lesson = _lesson()
    catalog = XiaoeCatalog(title="测试课程", reference=ref, chapters=[("第一章", 1)], lessons=[lesson])
    assert catalog.lesson_count == 1
    assert catalog.chapter_count == 1
    assert catalog.lessons_by_chapter() == [("第一章", [lesson])]
    assert lesson.key == "v_1"
    assert lesson.is_video and not lesson.is_document
    assert lesson.type_label == "视频"
    assert lesson.duration_label == "--"
    assert _lesson(duration_seconds=3725).duration_label == "1:02:05"
    assert _lesson(duration_seconds=125).duration_label == "2:05"
    assert _lesson(resource_type=RESOURCE_TYPE_DOCUMENT).type_label == "文档"
    assert _lesson(resource_type=7).type_label == "类型7"
