"""1.6.0 新增：应用图标（桌面快捷方式 / 任务栏 / 窗口共用同一份 ``app.ico``）。

三件事必须钉住：

1. 图标路径解析**源码态**落在 ``项目根/app/resources/icons/app.ico``；
2. 找不到时返回**空串且不抛异常**（没有图标也必须能启动）；
3. 冻结态（``sys.frozen`` + ``sys._MEIPASS``）拼到 ``_internal/...`` 那一级
   ——PyInstaller 6 onedir 把数据放在 ``_internal`` 下，拼错就等于没有图标。

另外锁两个接入点的守卫：非 Windows 不碰 ``ctypes.windll``、图标路径为空时
``_install_app_icon`` 直接跳过（不建 QIcon、不抛）。
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.bootstrap import resources
from app.bootstrap.resources import APP_ICON_PARTS, app_icon_path

pytestmark = pytest.mark.unit


def _fake_source_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)


def _fake_frozen(monkeypatch: pytest.MonkeyPatch, meipass: Path, exe_dir: Path) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "UnifiedMedia.exe"), raising=False)


# ---------------------------------------------------------------------------
# 1) 源码态：文件存在 → 返回它的路径
# ---------------------------------------------------------------------------


def test_icon_found_in_source_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """源码树里 ``app/resources/icons/app.ico`` 存在时，必须返回该文件的路径。"""
    _fake_source_mode(monkeypatch)

    icon = app_icon_path()

    assert icon, "源码态没找到图标（app/resources/icons/app.ico 应随仓库存在）"
    path = Path(icon)
    assert path.is_file(), icon
    assert path == resources.app_root().joinpath(*APP_ICON_PARTS)
    # 必须是绝对路径：调用方要直接喂给 QIcon，不能被工作目录影响
    assert path.is_absolute()


# ---------------------------------------------------------------------------
# 2) 文件不存在 → 空串，且不抛
# ---------------------------------------------------------------------------


def test_icon_missing_returns_empty_without_raising(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """整棵资源树都不存在 → 返回 ``""``，绝不抛（缺图标不是启动错误）。"""
    empty_root = tmp_path / "no-resources"
    empty_root.mkdir()
    _fake_source_mode(monkeypatch)
    monkeypatch.setattr(resources, "app_root", lambda: empty_root)

    assert app_icon_path() == ""


def test_icon_unreadable_path_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """路径解析自己抛 ``OSError``（盘符离线 / 权限）时也必须退成空串。"""
    _fake_source_mode(monkeypatch)

    def _boom() -> Path:
        raise OSError("drive offline")

    monkeypatch.setattr(resources, "app_root", _boom)

    assert app_icon_path() == ""


# ---------------------------------------------------------------------------
# 3) 冻结态：拼到 ``_internal`` 那一级
# ---------------------------------------------------------------------------


def test_icon_frozen_uses_meipass(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """冻结态：``<exe>/_internal/app/resources/icons/app.ico``（``_MEIPASS`` = ``_internal``）。"""
    exe_dir = tmp_path / "UnifiedMedia"
    internal = exe_dir / "_internal"
    expected = internal.joinpath(*APP_ICON_PARTS)
    expected.parent.mkdir(parents=True)
    expected.write_bytes(b"ico-stub")
    _fake_frozen(monkeypatch, internal, exe_dir)

    icon = app_icon_path()

    assert Path(icon) == expected, icon
    assert "\\_internal\\" in icon or "/_internal/" in icon, "冻结态路径没有落在 _internal 下"


def test_icon_frozen_falls_back_to_internal_when_meipass_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``_MEIPASS`` 缺席时仍能从 ``exe目录/_internal`` 命中（onedir 布局兜底）。"""
    exe_dir = tmp_path / "UnifiedMedia"
    expected = exe_dir / "_internal" / Path(*APP_ICON_PARTS)
    expected.parent.mkdir(parents=True)
    expected.write_bytes(b"ico-stub")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "UnifiedMedia.exe"), raising=False)

    assert Path(app_icon_path()) == expected


# ---------------------------------------------------------------------------
# 4) 接入点守卫（app/main.py）
# ---------------------------------------------------------------------------


