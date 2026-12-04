"""页面路由：懒创建 + 单一实例 + 别名（同页多视图）。

设计目标（V1 验收）：
1. 页面**懒创建**——第一次导航到某键时才构造；
2. 页面**永不重建**——``created_keys()`` 可证明整个生命周期内每个键只创建一次；
3. 支持**别名路由**：``player`` / ``downloader`` 复用 ``workbench`` 这一个页面实例，
   只切换该页面的 focus 模式。这样播放器与下载器对象全局唯一，
   切换导航既不会重建页面，也不会打断播放/下载。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QStackedWidget, QWidget

PageFactory = Callable[[], QWidget]


@dataclass(frozen=True)
class Route:
    """一条导航路由。

    Args:
        key: 路由键（导航项 UserRole 用它）。
        title: 导航显示名（中文）。
        glyph: 导航前缀符号。
        description: 顶部/提示用的一句话说明。
        factory: 构造页面的工厂；``None`` 表示这是别名路由。
        target: 别名指向的真实路由键。
        mode: 到达后调用的页面模式（例如 workbench 的 ``both``/``player``）。
    """

    key: str
    title: str
    glyph: str = ""
    description: str = ""
    factory: PageFactory | None = None
    target: str | None = None
    mode: str | None = None
    order: int = field(default=0, compare=False)

    @property
    def is_alias(self) -> bool:
        return self.target is not None


class PageRouter(QObject):
    """把路由键映射到 QStackedWidget 里的页面。"""

    page_changed = Signal(str)  # 当前路由键
    page_created = Signal(str)  # 新页面被构造（用于日志/测试）

    def __init__(self, stack: QStackedWidget, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._logger = logging.getLogger("unifiedmedia.ui.router")
        self._stack = stack
        self._routes: dict[str, Route] = {}
        self._order: list[str] = []
        self._pages: dict[str, QWidget] = {}
        self._created: list[str] = []
        self._current_key: str = ""

    # ---- 注册 -----------------------------------------------------------
    def register(self, route: Route) -> Route:
        if route.key in self._routes:
            raise ValueError(f"路由键重复：{route.key}")
        if route.factory is None and route.target is None:
            raise ValueError(f"路由 {route.key} 既没有 factory 也没有 target")
        if not route.is_alias:
            for existing in self._routes.values():
                if existing.target == route.key and existing.key == route.key:
                    raise ValueError(f"路由键不能同时是页面和别名：{route.key}")
        self._routes[route.key] = route
        if route.key not in self._order:
            self._order.append(route.key)
        return route

    def register_all(self, routes: "list[Route] | tuple[Route, ...]") -> None:
        for route in routes:
            self.register(route)

    # ---- 查询 -----------------------------------------------------------
    @property
    def current_key(self) -> str:
        return self._current_key

    def current_page(self) -> QWidget | None:
        return self._stack.currentWidget()

    def routes(self) -> list[Route]:
        return [self._routes[key] for key in self._order]

    def route(self, key: str) -> Route:
        try:
            return self._routes[key]
        except KeyError as exc:
            raise KeyError(f"未知路由：{key}（已注册：{', '.join(self._order)}）") from exc

    def created_keys(self) -> list[str]:
        """按创建顺序返回真实页面键（不含别名）。"""
        return list(self._created)

    def page(self, key: str | None = None) -> QWidget | None:
        """返回已创建的页面；``key`` 可为别名（解析到目标页）。"""
        if key is None:
            return self._pages.get(self._current_key)
        route = self.route(key)
        return self._pages.get(route.target or route.key)

    # ---- 导航 -----------------------------------------------------------
    def resolve(self, key: str) -> Route:
        route = self.route(key)
        if not route.is_alias:
            return route
        return self.route(route.target or key)

    def navigate(self, key: str) -> QWidget:
        """切换到路由对应的页面（必要时创建），返回该页面实例。"""
        route = self.route(key)
        real_route = self.resolve(key)
        page = self._ensure_page(real_route)
        self._stack.setCurrentWidget(page)

        mode = route.mode
        if mode is None and real_route.mode is not None and route is real_route:
            mode = real_route.mode
        if mode is not None and hasattr(page, "set_focus_mode"):
            page.set_focus_mode(mode)  # type: ignore[attr-defined]

        self._current_key = key
        self.page_changed.emit(key)
        return page

    def _ensure_page(self, route: Route) -> QWidget:
        cached = self._pages.get(route.key)
        if cached is not None:
            return cached
        if route.factory is None:  # pragma: no cover - register() 已保证
            raise ValueError(f"路由 {route.key} 缺少工厂")
        page = route.factory()
        self._stack.addWidget(page)
        self._pages[route.key] = page
        self._created.append(route.key)
        self._logger.debug("页面已创建：%s", route.key)
        self.page_created.emit(route.key)
        return page
