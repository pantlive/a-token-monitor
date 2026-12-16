"""Dashboard 设置页的内容开关：提问检索与告警内容摘要。

是否返回脱敏后的提问原文、告警会话内容，保存在 ``<state_dir>/content-access.json``，
优先于命令行的 ``--alert-context-content``（和扫描目录、脱敏代理一致：Web 配置 >
命令行参数 > 默认值）。

原文只应在本机查看，所以只有 Dashboard 监听本机地址时开关才生效、才允许写入；
开放到局域网时设置页只读，``effective()`` 一律视为关闭。
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any, Callable, Mapping

from .redact.rules import _write_private_json


CONTENT_ACCESS_FILENAME = "content-access.json"


class ContentAccessError(Exception):
    """请求参数不合法或当前模式不允许修改。"""


class ContentAccessController:
    """把内容开关暴露给 Dashboard；所有方法线程安全。"""

    def __init__(
        self,
        state_dir: Path,
        *,
        cli_enabled: bool = False,
        writable: bool = True,
        on_change: Callable[[bool], None] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.path = self.state_dir / CONTENT_ACCESS_FILENAME
        self.cli_enabled = bool(cli_enabled)
        self.writable = bool(writable)
        self._on_change = on_change
        self.logger = logger or logging.getLogger(__name__)
        self._lock = threading.RLock()

    def _web_settings(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            self.logger.warning("内容开关 Web 配置无法读取，已忽略: %s", self.path)
            return {}
        return raw if isinstance(raw, dict) else {}

    def effective(self) -> tuple[bool, str]:
        """返回 (是否生效, 来源)；来源是 web 或 cli。

        监听地址不是本机时一律返回关闭，但来源仍反映文件里是否有 Web 覆盖。
        """

        web = self._web_settings()
        if isinstance(web.get("enabled"), bool):
            enabled, source = web["enabled"], "web"
        else:
            enabled, source = self.cli_enabled, "cli"
        if not self.writable:
            return False, source
        return enabled, source

    def snapshot(self) -> dict[str, Any]:
        enabled, source = self.effective()
        return {
            "available": True,
            "enabled": enabled,
            "source": source,
            "cli_value": self.cli_enabled,
            "writable": self.writable,
        }

    def apply(self, body: Mapping[str, Any]) -> dict[str, Any]:
        action = str(body.get("action") or "").strip()
        if action not in {"set", "reset"}:
            raise ContentAccessError(f"未知操作: {action or '(空)'}")
        if not self.writable:
            raise ContentAccessError(
                "Dashboard 开放到了非本机地址，内容开关只读；请在本机用命令行修改"
            )
        with self._lock:
            if action == "set":
                enabled = body.get("enabled")
                if not isinstance(enabled, bool):
                    raise ContentAccessError("enabled 必须是布尔值")
                self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                _write_private_json(self.path, {"enabled": enabled})
            else:
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass
            enabled, _source = self.effective()
        if self._on_change is not None:
            self._on_change(enabled)
        return {"ok": True, "action": action, **self.snapshot()}


__all__ = [
    "CONTENT_ACCESS_FILENAME",
    "ContentAccessController",
    "ContentAccessError",
]
