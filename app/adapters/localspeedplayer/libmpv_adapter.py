# 迁移来源：LocalSpeedPlayer/src/local_speed_player/adapters/libmpv_adapter.py
# 迁移方式：原样搬用（仅改写包内相对导入），算法、参数与注释均未改动；改动点见各函数上方 [迁移] 标注。
# 上游项目：<PROJECT_ROOT>_reference\LocalSpeedPlayer（只读参考）

"""libmpv 播放引擎适配层。

职责：
- 通过 python-mpv 调用 libmpv（C API 绑定），不自行实现任何解码逻辑；
- 把 mpv 的属性/命令封装成 PlaybackEngine 接口；
- 只读取属性/发送命令，不让 mpv 的事件线程直接触碰 Qt 控件
  （UI 刷新由 PlayerController 的定时器在主线程拉取，天然线程安全）。

倍速使用 mpv 原生 `speed` 属性（由内核处理时钟与音画同步），
不做任何手工跳帧模拟。
"""
from __future__ import annotations

import time
from typing import Any

from .player_config import SUB_OSD_SPACE_H, SUB_OSD_SPACE_W
from .playback_engine import PlaybackEngine, PlaybackState
from .speed import clamp_speed, from_units, to_units
from . import mpv_locator
from .logging_util import get_logger

logger = get_logger("libmpv")

# 这些名字在 mpv 中主要通过 "选项" 命名空间读写（运行期属性可能不存在）
_OPTION_NAMES = frozenset(
    {
        "idle",
        "keep-open",
        "osc",
        "input-default-bindings",
        "input-vo-keyboard",
        "ytdl",
        "hwdec",
        "audio-pitch-correction",
        "demuxer-max-bytes",
        "demuxer-readahead-secs",
        "sub-auto",
        "sub-codepage",
    }
)


class LibMpvError(RuntimeError):
    """libmpv 初始化或调用失败。"""


