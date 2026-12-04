"""Qt 界面层：主壳、页面、通用控件、主题。

约束：界面层不得包含业务逻辑——不做 subprocess、不解析文件、不拼 yt-dlp 参数，
一律通过 ``app.services`` 暴露的接口完成工作。
"""

from __future__ import annotations

__all__: list[str] = []
