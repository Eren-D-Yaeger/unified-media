"""1.6.0 版本号契约。

只钉两件事：``app.__version__`` 是 ``1.6.0`` 且永远是 ``X.Y.Z`` 形态；
任务栏分组 ID（``app.main.APP_USER_MODEL_ID``）里的版本段与它同源——
bump 版本时漏改 AUMID 会让新旧版本在任务栏上串组，这是**无声的**回归。
"""

from __future__ import annotations

import re

import pytest

from app import __version__

pytestmark = pytest.mark.unit


def test_version_is_1_6_0() -> None:
    assert __version__ == "1.6.0"


def test_version_is_semver() -> None:
    """打包脚本 / 发布页 / spec 都按 ``X.Y.Z`` 取版本，形态不能变。"""
    assert re.match(r"^\d+\.\d+\.\d+$", __version__), f"版本号不是 X.Y.Z：{__version__!r}"


def test_app_user_model_id_tracks_version() -> None:
    """任务栏分组 ID 的版本段必须跟上 ``__version__``。"""
    from app.main import APP_USER_MODEL_ID

    assert APP_USER_MODEL_ID.endswith("." + __version__), (
        f"AUMID={APP_USER_MODEL_ID!r} 与 __version__={__version__!r} 不一致"
    )
