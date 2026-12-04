"""``FallbackBackend`` 单测：失败自动降级 + **隐私单调** + **重试优先于降级**。

全部用假后端，不联网、不加载模型、不用真 Key。

三条铁律各自的锁：

* **重试优先**：首选第一次全失败、第二次成功 → 一次都不降级（``backup.call_count == 0``）；
* **隐私单调**：``allow_online_from_local=False`` 时本地后端失败**不会**调用在线替身
  （``api.call_count == 0``），只有显式打开才允许；
* **只认技术失败**：``last_failed_indices`` 缺席 = 全部成功，所以"译文 == 原文"
  （``2024 → 2024``）绝不被当成失败 —— 这条最容易写错，单列一个用例。
"""

from __future__ import annotations

import pytest

from app.services.player.translate_backend import (
    TranslateAvailability,
    TranslateBackend,
    FallbackBackend,
)

pytestmark = pytest.mark.unit


class FakeBackend:
    """可控假后端：能模拟成功 / 技术失败 / 抛异常 / 不做失败上报。

    Args:
        name: 后端名（``argos`` / ``opus`` / ``api`` …，隐私判定只看它）。
        always_fail: 永远把这批条目都当技术失败（返回原文 + 报下标）。
        fail_calls: 前 N 次调用全部失败，之后成功（用来验"重试优先"）。
        fail_indices: 这几条永远技术失败（每次调用的入参下标）。
        echo: 原样返回输入（模拟"没翻译"），用于验"不按译文==原文判失败"。
        no_signal: **不提供** ``last_failed_indices`` 属性（= 全部成功）。
        raises: 每次调用都抛异常。
    """

    def __init__(
        self,
        name: str = "fake",
        *,
        available: bool = True,
        reason: str = "",
        always_fail: bool = False,
        fail_calls: int = 0,
        fail_indices: tuple[int, ...] | set[int] = (),
        echo: bool = False,
        no_signal: bool = False,
        raises: bool = False,
    ) -> None:
        self.name = name
        self._available = available
        self._reason = reason
        self._always_fail = always_fail
        self._fail_calls = fail_calls
        self._fail_indices = set(fail_indices)
        self._echo = echo
        self._no_signal = no_signal
        self._raises = raises
        self.calls: list[list[str]] = []
        self.call_count = 0
        self.last_failed_indices: set[int] = set()

    def probe(self, src: str = "zh", dst: str = "en") -> TranslateAvailability:
        return TranslateAvailability(self.name, self._available, self._reason)

    def translate(
        self,
        texts,
        src: str = "zh",
        dst: str = "en",
    ) -> list[str]:
        items = list(texts)
        self.calls.append(items)
        self.call_count += 1
        if self._raises:
            raise RuntimeError(f"{self.name} 炸了")
        fail_all = self._always_fail or self.call_count <= self._fail_calls
        results: list[str] = []
        failed: set[int] = set()
        for index, item in enumerate(items):
            if fail_all or index in self._fail_indices:
                results.append(str(item))  # 真后端的做法：失败保留原文
                failed.add(index)
            elif self._echo:
                results.append(str(item))
            else:
                results.append(f"[{self.name}] {item}")
        if not self._no_signal:
            self.last_failed_indices = failed
        return results


# ---------------------------------------------------------------------------
# 1. 只降级"技术失败"的那几条
# ---------------------------------------------------------------------------
def test_only_failed_item_goes_to_backup() -> None:
    """首选报 ``last_failed_indices={0}`` → 只有第 0 条走备选，其余用首选。"""
    primary = FakeBackend("argos", fail_indices={0})
    backup = FakeBackend("opus")
    chain = FallbackBackend([primary, backup])

    result = chain.translate(["one", "two", "three"], src="en", dst="zh")

    assert result == ["[opus] one", "[argos] two", "[argos] three"]
    # 备选只收到"那一条"，不是整批
    assert backup.calls == [["one"]]
    assert chain.last_fallback == {"opus": 1}


def test_last_fallback_counts_are_reset_between_calls() -> None:
    """``last_fallback`` 每次 translate 前清空（否则 UI 会累加成假数字）。"""
    primary = FakeBackend("argos", fail_indices={0})
    backup = FakeBackend("opus")
    chain = FallbackBackend([primary, backup])

    chain.translate(["one", "two"])
    assert chain.last_fallback == {"opus": 1}

    # 第二次让首选全部成功：primary 成功时不需要降级
    primary._fail_indices = set()
    chain.translate(["three", "four"])
    assert chain.last_fallback == {}


# ---------------------------------------------------------------------------
# 2. 重试优先于降级
# ---------------------------------------------------------------------------
def test_retry_before_fallback() -> None:
    """首选第一次失败、重试成功 → **不降级**（备选一次都不该被调用）。"""
    primary = FakeBackend("argos", fail_calls=1)
    backup = FakeBackend("opus")
    chain = FallbackBackend([primary, backup])

    result = chain.translate(["one", "two"])

    assert result == ["[argos] one", "[argos] two"]
    assert primary.call_count == 2, "首发 + 重试 1 次"
    assert backup.call_count == 0, "重试成功了就不该降级"
    assert chain.last_fallback == {}


def test_downgrade_only_after_retry_also_fails() -> None:
    """首选两次都失败才降级（首发 + 重试 + 备选 = 各 2 次 / 1 次）。"""
    primary = FakeBackend("argos", always_fail=True)
    backup = FakeBackend("opus")
    chain = FallbackBackend([primary, backup])

    result = chain.translate(["one"])

    assert result == ["[opus] one"]
    assert primary.call_count == 2
    assert backup.call_count == 1