def test_set_app_user_model_id_skips_non_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """非 Windows 不碰 ``ctypes.windll``（那里根本没有这个属性）。

    用替身 sys 而不是改真的 ``sys.platform``：后者是全局状态，会串到别的用例。
    """
    from types import SimpleNamespace

    from app import main as app_main

    monkeypatch.setattr(app_main, "sys", SimpleNamespace(platform="linux"))

    assert app_main._set_app_user_model_id() is False


def test_set_app_user_model_id_swallows_api_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """API 调用失败（老系统 / 被策略拦）返回 False，不把异常抛给启动流程。"""
    import ctypes
    from types import SimpleNamespace

    from app import main as app_main

    monkeypatch.setattr(app_main, "sys", SimpleNamespace(platform="win32"))

    class _Boom:
        def __getattr__(self, name: str) -> object:
            raise OSError("shell32 unavailable")

    monkeypatch.setattr(ctypes, "windll", _Boom(), raising=False)

    assert app_main._set_app_user_model_id("UnifiedMedia.test") is False


def test_install_app_icon_skips_when_path_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """图标路径为空 → 直接跳过，不建 QIcon、不抛。"""
    from app import main as app_main

    monkeypatch.setattr(app_main, "app_icon_path", lambda: "")

    assert app_main._install_app_icon(object()) is False


# ---------------------------------------------------------------------------
# 5) ico 必须真的带多尺寸帧（任务栏/标题栏按 DPI 各取一帧）
# ---------------------------------------------------------------------------


def _ico_frame_sizes(path: Path) -> list[tuple[int, int]]:
    """直接读 ICO 目录表拿真实帧尺寸（不经过 PIL 的转码，1:1 对文件负责）。"""
    data = path.read_bytes()
    reserved, kind, count = struct.unpack_from("<HHH", data, 0)
    assert reserved == 0 and kind == 1, f"{path} 不是 ICO（reserved={reserved} type={kind}）"
    sizes = []
    for i in range(count):
        w, h = struct.unpack_from("<BB", data, 6 + i * 16)
        sizes.append((w or 256, h or 256))
    return sizes


def test_app_ico_contains_standard_sizes() -> None:
    """app.ico 必须含 16/24/32/48/64/128/256 全套帧。

    原来只有一帧 256×256：小尺寸全靠系统缩放，深色任务栏下圆角深色块与底色
    几乎同色（Rec.709 Δlum ≈ 2.2），轮廓看不出来。
    """
    path = Path(app_icon_path())
    assert path.is_file(), path

    assert _ico_frame_sizes(path) == [
        (16, 16),
        (24, 24),
        (32, 32),
        (48, 48),
        (64, 64),
        (128, 128),
        (256, 256),
    ]


def test_app_ico_small_frames_have_light_outline() -> None:
    """16/24 帧最外一圈必须是浅色描边（深色底上靠它认轮廓），且源帧 256 不动。

    判据：16/24 帧的边缘像素平均 Rec.709 亮度要明显高于深色底色 #202020
    （修前边缘就是 #1B1E24，Δlum 只有 2.2）。
    """
    path = Path(app_icon_path())
    data = path.read_bytes()
    count = struct.unpack_from("<H", data, 4)[0]
    for i in range(count):
        w, h, _c, _r, _p, _b, size, offset = struct.unpack_from("<BBBBHHII", data, 6 + i * 16)
        w = w or 256
        if w not in (16, 24):
            continue
        payload = data[offset:offset + size]
        assert payload[:8] != b"\x89PNG\r\n\x1a\n", "测试按 32bpp DIB 解码，帧编码变了要同步改这里"
        bw, bh = struct.unpack_from("<ii", payload, 4)
        bh //= 2
        (bit,) = struct.unpack_from("<H", payload, 14)
        assert bit == 32, bit
        xor = payload[40:40 + bw * bh * 4]
        stride = bw * 4
        rows = [xor[y * stride:(y + 1) * stride] for y in range(bh)]
        # 边缘 = 最外一圈不透明像素（alpha > 200）
        edge: list[tuple[int, int, int]] = []
        for y, row in enumerate(rows):
            for x in range(bw):
                b, g, r, a = row[x * 4:x * 4 + 4]
                if a <= 200:
                    continue
                if x in (0, bw - 1) or y in (0, bh - 1):
                    edge.append((r, g, b))
        assert edge, f"{w}px 帧没有不透明边缘像素"
        avg = tuple(sum(c[k] for c in edge) / len(edge) for k in range(3))
        luma = 0.2126 * avg[0] + 0.7152 * avg[1] + 0.0722 * avg[2]
        assert luma > 100, f"{w}px 帧边缘平均亮度只有 {luma:.1f}（#202020 底色是 32），描边没生效"


