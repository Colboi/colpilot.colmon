import base64
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx


WINDOW_DEFINITIONS = (
    {
        'id': 'codex-weekly',
        'state_file': 'state.json',
        'title': 'Codex weekly',
        'kind': 'quota',
    },
    {
        'id': 'codex-five-hour',
        'state_file': 'codex-five-hour.state.json',
        'title': 'Codex 5hlimit',
        'kind': 'quota',
    },
    {
        'id': 'codex-tokens-today',
        'state_file': 'tokens-today.state.json',
        'title': 'Tokens today',
        'kind': 'count',
    },
)
WEEKLY_WINDOW_MINUTES = 7 * 24 * 60
FIVE_HOUR_WINDOW_MINUTES = 5 * 60
CODEX_QUERY_TIMEOUT_SECONDS = 20.0
CODEX_CHATGPT_BASE_URL = 'https://chatgpt.com/backend-api'
CODEX_HTTP_TIMEOUT_SECONDS = 15.0
CODEX_HTTP_RETRY_ATTEMPTS = 3
CODEX_HTTP_RETRY_DELAY_SECONDS = 0.6
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)


@dataclass(frozen=True)
class MetricReading:
    value: str
    detail: str
    display: dict[str, object]
    source_text: str


class CodexQuotaReader:
    def __init__(self, process_registry: Any, stop_event: threading.Event) -> None:
        self.process_registry = process_registry
        self.stop_event = stop_event

    def read(self, target_window_minutes: int) -> MetricReading:
        result = self._read_result()
        reading = self._parse_quota(result, target_window_minutes)
        return self._to_metric_reading(reading, target_window_minutes)

    def read_windows(self, target_window_minutes: tuple[int, ...]) -> dict[int, MetricReading]:
        result = self._read_result()
        return {
            window_minutes: self._to_metric_reading(
                self._parse_quota(result, window_minutes),
                window_minutes,
            )
            for window_minutes in target_window_minutes
        }

    def _read_result(self) -> dict[str, object]:
        if self.stop_event.is_set():
            raise RuntimeError('Colpilot 正在停止')
        direct_error: Exception | None = None
        try:
            return self._read_direct_usage()
        except Exception as error:
            direct_error = error
            if self.stop_event.is_set():
                raise RuntimeError('Colpilot 正在停止') from error

        candidates = self._command_candidates()
        if not candidates:
            if direct_error is not None:
                raise RuntimeError(f'Codex 配额读取失败：{direct_error}') from direct_error
            raise FileNotFoundError('没有找到 Codex App Server 可执行文件')
        last_error: Exception | None = direct_error
        configured = bool(os.environ.get('COLMON_CODEX_COMMAND', '').strip())
        for candidate in candidates:
            if self.stop_event.is_set():
                raise RuntimeError('Colpilot 正在停止')
            for approval_policy in ('never', 'untrusted'):
                if self.stop_event.is_set():
                    raise RuntimeError('Colpilot 正在停止')
                try:
                    result = self._read_once(candidate, approval_policy)
                    return result
                except Exception as error:
                    last_error = error
                    if not (
                        approval_policy == 'never'
                        and 'approval' in str(error).lower()
                    ):
                        break
            if configured:
                break
        raise RuntimeError(f'Codex 配额读取失败：{last_error}') from last_error

    def _read_direct_usage(self) -> dict[str, object]:
        codex_home = os.environ.get('CODEX_HOME', '').strip()
        source_home = Path(codex_home).expanduser() if codex_home else Path.home() / '.codex'
        auth_file = source_home / 'auth.json'
        if not auth_file.is_file():
            raise FileNotFoundError('Codex auth.json 不存在')
        auth = json.loads(auth_file.read_text(encoding='utf-8'))
        if not isinstance(auth, dict):
            raise ValueError('Codex auth.json 格式无效')
        tokens = auth.get('tokens') if isinstance(auth.get('tokens'), dict) else auth
        access_token = str(
            tokens.get('access_token')
            or tokens.get('accessToken')
            or auth.get('access_token')
            or auth.get('accessToken')
            or ''
        ).strip()
        if not access_token:
            raise ValueError('Codex auth.json 缺少 access_token')
        account_id = self._extract_account_id(auth, tokens)
        base_url = self._read_chatgpt_base_url(source_home / 'config.toml')
        usage_path = '/wham/usage' if '/backend-api' in base_url else '/api/codex/usage'
        url = f'{base_url}{usage_path}'
        headers = {
            'Authorization': f'Bearer {access_token}',
            'Accept': 'application/json',
            'User-Agent': 'colpilot-colmon/0.1.0',
        }
        if account_id:
            headers['chatgpt-account-id'] = account_id

        last_error: Exception | None = None
        response: httpx.Response | None = None
        for attempt in range(1, CODEX_HTTP_RETRY_ATTEMPTS + 1):
            if self.stop_event.is_set():
                raise RuntimeError('Colpilot 正在停止')
            try:
                response = httpx.get(url, headers=headers, timeout=CODEX_HTTP_TIMEOUT_SECONDS)
                break
            except httpx.TransportError as error:
                last_error = error
                if attempt >= CODEX_HTTP_RETRY_ATTEMPTS:
                    break
                if self.stop_event.wait(CODEX_HTTP_RETRY_DELAY_SECONDS * attempt):
                    raise RuntimeError('Colpilot 正在停止') from error
        if response is None:
            raise RuntimeError(f'直连 Codex 额度接口失败：{last_error}') from last_error
        if not response.is_success:
            raise RuntimeError(f'直连 Codex 额度接口返回 HTTP {response.status_code}')
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError('直连 Codex 额度接口返回格式无效')
        return self._normalize_direct_usage(payload)

    @staticmethod
    def _extract_account_id(auth: dict[str, object], tokens: dict[str, object]) -> str:
        for container in (tokens, auth):
            for key in ('account_id', 'accountId'):
                value = container.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        id_token = str(
            tokens.get('id_token')
            or tokens.get('idToken')
            or auth.get('id_token')
            or auth.get('idToken')
            or ''
        ).strip()
        parts = id_token.split('.')
        if len(parts) >= 2 and parts[1]:
            padded = parts[1] + '=' * (-len(parts[1]) % 4)
            try:
                claims = json.loads(base64.urlsafe_b64decode(padded).decode('utf-8'))
            except (ValueError, UnicodeDecodeError):
                claims = {}
            if isinstance(claims, dict):
                direct = claims.get('chatgpt_account_id')
                if isinstance(direct, str) and direct.strip():
                    return direct.strip()
                nested = claims.get('https://api.openai.com/auth')
                if isinstance(nested, dict):
                    nested_id = nested.get('chatgpt_account_id')
                    if isinstance(nested_id, str) and nested_id.strip():
                        return nested_id.strip()
        return ''

    @staticmethod
    def _read_chatgpt_base_url(config_path: Path) -> str:
        base_url = CODEX_CHATGPT_BASE_URL
        if config_path.is_file():
            for raw_line in config_path.read_text(encoding='utf-8', errors='replace').splitlines():
                line = raw_line.split('#', 1)[0].strip()
                match = re.match(r'^chatgpt_base_url\s*=\s*(.+)$', line)
                if match:
                    candidate = match.group(1).strip().strip('"\'').strip()
                    if candidate:
                        base_url = candidate
                    break
        normalized = base_url.rstrip('/')
        if re.fullmatch(r'https://(?:chatgpt|chat)\.openai\.com|https://chatgpt\.com', normalized, re.IGNORECASE):
            normalized += '/backend-api'
        return normalized

    @classmethod
    def _normalize_direct_usage(cls, payload: dict[str, object]) -> dict[str, object]:
        rate_limit = payload.get('rate_limit')
        if not isinstance(rate_limit, dict):
            raise ValueError('Codex 直连响应缺少 rate_limit')

        def convert_window(raw_window: object) -> dict[str, object] | None:
            if not isinstance(raw_window, dict):
                return None
            used_percent = cls._number(raw_window, 'used_percent', 'usedPercent')
            window_seconds = cls._number(raw_window, 'limit_window_seconds', 'limitWindowSeconds')
            window_mins = (
                int(round(window_seconds / 60))
                if window_seconds is not None and window_seconds > 0
                else cls._number(raw_window, 'window_duration_mins', 'windowDurationMins')
            )
            reset_at = raw_window.get('reset_at', raw_window.get('resets_at', raw_window.get('resetsAt')))
            return {
                'usedPercent': used_percent,
                'windowDurationMins': window_mins,
                'resetsAt': reset_at,
            }

        snapshot: dict[str, object] = {}
        primary = convert_window(rate_limit.get('primary_window') or rate_limit.get('primary'))
        secondary = convert_window(rate_limit.get('secondary_window') or rate_limit.get('secondary'))
        if primary is not None:
            snapshot['primary'] = primary
        if secondary is not None:
            snapshot['secondary'] = secondary
        if not snapshot:
            raise ValueError('Codex 直连响应缺少额度窗口')
        return {'rateLimits': snapshot}

    def _read_once(self, command: str, approval_policy: str) -> dict[str, object]:
        if self.stop_event.is_set():
            raise RuntimeError('Colpilot 正在停止')
        is_script = command.lower().endswith(('.cmd', '.bat'))
        arguments = ['-s', 'read-only', '-a', approval_policy, 'app-server']
        if is_script:
            command_line = ' '.join(self._quote_windows_argument(value) for value in arguments)
            executable = os.environ.get('COMSPEC', 'cmd.exe')
            process_arguments = [executable, '/d', '/s', '/c', f'"{command}" {command_line}']
        else:
            process_arguments = [command, *arguments]
        codex_home = os.environ.get('CODEX_HOME', '').strip()
        source_home = Path(codex_home).expanduser() if codex_home else Path.home() / '.codex'
        auth_file = source_home / 'auth.json'
        # 使用仅包含 auth.json 的隔离 CODEX_HOME，避免 app-server 每次启动都执行 git ls-remote 同步插件。
        with TemporaryDirectory(prefix='colmon-codex-home-') as isolated_home:
            process_env: dict[str, str] | None = None
            process_cwd: str | None = None
            if auth_file.is_file():
                shutil.copy2(auth_file, Path(isolated_home) / 'auth.json')
                process_env = {**os.environ, 'CODEX_HOME': isolated_home}
                system_proxies = urllib.request.getproxies()
                if 'HTTP_PROXY' not in process_env and 'http_proxy' not in process_env and system_proxies.get('http'):
                    process_env['HTTP_PROXY'] = system_proxies['http']
                if 'HTTPS_PROXY' not in process_env and 'https_proxy' not in process_env and system_proxies.get('https'):
                    process_env['HTTPS_PROXY'] = system_proxies['https']
                process_cwd = isolated_home
            startupinfo = None
            if os.name == 'nt':
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = subprocess.SW_HIDE
            process = subprocess.Popen(
                process_arguments,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding='utf-8',
                errors='replace',
                env=process_env,
                cwd=process_cwd,
                startupinfo=startupinfo,
                creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
            )
            self.process_registry.register('colmon:codex-app-server', process)
            output_queue: queue.Queue[str | None] = queue.Queue()
            stdout_thread = threading.Thread(
                target=self._read_output,
                args=(process.stdout, output_queue),
                daemon=True,
            )
            stderr_thread = threading.Thread(
                target=self._drain_output,
                args=(process.stderr,),
                daemon=True,
            )
            stdout_thread.start()
            stderr_thread.start()
            try:
                self._send(process, {'id': 1, 'method': 'initialize', 'params': {
                    'clientInfo': {'name': 'colpilot-colmon', 'title': 'Colpilot', 'version': '0.1.0'},
                }})
                self._read_response(output_queue, 1)
                self._send(process, {'method': 'initialized', 'params': {}})
                self._send(process, {'id': 2, 'method': 'account/rateLimits/read'})
                result = self._read_response(output_queue, 2)
                try:
                    self._parse_quota(result, WEEKLY_WINDOW_MINUTES)
                except ValueError:
                    self._send(process, {'id': 3, 'method': 'account/read', 'params': {}})
                    account_result = self._read_response(output_queue, 3)
                    if not self._should_retry_empty_quota(result, account_result):
                        raise
                    if self.stop_event.wait(0.3):
                        raise RuntimeError('Colpilot 正在停止')
                    self._send(process, {'id': 4, 'method': 'account/rateLimits/read'})
                    result = self._read_response(output_queue, 4)
                return result
            finally:
                self.process_registry.stop_process(process)
                stdout_thread.join(timeout=1)
                stderr_thread.join(timeout=1)

    def _read_response(self, output_queue: queue.Queue[str | None], response_id: int) -> dict[str, object]:
        deadline = time.monotonic() + CODEX_QUERY_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if self.stop_event.is_set():
                raise RuntimeError('Colpilot 正在停止')
            try:
                line = output_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if line is None:
                raise RuntimeError('Codex App Server 在返回结果前退出')
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(message, dict) or message.get('id') != response_id:
                continue
            if isinstance(message.get('error'), dict):
                error = message['error']
                raise RuntimeError(str(error.get('message') or 'Codex App Server 返回了错误'))
            result = message.get('result')
            if not isinstance(result, dict):
                raise ValueError('Codex App Server 返回的数据格式无效')
            return result
        raise TimeoutError('Codex App Server 响应超时')

    @staticmethod
    def _read_output(stream: Any, output_queue: queue.Queue[str | None]) -> None:
        if stream is None:
            output_queue.put(None)
            return
        for line in iter(stream.readline, ''):
            output_queue.put(line)
        output_queue.put(None)

    @staticmethod
    def _drain_output(stream: Any) -> None:
        if stream is not None:
            for _ in iter(stream.readline, ''):
                pass

    @staticmethod
    def _send(process: subprocess.Popen[Any], message: dict[str, object]) -> None:
        if process.stdin is None:
            raise RuntimeError('Codex App Server 输入流不可用')
        process.stdin.write(json.dumps(message, ensure_ascii=False) + '\n')
        process.stdin.flush()

    @staticmethod
    def _quote_windows_argument(value: str) -> str:
        return '"' + value.replace('"', '\\"') + '"'

    @staticmethod
    def _command_candidates() -> list[str]:
        configured = os.environ.get('COLMON_CODEX_COMMAND', '').strip()
        candidates: list[str] = []
        if configured:
            candidates.append(configured)
        local_app_data = Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData' / 'Local'))
        codex_bin_root = local_app_data / 'OpenAI' / 'Codex' / 'bin'
        candidates.extend([
            str(local_app_data / 'OpenAI' / 'Codex' / 'bin' / 'codex.exe'),
            str(local_app_data / 'Programs' / 'Codex' / 'resources' / 'codex.exe'),
            str(local_app_data / 'Microsoft' / 'WindowsApps' / 'codex.exe'),
            str(Path.home() / 'AppData' / 'Roaming' / 'npm' / 'codex.cmd'),
        ])
        versioned_commands = list(codex_bin_root.glob('*/codex.exe'))
        versioned_commands.sort(key=lambda path: path.stat().st_mtime, reverse=True)
        candidates.extend(str(path) for path in versioned_commands)
        for name in ('codex.exe', 'codex.cmd', 'codex'):
            located = shutil.which(name)
            if located:
                candidates.append(located)
        result: list[str] = []
        seen: set[str] = set()
        for candidate in candidates:
            path = Path(candidate)
            if path.is_absolute() and not path.is_file():
                continue
            key = str(path).lower()
            if key not in seen:
                seen.add(key)
                result.append(candidate)
        return result

    @classmethod
    def _parse_quota(cls, result: dict[str, object], target_window_minutes: int) -> dict[str, object]:
        snapshot = cls._select_snapshot(result)
        window = cls._select_window(snapshot, target_window_minutes)
        used = cls._number(window, 'usedPercent', 'used_percent')
        if used is None:
            remaining = cls._number(window, 'remainingPercent', 'remaining_percent')
            if remaining is None:
                raise ValueError('Codex 配额数据缺少 usedPercent')
            used = 100 - remaining
        remaining = max(0.0, min(100.0, 100 - used))
        return {
            'remaining': remaining,
            'used': used,
            'reset_at': cls._text(window, 'resetsAt', 'resets_at'),
            'duration': cls._number(window, 'windowDurationMins', 'window_duration_mins') or 0,
        }

    @staticmethod
    def _select_snapshot(result: dict[str, object]) -> dict[str, object]:
        by_id = CodexQuotaReader._property(result, 'rateLimitsByLimitId', 'rate_limits_by_limit_id')
        if isinstance(by_id, dict):
            codex = by_id.get('codex')
            if isinstance(codex, dict) and CodexQuotaReader._has_windows(codex):
                return codex
        direct = CodexQuotaReader._property(result, 'rateLimits', 'rate_limits')
        if isinstance(direct, dict) and CodexQuotaReader._has_windows(direct):
            return direct
        if isinstance(by_id, dict):
            alternatives = [value for value in by_id.values() if isinstance(value, dict) and CodexQuotaReader._has_windows(value)]
            if len(alternatives) == 1:
                return alternatives[0]
        raise ValueError('Codex 配额数据没有明确的窗口')

    @staticmethod
    def _select_window(snapshot: dict[str, object], target_window_minutes: int) -> dict[str, object]:
        secondary: dict[str, object] | None = None
        for name in ('primary', 'secondary'):
            value = snapshot.get(name)
            if not isinstance(value, dict):
                continue
            if name == 'secondary':
                secondary = value
            duration = CodexQuotaReader._number(value, 'windowDurationMins', 'window_duration_mins')
            if duration is None:
                continue
            if (
                target_window_minutes == WEEKLY_WINDOW_MINUTES and duration >= WEEKLY_WINDOW_MINUTES
            ) or duration == target_window_minutes:
                return value
        if target_window_minutes == WEEKLY_WINDOW_MINUTES and secondary is not None:
            return secondary
        raise ValueError(f'Codex 配额数据没有 {target_window_minutes} 分钟窗口')

    @staticmethod
    def _has_windows(value: dict[str, object]) -> bool:
        return isinstance(value.get('primary'), dict) or isinstance(value.get('secondary'), dict)

    @staticmethod
    def _property(value: dict[str, object], *names: str) -> object:
        for name in names:
            if name in value:
                return value[name]
        return None

    @staticmethod
    def _number(value: dict[str, object], *names: str) -> float | None:
        item = CodexQuotaReader._property(value, *names)
        if isinstance(item, bool):
            return None
        if isinstance(item, int | float):
            return float(item)
        if isinstance(item, str):
            try:
                return float(item)
            except ValueError:
                return None
        return None

    @staticmethod
    def _text(value: dict[str, object], *names: str) -> str:
        item = CodexQuotaReader._property(value, *names)
        return str(item) if item is not None else ''

    @classmethod
    def _should_retry_empty_quota(cls, result: dict[str, object], account: dict[str, object]) -> bool:
        try:
            cls._select_snapshot(result)
            return False
        except ValueError:
            account_value = account.get('account')
            return isinstance(account_value, dict) and any(
                str(account_value.get(name) or '').strip()
                for name in ('id', 'email', 'planType', 'plan_type', 'type')
            )

    @staticmethod
    def _to_metric_reading(reading: dict[str, object], target_window_minutes: int) -> MetricReading:
        return quota_metric_reading(
            float(reading['remaining']),
            str(reading.get('reset_at') or ''),
            target_window_minutes,
        )


