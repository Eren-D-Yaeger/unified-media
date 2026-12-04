"""单元测试：事件总线（零 Qt 依赖）。"""

from __future__ import annotations

import threading

import pytest

from app.services.events.event_bus import (
    TOPIC_ERROR_RAISED,
    TOPIC_PROGRESS,
    TOPIC_STATUS_TEXT,
    WILDCARD,
    EventBus,
)

pytestmark = pytest.mark.unit


def test_subscribe_and_publish() -> None:
    bus = EventBus()
    seen: list[tuple[str, object]] = []

    bus.subscribe("demo.topic", lambda topic, payload: seen.append((topic, payload)))
    delivered = bus.publish("demo.topic", {"value": 42})

    assert delivered == 1
    assert seen == [("demo.topic", {"value": 42})]


def test_publish_without_subscribers_returns_zero() -> None:
    bus = EventBus()
    assert bus.publish("nobody.listens", "x") == 0


def test_unsubscribe_stops_delivery() -> None:
    bus = EventBus()
    seen: list[str] = []
    subscription = bus.subscribe("t", lambda _topic, payload: seen.append(str(payload)))

    bus.publish("t", "first")
    assert bus.unsubscribe(subscription) is True
    bus.publish("t", "second")

    assert seen == ["first"]
    assert bus.unsubscribe(subscription) is False  # 重复退订安全


def test_wildcard_receives_everything() -> None:
    bus = EventBus()
    topics: list[str] = []
    bus.subscribe(WILDCARD, lambda topic, _payload: topics.append(topic))

    bus.publish(TOPIC_STATUS_TEXT, "就绪")
    bus.publish(TOPIC_PROGRESS, 42)

    assert topics == [TOPIC_STATUS_TEXT, TOPIC_PROGRESS]


def test_callback_exception_is_isolated() -> None:
    """一个坏订阅者不能阻断其它订阅者。"""
    bus = EventBus()
    seen: list[str] = []

    def boom(_topic: str, _payload: object) -> None:
        raise RuntimeError("订阅者炸了")

    bus.subscribe("t", boom)
    bus.subscribe("t", lambda _topic, payload: seen.append(str(payload)))

    delivered = bus.publish("t", "ok")

    assert delivered == 1, "只有成功的那个回调计入投递数"
    assert seen == ["ok"]


def test_subscribe_requires_callable() -> None:
    bus = EventBus()
    with pytest.raises(TypeError):
        bus.subscribe("t", "not callable")  # type: ignore[arg-type]


def test_subscriber_counts_and_topics() -> None:
    bus = EventBus()
    bus.subscribe("a", lambda *_: None)
    bus.subscribe("a", lambda *_: None)
    bus.subscribe("b", lambda *_: None)

    assert bus.subscriber_count("a") == 2
    assert bus.subscriber_count() == 3
    assert bus.topics() == ("a", "b")

    bus.clear()
    assert bus.subscriber_count() == 0


def test_thread_safety_of_publish() -> None:
    """多线程发布不丢事件、不崩。"""
    bus = EventBus()
    counter = {"value": 0}
    lock = threading.Lock()

    def on_event(_topic: str, _payload: object) -> None:
        with lock:
            counter["value"] += 1

    bus.subscribe("t", on_event)

    threads = [threading.Thread(target=lambda: [bus.publish("t", 1) for _ in range(50)]) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert counter["value"] == 200


def test_error_report_roundtrip_through_bus() -> None:
    """错误报告能原样经总线传给订阅者。"""
    from app.models.errors import ErrorReport

    bus = EventBus()
    received: list[ErrorReport] = []
    bus.subscribe(TOPIC_ERROR_RAISED, lambda _topic, payload: received.append(payload))

    report = ErrorReport.from_exception(ValueError("测试异常"), source="unit")
    bus.publish(TOPIC_ERROR_RAISED, report)

    assert len(received) == 1
    assert "测试异常" in received[0].summary
    assert "ValueError" in received[0].details
    assert received[0].source == "unit"


def test_services_layer_has_no_qt_imports() -> None:
    """硬约束：app/services/** 不得出现 PySide6/shiboken6 导入。

    QA S5：只匹配行首字符串会漏掉 `if TYPE_CHECKING:` 块、`importlib.import_module("PySide6...")`
    这类动态导入。这里改成 **AST 扫描**：
    - 遍历 `Import` / `ImportFrom` 节点（含 TYPE_CHECKING 块内的静态导入）；
    - 额外检查字符串常量里出现的 `PySide6` / `shiboken6`（动态 import 的常见写法）。
    """
    import ast
    from pathlib import Path

    FORBIDDEN = ("PySide6", "shiboken6")
    services_root = Path(__file__).resolve().parents[2] / "app" / "services"
    offenders: list[str] = []

    for path in services_root.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        relative = path.relative_to(services_root).as_posix()
        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as exc:  # 语法错误的模块本身就该被发现
            offenders.append(f"{relative}: SyntaxError {exc}")
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in FORBIDDEN:
                        offenders.append(f"{relative}:{node.lineno} import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if module.split(".")[0] in FORBIDDEN:
                    offenders.append(f"{relative}:{node.lineno} from {module} import ...")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                value = node.value
                if any(f"import_module(\"{name}" in value.replace("'", '"') for name in FORBIDDEN):
                    offenders.append(f"{relative}:{node.lineno} 动态导入字符串 {value[:40]!r}")

    assert offenders == [], f"服务层出现 Qt 依赖：{offenders}"
