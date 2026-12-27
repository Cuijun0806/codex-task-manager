import datetime as dt
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from . import codex, platforms

HOME = Path.home() / '.codex_scheduler'
BUSY = {'queued', 'running', 'waiting'}


class SchedulerBusy(RuntimeError):
    pass


def local_time(timestamp):
    return dt.datetime.fromtimestamp(timestamp).strftime('%Y-%m-%d %H:%M')


def next_daily(clock, now):
    local = dt.datetime.fromtimestamp(now)
    hour, minute = map(int, clock.split(':'))
    candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate.timestamp() <= now:
        candidate += dt.timedelta(days=1)
    return candidate.timestamp()


def schedule_date(task, now):
    if task['mode'] == 'daily':
        return next_daily(task['when'], now)
    if task['mode'] == 'once':
        timestamp = dt.datetime.strptime(task['when'], '%Y-%m-%dT%H:%M').timestamp()
        if timestamp <= now:
            raise ValueError('单次执行时间须晚于当前时间。')
        return timestamp
    limits = codex.quota()
    window = codex.named_quota_window(limits, task['window'])
    reset = window.get('resetsAt')
    if not reset or reset <= now:
        raise ValueError('Codex 暂未返回所选窗口的下次重置时间。可稍后重试或使用定时执行。')
    return reset


def text_field(data, key, limit, *, strip=True):
    value = data.get(key, '')
    if not isinstance(value, str) or len(value) > limit or '\0' in value:
        raise ValueError(f'字段 {key} 格式有误或内容过长。')
    return value.strip() if strip else value


def resolve_platform(data):
    platform_id = data.get('platform')
    if platform_id in (None, ''):
        legacy_kind = data.get('kind')
        platform_id = 'codex' if legacy_kind in (None, '', 'codex') else legacy_kind
    platform_id = text_field({'platform': platform_id}, 'platform', 64)
    adapter = platforms.get_platform(platform_id)
    if adapter is None:
        raise ValueError('不支持的运行平台。')
    return platform_id, adapter


def task_fields(data):
    platform_id, adapter = resolve_platform(data)
    mode = data.get('mode', 'once')
    if mode not in ('daily', 'once', 'reset'):
        raise ValueError('执行方式无效。')
    if mode == 'reset' and not adapter.supports_reset_schedule:
        raise ValueError(f'{adapter.name} 平台暂不支持额度重置调度。')
    name = text_field(data, 'name', 200)
    prompt = text_field(data, 'prompt', 100_000, strip=False)
    if not name or not prompt.strip():
        raise ValueError('请填写任务名称和提示词。')
    when = text_field(data, 'when', 20)
    try:
        if mode == 'daily':
            when = dt.datetime.strptime(when, '%H:%M').strftime('%H:%M')
        elif mode == 'once':
            when = dt.datetime.strptime(when, '%Y-%m-%dT%H:%M').strftime('%Y-%m-%dT%H:%M')
        else:
            when = ''
    except ValueError as error:
        example = '02:00' if mode == 'daily' else '2027-01-01 02:00'
        raise ValueError(f'请输入有效的本机时间，例如 {example}。') from error
    window = data.get('window', 'primary')
    if window not in ('primary', 'secondary'):
        raise ValueError('额度窗口无效。')
    enabled = data.get('enabled', True)
    if not isinstance(enabled, bool):
        raise ValueError('启用状态无效。')
    create_new = data.get('create_new', False)
    if not isinstance(create_new, bool):
        raise ValueError('新建会话选项无效。')
    session_name = text_field(data, 'session_name', 120) if create_new or platform_id != 'codex' else ''
    if session_name and any(character in session_name for character in '\r\n\t'):
        raise ValueError('新会话名称不能包含换行或制表符。')
    thread_id = text_field(data, 'thread_id', 180)
    if thread_id and not re.fullmatch(r'[A-Za-z0-9_-]+', thread_id):
        raise ValueError('会话 ID 无效。')
    model = text_field(data, 'model', 160)
    if platform_id == 'codex':
        project = codex.project_path(text_field(data, 'project', 2048))
        if create_new:
            if not session_name:
                raise ValueError('请填写新会话名称。')
        elif not thread_id:
            raise ValueError('请选择已有桌面会话，或将任务改为新建项目会话。')
    else:
        raw_project = text_field(data, 'project', 2048)
        project = codex.project_path(raw_project) if raw_project else ''
    if not adapter.implemented:
        enabled = False
    fields = dict(
        platform=platform_id, name=name, prompt=prompt, project=project, thread_id=thread_id,
        create_new=create_new, session_name=session_name, model=model,
        mode=mode, when=when, window=window, enabled=enabled,
    )
    return adapter.validate(fields, data)