def quota_metric_reading(remaining: float, reset_at: str, window_minutes: int) -> MetricReading:
    percentage = f'{remaining:.3g}%'
    reset_text = _format_quota_reset(reset_at)
    window_text = '5 小时' if window_minutes == FIVE_HOUR_WINDOW_MINUTES else '7 天'
    return MetricReading(
        value=percentage,
        detail=f'剩余时间：{reset_text}' if reset_text != '--' else f'{window_text}窗口暂时没有重置时间',
        display={
            'percentageText': percentage,
            'resetRemainingText': reset_text,
            'resetAt': reset_at,
            'windowDurationMinutes': window_minutes,
        },
        source_text=percentage,
    )


def _format_quota_reset(value: str) -> str:
    if not value or value.lower() == 'null':
        return '--'
    try:
        numeric = int(value)
        timestamp = datetime.fromtimestamp(
            numeric / 1000 if numeric >= 1_000_000_000_000 else numeric,
            tz=timezone.utc,
        ).astimezone()
    except ValueError:
        try:
            timestamp = datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone()
        except ValueError:
            return '--'
    seconds = max(0, int((timestamp - datetime.now().astimezone()).total_seconds() + 59) // 60 * 60)
    total_minutes = max(1, (seconds + 59) // 60)
    days, remainder = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(remainder, 60)
    if days:
        return f'{days}d {hours}h' if hours else f'{days}d'
    if hours:
        return f'{hours}h {minutes}m' if minutes else f'{hours}h'
    return f'{minutes}m'


class TokenTodayReader:
    def __init__(self, stop_event: threading.Event) -> None:
        self.stop_event = stop_event

    def read(self) -> MetricReading:
        codex_home = os.environ.get('CODEX_HOME', '').strip()
        root = Path(codex_home).expanduser() if codex_home else Path.home() / '.codex'
        sessions = root / 'sessions'
        if not sessions.is_dir():
            raise FileNotFoundError(f'Codex sessions 目录不存在：{sessions}')
        total = 0
        for path in sessions.rglob('*.jsonl'):
            if self.stop_event.is_set():
                raise RuntimeError('Colpilot 正在停止')
            total += self._read_file(path)
        value = str(total)
        return MetricReading(
            value=value,
            detail='Codex 当日 token 总量',
            display={'numberText': value},
            source_text=value,
        )

    def _read_file(self, path: Path) -> int:
        total = 0
        with path.open('r', encoding='utf-8', errors='replace') as stream:
            for line in stream:
                if self.stop_event.is_set():
                    raise RuntimeError('Colpilot 正在停止')
                if 'token_count' not in line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                value = self._parse_event(event)
                if value is not None:
                    total += value
        return total

    @staticmethod
    def _parse_event(event: object) -> int | None:
        if not isinstance(event, dict) or event.get('type') != 'event_msg':
            return None
        timestamp = event.get('timestamp')
        if not isinstance(timestamp, str):
            return None
        try:
            event_date = datetime.fromisoformat(timestamp.replace('Z', '+00:00')).astimezone().date()
        except ValueError:
            return None
        if event_date != date.today():
            return None
        payload = event.get('payload')
        if not isinstance(payload, dict) or payload.get('type') != 'token_count':
            return None
        info = payload.get('info')
        usage = info.get('last_token_usage') if isinstance(info, dict) else None
        if not isinstance(usage, dict):
            usage = info.get('lastTokenUsage') if isinstance(info, dict) else None
        if not isinstance(usage, dict):
            return None
        total = usage.get('total_tokens', usage.get('totalTokens'))
        if isinstance(total, bool):
            return None
        if isinstance(total, int):
            return max(0, total)
        if isinstance(total, str):
            try:
                return max(0, int(total))
            except ValueError:
                return None
        return None
