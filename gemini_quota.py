import base64
import ctypes
import ctypes.wintypes as wintypes
import hashlib
import html
import json
import logging
import os
import re
import secrets
import threading
import time
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlencode, urlparse

import httpx

from .taskbar import FIVE_HOUR_WINDOW_MINUTES, WEEKLY_WINDOW_MINUTES, MetricReading, quota_metric_reading


GEMINI_QUOTA_WINDOWS = {
    'gemini-weekly': ('gemini-weekly', WEEKLY_WINDOW_MINUTES),
    'gemini-five-hour': ('gemini-5h', FIVE_HOUR_WINDOW_MINUTES),
}

AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
TOKEN_URL = 'https://oauth2.googleapis.com/token'
USERINFO_URL = 'https://www.googleapis.com/oauth2/v2/userinfo'
API_BASE_URL = 'https://cloudcode-pa.googleapis.com'
API_DAILY_BASE_URL = 'https://daily-cloudcode-pa.googleapis.com'
ANTIGRAVITY_CLIENT_VERSION = '2.23.1'
ANTIGRAVITY_USER_AGENT = f'antigravity/hub/{ANTIGRAVITY_CLIENT_VERSION} darwin/arm64'
ANTIGRAVITY_ONBOARD_USER_AGENT = f'{ANTIGRAVITY_USER_AGENT} google-api-nodejs-client/10.3.0'
ANTIGRAVITY_GOOG_API_CLIENT = 'gl-node/22.21.1'
SCOPES = (
    'https://www.googleapis.com/auth/cloud-platform',
    'https://www.googleapis.com/auth/userinfo.email',
    'https://www.googleapis.com/auth/userinfo.profile',
    'https://www.googleapis.com/auth/cclog',
    'https://www.googleapis.com/auth/experimentsandconfigs',
)
ANTIGRAVITY_METADATA = {'ideType': 'ANTIGRAVITY'}
ANTIGRAVITY_CONTROL_PLANE_METADATA = {
    'ide_type': 'ANTIGRAVITY',
    'ide_version': ANTIGRAVITY_CLIENT_VERSION,
    'ide_name': 'antigravity',
}
REFRESH_SAFETY_SECONDS = 60.0
LOGIN_TIMEOUT_SECONDS = 180.0
HTTP_TIMEOUT_SECONDS = 15.0
HTTP_RETRY_ATTEMPTS = 3
HTTP_RETRY_DELAY_SECONDS = 0.6
LOCAL_RPC_TIMEOUT_SECONDS = 5.0
LOCAL_RPC_SERVICE = 'exa.language_server_pb.LanguageServerService'
STILL_ACTIVE = 259
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
NOT_SIGNED_IN_ERROR = '未登录 Google 账号且未检测到运行中的 Antigravity，请在持续监控面板登录 Google 或启动 Antigravity'

if os.name == 'nt':
    _KERNEL32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _KERNEL32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _KERNEL32.OpenProcess.restype = wintypes.HANDLE
    _KERNEL32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _KERNEL32.GetExitCodeProcess.restype = wintypes.BOOL
    _KERNEL32.CloseHandle.argtypes = [wintypes.HANDLE]
    _KERNEL32.CloseHandle.restype = wintypes.BOOL
else:
    _KERNEL32 = None

logger = logging.getLogger(__name__)


def _is_process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if _KERNEL32 is None:
        return False
    handle = _KERNEL32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD()
        return bool(_KERNEL32.GetExitCodeProcess(handle, ctypes.byref(exit_code))) and exit_code.value == STILL_ACTIVE
    finally:
        _KERNEL32.CloseHandle(handle)