def new_task(fields):
    task = dict(id=str(uuid.uuid4()), next_at=None, pending_at=None, source='', phase='idle',
                quota_blocked=False, result='', message='', submission_id='', turn_id='',
                platform='codex', create_new=False, session_name='', revision=0)
    task.update(fields)
    return task


def event_conversation(task, fallback=''):
    if task.get('create_new') and task.get('session_name'):
        return task['session_name']
    return task.get('name') or fallback or '未命名会话'


class Scheduler:
    def __init__(self, directory=HOME, execute=None):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.lockfile = self._lock_directory()
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.execute = execute
        self.worker = None
        try:
            self.db = sqlite3.connect(self.directory / 'scheduler.sqlite3', check_same_thread=False)
            self.db.executescript('''
                CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, at REAL NOT NULL, task_id TEXT NOT NULL,
                    name TEXT NOT NULL, result TEXT NOT NULL, message TEXT NOT NULL,
                    project TEXT NOT NULL DEFAULT '', thread_id TEXT NOT NULL DEFAULT '',
                    conversation TEXT NOT NULL DEFAULT '', platform TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY, path TEXT NOT NULL, path_key TEXT UNIQUE NOT NULL
                );
            ''')
            self._migrate_events()
            self._import_legacy()
            self._remove_chatgpt_tasks()
            self._migrate_task_platforms()
            self._seed_projects()
            for task in self._tasks():
                if task['phase'] == 'running':
                    self._review(task, '上次退出时任务正在执行。请检查原会话，再决定是否重发。')
                    continue
                platform_id = task.get('platform') or 'codex'
                adapter = platforms.get_platform(platform_id)
                if adapter is None or not adapter.implemented:
                    if task['enabled'] or task['phase'] in BUSY:
                        name = adapter.name if adapter else platform_id
                        task.update(enabled=False, next_at=None, pending_at=None, phase='idle', source='',
                                    quota_blocked=False, result='',
                                    message=f'{name} 平台适配器尚未实现，任务已暂停。')
                        self._put(task, 'paused')
                elif (adapter.requires_session_binding and not task.get('thread_id') and
                      not task.get('create_new') and (task['enabled'] or task['phase'] in BUSY)):
                    task.update(enabled=False, next_at=None, pending_at=None, phase='idle', source='',
                                quota_blocked=False, message='请先绑定桌面会话，再启用任务。')
                    self._put(task, 'paused')
        except Exception:
            if hasattr(self, 'db'):
                self.db.close()
            self.lockfile.close()
            raise

    def _migrate_events(self):
        columns = {row[1] for row in self.db.execute('PRAGMA table_info(events)')}
        with self.db:
            for name in ('project', 'thread_id', 'conversation', 'platform'):
                if name not in columns:
                    self.db.execute(f"ALTER TABLE events ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
            tasks = {task['id']: task for task in self._tasks()}
            updates = []
            for event_id, task_id, name in self.db.execute('SELECT id, task_id, name FROM events'):
                task = tasks.get(task_id)
                if task is None:
                    continue
                updates.append((task.get('project') or '', task.get('thread_id') or '',
                                event_conversation(task, name), task.get('platform') or 'codex', event_id))
            if updates:
                self.db.executemany(
                    'UPDATE events SET project=?, thread_id=?, conversation=?, platform=? WHERE id=?', updates)

    def _lock_directory(self):
        lockfile = (self.directory / 'scheduler.lock').open('a+b')
        try:
            if os.name == 'nt':
                import msvcrt
                if lockfile.tell() == 0:
                    lockfile.write(b'0')
                    lockfile.flush()
                lockfile.seek(0)
                msvcrt.locking(lockfile.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lockfile.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            lockfile.close()
            raise SchedulerBusy('任务调度器已在运行，请刷新或重新打开现有网页。') from error
        return lockfile

    def _import_legacy(self):
        if self.db.execute("SELECT 1 FROM metadata WHERE key='legacy_imported'").fetchone():
            return
        path = self.directory / 'tasks.json'
        if not path.exists():
            return
        try:
            old_tasks = json.loads(path.read_text(encoding='utf-8-sig'))
            if not isinstance(old_tasks, list) or any(not isinstance(task, dict) for task in old_tasks):
                raise ValueError('应为任务列表')
        except (OSError, ValueError) as error:
            raise RuntimeError(f'未能读取旧版任务：{error}') from error
        with self.db:
            for old in old_tasks:
                if old.get('session_type') in ('ChatGPT 普通会话', '普通会话'):
                    continue
                mode = 'daily' if old.get('mode') == '每日' else 'once'
                clock = old.get('time') or '02:00'
                if not isinstance(clock, str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', clock):
                    clock = '02:00'
                when = clock if mode == 'daily' else dt.datetime.fromtimestamp(
                    next_daily(clock, time.time())).strftime('%Y-%m-%dT%H:%M')
                task = new_task(dict(
                    platform='codex', mode=mode, when=when, window='primary', enabled=False, model='',
                    name=old.get('conversation_name') or old.get('name') or '旧版任务',
                    project=old.get('path') or '',
                    thread_id=old.get('thread_id') or '',
                    prompt=old.get('prompt') if isinstance(old.get('prompt'), str) else '',
                ))
                task['message'] = '从窗口版导入。检查配置后可启用。'
                if old.get('status') in ('执行中', '排队', '上次中断，请检查日志'):
                    task.update(phase='review', result='review', message='旧版执行状态待确认，请检查原会话。')
                self._write(task, 'imported')
            self.db.execute("INSERT INTO metadata VALUES ('legacy_imported')")

    def _remove_chatgpt_tasks(self):
        removed = [task for task in self._tasks()
                   if task.get('kind') == 'chatgpt' or task.get('platform') == 'chatgpt']
        if not removed:
            return
        with self.db:
            for task in removed:
                self.db.execute('DELETE FROM tasks WHERE id=?', (task['id'],))
                task['message'] = '已移除不再支持的 ChatGPT 会话任务。'
                self._event(task, 'removed')

    def _migrate_task_platforms(self):
        with self.db:
            for task in self._tasks():
                if task.get('platform'):
                    continue
                task['platform'] = 'codex'
                task['revision'] = task.get('revision', 0) + 1
                self.db.execute('UPDATE tasks SET data=? WHERE id=?',
                                (json.dumps(task, ensure_ascii=False), task['id']))

    def _adapter(self, task, require_implemented=False):
        platform_id = task.get('platform') or 'codex'
        adapter = platforms.get_platform(platform_id)
        if adapter is None:
            raise ValueError(f'不支持的运行平台：{platform_id}')
        if require_implemented and not adapter.implemented:
            raise ValueError(f'{adapter.name} 平台适配器尚未实现，暂不能执行或启用。')
        return adapter

    def _seed_projects(self):
        if self.db.execute("SELECT 1 FROM metadata WHERE key='projects_seeded'").fetchone():
            return
        with self.db:
            for task in self._tasks():
                try:
                    path = codex.project_path(task['project'])
                except (ValueError, OSError):
                    continue
                self._write_project(path)
            self.db.execute("INSERT INTO metadata VALUES ('projects_seeded')")

    def _write_project(self, path):
        key = os.path.normcase(path)
        self.db.execute('INSERT INTO projects VALUES (?, ?, ?) ON CONFLICT(path_key) DO NOTHING',
                        (str(uuid.uuid4()), path, key))
        return self.db.execute('SELECT id, path FROM projects WHERE path_key=?', (key,)).fetchone()

    def _projects(self):
        return [{'id': project_id, 'path': path, 'name': Path(path).name or path}
                for project_id, path in self.db.execute('SELECT id, path FROM projects ORDER BY path_key')]

    def add_project(self, directory):
        path = codex.project_path(directory)
        with self.lock, self.db:
            project_id, path = self._write_project(path)
        return {'id': project_id, 'path': path, 'name': Path(path).name or path}

    def import_codex_projects(self, discover=None):
        candidates = (discover or codex.list_projects)()
        paths = []
        seen = set()
        for item in candidates:
            try:
                path = codex.project_path(item.get('path'))
            except (ValueError, OSError):
                continue
            key = os.path.normcase(path)
            if key in seen:
                continue
            seen.add(key)
            paths.append(path)
        added = []
        skipped = []
        with self.lock, self.db:
            for path in paths:
                key = os.path.normcase(path)
                row = self.db.execute('SELECT id, path FROM projects WHERE path_key=?', (key,)).fetchone()
                if row:
                    skipped.append({'id': row[0], 'path': row[1], 'name': Path(row[1]).name or row[1]})
                    continue
                project_id, stored_path = self._write_project(path)
                added.append({'id': project_id, 'path': stored_path,
                              'name': Path(stored_path).name or stored_path})
        return {'added': added, 'skipped': skipped}

    def remove_project(self, project_id):
        with self.lock, self.db:
            if not self.db.execute('DELETE FROM projects WHERE id=?', (project_id,)).rowcount:
                raise KeyError('项目目录未登记。')

    def _tasks(self):
        return [json.loads(row[0]) for row in self.db.execute('SELECT data FROM tasks ORDER BY rowid DESC')]

    def _get(self, task_id):
        row = self.db.execute('SELECT data FROM tasks WHERE id=?', (task_id,)).fetchone()
        if row is None:
            raise KeyError('任务不存在。')
        return json.loads(row[0])

    def _write(self, task, event=None):
        task['revision'] += 1
        self.db.execute('INSERT INTO tasks VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
                        (task['id'], json.dumps(task, ensure_ascii=False)))
        if event:
            self._event(task, event)

    def _event(self, task, event):
        self.db.execute(
            'INSERT INTO events (at, task_id, name, result, message, project, thread_id, conversation, platform) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (time.time(), task['id'], task['name'], event, task['message'],
             task.get('project') or '', task.get('thread_id') or '', event_conversation(task),
             task.get('platform') or 'codex'),
        )
        self.db.execute('DELETE FROM events WHERE id <= (SELECT max(id)-1000 FROM events)')

    def _put(self, task, event=None):
        with self.db:
            self._write(task, event)

    def state(self):
        with self.lock:
            events = self.db.execute(
                'SELECT at, task_id, name, result, message, project, thread_id, conversation, platform '
                'FROM events ORDER BY id DESC LIMIT 300'
            )
            keys = ('at', 'task_id', 'name', 'result', 'message', 'project', 'thread_id',
                    'conversation', 'platform')
            return {'tasks': self._tasks(), 'projects': self._projects(),
                    'events': [dict(zip(keys, event)) for event in events],
                    'timezone': dt.datetime.now().astimezone().strftime('%z')}

    def update(self, data, task_id=None):
        fields = task_fields(data)
        platform_adapter = self._adapter(fields)
        previous = None
        if task_id:
            with self.lock:
                previous = self._get(task_id)
                if previous['phase'] in BUSY:
                    raise ValueError('请先暂停排队或等待中的任务。运行中的任务无法编辑。')
                if previous['phase'] == 'review' and fields['enabled']:
                    raise ValueError('请检查原会话，再通过启用操作确认重新调度。')
        planned = None
        if fields['enabled']:
            unchanged = previous and previous['enabled'] and all(
                previous[key] == fields[key] for key in ('platform', 'mode', 'when', 'window'))
            planned = previous['next_at'] if unchanged else schedule_date(fields, time.time())
        with self.lock:
            if previous:
                task = self._get(task_id)
                if task['revision'] != previous['revision']:
                    raise ValueError('任务状态已变化，请刷新后重试。')
                task.update(fields)
            else:
                task = new_task(fields)
            task['next_at'] = planned
            task['message'] = ('任务已保存。' if platform_adapter.implemented else
                               f'{platform_adapter.name} 平台适配器尚未实现，任务已保存为暂停状态。')
            self._put(task, 'saved')
        self.wake.set()
        return task

    def toggle(self, task_id, confirmed=False):
        with self.lock:
            task = self._get(task_id)
            if task['phase'] == 'running':
                raise ValueError('任务正在执行。')
            if task['enabled'] or task['phase'] in ('queued', 'waiting'):
                task.update(enabled=False, next_at=None, pending_at=None, phase='idle', source='',
                            quota_blocked=False, message='已暂停任务。')
                self._put(task, 'paused')
                self.wake.set()
                return task
            if task['phase'] == 'review' and not confirmed:
                raise ValueError('请先检查原会话是否已收到提示词。')
            task_fields(task)
            self._adapter(task, require_implemented=True)
        due = schedule_date(task, time.time())
        with self.lock:
            if self._get(task_id)['revision'] != task['revision']:
                raise ValueError('任务状态已变化，请刷新后重试。')
            task.update(enabled=True, next_at=due, phase='idle', message='已启用任务。')
            self._put(task, 'enabled')
        self.wake.set()
        return task

    def enqueue(self, task_id, confirmed=False):
        with self.lock:
            task = self._get(task_id)
            if task['phase'] in BUSY:
                raise ValueError('任务已在排队、等待额度或正在执行。')
            if task['phase'] == 'review' and not confirmed:
                raise ValueError('请先检查原会话是否已收到提示词。')
            task_fields(task)
            self._adapter(task, require_implemented=True)
            task.update(phase='queued', source='manual', pending_at=time.time(),
                        quota_blocked=False, message='已加入执行队列。')
            self._put(task, 'queued')
        self.wake.set()
        return task

    def delete(self, task_id):
        with self.lock, self.db:
            task = self._get(task_id)
            if task['phase'] in BUSY:
                raise ValueError('请先暂停排队或等待中的任务。运行中的任务无法删除。')
            self.db.execute('DELETE FROM tasks WHERE id=?', (task_id,))
            task['message'] = '任务已删除。'
            self._event(task, 'deleted')

    def reconcile(self, task_id):
        with self.lock:
            task = self._get(task_id)
            if (not task.get('turn_id') or not task.get('thread_id') or task['phase'] in BUSY):
                raise ValueError('没有可核对的已提交轮次。')
            adapter = self._adapter(task, require_implemented=True)
        turn = adapter.verify(task)
        if not turn or turn.get('status') not in ('completed', 'interrupted', 'failed'):
            raise ValueError('平台尚未报告该轮次的最终状态，可以稍后核对。')
        status = turn['status']
        if status != 'completed' and not turn.get('completedAt'):
            raise ValueError('平台尚未确认该轮次已结束，可以稍后核对。')
        with self.lock:
            if self._get(task_id)['revision'] != task['revision']:
                raise ValueError('任务状态已变化，请刷新后重试。')
            if status == 'completed':
                task.update(phase='idle', result='completed', message='已核对原会话，本轮已完成。')
            elif status == 'interrupted':
                task.update(phase='idle', result='interrupted', message='原会话已执行提示词，平台记录本轮中断。')
            else:
                error = (turn.get('error') or {}).get('message') or '平台报告执行失败。'
                task.update(phase='review', result='review', message=f'原会话本轮执行失败。{error}'[:1000])
            self._put(task, 'reconciled')
        return task

    def _claim(self, now):
        with self.lock:
            choices = []
            for task in self._tasks():
                expected = task['next_at'] if task['enabled'] else None
                pending = task['pending_at']
                if task['phase'] in ('queued', 'waiting') and pending is not None and pending <= now:
                    source = 'schedule' if expected is not None and expected <= now else task['source']
                    choices.append((pending, task['id'], source, task))
                elif task['phase'] == 'idle' and expected is not None and expected <= now:
                    choices.append((expected, task['id'], 'schedule', task))
            if not choices:
                return None
            _, _, source, task = min(choices)
            task.update(phase='running', source=source, pending_at=None,
                        turn_id='', message='正在检查执行条件。')
            self._put(task, 'running')
            return task

    def _review(self, task, message):
        task.update(phase='review', enabled=False, next_at=None, pending_at=None, source='',
                    quota_blocked=False, result='review', message=message)
        self._put(task, 'review')

    def _finish(self, task, result, message):
        if task['source'] == 'schedule':
            if task['mode'] == 'daily':
                task['next_at'] = next_daily(task['when'], time.time())
            else:
                task.update(enabled=False, next_at=None)
        task.update(phase='idle', pending_at=None, source='', quota_blocked=False,
                    result=result, message=message)
        self._put(task, result)

    def _record(self, task, key, value):
        with self.lock:
            task[key] = value
            is_codex = (task.get('platform') or 'codex') == 'codex'
            platform_name = self._platform_name(task)
            if key == 'submission_id':
                task['message'] = ('提示词已加入目标会话的桌面队列。' if is_codex else
                                   f'提示词已提交到 {platform_name}。')
                self._put(task, 'desktop_queued')
            elif key == 'turn_id':
                task['message'] = ('Codex 桌面端已接收并开始处理提示词。' if is_codex else
                                   f'{platform_name} 已接收并开始处理提示词。')
                self._put(task, 'desktop_running')
            else:
                if is_codex and task.get('create_new'):
                    task['message'] = f"已由 Codex 创建会话「{task.get('session_name') or task['name']}」，正在交给桌面端。"
                else:
                    task['message'] = ('已更新目标会话。' if is_codex else
                                       f'已更新 {platform_name} 目标会话。')
                self._put(task, 'thread_created')

    def _platform_name(self, task):
        platform_id = task.get('platform') or 'codex'
        adapter = platforms.get_platform(platform_id)
        return adapter.name if adapter else platform_id

    def _run_execution(self, task, save_submission, save_turn, save_thread):
        adapter = platforms.get_platform(task.get('platform') or 'codex')
        if adapter is None:
            raise platforms.PlatformNotImplemented(f"不支持的运行平台：{task.get('platform')}")
        if not adapter.implemented:
            raise platforms.PlatformNotImplemented(f'{adapter.name} 平台适配器尚未实现。')
        if self.execute is not None and adapter.id == 'codex':
            return self.execute(task, save_submission, save_turn, save_thread)
        return adapter.execute(task, save_submission, save_turn, save_thread)

    def step(self, now=None):
        task = self._claim(time.time() if now is None else now)
        if task is None:
            return False
        try:
            self._run_execution(task, lambda value: self._record(task, 'submission_id', value),
                                lambda value: self._record(task, 'turn_id', value),
                                lambda value: self._record(task, 'thread_id', value))
        except codex.QuotaWait as error:
            with self.lock:
                message = str(error)[:1000]
                task.update(phase='waiting', pending_at=error.when, quota_blocked=True, message=message)
                self._put(task, 'waiting')
        except codex.NeedsReview as error:
            with self.lock:
                self._review(task, str(error)[:1000])
        except codex.DesktopQueued as error:
            with self.lock:
                self._finish(task, 'desktop_queued', str(error)[:1000])
        except codex.DesktopInterrupted as error:
            with self.lock:
                self._finish(task, 'interrupted', str(error)[:1000])
        except Exception as error:
            with self.lock:
                self._finish(task, 'failed', str(error)[:1000])
        else:
            with self.lock:
                is_codex = (task.get('platform') or 'codex') == 'codex'
                self._finish(task, 'completed',
                             'Codex 桌面端本轮已完成。' if is_codex else
                             f'{self._platform_name(task)} 本轮已完成。')
        return True

    def start(self):
        def loop():
            while not self.stop.is_set():
                try:
                    if self.step():
                        continue
                except Exception:
                    logging.exception('调度循环失败')
                self.wake.wait(1)
                self.wake.clear()

        self.worker = threading.Thread(target=loop, daemon=True)
        self.worker.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.worker:
            self.worker.join(timeout=2)
        if self.worker is None or not self.worker.is_alive():
            with self.lock:
                self.db.close()
                self.lockfile.close()