# ---------------------------------------------------------------------------
# 6) 默认不再往进程上设自定义 AUMID
# ---------------------------------------------------------------------------


def _stub_qt(monkeypatch: pytest.MonkeyPatch) -> type:
    """把 PySide6 三件套换成最小替身，让 ``create_application`` 能在无 Qt 环境跑。"""

    class _StubApp:
        created: list["_StubApp"] = []

        def __init__(self, argv: Any = None) -> None:
            self.argv = argv
            self.calls: list[tuple[str, Any]] = []
            _StubApp.created.append(self)

        @staticmethod
        def instance() -> None:
            return None

        def _record(self, name: str, value: Any) -> None:
            self.calls.append((name, value))

        def setApplicationName(self, v: Any) -> None:
            self._record("setApplicationName", v)

        def setApplicationDisplayName(self, v: Any) -> None:
            self._record("setApplicationDisplayName", v)

        def setOrganizationName(self, v: Any) -> None:
            self._record("setOrganizationName", v)

        def setApplicationVersion(self, v: Any) -> None:
            self._record("setApplicationVersion", v)

        def setQuitOnLastWindowClosed(self, v: Any) -> None:
            self._record("setQuitOnLastWindowClosed", v)

        def setWindowIcon(self, v: Any) -> None:
            self._record("setWindowIcon", v)

    class _StubGuiApp:
        @staticmethod
        def setHighDpiScaleFactorRoundingPolicy(policy: Any) -> None:
            return None

    qt_core = SimpleNamespace(
        Qt=SimpleNamespace(HighDpiScaleFactorRoundingPolicy=SimpleNamespace(PassThrough=1))
    )
    qt_gui = SimpleNamespace(QGuiApplication=_StubGuiApp, QIcon=lambda *a, **k: object())
    qt_widgets = SimpleNamespace(QApplication=_StubApp)

    monkeypatch.setitem(sys.modules, "PySide6.QtCore", qt_core)
    monkeypatch.setitem(sys.modules, "PySide6.QtGui", qt_gui)
    monkeypatch.setitem(sys.modules, "PySide6.QtWidgets", qt_widgets)
    return _StubApp


def test_custom_aumid_disabled_by_default() -> None:
    """默认不设自定义 AUMID（设了没人认领时任务栏会退回通用占位图标）。"""
    from app import main as app_main

    assert app_main.ENABLE_CUSTOM_APP_USER_MODEL_ID is False


def test_create_application_does_not_set_custom_aumid(monkeypatch: pytest.MonkeyPatch) -> None:
    """``create_application`` 默认**不**调 ``_set_app_user_model_id``。"""
    from app import main as app_main

    _stub_qt(monkeypatch)
    monkeypatch.setattr(app_main, "app_icon_path", lambda: "")
    called: list[str] = []
    monkeypatch.setattr(
        app_main, "_set_app_user_model_id", lambda app_id=app_main.APP_USER_MODEL_ID: called.append(app_id) or True
    )

    app_main.create_application([])

    assert called == [], f"默认不该设 AUMID，实际设了 {called}"


def test_create_application_sets_custom_aumid_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """开关打开时仍然会设——保证这条路径没有被改坏（不是把函数删了了事）。"""
    from app import main as app_main

    _stub_qt(monkeypatch)
    monkeypatch.setattr(app_main, "app_icon_path", lambda: "")
    monkeypatch.setattr(app_main, "ENABLE_CUSTOM_APP_USER_MODEL_ID", True)
    called: list[str] = []
    monkeypatch.setattr(
        app_main, "_set_app_user_model_id", lambda app_id=app_main.APP_USER_MODEL_ID: called.append(app_id) or True
    )

    app_main.create_application([])

    assert called == [app_main.APP_USER_MODEL_ID]