def _discover_desktop_hubs() -> list[dict[str, object]]:
    daemon_dir = Path.home() / '.gemini' / 'antigravity' / 'daemon'
    if not daemon_dir.is_dir():
        return []
    candidates: list[tuple[float, dict[str, object]]] = []
    for entry in daemon_dir.glob('hub_*.json'):
        match = re.fullmatch(r'hub_(\d+)\.json', entry.name)
        if not match:
            continue
        port = int(match.group(1))
        if not (0 < port < 65536):
            continue
        try:
            stat = entry.stat()
            if stat.st_size > 4096:
                continue
            data = json.loads(entry.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        pid = data.get('pid')
        http_port = data.get('httpPort')
        csrf_token = data.get('csrfToken')
        if (
            not isinstance(pid, int)
            or isinstance(pid, bool)
            or http_port != port
            or not isinstance(csrf_token, str)
            or len(csrf_token) < 32
        ):
            continue
        if not _is_process_alive(pid):
            continue
        candidates.append((stat.st_mtime, {'pid': pid, 'port': port, 'csrf_token': csrf_token}))
    candidates.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in candidates]


def _oauth_client(client_config_path: Path | None = None) -> tuple[str, str]:
    client_id = os.environ.get('ANTIGRAVITY_OAUTH_CLIENT_ID', '').strip()
    client_secret = os.environ.get('ANTIGRAVITY_OAUTH_CLIENT_SECRET', '').strip()
    if client_id and client_secret:
        return client_id, client_secret
    if client_config_path is not None and client_config_path.is_file():
        data = json.loads(client_config_path.read_text(encoding='utf-8'))
        if isinstance(data, dict):
            file_id = str(data.get('client_id') or '').strip()
            file_secret = str(data.get('client_secret') or '').strip()
            if file_id and file_secret:
                return file_id, file_secret
    raise RuntimeError(
        '未配置 Google OAuth 客户端信息，请配置环境变量 '
        'ANTIGRAVITY_OAUTH_CLIENT_ID / ANTIGRAVITY_OAUTH_CLIENT_SECRET '
        '或在 data/gemini-oauth-client.json 中提供 client_id 与 client_secret'
    )


def _generate_pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b'=').decode('ascii')
    digest = hashlib.sha256(verifier.encode('ascii')).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')
    return verifier, challenge


def _build_authorization_url(client_id: str, redirect_uri: str, state: str, code_challenge: str) -> str:
    params = {
        'client_id': client_id,
        'redirect_uri': redirect_uri,
        'response_type': 'code',
        'scope': ' '.join(SCOPES),
        'access_type': 'offline',
        'prompt': 'consent',
        'state': state,
        'code_challenge': code_challenge,
        'code_challenge_method': 'S256',
    }
    return f'{AUTH_URL}?{urlencode(params, quote_via=quote)}'


def _callback_html(ok: bool, detail: str) -> bytes:
    title = 'Google 登录成功' if ok else 'Google 登录失败'
    body = (
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width">'
        f'<title>{html.escape(title)}</title>'
        '<body style="font:16px system-ui;padding:40px;max-width:560px;margin:auto;color:#1e293b">'
        f'<h1>{html.escape(title)}</h1>'
        f'<p>{html.escape(detail)}</p>'
        '</body></html>'
    )
    return body.encode('utf-8')


def _parse_error_detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        for candidate in (
            body.get('error_description'),
            body.get('error', {}).get('message') if isinstance(body.get('error'), dict) else None,
            body.get('message'),
            body.get('error') if isinstance(body.get('error'), str) else None,
        ):
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
    return f'HTTP {response.status_code}'


class GeminiAuthError(RuntimeError):
    pass


