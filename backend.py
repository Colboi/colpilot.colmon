import json
import threading
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any

from . import PLUGIN_ID
from .gemini_quota import GeminiOAuthManager
from .native_host import DEFAULT_WINDOW_ORDER, TaskbarWindowController, WINDOW_DEFINITIONS


MIN_REFRESH_INTERVAL_SECONDS = 10
MAX_REFRESH_INTERVAL_SECONDS = 3600
DEFAULT_REFRESH_INTERVAL_SECONDS = 60
WINDOWS = WINDOW_DEFINITIONS
WINDOWS_BY_ID = {definition['id']: definition for definition in WINDOWS}
SUPPORTED_SETTING_KEYS = {'refresh_interval_seconds', 'window_order', 'hidden_windows'}


class ColmonPlugin:
    plugin_id = PLUGIN_ID

    def __init__(
        self,
        plugin_root: Path,
        config_store: object,
        process_registry: Any,
    ) -> None:
        self.root = plugin_root
        self.config_store = config_store
        self.process_registry = process_registry
        self.legacy_settings_path = self.root / 'settings.json'
        self._migrate_legacy_settings()
        self.data_root = self.root / 'data'
        self.artifact_directory = self.data_root / 'artifacts'
        self.controller: TaskbarWindowController | None = None
        self.lock = threading.RLock()
        self.gemini_auth = GeminiOAuthManager(
            self.data_root / 'gemini-oauth.json',
            on_auth_changed=self._trigger_gemini_refresh,
        )

    def start(self) -> None:
        with self.lock:
            self._start_locked()

    def stop(self) -> None:
        with self.lock:
            self.gemini_auth.cancel_login()
            self._stop_locked()

    def runtime_status(self) -> dict[str, object]:
        with self.lock:
            controller = self.controller
            if controller is None:
                return {
                    'status': 'stopped',
                    'detail': 'colmon 插件未运行',
                    'exit_code': None,
                }
            return controller.runtime_status()

    def update_settings(self, settings: dict[str, object], enabled: bool) -> None:
        unknown_keys = sorted(set(settings) - SUPPORTED_SETTING_KEYS)
        if unknown_keys:
            raise ValueError(f'unsupported settings: {", ".join(unknown_keys)}')
        if not settings:
            raise ValueError('settings must not be empty')

        with self.lock:
            current = self._read_settings_locked()
            updated = {
                'refresh_interval_seconds': current['refresh_interval_seconds'],
                'window_order': list(current['window_order']),
                'hidden_windows': list(current['hidden_windows']),
            }
            if 'refresh_interval_seconds' in settings:
                updated['refresh_interval_seconds'] = self._validate_refresh_interval(
                    settings['refresh_interval_seconds']
                )
            if 'window_order' in settings:
                updated['window_order'] = self._validate_window_order(settings['window_order'])
            if 'hidden_windows' in settings:
                updated['hidden_windows'] = self._validate_hidden_windows(settings['hidden_windows'])
            if updated == current:
                return

            refresh_changed = (
                updated['refresh_interval_seconds'] != current['refresh_interval_seconds']
            )
            self._write_settings_locked(updated)
            self._prepare_runtime_locked()
            if refresh_changed:
                self._stop_locked()
                if enabled:
                    self._start_locked()
            elif self.controller is not None:
                self.controller.update_layout(
                    updated['window_order'],
                    updated['hidden_windows'],
                )

    def status(self, enabled: bool) -> dict[str, object]:
        with self.lock:
            settings = self._read_settings_locked()
            refresh_interval_seconds = settings['refresh_interval_seconds']
            window_order = list(settings['window_order'])
            hidden_windows = set(settings['hidden_windows'])
            runtime = self.runtime_status()
            controller = self.controller
            process_id = controller.helper_pid if controller is not None else None

        ordered_definitions = [
            WINDOWS_BY_ID[window_id]
            for window_id in window_order
            if window_id in WINDOWS_BY_ID
        ]
        return {
            'runtime': runtime,
            'windows': [
                self._read_window_status(
                    definition,
                    enabled,
                    runtime,
                    refresh_interval_seconds,
                    process_id,
                    controller,
                    show_on_taskbar=definition['id'] not in hidden_windows,
                )
                for definition in ordered_definitions
            ],
            'window_count': len(ordered_definitions),
            'visible_window_count': sum(
                1 for definition in ordered_definitions if definition['id'] not in hidden_windows
            ),
            'window_order': window_order,
            'hidden_windows': sorted(hidden_windows),
            'managed_in_process': False,
            'managed_by_plugin': True,
            'refresh_interval_seconds': refresh_interval_seconds,
            'minimum_refresh_interval_seconds': MIN_REFRESH_INTERVAL_SECONDS,
            'maximum_refresh_interval_seconds': MAX_REFRESH_INTERVAL_SECONDS,
            'process_id': process_id,
            'gemini_auth': self.gemini_auth.status(),
            'updated_at': datetime.now().astimezone().isoformat(timespec='seconds'),
        }

    def perform_action(
        self,
        action: str,
        payload: dict[str, object],
        enabled: bool,
    ) -> dict[str, object]:
        del payload
        if action == 'gemini-login':
            self.gemini_auth.start_login()
            return self.status(enabled)
        if action == 'gemini-cancel-login':
            self.gemini_auth.cancel_login()
            return self.status(enabled)
        if action == 'gemini-logout':
            self.gemini_auth.logout()
            return self.status(enabled)
        if action == 'gemini-refresh':
            self._trigger_gemini_refresh()
            return self.status(enabled)
        raise ValueError(f'unsupported action: {action}')

    def _trigger_gemini_refresh(self) -> None:
        with self.lock:
            controller = self.controller
        if controller is not None:
            controller.trigger_gemini_refresh()

    def _start_locked(self) -> None:
        if self.controller is not None:
            return

        settings = self._read_settings_locked()
        self._prepare_runtime_locked()
        controller = TaskbarWindowController(
            plugin_root=self.root,
            artifact_directory=self.artifact_directory,
            refresh_interval_seconds=settings['refresh_interval_seconds'],
            process_registry=self.process_registry,
            gemini_auth=self.gemini_auth,
            window_order=settings['window_order'],
            hidden_windows=settings['hidden_windows'],
        )
        controller.start()
        self.controller = controller

    def _stop_locked(self) -> None:
        if self.controller is None:
            return
        controller = self.controller
        self.controller = None
        controller.stop()

    def _read_settings_locked(self) -> dict[str, Any]:
        data = self.config_store.read_section(self.plugin_id)
        unknown_keys = sorted(set(data) - SUPPORTED_SETTING_KEYS)
        if unknown_keys:
            raise ValueError(f'unsupported saved settings: {", ".join(unknown_keys)}')
        raw_order = data.get('window_order', '')
        order_items = [item.strip() for item in raw_order.split(',') if item.strip()] if raw_order else []
        window_order = self._normalize_window_order(order_items)
        raw_hidden = data.get('hidden_windows', '')
        hidden_items = [item.strip() for item in raw_hidden.split(',') if item.strip()] if raw_hidden else []
        hidden_windows = sorted({item for item in hidden_items if item in WINDOWS_BY_ID})
        return {
            'refresh_interval_seconds': self._validate_refresh_interval(
                self._parse_integer(
                    data.get(
                        'refresh_interval_seconds',
                        str(DEFAULT_REFRESH_INTERVAL_SECONDS),
                    )
                )
            ),
            'window_order': window_order,
            'hidden_windows': hidden_windows,
        }

    def _write_settings_locked(self, settings: dict[str, Any]) -> None:
        self.config_store.update_section(
            self.plugin_id,
            {
                'refresh_interval_seconds': settings['refresh_interval_seconds'],
                'window_order': ','.join(settings['window_order']),
                'hidden_windows': ','.join(settings['hidden_windows']),
            },
        )

    @staticmethod
    def _normalize_window_order(items: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in items:
            if item in WINDOWS_BY_ID and item not in seen:
                seen.add(item)
                normalized.append(item)
        for item in DEFAULT_WINDOW_ORDER:
            if item in WINDOWS_BY_ID and item not in seen:
                seen.add(item)
                normalized.append(item)
        return normalized

    @classmethod
    def _validate_window_order(cls, value: object) -> list[str]:
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError('window_order 必须是窗口标识列表')
        cleaned = [item.strip() for item in value if item.strip()]
        unknown = sorted(set(cleaned) - set(WINDOWS_BY_ID))
        if unknown:
            raise ValueError(f'window_order 包含未知窗口：{", ".join(unknown)}')
        return cls._normalize_window_order(cleaned)

    @staticmethod
    def _validate_hidden_windows(value: object) -> list[str]:
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError('hidden_windows 必须是窗口标识列表')
        cleaned = [item.strip() for item in value if item.strip()]
        unknown = sorted(set(cleaned) - set(WINDOWS_BY_ID))
        if unknown:
            raise ValueError(f'hidden_windows 包含未知窗口：{", ".join(unknown)}')
        return sorted(set(cleaned))

    def _migrate_legacy_settings(self) -> None:
        self.config_store.migrate_json_section(
            self.plugin_id,
            self.legacy_settings_path,
            {'refresh_interval_seconds'},
        )

    def _prepare_runtime_locked(self) -> None:
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.artifact_directory.mkdir(parents=True, exist_ok=True)

    def _read_window_status(
        self,
        definition: dict[str, str],
        enabled: bool,
        runtime: dict[str, object],
        refresh_interval_seconds: int,
        process_id: int | None,
        controller: TaskbarWindowController | None,
        *,
        show_on_taskbar: bool = True,
    ) -> dict[str, object]:
        base = {
            'id': definition['id'],
            'title': definition['title'],
            'status': 'waiting',
            'value': '--',
            'detail': '等待 colmon 插件写入状态',
            'updated_at': None,
            'age_seconds': None,
            'refresh_interval_seconds': refresh_interval_seconds,
            'display': None,
            'attached': False,
            'show_on_taskbar': show_on_taskbar,
            'process_id': process_id,
        }
        if not enabled:
            return {**base, 'status': 'stopped', 'detail': '插件已停用'}
        if runtime['status'] != 'running':
            return {**base, 'status': runtime['status'], 'detail': runtime['detail']}

        state_path = self.artifact_directory / definition['state_file']
        if not state_path.is_file():
            return base

        state_file_lock = controller.state_file_lock if controller is not None else nullcontext()
        try:
            with state_file_lock:
                state = json.loads(state_path.read_text(encoding='utf-8'))
                file_age_seconds = max(
                    0,
                    int(datetime.now().timestamp() - state_path.stat().st_mtime),
                )
        except (OSError, json.JSONDecodeError) as error:
            return {
                **base,
                'status': 'error',
                'detail': f'任务栏状态暂时无法读取：{error}',
            }
        if not isinstance(state, dict):
            return {**base, 'status': 'error', 'detail': '任务栏状态格式无效'}

        display = state.get('display')
        if not isinstance(display, dict):
            return {**base, 'status': 'error', 'detail': '任务栏显示数据格式无效'}

        attached = state.get('attached') is True
        stale = file_age_seconds > max(refresh_interval_seconds * 3, 180)
        state_status = state.get('status')
        if state_status == 'error':
            status = 'error'
            detail = str(state.get('detail') or '任务栏数据读取失败')
        elif state_status != 'ready':
            status = 'waiting'
            detail = str(state.get('detail') or '等待任务栏数据')
        elif show_on_taskbar and not attached:
            status = 'error'
            detail = '任务栏窗口没有正确附着'
        elif stale:
            status = 'stale'
            detail = self._display_detail(definition['kind'], display, True)
        else:
            status = 'ready'
            detail = self._display_detail(definition['kind'], display, False)
        value = self._display_value(definition['kind'], display)
        updated_at = state.get('timestamp') if isinstance(state.get('timestamp'), str) else None
        return {
            **base,
            'title': str(display.get('title') or definition['title']),
            'status': status,
            'value': value,
            'detail': detail,
            'updated_at': updated_at,
            'age_seconds': file_age_seconds,
            'refresh_interval_seconds': display.get(
                'refreshIntervalSeconds', refresh_interval_seconds
            ),
            'display': display,
            'attached': attached,
            'process_id': state.get('processId', process_id),
            'placement': state.get('placement'),
        }

    @staticmethod
    def _display_value(kind: str, display: dict[str, object]) -> str:
        if kind == 'count':
            return str(display.get('numberText') or '--')
        return str(display.get('percentageText') or '--%')

    @staticmethod
    def _display_detail(kind: str, display: dict[str, object], stale: bool) -> str:
        if stale:
            return '任务栏状态超过更新期限'
        if kind == 'count':
            return 'Codex 当日 token 总量'
        reset_text = str(display.get('resetRemainingText') or '--')
        return f'剩余时间：{reset_text}'

    @staticmethod
    def _validate_refresh_interval(value: object) -> int:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or value < MIN_REFRESH_INTERVAL_SECONDS
            or value > MAX_REFRESH_INTERVAL_SECONDS
        ):
            raise ValueError(
                f'refresh_interval_seconds 必须是 {MIN_REFRESH_INTERVAL_SECONDS} 到 '
                f'{MAX_REFRESH_INTERVAL_SECONDS} 之间的整数'
            )
        if isinstance(value, float) and not value.is_integer():
            raise ValueError('refresh_interval_seconds 必须是整数')
        return min(int(value), MAX_REFRESH_INTERVAL_SECONDS)

    @staticmethod
    def _parse_integer(value: str) -> int:
        try:
            return int(value.strip())
        except ValueError as error:
            raise ValueError('refresh_interval_seconds 必须是整数') from error


def create_plugin(
    plugin_root: Path,
    config_store: object,
    process_registry: Any,
) -> ColmonPlugin:
    return ColmonPlugin(plugin_root, config_store, process_registry)