# ---------------------------------------------------------------------------
# 3. 隐私单调：本地失败后不许改用在线 API
# ---------------------------------------------------------------------------
def test_privacy_monotonic_blocks_online_after_local_failure() -> None:
    """``allow_online_from_local=False``（默认）：本地失败后**不**调用在线替身。"""
    local = FakeBackend("argos", always_fail=True)
    api = FakeBackend("api")
    chain = FallbackBackend([local, api], allow_online_from_local=False)

    result = chain.translate(["one", "two"])

    assert api.call_count == 0, "默认绝不因为本地失败就把字幕全文发到网上"
    assert result == ["one", "two"], "剩余条目按失败处理 → 原文"
    assert "隐私单调" in chain.last_errors.get("api", "")


def test_privacy_allows_online_when_explicitly_enabled() -> None:
    """显式打开 ``allow_online_from_local=True`` 才允许降级到在线 API。"""
    local = FakeBackend("argos", always_fail=True)
    api = FakeBackend("api")
    chain = FallbackBackend([local, api], allow_online_from_local=True)

    result = chain.translate(["one", "two"])

    assert api.call_count == 1
    assert result == ["[api] one", "[api] two"]
    assert chain.last_fallback == {"api": 2}


def test_online_to_local_downgrade_is_always_allowed() -> None:
    """``api → opus → argos`` 方向（上线→本地）与隐私开关无关，永远允许。"""
    api = FakeBackend("api", always_fail=True)
    local = FakeBackend("argos")
    chain = FallbackBackend([api, local], allow_online_from_local=False)

    result = chain.translate(["one"])

    assert result == ["[argos] one"]
    assert chain.last_fallback == {"argos": 1}


# ---------------------------------------------------------------------------
# 4. 全链失败 / 空输入 / 契约
# ---------------------------------------------------------------------------
def test_whole_chain_failure_returns_original_texts() -> None:
    first = FakeBackend("argos", always_fail=True)
    second = FakeBackend("opus", always_fail=True)
    chain = FallbackBackend([first, second])

    result = chain.translate(["a", "b", "c"])

    assert result == ["a", "b", "c"], "整条链都失败 → 对应条目返回原文"
    assert len(result) == 3
    assert chain.last_failed_indices == {0, 1, 2}


def test_backend_exception_never_escapes() -> None:
    """后端直接抛异常也不许冒泡（流水线靠返回值判定失败）。"""
    boom = FakeBackend("argos", raises=True)
    backup = FakeBackend("opus")
    chain = FallbackBackend([boom, backup])

    result = chain.translate(["a", "b"])

    assert result == ["[opus] a", "[opus] b"]
    assert "RuntimeError" in chain.last_errors.get("argos", "")


def test_empty_input_returns_empty_list() -> None:
    chain = FallbackBackend([FakeBackend("argos")])
    assert chain.translate([]) == []


def test_empty_chain_returns_original() -> None:
    chain = FallbackBackend([])
    assert chain.translate(["a"]) == ["a"]
    assert chain.probe().available is False


def test_name_is_fallback() -> None:
    assert FallbackBackend([FakeBackend("argos")]).name == "fallback"


def test_satisfies_backend_protocol() -> None:
    chain = FallbackBackend([FakeBackend("argos")])
    assert isinstance(chain, TranslateBackend)


# ---------------------------------------------------------------------------
# 5. 只按技术失败降级（绝不用"译文 == 原文"判断）
# ---------------------------------------------------------------------------
def test_missing_failed_indices_means_all_success() -> None:
    """没有 ``last_failed_indices`` 属性 = 全部成功，哪怕译文与原文一模一样。"""
    primary = FakeBackend("argos", echo=True, no_signal=True)
    backup = FakeBackend("opus")
    chain = FallbackBackend([primary, backup])

    result = chain.translate(["2024", "5.0"])

    assert backup.call_count == 0, "2024→2024 是正常译文，不能判失败"
    assert result == ["2024", "5.0"]
    assert chain.last_fallback == {}


def test_numeric_identity_is_not_a_failure_even_with_signal() -> None:
    """报了 ``last_failed_indices`` 但不含该下标时，译文等于原文也算成功。"""
    primary = FakeBackend("argos", echo=True)
    backup = FakeBackend("opus")
    chain = FallbackBackend([primary, backup])

    result = chain.translate(["2024", "hello"])

    assert backup.call_count == 0
    assert result == ["2024", "hello"]


# ---------------------------------------------------------------------------
# 6. probe：链上第一个可用
# ---------------------------------------------------------------------------
def test_probe_returns_first_available_backend() -> None:
    first = FakeBackend("argos", available=False, reason="缺模型")
    second = FakeBackend("opus", available=True, reason="可用")
    chain = FallbackBackend([first, second])

    availability = chain.probe()

    assert availability.available is True
    assert availability.backend == "opus"


def test_probe_all_unavailable_explains_each_reason() -> None:
    chain = FallbackBackend([
        FakeBackend("argos", available=False, reason="缺模型"),
        FakeBackend("opus", available=False, reason="缺依赖"),
    ])

    availability = chain.probe()

    assert availability.available is False
    assert "缺模型" in availability.reason
    assert "缺依赖" in availability.reason


def test_probe_survives_backend_probe_exception() -> None:
    class Exploding(FakeBackend):
        def probe(self, src: str = "zh", dst: str = "en") -> TranslateAvailability:
            raise RuntimeError("探测炸了")

    chain = FallbackBackend([Exploding("argos"), FakeBackend("opus", available=True)])

    availability = chain.probe()
    assert availability.available is True
    assert availability.backend == "opus"