class GeminiOAuthManager:
    def __init__(
        self,
        credential_path: Path,
        on_auth_changed: Callable[[], None] | None = None,
    ) -> None:
        self.credential_path = credential_path
        self.on_auth_changed = on_auth_changed
        self._lock = threading.RLock()
        self._login_thread: threading.Thread | None = None
        self._login_server: ThreadingHTTPServer | None = None
        self._login_cancel_event = threading.Event()
        self._login_in_progress = False
        self._auth_url: str | None = None
        self._last_error: str | None = None
        self._active_source: str = 'none'
        self._local_email: str = ''

    def status(self) -> dict[str, object]:
        with self._lock:
            credential = self._read_credential_locked()
            signed_in = bool(
                credential
                and credential.get('access_token')
                and credential.get('refresh_token')
            )
            return {
                'signed_in': signed_in,
                'email': str(credential.get('email') or '') if credential else '',
                'name': str(credential.get('name') or '') if credential else '',
                'updated_at': credential.get('updated_at') if credential else None,
                'login_in_progress': self._login_in_progress,
                'auth_url': self._auth_url if self._login_in_progress else None,
                'error': self._last_error,
                'source': 'oauth' if signed_in else self._active_source,
                'local_email': self._local_email,
            }

    def set_runtime_source(self, source: str, local_email: str = '') -> None:
        with self._lock:
            self._active_source = source
            self._local_email = local_email

    def is_signed_in(self) -> bool:
        with self._lock:
            credential = self._read_credential_locked()
            return bool(
                credential
                and credential.get('access_token')
                and credential.get('refresh_token')
            )

    def start_login(self) -> dict[str, object]:
        with self._lock:
            if self._login_in_progress and self._auth_url:
                webbrowser.open(self._auth_url)
                return self.status()

            self._cancel_login_locked()
            client_id, client_secret = _oauth_client(self.credential_path.parent / 'gemini-oauth-client.json')
            state = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b'=').decode('ascii')
            code_verifier, code_challenge = _generate_pkce()
            callback_result: dict[str, str] = {}
            callback_received = threading.Event()

            class OAuthCallbackHandler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    parsed = urlparse(self.path)
                    if parsed.path != '/oauth-callback':
                        self.send_response(404)
                        self.send_header('Content-Type', 'text/plain; charset=utf-8')
                        self.end_headers()
                        self.wfile.write(b'Not found')
                        return

                    query = parse_qs(parsed.query)
                    callback_state = (query.get('state') or [''])[0]
                    code = (query.get('code') or [''])[0]
                    oauth_error = (query.get('error') or [''])[0]
                    ok = callback_state == state and bool(code) and not oauth_error
                    detail = (
                        '已完成授权，请返回 Colpilot 查看 Gemini 额度，可关闭此标签页。'
                        if ok
                        else f'授权未完成：{oauth_error or "参数无效"}，请返回 Colpilot 重试。'
                    )
                    payload = _callback_html(ok, detail)
                    self.send_response(200 if ok else 400)
                    self.send_header('Content-Type', 'text/html; charset=utf-8')
                    self.send_header('Cache-Control', 'no-store')
                    self.send_header('Connection', 'close')
                    self.send_header('Content-Length', str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

                    if callback_state != state:
                        return
                    if oauth_error:
                        callback_result['error'] = oauth_error
                    elif not code:
                        callback_result['error'] = 'missing_code'
                    else:
                        callback_result['code'] = code
                    callback_received.set()

                def log_message(self, format: str, *args: object) -> None:
                    return

            server = ThreadingHTTPServer(('127.0.0.1', 0), OAuthCallbackHandler)
            server.daemon_threads = True
            port = server.server_address[1]
            redirect_uri = f'http://127.0.0.1:{port}/oauth-callback'
            auth_url = _build_authorization_url(client_id, redirect_uri, state, code_challenge)

            self._login_cancel_event = threading.Event()
            cancel_event = self._login_cancel_event
            self._login_server = server
            self._login_in_progress = True
            self._auth_url = auth_url
            self._last_error = None

            def serve_loop() -> None:
                try:
                    server.serve_forever(poll_interval=0.2)
                except OSError:
                    return

            def wait_for_login() -> None:
                serve_thread = threading.Thread(target=serve_loop, name='colmon-oauth-http', daemon=True)
                serve_thread.start()
                try:
                    deadline = time.monotonic() + LOGIN_TIMEOUT_SECONDS
                    while not callback_received.is_set() and not cancel_event.is_set():
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        callback_received.wait(timeout=min(0.25, remaining))

                    if cancel_event.is_set():
                        return
                    if not callback_received.is_set():
                        with self._lock:
                            self._last_error = 'Google 登录超时，请重新点击登录'
                        return
                    if 'error' in callback_result:
                        with self._lock:
                            self._last_error = f"Google 登录失败：{callback_result['error']}"
                        return

                    credential = self._exchange_code(
                        code=callback_result['code'],
                        client_id=client_id,
                        client_secret=client_secret,
                        redirect_uri=redirect_uri,
                        code_verifier=code_verifier,
                    )
                    identity = self._fetch_userinfo(str(credential['access_token']))
                    credential['email'] = identity['email']
                    credential['name'] = identity['name']
                    credential['updated_at'] = datetime.now().astimezone().isoformat(timespec='seconds')
                    with self._lock:
                        self._write_credential_locked(credential)
                        self._last_error = None
                    logger.info('Gemini Google OAuth 登录成功 email=%s', identity['email'])
                    if self.on_auth_changed is not None:
                        self.on_auth_changed()
                except Exception as error:
                    logger.exception('Gemini Google OAuth 登录失败')
                    with self._lock:
                        self._last_error = f'Google 登录失败：{error}'
                finally:
                    try:
                        server.shutdown()
                        server.server_close()
                    except OSError:
                        pass
                    with self._lock:
                        if self._login_server is server:
                            self._login_server = None
                            self._login_in_progress = False
                            self._auth_url = None

            self._login_thread = threading.Thread(
                target=wait_for_login,
                name='colmon-gemini-oauth',
                daemon=True,
            )
            self._login_thread.start()
            webbrowser.open(auth_url)
            return self.status()

    def cancel_login(self) -> dict[str, object]:
        with self._lock:
            self._cancel_login_locked()
            return self.status()

    def logout(self) -> dict[str, object]:
        with self._lock:
            self._cancel_login_locked()
            if self.credential_path.is_file():
                self.credential_path.unlink()
            self._last_error = None
        if self.on_auth_changed is not None:
            self.on_auth_changed()
        return self.status()

    def get_valid_credential(self) -> dict[str, object]:
        with self._lock:
            credential = self._read_credential_locked()
        if not credential or not credential.get('access_token'):
            raise GeminiAuthError(NOT_SIGNED_IN_ERROR)

        expires_at = credential.get('expires_at')
        needs_refresh = (
            isinstance(expires_at, (int, float))
            and not isinstance(expires_at, bool)
            and expires_at - time.time() <= REFRESH_SAFETY_SECONDS
        )
        if not needs_refresh:
            return dict(credential)
        return self._refresh_credential(credential)

    def update_project_id(self, project_id: str) -> None:
        if not project_id:
            return
        with self._lock:
            credential = self._read_credential_locked()
            if not credential or credential.get('project_id') == project_id:
                return
            credential['project_id'] = project_id
            credential['updated_at'] = datetime.now().astimezone().isoformat(timespec='seconds')
            self._write_credential_locked(credential)

    def _refresh_credential(self, credential: dict[str, object]) -> dict[str, object]:
        refresh_token = str(credential.get('refresh_token') or '').strip()
        client_id = str(credential.get('client_id') or '').strip()
        client_secret = str(credential.get('client_secret') or '').strip()
        if not refresh_token or not client_id or not client_secret:
            raise GeminiAuthError('Google 登录凭据不完整，请重新登录 Google')

        response = self._post_with_retry(
            TOKEN_URL,
            data={
                'client_id': client_id,
                'client_secret': client_secret,
                'refresh_token': refresh_token,
                'grant_type': 'refresh_token',
            },
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        if response.status_code in (400, 401):
            detail = _parse_error_detail(response)
            raise GeminiAuthError(f'Google 登录已失效，请重新登录：{detail}')
        if not response.is_success:
            raise RuntimeError(f'刷新 Google 访问令牌失败：{_parse_error_detail(response)}')

        payload = response.json()
        access_token = str(payload.get('access_token') or '').strip()
        if not access_token:
            raise GeminiAuthError('刷新 Google 访问令牌未返回 access_token，请重新登录')

        expires_in = payload.get('expires_in', 0)
        expires_at = time.time() + max(0.0, float(expires_in))
        updated = {
            **credential,
            'access_token': access_token,
            'refresh_token': str(payload.get('refresh_token') or '').strip() or refresh_token,
            'expires_at': expires_at,
            'id_token': str(payload.get('id_token') or '').strip() or str(credential.get('id_token') or ''),
            'updated_at': datetime.now().astimezone().isoformat(timespec='seconds'),
        }
        with self._lock:
            self._write_credential_locked(updated)
        return updated

    @staticmethod
    def _post_with_retry(
        url: str,
        *,
        stop_event: threading.Event | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        last_error: Exception | None = None
        for attempt in range(1, HTTP_RETRY_ATTEMPTS + 1):
            if stop_event is not None and stop_event.is_set():
                raise RuntimeError('Colpilot 正在停止')
            try:
                return httpx.post(url, **kwargs)
            except httpx.TransportError as error:
                last_error = error
                if attempt >= HTTP_RETRY_ATTEMPTS:
                    break
                logger.warning(
                    '请求出现瞬时传输错误，准备重试 (%d/%d): url=%s error=%s',
                    attempt,
                    HTTP_RETRY_ATTEMPTS,
                    url,
                    error,
                )
                if stop_event is not None:
                    if stop_event.wait(HTTP_RETRY_DELAY_SECONDS * attempt):
                        raise RuntimeError('Colpilot 正在停止') from error
                else:
                    time.sleep(HTTP_RETRY_DELAY_SECONDS * attempt)
        assert last_error is not None
        raise last_error

    @staticmethod
    def _exchange_code(
        *,
        code: str,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> dict[str, object]:
        response = httpx.post(
            TOKEN_URL,
            data={
                'client_id': client_id,
                'client_secret': client_secret,
                'code': code,
                'code_verifier': code_verifier,
                'grant_type': 'authorization_code',
                'redirect_uri': redirect_uri,
            },
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        if not response.is_success:
            raise RuntimeError(_parse_error_detail(response))
        payload = response.json()
        access_token = str(payload.get('access_token') or '').strip()
        refresh_token = str(payload.get('refresh_token') or '').strip()
        if not access_token:
            raise RuntimeError('Google OAuth 未返回 access_token')
        expires_in = payload.get('expires_in', 0)
        return {
            'access_token': access_token,
            'refresh_token': refresh_token,
            'expires_at': time.time() + max(0.0, float(expires_in)),
            'id_token': str(payload.get('id_token') or '').strip(),
            'client_id': client_id,
            'client_secret': client_secret,
            'project_id': '',
        }

    @staticmethod
    def _fetch_userinfo(access_token: str) -> dict[str, str]:
        response = httpx.get(
            USERINFO_URL,
            headers={'Authorization': f'Bearer {access_token}'},
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        if not response.is_success:
            raise RuntimeError(f'读取 Google 账号信息失败：{_parse_error_detail(response)}')
        payload = response.json()
        email = str(payload.get('email') or '').strip().lower()
        if not email:
            raise RuntimeError('Google 账号信息缺少邮箱地址')
        return {
            'email': email,
            'name': str(payload.get('name') or '').strip(),
        }

    def _cancel_login_locked(self) -> None:
        self._login_cancel_event.set()
        server = self._login_server
        self._login_server = None
        self._login_in_progress = False
        self._auth_url = None
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except OSError:
                pass

    def _read_credential_locked(self) -> dict[str, object] | None:
        if not self.credential_path.is_file():
            return None
        data = json.loads(self.credential_path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            return None
        return data

    def _write_credential_locked(self, credential: dict[str, object]) -> None:
        self.credential_path.parent.mkdir(parents=True, exist_ok=True)
        self.credential_path.write_text(
            json.dumps(credential, ensure_ascii=False, indent=2) + '\n',
            encoding='utf-8',
        )


class GeminiQuotaReader:
    def __init__(self, auth_manager: GeminiOAuthManager, stop_event: threading.Event) -> None:
        self.auth_manager = auth_manager
        self.stop_event = stop_event

    def read_buckets(self) -> dict[str, dict[str, object]]:
        if self.stop_event.is_set():
            raise RuntimeError('Colpilot 正在停止')

        if self.auth_manager.is_signed_in():
            self.auth_manager.set_runtime_source('oauth')
            return self._read_oauth_buckets()

        return self._read_local_hub_buckets()

    def _read_local_hub_buckets(self) -> dict[str, dict[str, object]]:
        hubs = _discover_desktop_hubs()
        if not hubs:
            self.auth_manager.set_runtime_source('none')
            raise GeminiAuthError(NOT_SIGNED_IN_ERROR)

        last_error: Exception | None = None
        for hub in hubs:
            if self.stop_event.is_set():
                raise RuntimeError('Colpilot 正在停止')
            port = int(hub['port'])
            csrf_token = str(hub['csrf_token'])
            headers = {
                'Content-Type': 'application/json',
                'connect-protocol-version': '1',
                'x-codeium-csrf-token': csrf_token,
            }
            try:
                response = httpx.post(
                    f'http://127.0.0.1:{port}/{LOCAL_RPC_SERVICE}/RetrieveUserQuotaSummary',
                    headers=headers,
                    json={'forceRefresh': True},
                    timeout=LOCAL_RPC_TIMEOUT_SECONDS,
                )
                if not response.is_success:
                    last_error = RuntimeError(f'本地 Antigravity 接口返回 HTTP {response.status_code}')
                    continue
                payload = response.json()
                buckets = self._extract_gemini_buckets(payload if isinstance(payload, dict) else {})
                if buckets:
                    local_email = self._read_local_hub_email(port, headers)
                    self.auth_manager.set_runtime_source('local_rpc', local_email)
                    return buckets
            except Exception as error:
                last_error = error

        self.auth_manager.set_runtime_source('none')
        if last_error is not None:
            raise RuntimeError(f'本地 Antigravity 额度读取失败：{last_error}') from last_error
        raise ValueError('本地 Antigravity 未返回 Gemini 额度数据')

    @staticmethod
    def _read_local_hub_email(port: int, headers: dict[str, str]) -> str:
        try:
            response = httpx.post(
                f'http://127.0.0.1:{port}/{LOCAL_RPC_SERVICE}/GetUserStatus',
                headers=headers,
                json={
                    'metadata': {
                        'ideName': 'antigravity',
                        'extensionName': 'antigravity',
                        'ideVersion': 'unknown',
                        'locale': 'en',
                    }
                },
                timeout=1.5,
            )
            if not response.is_success:
                return ''
            payload = response.json()
            user_status = payload.get('userStatus') if isinstance(payload, dict) else None
            if isinstance(user_status, dict) and isinstance(user_status.get('email'), str):
                return user_status['email'].strip().lower()
        except Exception:
            return ''
        return ''

    def _read_oauth_buckets(self) -> dict[str, dict[str, object]]:
        credential = self.auth_manager.get_valid_credential()
        access_token = str(credential['access_token'])
        project_id = str(credential.get('project_id') or '').strip()

        if not project_id:
            load_response = self._cloud_code_request(
                '/v1internal:loadCodeAssist',
                access_token,
                {'metadata': ANTIGRAVITY_METADATA},
            )
            project_id = self._resolve_project_id(load_response, access_token)
            if project_id:
                self.auth_manager.update_project_id(project_id)

        project_body = {'project': project_id} if project_id else {}
        last_error: Exception | None = None
        for base_url in (API_DAILY_BASE_URL, API_BASE_URL):
            if self.stop_event.is_set():
                raise RuntimeError('Colpilot 正在停止')
            try:
                summary = self._cloud_code_request(
                    '/v1internal:retrieveUserQuotaSummary',
                    access_token,
                    project_body,
                    base_url=base_url,
                )
            except GeminiAuthError:
                raise
            except Exception as error:
                last_error = error
                continue

            buckets = self._extract_gemini_buckets(summary)
            if buckets:
                return buckets

        if last_error is not None:
            raise RuntimeError(f'Gemini 额度接口请求失败：{last_error}') from last_error
        raise ValueError('Cloud Code 未返回 Gemini 额度数据')

    @staticmethod
    def reading_for(buckets: dict[str, dict[str, object]], window_id: str) -> MetricReading:
        bucket_id, window_minutes = GEMINI_QUOTA_WINDOWS[window_id]
        bucket = buckets.get(bucket_id)
        window_name = '5 小时' if window_minutes == FIVE_HOUR_WINDOW_MINUTES else '每周'
        if bucket is None or bucket.get('remaining_fraction') is None:
            raise ValueError(f'Google 账号未提供 Gemini {window_name}额度')
        fraction = bucket['remaining_fraction']
        if type(fraction) not in (int, float) or not 0 <= fraction <= 1:
            raise ValueError(f'Gemini {window_name}剩余比例无效')
        reset_at = bucket.get('reset_time')
        if reset_at is not None and not isinstance(reset_at, str):
            raise ValueError(f'Gemini {window_name}重置时间格式无效')
        return quota_metric_reading(fraction * 100, reset_at or '', window_minutes)

    def _cloud_code_request(
        self,
        endpoint: str,
        access_token: str,
        body: dict[str, object],
        *,
        base_url: str = API_BASE_URL,
        user_agent: str = ANTIGRAVITY_USER_AGENT,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, object]:
        headers = {
            'Authorization': f'Bearer {access_token}',
            'Accept': '*/*',
            'Content-Type': 'application/json',
            'User-Agent': user_agent,
            **(extra_headers or {}),
        }
        response = GeminiOAuthManager._post_with_retry(
            f'{base_url}{endpoint}',
            stop_event=self.stop_event,
            headers=headers,
            json=body,
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        if response.is_success:
            data = response.json()
            return data if isinstance(data, dict) else {}

        detail = _parse_error_detail(response)
        if response.status_code in (400, 401):
            raise GeminiAuthError(f'Google 登录已失效，请重新登录：{detail}')
        if response.status_code == 403 and 'verify' in detail.lower() and 'accounts.google.com' in detail.lower():
            raise GeminiAuthError('Google 要求账号验证，请先完成账号验证后重新刷新')
        raise RuntimeError(f'{endpoint} 返回错误（HTTP {response.status_code}）：{detail}')

    def _resolve_project_id(self, load_response: dict[str, object], access_token: str) -> str:
        project_id = self._project_id_from(load_response)
        if project_id:
            return project_id
        tier_id = self._onboard_tier(load_response)
        for attempt in range(5):
            if self.stop_event.is_set():
                raise RuntimeError('Colpilot 正在停止')
            onboarded = self._cloud_code_request(
                '/v1internal:onboardUser',
                access_token,
                {
                    'tier_id': tier_id,
                    'metadata': ANTIGRAVITY_CONTROL_PLANE_METADATA,
                },
                base_url=API_DAILY_BASE_URL,
                user_agent=ANTIGRAVITY_ONBOARD_USER_AGENT,
                extra_headers={'x-goog-api-client': ANTIGRAVITY_GOOG_API_CLIENT},
            )
            project_id = self._project_id_from(onboarded)
            if project_id:
                return project_id
            if attempt < 4 and self.stop_event.wait(2.0):
                raise RuntimeError('Colpilot 正在停止')
        return ''

    @staticmethod
    def _project_id_from(value: object) -> str:
        if not isinstance(value, dict):
            return ''
        containers = [value]
        if isinstance(value.get('response'), dict):
            containers.append(value['response'])
        for container in containers:
            for key in ('cloudaicompanionProject', 'projectId', 'project'):
                project = container.get(key)
                if isinstance(project, str) and project.strip():
                    return project.strip()
                if isinstance(project, dict):
                    for nested_key in ('value', 'id', 'projectId'):
                        nested = project.get(nested_key)
                        if isinstance(nested, str) and nested.strip():
                            return nested.strip()
        return ''

    @staticmethod
    def _onboard_tier(response: dict[str, object]) -> str:
        allowed = response.get('allowedTiers')
        if isinstance(allowed, list):
            for tier in allowed:
                if isinstance(tier, dict) and tier.get('isDefault') is True:
                    tier_id = str(tier.get('id') or '').strip()
                    if tier_id:
                        return tier_id
            for tier in allowed:
                if isinstance(tier, dict):
                    tier_id = str(tier.get('id') or '').strip()
                    if tier_id:
                        return tier_id
        for key in ('paidTier', 'currentTier'):
            tier = response.get(key)
            if isinstance(tier, dict):
                tier_id = str(tier.get('id') or '').strip()
                if tier_id:
                    return tier_id
        return 'free-tier'

    @classmethod
    def _extract_gemini_buckets(cls, payload: dict[str, object]) -> dict[str, dict[str, object]]:
        summary = payload.get('response') or payload.get('summary') or payload
        if not isinstance(summary, dict):
            return {}
        groups = summary.get('groups')
        if not isinstance(groups, list):
            return {}

        result: dict[str, dict[str, object]] = {}
        for group in groups:
            if not isinstance(group, dict):
                continue
            display_name = str(group.get('displayName') or group.get('name') or '').strip()
            is_gemini_group = bool(re.fullmatch(r'gemini(?:\s+models)?', display_name, re.IGNORECASE))
            buckets = group.get('buckets')
            if not isinstance(buckets, list):
                continue
            for bucket in buckets:
                if not isinstance(bucket, dict) or bucket.get('disabled') is True:
                    continue
                bucket_id = str(bucket.get('bucketId') or bucket.get('id') or '').strip().lower()
                if not is_gemini_group and not bucket_id.startswith('gemini'):
                    continue
                kind = cls._quota_bucket_kind(bucket)
                if kind is None:
                    continue
                fraction = cls._quota_remaining_fraction(bucket)
                if fraction is None:
                    continue
                target_id = 'gemini-weekly' if kind == 'weekly' else 'gemini-5h'
                result[target_id] = {
                    'id': target_id,
                    'remaining_fraction': max(0.0, min(1.0, fraction)),
                    'reset_time': cls._parse_reset_time(bucket.get('resetTime') or bucket.get('reset_time')),
                }
        return result

    @staticmethod
    def _quota_bucket_kind(bucket: dict[str, object]) -> str | None:
        session_aliases = {'session', '5h', '5-hour', 'five hour', 'five-hour'}
        candidates: list[str] = []
        for field in ('window', 'bucketId', 'id', 'displayName', 'name'):
            raw = bucket.get(field)
            if not isinstance(raw, str):
                continue
            normalized = raw.strip().lower().replace('_', '-')
            if not normalized:
                continue
            candidates.append(normalized)
            if normalized.endswith(' limit'):
                candidates.append(normalized[:-len(' limit')])
            if normalized.endswith(' limit remaining'):
                candidates.append(normalized[:-len(' limit remaining')])
        for candidate in candidates:
            if candidate == 'weekly' or candidate.endswith('-weekly'):
                return 'weekly'
            if candidate in session_aliases or any(candidate.endswith(f'-{alias}') for alias in session_aliases):
                return 'session'
        return None

    @staticmethod
    def _quota_remaining_fraction(bucket: dict[str, object]) -> float | None:
        for key in ('remainingFraction', 'remaining_fraction'):
            direct = bucket.get(key)
            if isinstance(direct, (int, float)) and not isinstance(direct, bool):
                return float(direct)
        remaining = bucket.get('remaining')
        if isinstance(remaining, dict):
            nested = remaining.get('remainingFraction')
            if isinstance(nested, (int, float)) and not isinstance(nested, bool):
                return float(nested)
            if remaining.get('case') == 'remainingFraction':
                value = remaining.get('value')
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    return float(value)
        return None

    @staticmethod
    def _parse_reset_time(value: object) -> str:
        if value is None or value == '':
            return ''
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            seconds = value / 1000.0 if value > 20_000_000_000 else float(value)
            return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat().replace('+00:00', 'Z')
        return str(value).strip()
