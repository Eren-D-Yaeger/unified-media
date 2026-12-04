"""旧项目适配层：从 LocalSpeedPlayer / youtube-batch-downloader 迁移的代码。

这一层是**唯一允许**同时接触旧算法与 Qt 的地方（用于把回调桥接成 Qt 信号）。
迁移来的文件必须在顶部注明来源路径与原始行数。
"""

from __future__ import annotations

__all__: list[str] = []
