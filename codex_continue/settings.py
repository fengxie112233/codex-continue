"""无需安装第三方库的 JSON 设置存储。"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from .timeutil import default_stop_at, now_ts, stop_fields

FIXED_PROMPT = "继续"
GOAL_PROMPT = (
    "请接着当前聊天中尚未完成的目标继续做。先简要确认已有进度，然后直接推进下一步并完成必要的工作；"
    "不要只复述计划或反复征求确认。如果目标确实已经完成，请明确说明结果和验证情况。"
)
REFRESH_PROMPT = "叮咚鸡"
REFRESH_WINDOW_START = "06:00"
REFRESH_WINDOW_END = "09:00"
SETTINGS_VERSION = 4


def normalize_clock_text(value: Any) -> str | None:
    """把用户填写的 24 小时制时间规范化为 HH:MM；无法解析时返回 None。"""
    if not isinstance(value, str):
        return None
    text = value.strip().replace("：", ":")
    match = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", text)
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    second = int(match.group(3) or 0)
    if hour > 23 or minute > 59 or second > 59:
        return None
    return f"{hour:02d}:{minute:02d}"


def data_dir() -> Path:
    override = os.environ.get("CODEX_CONTINUE_DATA_DIR")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "CodexContinue"
    return Path.home() / ".codex_continue"


def default_settings(now: float | None = None) -> dict[str, Any]:
    date_text, time_text = stop_fields(default_stop_at(now_ts() if now is None else now))
    return {
        "version": SETTINGS_VERSION,
        "selected_thread_id": None,
        "project_filter": "全部项目",
        "search": "",
        "mode": "goal",
        "prompts": {"fixed": FIXED_PROMPT, "goal": GOAL_PROMPT},
        "interval_seconds": 3,
        "stop_time_enabled": True,
        "stop_date": date_text,
        "stop_time": time_text,
        "weekly_stop_enabled": True,
        # 默认沿用聊天自己的审批策略。把聊天设为 never 会被 Codex 持久保存且
        # 本工具无法经协议还原，因此必须由用户明确勾选。
        "autonomous_no_approval": False,
        # 程序打开期间阻止自动关机/重启与空闲睡眠（标准用户权限 API，可随时关闭）。
        "prevent_shutdown": True,
        "geometry": "",
        # 独立的 5 小时额度刷新（唤醒）任务。
        "refresh_thread_id": None,
        "refresh_thread_confirmed": False,
        "refresh_prompt": REFRESH_PROMPT,
        "refresh_window_start": REFRESH_WINDOW_START,
        "refresh_window_end": REFRESH_WINDOW_END,
        "refresh_last_ping_at": 0.0,
        "refresh_geometry": "",
    }


class SettingsStore:
    def __init__(self, directory: Path | None = None):
        self.directory = Path(directory) if directory else data_dir()
        self.path = self.directory / "settings.json"

    def load(self) -> dict[str, Any]:
        defaults = default_settings()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return defaults
        if not isinstance(raw, dict):
            return defaults
        old_version = raw.get("version")
        merged = dict(defaults)
        for key in defaults:
            if key in raw:
                merged[key] = raw[key]
        prompts = defaults["prompts"].copy()
        if isinstance(raw.get("prompts"), dict):
            for key in ("fixed", "goal"):
                value = raw["prompts"].get(key)
                if isinstance(value, str):
                    prompts[key] = value
        merged["prompts"] = prompts
        # v1 的“无人值守”默认是 true，但它会把聊天审批策略不可逆地改成 never。
        # 升级时不能把旧默认当成用户在新版里的明确同意：v1/无版本配置一律重置为
        # false，只有 v2 起用户再次勾选并保存的 true 才被接受。
        # v2 起“无人值守”是明确 opt-in，v2→v3 升级必须保留；只有 v1/无版本才重置。
        if old_version not in (2, 3, SETTINGS_VERSION) or merged.get("autonomous_no_approval") is not True:
            merged["autonomous_no_approval"] = False
        merged["version"] = SETTINGS_VERSION
        # 防止手工改坏设置文件导致界面启动失败。
        if merged.get("mode") not in ("fixed", "goal"):
            merged["mode"] = defaults["mode"]
        if not isinstance(merged.get("search"), str):
            merged["search"] = ""
        if not isinstance(merged.get("project_filter"), str):
            merged["project_filter"] = defaults["project_filter"]
        for key in ("stop_time_enabled", "weekly_stop_enabled", "autonomous_no_approval", "prevent_shutdown"):
            merged[key] = bool(merged.get(key))
        try:
            interval = int(merged.get("interval_seconds", defaults["interval_seconds"]))
        except (TypeError, ValueError):
            interval = defaults["interval_seconds"]
        merged["interval_seconds"] = max(0, min(3600, interval))
        if not isinstance(merged.get("refresh_thread_id"), str) or not merged.get("refresh_thread_id"):
            merged["refresh_thread_id"] = None
        # v3 曾自动填充第一条候选。保留旧 ID，但不能当作选中确认。
        merged["refresh_thread_confirmed"] = (
            old_version == SETTINGS_VERSION and merged["refresh_thread_confirmed"] is True
            and bool(merged["refresh_thread_id"])
        )
        prompt = merged.get("refresh_prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            merged["refresh_prompt"] = REFRESH_PROMPT
        else:
            merged["refresh_prompt"] = prompt.strip()[:2000]
        start = normalize_clock_text(merged.get("refresh_window_start"))
        end = normalize_clock_text(merged.get("refresh_window_end"))
        if start is None or end is None or start == end:
            start, end = REFRESH_WINDOW_START, REFRESH_WINDOW_END
        merged["refresh_window_start"] = start
        merged["refresh_window_end"] = end
        try:
            last_ping = float(merged.get("refresh_last_ping_at", 0.0))
        except (TypeError, ValueError):
            last_ping = 0.0
        merged["refresh_last_ping_at"] = last_ping if math.isfinite(last_ping) and last_ping > 0 else 0.0
        if not isinstance(merged.get("refresh_geometry"), str):
            merged["refresh_geometry"] = ""
        return merged

    def save(self, settings: dict[str, Any]) -> None:
        self._atomic_save(self.path, settings)

    def save_ping(self, attempted_at: float, not_before: float) -> None:
        """由发送线程同步调用。独立文件避免 UI 队列晚到或覆盖冷却记录。"""
        self._atomic_save(self.directory / "refresh-cooldown.json",
                          {"attempted_at": attempted_at, "not_before": not_before})

    def load_ping(self) -> tuple[float, float] | None:
        path = self.directory / "refresh-cooldown.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if not isinstance(data, dict):
            raise ValueError("冷却记录格式异常")
        values = data.get("attempted_at"), data.get("not_before")
        if not all(type(v) in (float, int) and math.isfinite(v) and 0 <= v <= 253402214399 for v in values):
            raise ValueError("冷却记录时间异常")
        return float(values[0]), float(values[1])

    def _atomic_save(self, path: Path, settings: dict[str, Any]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix="settings-", suffix=".tmp", dir=str(self.directory))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(settings, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    @property
    def log_dir(self) -> Path:
        return self.directory / "logs"
