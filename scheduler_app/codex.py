import json
import os
import queue
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from urllib.parse import quote, urlencode

from . import VERSION
from .codex_ui import ModelSwitchError, switch_desktop_model
from .windows_owner import require_desktop_owner

QUOTA_WINDOWS = {
    'primary': (5 * 60, '5小时剩余额度'),
    'secondary': (7 * 24 * 60, '周剩余额度'),
}


class RpcError(RuntimeError):
    pass


class QuotaWait(RuntimeError):
    def __init__(self, when, message):
        super().__init__(message)
        self.when = when


class NeedsReview(RuntimeError):
    pass


class DesktopQueued(RuntimeError):
    pass


class DesktopInterrupted(RuntimeError):
    pass


def executable():
    override = os.environ.get('CODEX_SCHEDULER_CLI')
    if override:
        if Path(override).is_file():
            return override
        raise RuntimeError('CODEX_SCHEDULER_CLI 指向的文件不存在。')
    found = shutil.which('codex.exe' if os.name == 'nt' else 'codex')
    if found:
        return found
    if os.name == 'nt':
        result = subprocess.run(
            ['powershell.exe', '-NoProfile', '-Command',
             "$a=Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1; "
             "if ($a) { Join-Path $a.InstallLocation 'app\\resources\\codex.exe' }"],
            capture_output=True, text=True, timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        candidate = result.stdout.strip()
        if candidate and Path(candidate).is_file():
            return candidate
    raise RuntimeError('未找到 Codex CLI 或桌面版。')


class AppServer:
    def __init__(self):
        self.messages = queue.Queue()
        self.stderr = deque(maxlen=8)
        self.request_id = 0
        self.process = subprocess.Popen(
            [executable(), 'app-server', '--listen', 'stdio://'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding='utf-8', errors='replace', bufsize=1,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        threading.Thread(target=self._read_messages, daemon=True).start()
        threading.Thread(target=self._read_errors, daemon=True).start()
        try:
            self.request('initialize', {
                'clientInfo': {'name': 'codex-scheduler', 'title': 'Codex 定时任务管理器', 'version': VERSION},
                'capabilities': {'experimentalApi': True},
            })
            self._send({'method': 'initialized'})
        except Exception:
            self.close()
            raise

    def _read_messages(self):
        try:
            for line in self.process.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self.messages.put(message)
        finally:
            self.messages.put(None)

    def _read_errors(self):
        for line in self.process.stderr:
            self.stderr.append(line.strip())

    def _send(self, message):
        self.process.stdin.write(json.dumps(message, ensure_ascii=False) + '\n')
        self.process.stdin.flush()

    def _receive(self, deadline):
        try:
            message = self.messages.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty as error:
            raise TimeoutError('等待 Codex 响应超时。') from error
        if message is None:
            tail = ' '.join(self.stderr)[-600:]
            raise RuntimeError(f'Codex app-server 已退出。{tail}')
        if 'method' in message and 'id' in message:
            self._send({'id': message['id'], 'error': {
                'code': -32601, 'message': 'Scheduled runs cannot approve interactive requests.',
            }})
            return {}
        return message

    def request(self, method, params=None, timeout=30):
        self.request_id += 1
        request_id = self.request_id
        request = {'id': request_id, 'method': method}
        if params is not None:
            request['params'] = params
        self._send(request)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            message = self._receive(deadline)
            if message.get('id') == request_id and 'method' not in message:
                if 'error' in message:
                    raise RpcError(f'{method}：{message["error"].get("message", "请求被拒绝")}')
                return message['result']
        raise TimeoutError(f'{method} 响应超时。')

    def pages(self, method, params):
        seen = set()
        while True:
            response = self.request(method, params)
            yield from response['data']
            cursor = response.get('nextCursor')
            if not cursor:
                return
            if cursor in seen:
                raise RuntimeError('Codex 返回了重复的分页游标。')
            seen.add(cursor)
            params = {**params, 'cursor': cursor}

    def close(self):
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def project_path(path):
    if not path or not Path(path).expanduser().is_absolute():
        raise ValueError('请输入项目目录的绝对路径。')
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_dir():
        raise ValueError('项目目录不存在。')
    return str(resolved)


def same_project(first, second):
    return bool(first and second and os.path.normcase(str(Path(first).resolve())) ==
                os.path.normcase(str(Path(second).resolve())))


def open_desktop(thread_id='', project=''):
    if os.name != 'nt':
        raise RuntimeError('从调度器打开 Codex 桌面端目前仅支持 Windows。')
    if thread_id:
        url = 'codex://threads/' + quote(thread_id, safe='')
    else:
        url = 'codex://threads/new?' + urlencode({'path': project_path(project)})
    try:
        os.startfile(url)
    except OSError as error:
        raise RuntimeError('无法打开 Codex 桌面端。请确认桌面版已安装并能打开 Codex 会话链接。') from error


def list_threads(path):
    cwd = project_path(path)
    with AppServer() as client:
        return [
            {'id': row['id'], 'name': row.get('name') or row.get('preview') or '未命名对话',
             'model': row.get('model')}
            for row in client.pages('thread/list', {'cwd': [cwd], 'limit': 100})
            if same_project(row.get('cwd'), cwd)
        ]


def list_models():
    with AppServer() as client:
        return [
            {'id': row.get('model') or row['id'], 'name': row.get('displayName') or row['id'],
             'default': bool(row.get('isDefault'))}
            for row in client.pages('model/list', {'limit': 50, 'includeHidden': False})
            if not row.get('hidden')
        ]


def list_projects():
    projects = []
    seen = set()
    with AppServer() as client:
        rows = client.pages('project/list', {
            'limit': 100, 'sortKey': 'recencyAt', 'sortDirection': 'desc',
        })
        for row in rows:
            for root in row.get('roots') or []:
                try:
                    path = project_path(root.get('path'))
                except (ValueError, OSError):
                    continue
                key = os.path.normcase(path)
                if key in seen:
                    continue
                seen.add(key)
                projects.append({
                    'id': row.get('id') or '',
                    'name': row.get('name') or Path(path).name or path,
                    'path': path,
                    'recencyAt': row.get('recencyAt'),
                })
    return projects


def rate_limits(client):
    result = client.request('account/rateLimits/read', timeout=20)
    buckets = result.get('rateLimitsByLimitId') or {}
    snapshot = buckets.get('codex') or result.get('rateLimits') or {}
    return {
        'primary': snapshot.get('primary'), 'secondary': snapshot.get('secondary'),
        'allowed': result.get('ordinaryUsageAllowed'),
        'reason': snapshot.get('rateLimitReachedType'),
    }


def quota():
    with AppServer() as client:
        return rate_limits(client)


def named_quota_window(limits, key):
    minutes, _ = QUOTA_WINDOWS[key]
    for name in QUOTA_WINDOWS:
        window = limits.get(name) or {}
        if window.get('windowDurationMins') == minutes:
            return window
    fallback = limits.get(key) or {}
    if fallback.get('windowDurationMins') is None:
        return fallback
    return {}


def quota_summary(limits):
    windows = []
    for key, (_, label) in QUOTA_WINDOWS.items():
        window = named_quota_window(limits, key)
        used = window.get('usedPercent')
        remaining = max(0, min(100, 100 - used)) if isinstance(used, (int, float)) else None
        windows.append({'key': key, 'label': label, 'remainingPercent': remaining,
                        'resetsAt': window.get('resetsAt')})
    return {'windows': windows, 'allowed': limits.get('allowed')}


def retry_at(limits, now):
    windows = [limits[key] for key in ('primary', 'secondary') if limits.get(key)]
    exhausted = [window for window in windows if window.get('usedPercent', 0) >= 100]
    if not exhausted and limits.get('allowed') is not False and not limits.get('reason'):
        return None
    reset_times = [window.get('resetsAt') or 0 for window in exhausted or windows]
    return max(now + 60, max(reset_times, default=0))


def queued_turn(client, thread_id, client_id):
    response = client.request('thread/turns/list', {
        'threadId': thread_id, 'limit': 6, 'itemsView': 'full', 'deferImages': True,
    })
    return next((turn for turn in response['data'] if any(
        item.get('type') == 'userMessage' and item.get('clientId') == client_id
        for item in turn.get('items', [])
    )), None)


def verify_turn(thread_id, turn_id):
    with AppServer() as client:
        return next((turn for turn in client.pages('thread/turns/list', {
            'threadId': thread_id, 'limit': 30, 'itemsView': 'notLoaded',
        }) if turn['id'] == turn_id), None)


def observe_desktop_turn(client, thread_id, client_id, save_turn):
    deadline = time.monotonic() + 90
    turn_id = None
    provisional = None
    while time.monotonic() < deadline:
        turn = queued_turn(client, thread_id, client_id)
        if turn and turn_id is None:
            turn_id = turn['id']
            save_turn(turn_id)
            deadline = time.monotonic() + 12 * 3600
        status = turn.get('status') if turn else None
        if status == 'completed':
            return
        if status in ('interrupted', 'failed'):
            now = time.monotonic()
            if not provisional or provisional[0] != status:
                provisional = (status, now)
            # A read-only server can briefly project an unclosed live Desktop turn as interrupted.
            if now - provisional[1] >= 24:
                if status == 'interrupted':
                    raise DesktopInterrupted('桌面端已执行提示词，Codex 记录本轮中断。可在原会话查看或重新核对。')
                detail = (turn.get('error') or {}).get('message') or 'Codex 报告执行失败。'
                raise NeedsReview(f'桌面端已接收提示词，本轮执行失败。{detail}')
        elif turn:
            provisional = None
        time.sleep(8)
    if turn_id is not None:
        raise NeedsReview('桌面端已开始执行，超过本次跟踪时限。请在原会话继续查看。')
    raise DesktopQueued('提示词已进入桌面会话队列，尚未确认执行。请在桌面端查看该会话。')


def ensure_quota(client, needs_quota):
    try:
        limits = rate_limits(client)
        if needs_quota and not any(limits.get(key) for key in ('primary', 'secondary')):
            raise RuntimeError('Codex 暂未返回可用额度窗口。')
    except Exception as error:
        if needs_quota:
            raise QuotaWait(time.time() + 120, f'额度查询失败，稍后复查。{error}') from error
    else:
        retry = retry_at(limits, time.time())
        if retry is not None:
            raise QuotaWait(retry, 'Codex 额度尚未恢复，到时复查。')


def create_project_thread(client, cwd, model, name):
    params = {'cwd': cwd, 'ephemeral': False}
    if model:
        params['model'] = model
    started = client.request('thread/start', params)
    thread = started.get('thread') or {}
    thread_id = thread.get('id')
    if not thread_id or not same_project(thread.get('cwd'), cwd):
        raise RuntimeError('Codex 未返回有效的新会话。')
    client.request('thread/name/set', {'threadId': thread_id, 'name': name})
    return thread_id


def model_choices(client, model_id):
    rows = list(client.pages('model/list', {'limit': 50, 'includeHidden': False}))
    names = [row.get('displayName') or row.get('id') for row in rows
             if row.get('displayName') or row.get('id')]
    target = next((row.get('displayName') or row.get('id') for row in rows
                   if row.get('id') == model_id or row.get('model') == model_id), model_id)
    return target, names


def confirm_thread_model(client, thread_id, model):
    thread = None
    for attempt in range(12):
        thread = client.request('thread/read', {'threadId': thread_id})['thread']
        if thread.get('model') == model:
            return thread
        if attempt < 11:
            time.sleep(0.4)
    return thread


def run_task(task, save_submission, save_turn, save_thread=None):
    cwd = project_path(task['project'])
    create_new = bool(task.get('create_new'))
    thread_id = task['thread_id']
    needs_quota = create_new or task['mode'] == 'reset' or task['quota_blocked']
    thread_title = ''
    target_model_name = ''
    known_model_names = []
    if create_new:
        session_name = task.get('session_name') or task['name']
        thread_title = session_name
        try:
            server = AppServer()
        except (OSError, RuntimeError) as error:
            if needs_quota:
                raise QuotaWait(time.time() + 120, f'暂未连接 Codex，稍后复查。{error}') from error
            raise
        with server as client:
            ensure_quota(client, needs_quota)
            thread_id = create_project_thread(client, cwd, task.get('model') or '', session_name)
            if save_thread:
                save_thread(thread_id)
    else:
        if not thread_id:
            raise RuntimeError('请选择已有桌面会话，或将任务改为新建项目会话。')
        try:
            server = AppServer()
        except (OSError, RuntimeError) as error:
            if needs_quota:
                raise QuotaWait(time.time() + 120, f'暂未连接 Codex，稍后复查。{error}') from error
            raise
        with server as client:
            ensure_quota(client, needs_quota)
            thread = client.request('thread/read', {'threadId': thread_id})['thread']
            if thread['id'] != thread_id or not same_project(thread.get('cwd'), cwd):
                raise RuntimeError('目标会话不属于该项目，已阻止发送。')
            if thread.get('canAcceptDirectInput') is False:
                raise RuntimeError('该会话无法直接接收输入，请在 Codex 桌面端选择另一个项目会话。')
            thread_title = thread.get('name') or thread.get('preview') or ''
            previous = task.get('submission_id')
            if previous and any(row.get('id') == previous for row in client.pages('thread/queue/list', {
                    'threadId': thread_id, 'limit': 100})):
                raise NeedsReview('上一条提示词仍在该会话的桌面队列中。请先在桌面端检查该队列。')
            if task['model'] and task['model'] != thread.get('model'):
                target_model_name, known_model_names = model_choices(client, task['model'])
                try:
                    client.request('thread/resume', {
                        'threadId': thread_id, 'model': task['model'], 'excludeTurns': True,
                    })
                except RpcError:
                    pass

    try:
        server = AppServer()
    except (OSError, RuntimeError) as error:
        if needs_quota:
            raise QuotaWait(time.time() + 120, f'暂未连接 Codex，稍后复查。{error}') from error
        raise
    with server as client:
        open_desktop(thread_id)
        require_desktop_owner(thread_id)
        thread = None
        if create_new or task['model']:
            thread = client.request('thread/read', {'threadId': thread_id})['thread']
        if create_new:
            if thread['id'] != thread_id or not same_project(thread.get('cwd'), cwd):
                raise RuntimeError('新建会话不属于该项目，已阻止发送。')
            if thread.get('canAcceptDirectInput') is False:
                raise RuntimeError('新建会话无法直接接收输入，请在 Codex 桌面端检查该项目。')
        if task['model'] and thread.get('model') != task['model']:
            if not target_model_name:
                target_model_name, known_model_names = model_choices(client, task['model'])
            try:
                switch_desktop_model(thread_title, task['model'], target_model_name, known_model_names)
            except ModelSwitchError as error:
                raise RuntimeError(str(error)) from error
            thread = confirm_thread_model(client, thread_id, task['model'])
            if thread.get('model') != task['model']:
                current = thread.get('model') or '尚未报告'
                raise RuntimeError(
                    f"无法自动切换 Codex 桌面会话模型到 {task['model']}，当前仍为 {current}。"
                )
        client_id = str(uuid.uuid4())
        params = {'threadId': thread_id, 'clientUserMessageId': client_id,
                  'input': [{'type': 'text', 'text': task['prompt'], 'text_elements': []}]}
        try:
            receipt = client.request('thread/queue/add', params)['queuedSubmission']
            if receipt.get('clientUserMessageId') != client_id or not receipt.get('id'):
                raise RuntimeError('Codex 返回的队列回执无法匹配本次提交。')
            save_submission(receipt['id'])
        except RpcError:
            raise
        except Exception as error:
            raise NeedsReview(f'无法确认提示词是否已入队。请在桌面端检查原会话。{error}') from error
        try:
            observe_desktop_turn(client, thread_id, client_id, save_turn)
        except (DesktopQueued, DesktopInterrupted, NeedsReview):
            raise
        except Exception as error:
            raise DesktopQueued(f'提示词已入队，暂时无法确认桌面端执行结果。{error}') from error
