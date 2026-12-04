# 迁移来源：LocalSpeedPlayer/src/local_speed_player/utils/win_focus.py
# 迁移方式：原样搬用（仅改写包内相对导入），算法、参数与注释均未改动；改动点见各函数上方 [迁移] 标注。
# 上游项目：<PROJECT_ROOT>_reference\LocalSpeedPlayer（只读参考）

"""Windows 窗口焦点辅助。

背景（重要技术决策，见 DECISIONS.md D-006）：
mpv 通过 ``--wid`` 嵌入后会在主窗口内创建自己的子窗口。若该子窗口抢走
键盘焦点，Qt 就收不到按键。实测（2026-10-09，mpv 0.41 + PySide6 6.12）：

1. 只要给 mpv 设置 ``input-vo-keyboard=no``（本项目已设置），
   点击视频区域不会让 mpv 的子窗口获得焦点，Qt 能正常收到按键；
2. 曾尝试注册 ``QAbstractNativeEventFilter`` 全局拦截按键，但 PySide6 中
   返回值 ``(True, 0)`` 不能可靠地阻止 Qt 继续翻译该消息，导致
   同一个按键被"原生过滤器 + keyPressEvent"处理两次（例如按 M 会
   静音又立刻取消静音）。因此该方案已废弃。

现在的做法：统一由 ``MainWindow.keyPressEvent`` 处理快捷键，
并在点击视频区域后用本模块把焦点强制拉回主窗口。
"""
from __future__ import annotations

import sys

from .logging_util import get_logger

logger = get_logger("win_focus")


def force_focus_to_window(hwnd: int) -> None:
    """把键盘焦点强制拉回指定窗口（点击视频区域或切换全屏后调用）。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.user32.SetFocus(hwnd)
    except Exception as exc:  # noqa: BLE001
        logger.debug("SetFocus 失败: %s", exc)