class LibMpvAdapter(PlaybackEngine):
    """基于 libmpv 的播放引擎实现。"""

    def __init__(self, hwdec: str = "auto-safe", pitch_correction: bool = True) -> None:
        self._mpv: Any = None
        self._wid: int | None = None
        self._available = False
        self._lib_path: str | None = None
        self._current_path: str | None = None
        self._loading_since: float | None = None
        self._last_error: str | None = None
        self._hwdec_requested = hwdec
        self._pitch_correction = pitch_correction
        # AI 实时字幕覆盖层的缓存样式（随视频高度变化而重算）
        self._overlay_style_height = -1
        self._overlay_style_text = ""
        self._mpv_log_buffer: list[str] = []
        self._render_ready = False
        # 由本程序显式添加的外挂字幕（用于去重与清理）
        self._external_subs: list[str] = []

    # ------------------------------------------------------------------ 生命周期
    def initialize(self, wid: int | None = None) -> None:
        if self._available and self._mpv is not None:
            if wid is not None:
                self._wid = wid
                try:
                    self._mpv.wid = wid
                except Exception as exc:  # noqa: BLE001
                    logger.debug("更新 wid 失败: %s", exc)
            return

        lib = mpv_locator.prepare_dll_search_path()
        self._lib_path = str(lib) if lib else None

        try:
            import mpv  # noqa: PLC0415 - 延迟导入，先保证 DLL 搜索路径已就绪
        except Exception as exc:  # noqa: BLE001
            raise LibMpvError(f"无法导入 python-mpv 绑定: {exc}") from exc

        self._wid = wid
        options: dict[str, Any] = dict(
            idle="yes",
            keep_open="yes",
            osc=False,
            input_default_bindings=False,
            input_vo_keyboard=False,
            ytdl=False,
            hwdec=self._hwdec_requested,
            audio_pitch_correction=self._pitch_correction,
            # 字幕：关闭 mpv 自带的自动外挂加载，改由本程序显式发现并 sub-add，
            # 这样"同目录同名字幕"的匹配规则、去重与编码处理都在我们掌控内。
            sub_auto="no",
            sub_visibility=True,
            volume=100,
            mute=False,
            log_handler=self._on_mpv_log,
            loglevel="error",
            # 提高 seek 与变速时的响应性
            demuxer_max_bytes="1500MiB",
            demuxer_readahead_secs="240",
        )
        if wid is not None:
            options["wid"] = int(wid)
        else:
            options["vo"] = "null"
            options["ao"] = "null"

        try:
            self._mpv = mpv.MPV(**options)
        except Exception as exc:  # noqa: BLE001
            raise LibMpvError(f"libmpv 初始化失败: {exc}") from exc

        self._available = True
        logger.info("libmpv 初始化成功: %s", self.backend_name)

    def shutdown(self) -> None:
        if self._mpv is not None:
            try:
                self._mpv.terminate()
            except Exception as exc:  # noqa: BLE001
                logger.debug("终止 mpv 时出错: %s", exc)
        self._mpv = None
        self._available = False

    @property
    def available(self) -> bool:
        return self._available and self._mpv is not None

    @property
    def backend_name(self) -> str:
        version = ""
        if self._mpv is not None:
            try:
                version = str(self._mpv.mpv_version or "")
            except Exception:  # noqa: BLE001
                version = ""
        return f"mpv/{version}" if version else "mpv"

    @property
    def lib_path(self) -> str | None:
        return self._lib_path

    # ------------------------------------------------------------------ mpv 日志
    def _on_mpv_log(self, level: str, prefix: str, text: str) -> None:
        try:
            level_l = (level or "").lower()
            msg = f"[{prefix}] {text}".strip()
            self._mpv_log_buffer.append(msg)
            if len(self._mpv_log_buffer) > 200:
                del self._mpv_log_buffer[:100]
            if level_l in ("error", "fatal"):
                self._last_error = msg
                logger.error("mpv: %s", msg)
            elif level_l == "warn":
                logger.warning("mpv: %s", msg)
            else:
                logger.debug("mpv: %s", msg)
        except Exception:  # noqa: BLE001 - 日志回调里绝不能再抛异常
            pass

    def get_last_error(self) -> str | None:
        return self._last_error

    def clear_last_error(self) -> None:
        self._last_error = None

    def _set(self, prop: str, value: Any) -> None:
        """设置 mpv 属性/选项。

        注意：python-mpv 的 ``player[name]`` 访问的是 ``options/<name>``，
        而运行期状态属性必须走 ``_set_property``。这里按属性性质选择顺序，
        并在第一个命名空间失败时自动回退到另一个。
        """
        if self._mpv is None:
            return
        if prop in _OPTION_NAMES:
            order = ("options/" + prop, prop)
        else:
            order = (prop, "options/" + prop)
        for name in order:
            try:
                self._mpv._set_property(name, value)
                return
            except Exception as exc:  # noqa: BLE001
                logger.debug("设置 %s=%r 失败(%s): %s", name, value, name, exc)

    def _get(self, prop: str, default: Any = None) -> Any:
        """读取 mpv 运行期属性（失败时回退到选项命名空间）。"""
        if self._mpv is None:
            return default
        if prop in _OPTION_NAMES:
            order = ("options/" + prop, prop)
        else:
            order = (prop, "options/" + prop)
        for name in order:
            try:
                value = self._mpv._get_property(name)
                if value is not None:
                    return value
            except Exception:  # noqa: BLE001 - 属性不存在属正常情况
                continue
        return default

    # ------------------------------------------------------------------ 加载与控制
    def load(self, path: str) -> None:
        if not self.available:
            raise LibMpvError("播放内核未初始化")
        self._current_path = path
        self._loading_since = time.time()
        self._last_error = None
        self._mpv_log_buffer.clear()
        # 换文件后 mpv 会丢弃上一部影片的字幕轨，这里同步清空我们自己的记录
        self._external_subs.clear()
        try:
            self._mpv.command("loadfile", path, "replace")
        except Exception as exc:  # noqa: BLE001
            raise LibMpvError(f"无法打开文件: {path} ({exc})") from exc

    def play(self) -> None:
        self._set("pause", False)

    def pause(self) -> None:
        self._set("pause", True)

    def toggle_pause(self) -> None:
        try:
            self._set("pause", not bool(self._get("pause", False)))
        except Exception as exc:  # noqa: BLE001
            logger.debug("切换暂停失败: %s", exc)

    def stop(self) -> None:
        try:
            if self._mpv is not None:
                self._mpv.command("stop")
        except Exception as exc:  # noqa: BLE001
            logger.debug("停止失败: %s", exc)
        self._current_path = None

    def seek_absolute(self, seconds: float) -> None:
        try:
            if self._mpv is not None:
                self._mpv.command("seek", float(seconds), "absolute")
        except Exception as exc:  # noqa: BLE001
            logger.debug("绝对跳转失败: %s", exc)

    def seek_relative(self, offset_seconds: float) -> None:
        try:
            if self._mpv is not None:
                self._mpv.command("seek", float(offset_seconds), "relative")
        except Exception as exc:  # noqa: BLE001
            logger.debug("相对跳转失败: %s", exc)

    # ------------------------------------------------------------------ 状态读取
    def get_position(self) -> float | None:
        v = self._get("time-pos", None)
        return float(v) if isinstance(v, (int, float)) else None

    def get_duration(self) -> float | None:
        v = self._get("duration", None)
        return float(v) if isinstance(v, (int, float)) else None

    def is_paused(self) -> bool:
        return bool(self._get("pause", True))

    def is_eof_reached(self) -> bool:
        return bool(self._get("eof-reached", False))

    def is_idle(self) -> bool:
        # idle-active 为 True 表示当前没有加载任何文件
        return bool(self._get("idle-active", True))

    def get_state(self) -> PlaybackState:
        if self._current_path is None:
            return PlaybackState.IDLE
        if self.is_eof_reached():
            return PlaybackState.ENDED
        pos = self.get_position()
        if pos is None:
            if self._loading_since is not None and (time.time() - self._loading_since) > 20:
                return PlaybackState.ERROR
            return PlaybackState.LOADING
        return PlaybackState.PAUSED if self.is_paused() else PlaybackState.PLAYING

    @property
    def current_path(self) -> str | None:
        return self._current_path

    @property
    def is_video_configured(self) -> bool:
        """视频输出是否已经配置好（可以显示画面）。"""
        return bool(self._get("vo-configured", False))

    # ------------------------------------------------------------------ 倍速
    def set_speed(self, speed: float) -> float:
        """设置倍速并读回内核实际值。"""
        target = clamp_speed(speed)
        self._set("speed", target)
        actual = self.get_speed()
        logger.info("倍速请求 %.2f，内核读回 %.2f", target, actual)
        return actual

    def get_speed(self) -> float:
        v = self._get("speed", 1.0)
        try:
            return float(v)
        except (TypeError, ValueError):
            return 1.0

    def set_pitch_correction(self, enabled: bool) -> None:
        self._pitch_correction = bool(enabled)
        self._set("audio-pitch-correction", bool(enabled))

    def get_pitch_correction(self) -> bool:
        v = self._get("audio-pitch-correction", self._pitch_correction)
        return bool(v)

    # ------------------------------------------------------------------ 音量
    def set_volume(self, volume: float) -> None:
        self._set("volume", max(0.0, min(100.0, float(volume))))

    def get_volume(self) -> float:
        v = self._get("volume", 100.0)
        try:
            return float(v)
        except (TypeError, ValueError):
            return 100.0

    def set_mute(self, muted: bool) -> None:
        self._set("mute", bool(muted))

    def get_mute(self) -> bool:
        return bool(self._get("mute", False))

    # ------------------------------------------------------------------ 字幕
    def add_subtitle(
        self,
        path: str,
        select: bool = True,
        title: str | None = None,
        lang: str | None = None,
    ) -> bool:
        """添加外挂字幕文件（srt/ass/ssa/sub/vtt）。

        ``select=True`` 立即选中该轨；``select=False`` 走 mpv 的 ``auto``
        策略（在没有已选字幕时才自动选中），因此不会抢走用户的选择。
        ``title`` / ``lang`` 用于在轨道列表里显示可读名称与语言。
        """
        try:
            if self._mpv is None:
                return False
            self._mpv.sub_add(path, "select" if select else "auto", title, lang)
            if path not in self._external_subs:
                self._external_subs.append(path)
            logger.info("已加载外挂字幕: %s", title or path)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("加载字幕失败 %s: %s", path, exc)
            return False

    @property
    def external_subtitles(self) -> list[str]:
        """本程序显式添加过的外挂字幕路径（只读副本）。"""
        return list(self._external_subs)

    def set_subtitle_visibility(self, visible: bool) -> None:
        self._set("sub-visibility", bool(visible))

    def get_subtitle_visibility(self) -> bool:
        return bool(self._get("sub-visibility", True))

    def get_subtitle_tracks(self) -> list[dict]:
        tracks = self._get("track-list", []) or []
        result = []
        for t in tracks:
            if t.get("type") != "sub":
                continue
            track_id = t.get("id")
            result.append(
                {
                    "id": track_id,
                    "title": t.get("title") or t.get("lang") or f"字幕 {track_id}",
                    "lang": t.get("lang"),
                    "external": bool(t.get("external", False)),
                    "filename": t.get("external-filename"),
                    "codec": t.get("codec"),
                    "selected": bool(t.get("selected", False)),
                }
            )
        return result

    def get_current_subtitle_track(self):
        """返回当前**真正选中**的字幕轨 id；没有选中则返回 None。

        为什么不直接读 ``sid``：mpv 的 ``sid`` 默认值是字符串 ``"auto"``，
        它表示"按语言偏好自动挑一条"，在没有任何轨道被选中时它**依然**是
        ``"auto"``。若把它当成"已选中"，就会出现"明明没字幕却认为有字幕"，
        以及"程序不敢自动选轨"的问题（V1.1 实测踩到）。
        因此这里以 ``track-list`` 里 ``selected=True`` 的轨道为准。
        """
        try:
            for t in self.get_subtitle_tracks():
                if t.get("selected"):
                    return t.get("id")
        except Exception:  # noqa: BLE001
            pass
        return None

    def set_subtitle_track(self, track_id: str | int | None) -> None:
        """选中字幕轨；``None``/``"no"`` 表示关闭字幕，``"auto"`` 交回自动策略。"""
        if track_id is None:
            self._set("sid", "no")
            return
        if isinstance(track_id, str) and track_id.strip().lower() in ("no", "none", ""):
            self._set("sid", "no")
            return
        self._set("sid", track_id)

    def get_subtitle_delay(self) -> float:
        try:
            return float(self._get("sub-delay", 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def set_subtitle_delay(self, seconds: float) -> float:
        self._set("sub-delay", round(float(seconds), 3))
        return self.get_subtitle_delay()

    def get_subtitle_scale(self) -> float:
        try:
            return float(self._get("sub-scale", 1.0) or 1.0)
        except (TypeError, ValueError):
            return 1.0

    def set_subtitle_scale(self, scale: float) -> float:
        self._set("sub-scale", round(float(scale), 3))
        return self.get_subtitle_scale()

    def get_current_subtitle_text(self) -> str:
        """当前正在显示的字幕文本（用于验证字幕真的在渲染）。"""
        v = self._get("sub-text", "")
        return str(v) if v else ""

    def remove_subtitle_track(self, track_id: str | int) -> bool:
        try:
            if self._mpv is None:
                return False
            self._mpv.command("sub-remove", track_id)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("移除字幕轨失败 %s: %s", track_id, exc)
            return False

    # ------------------------------------------------------------------ AI 字幕覆盖层
    def _overlay_style(self) -> str:
        """实时字幕的内联 ASS 样式（字号随视频高度缩放，保证任何画面上都清晰可读）。

        不指定样式时 mpv 会用默认 OSD 样式：字号偏小、且在明亮画面上几乎看不清。
        """
        height = 0
        try:
            if self._mpv is not None:
                height = int(self._mpv.height or 0)
        except Exception:  # noqa: BLE001
            height = 0
        if height != self._overlay_style_height:
            size = max(20, min(110, int(round(height * 0.048)))) if height > 0 else 44
            self._overlay_style_height = height
            self._overlay_style_text = (
                f"{{\\an2\\fs{size}\\bord3\\shad0\\c&H00FFFFFF&\\3c&H00000000&}}"
            )
        return self._overlay_style_text

    def set_overlay(self, overlay_id: int, text: str, duration: float = -1) -> bool:
        """在视频画面上显示一段 ASS 文本（用于"边播边生成"的实时字幕）。

        使用 mpv 的 ``osd-overlay``：它渲染在 mpv 自己的视频输出里，
        因此不会被原生子窗口遮挡（这正是不能用普通 Qt QLabel 的原因）。
        ``text`` 为空等价于清除该 overlay。
        """
        if self._mpv is None:
            return False
        try:
            if not text:
                self._mpv.command("osd-overlay", int(overlay_id), "none", "")
                return True
            payload = self._overlay_style() + text
            self._mpv.command(
                "osd-overlay", int(overlay_id), "ass-events", payload, 0
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("设置 OSD 覆盖层失败: %s", exc)
            return False

    # ------------------------------------------------------------------ V1.2.1 样式化覆盖层
    def overlay_space(self) -> tuple[int, int]:
        """``ass-events`` 覆盖层的**ASS 虚拟坐标空间**（V1.2.1 修复的核心）。

        mpv 在不显式给 ``res_x/res_y`` 时使用固定的 1280x720 空间，再把整个空间
        等比缩放到视频显示区。**不要**用 ``osd_dimensions()`` 调这个函数的结果：
        后者返回的是视频输出区的**物理像素**（高 DPI 屏上还会再乘一次缩放比），
        拿它当坐标空间算 ``\\pos()`` 会把字幕推到画面外——这正是"生成了却看不见"
        的根因。详见 ``config.SUB_OSD_SPACE_W`` 的实测记录。
        """
        return SUB_OSD_SPACE_W, SUB_OSD_SPACE_H

    def osd_dimensions(self) -> tuple[int, int]:
        """视频输出区（OSD 层）的尺寸，**物理像素**。

        只用于信息展示 / 诊断；**不是** ``\\pos()`` 的坐标空间。
        字幕坐标请用 :meth:`overlay_space`。
        """
        try:
            if self._mpv is not None:
                dim = self._mpv.osd_dimensions or {}
                w = int(dim.get("w") or 0)
                h = int(dim.get("h") or 0)
                if w > 0 and h > 0:
                    return w, h
                params = self._mpv.video_params or {}
                w = int(params.get("w") or 0)
                h = int(params.get("h") or 0)
                if w > 0 and h > 0:
                    return w, h
        except Exception as exc:  # noqa: BLE001
            logger.debug("读取 OSD 尺寸失败: %s", exc)
        return 1280, 720

    def set_overlay_payload(self, overlay_id: int, payload: str) -> bool:
        """发送**已经带全套样式标签**的 ass-events 负载（V1.2.1 字幕样式系统）。

        与 :meth:`set_overlay` 的区别：这里不再套默认样式，字号/字体/颜色/
        位置/衬底全部由 ``ai_subtitles.style.build_overlay_payload`` 算好，
        因此"用户改字号/位置立即生效"这条需求才有实现基础。
        """
        if self._mpv is None:
            return False
        try:
            if not payload:
                self._mpv.command("osd-overlay", int(overlay_id), "none", "")
                return True
            self._mpv.command("osd-overlay", int(overlay_id), "ass-events", payload, 0)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("设置样式化覆盖层失败: %s", exc)
            return False

    def clear_overlay(self, overlay_id: int = 1) -> None:
        if self._mpv is None:
            return
        try:
            self._mpv.command("osd-overlay", int(overlay_id), "none", "")
        except Exception as exc:  # noqa: BLE001
            logger.debug("清除 OSD 覆盖层失败: %s", exc)

    def capture_frame(self, includes: str = "subtitles") -> tuple[int, int, int, bytes] | None:
        """取当前视频帧的原始像素 ``(宽, 高, 行距, bgr0 字节)``，**含 OSD / 字幕**。

        走的是 mpv 自己的渲染管线（``screenshot-raw``），不是系统截屏：
        截屏会受其它窗口遮挡、也可能抓到过期画面，无法用来判断"字幕到底画上没有"。
        """
        if self._mpv is None:
            return None
        try:
            res = self._mpv.command("screenshot-raw", includes)
        except Exception as exc:  # noqa: BLE001
            logger.debug("抓取视频帧失败: %s", exc)
            return None
        try:
            return int(res["w"]), int(res["h"]), int(res["stride"]), bytes(res["data"])
        except Exception as exc:  # noqa: BLE001
            logger.debug("解析视频帧失败: %s", exc)
            return None

    def reload_subtitles(self) -> bool:
        """让 mpv 重新读取外挂字幕文件（用于"限频写 SRT"的备选实时方案）。"""
        if self._mpv is None:
            return False
        try:
            self._mpv.command("sub-reload")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("sub-reload 失败: %s", exc)
            return False

    def get_audio_tracks(self) -> list[dict]:
        """当前媒体的音频轨列表（用于让用户选择识别哪条音轨）。"""
        tracks = self._get("track-list", []) or []
        result = []
        for t in tracks:
            if t.get("type") != "aid" and t.get("type") != "audio":
                continue
            result.append(
                {
                    "id": t.get("id"),
                    "title": t.get("title") or t.get("lang") or f"音轨 {t.get('id')}",
                    "lang": t.get("lang"),
                    "codec": t.get("codec"),
                    "selected": bool(t.get("selected", False)),
                }
            )
        return result

    # ------------------------------------------------------------------ 硬解
    def set_hwdec(self, mode: str) -> None:
        self._hwdec_requested = mode
        self._set("hwdec", mode)

    def get_hwdec(self) -> str:
        return str(self._get("hwdec", self._hwdec_requested))

    def get_hwdec_current(self) -> str:
        v = self._get("hwdec-current", None)
        if v is None:
            return "no"
        return str(v)

    def get_video_params(self) -> dict:
        params = self._get("video-params", {}) or {}
        return {
            "width": params.get("w"),
            "height": params.get("h"),
            "pixelformat": params.get("pixelformat"),
            "codec": self._get("video-codec", None),
            "hwdec": self.get_hwdec_current(),
            "fps": self._get("container-fps", None),
            "dropped_frames": self._get("frame-drop-count", None),
            "decoder_dropped": self._get("decoder-frame-drop-count", None),
        }

    # ------------------------------------------------------------------ 调色/其余
    def get_speed_units(self) -> int:
        return to_units(self.get_speed())

    def get_speed_value(self) -> float:
        return from_units(self.get_speed_units())
