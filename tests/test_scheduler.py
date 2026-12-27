import http.client
import base64
import json
import re
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
import subprocess
from pathlib import Path
from unittest.mock import patch

from scheduler_app import codex, codex_ui, platforms, server as web_server
from scheduler_app.scheduler import Scheduler
from scheduler_app.server import create_server
from scheduler_app.windows_owner import is_desktop_process


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.data = self.root / 'data'
        self.now = time.time()
        self.fields = dict(name='夜间任务', prompt='跑测试', kind='codex', project=str(self.root), thread_id='target-thread',
                           model='selected-model', mode='daily', when='02:00', enabled=False)

    def open_scheduler(self, execute=lambda *_: None):
        return Scheduler(self.data, execute=execute)

    def test_reset_waits_until_both_windows_available_and_sends_once(self):
        calls = []

        def execute(task, save_submission, save_turn, save_thread):
            calls.append((task['thread_id'], task['model']))
            if len(calls) == 1:
                raise codex.QuotaWait(self.now + 900, '次窗口尚未恢复')
            save_turn('turn-one')

        with patch('scheduler_app.codex.quota', return_value={'primary': {'resetsAt': self.now + 300}}):
            scheduler = self.open_scheduler(execute)
            self.addCleanup(scheduler.close)
            task = scheduler.update(dict(self.fields, mode='reset', enabled=True, thread_id='existing-thread'))

        self.assertFalse(scheduler.step(self.now + 299))
        self.assertTrue(scheduler.step(self.now + 300))
        saved = scheduler.state()['tasks'][0]
        self.assertEqual((saved['phase'], saved['pending_at']), ('waiting', self.now + 900))
        self.assertFalse(scheduler.step(self.now + 899))
        self.assertTrue(scheduler.step(self.now + 900))
        self.assertFalse(scheduler.step(self.now + 901))
        self.assertEqual(calls, [('existing-thread', 'selected-model')] * 2)
        saved = scheduler.state()['tasks'][0]
        self.assertEqual((saved['id'], saved['turn_id'], saved['result'], saved['enabled']),
                         (task['id'], 'turn-one', 'completed', False))

    def test_queued_survives_restart_and_inflight_requires_review(self):
        scheduler = self.open_scheduler()
        task = scheduler.update(self.fields)
        scheduler.enqueue(task['id'])
        scheduler.close()
        scheduler = self.open_scheduler()
        try:
            self.assertEqual(scheduler.state()['tasks'][0]['phase'], 'queued')
            self.assertIsNotNone(scheduler._claim(self.now + 30))
        finally:
            scheduler.close()
        scheduler = self.open_scheduler()
        self.addCleanup(scheduler.close)
        self.assertFalse(scheduler.step(self.now + 40))
        self.assertEqual(scheduler.state()['tasks'][0]['phase'], 'review')
        with self.assertRaisesRegex(ValueError, '请先检查'):
            scheduler.enqueue(task['id'])

    def test_missed_daily_runs_once_and_preserves_desktop_target(self):
        past = self.now - 3 * 86400
        calls = []

        def execute(task, save_submission, save_turn, save_thread):
            calls.append(task['thread_id'])
            save_submission('queue-receipt')

        scheduler = self.open_scheduler(execute)
        self.addCleanup(scheduler.close)
        with patch('scheduler_app.scheduler.time.time', return_value=past):
            task = scheduler.update(dict(self.fields, enabled=True))
        self.assertTrue(scheduler.step())
        self.assertFalse(scheduler.step())
        self.assertGreater(scheduler.state()['tasks'][0]['next_at'], self.now)
        scheduler.enqueue(task['id'])
        self.assertTrue(scheduler.step())
        self.assertEqual(calls, ['target-thread', 'target-thread'])
        self.assertEqual(scheduler.state()['tasks'][0]['submission_id'], 'queue-receipt')

    def test_new_session_task_keeps_schedule_without_existing_thread(self):
        scheduler = self.open_scheduler()
        fields = dict(self.fields, thread_id='', create_new=True, session_name='夜间新会话', enabled=True)
        task = scheduler.update(fields)
        scheduler.close()
        scheduler = self.open_scheduler()
        self.addCleanup(scheduler.close)
        saved = scheduler.state()['tasks'][0]
        self.assertEqual((saved['id'], saved['create_new'], saved['session_name'], saved['thread_id']),
                         (task['id'], True, '夜间新会话', ''))
        self.assertTrue(saved['enabled'])
        self.assertIsNotNone(saved['next_at'])
        with self.assertRaisesRegex(ValueError, '新会话名称'):
            scheduler.update(dict(fields, session_name='', enabled=False))

    def test_legacy_import_is_paused_and_happens_once(self):
        self.data.mkdir()
        original = json.dumps([{'name': '旧任务', 'prompt': '继续', 'mode': '每日', 'time': '02:00',
                                'path': str(self.root), 'thread_id': 'old-thread'}])
        legacy = self.data / 'tasks.json'
        legacy.write_text(original, encoding='utf-8')
        scheduler = self.open_scheduler()
        try:
            with self.assertRaisesRegex(RuntimeError, '已在运行'):
                self.open_scheduler()
            self.assertFalse(scheduler.state()['tasks'][0]['enabled'])
        finally:
            scheduler.close()
        scheduler = self.open_scheduler()
        self.addCleanup(scheduler.close)
        self.assertEqual(len(scheduler.state()['tasks']), 1)
        self.assertEqual(legacy.read_text(encoding='utf-8'), original)
        self.assertEqual(scheduler.state()['projects'][0]['path'], str(self.root))

    def test_project_catalog_persists_and_removal_keeps_task(self):
        scheduler = self.open_scheduler()
        try:
            project = scheduler.add_project(str(self.root))
            self.assertEqual(scheduler.add_project(str(self.root / '.')), project)
            task = scheduler.update(self.fields)
        finally:
            scheduler.close()
        scheduler = self.open_scheduler()
        self.addCleanup(scheduler.close)
        self.assertEqual(scheduler.state()['projects'], [project])
        scheduler.remove_project(project['id'])
        self.assertEqual(scheduler.state()['projects'], [])
        self.assertTrue(self.root.is_dir())
        self.assertEqual(scheduler.state()['tasks'][0], task)

    def test_import_codex_projects_adds_missing_and_skips_existing(self):
        scheduler = self.open_scheduler()
        self.addCleanup(scheduler.close)
        existing = scheduler.add_project(str(self.root))
        second = self.root / 'second-project'
        second.mkdir()
        missing = self.root / 'missing-project'
        candidates = [
            {'id': 'p1', 'name': '已有项目', 'path': str(self.root)},
            {'id': 'p2', 'name': '新项目', 'path': str(second)},
            {'id': 'p3', 'name': '不存在', 'path': str(missing)},
        ]
        imported = scheduler.import_codex_projects(lambda: candidates)
        self.assertEqual([item['path'] for item in imported['added']], [str(second)])
        self.assertEqual([item['id'] for item in imported['skipped']], [existing['id']])
        self.assertEqual({item['path'] for item in scheduler.state()['projects']},
                         {str(self.root), str(second)})
        again = scheduler.import_codex_projects(lambda: candidates)
        self.assertEqual(again['added'], [])
        self.assertEqual(len(again['skipped']), 2)

    def test_web_mutations_require_local_host_and_page_token(self):
        scheduler = self.open_scheduler()
        self.addCleanup(scheduler.close)
        server = create_server(scheduler, 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=4)
        self.addCleanup(connection.close)

        def request(method, path, body=None, headers=None):
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.read().decode()

        self.assertEqual(request('GET', '/', headers={'Host': 'foreign.example'})[0], 403)
        status, catalog = request('GET', '/api/platforms')
        self.assertEqual(status, 200)
        self.assertEqual([item['id'] for item in json.loads(catalog)],
                         ['codex', 'workbuddy', 'dsh'])
        page = request('GET', '/')[1]
        token = re.search(r'name="scheduler-token" content="([^"]+)"', page)[1]
        body = json.dumps(self.fields)
        headers = {'Content-Type': 'application/json'}
        self.assertEqual(request('POST', '/api/tasks', body, headers)[0], 403)
        headers['X-Scheduler-Token'] = token
        self.assertEqual(request('POST', '/api/tasks', body, dict(headers, Origin='https://foreign.example'))[0], 403)
        status, task = request('POST', '/api/tasks', body, headers)
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(task)['model'], 'selected-model')
        new_session = json.dumps(dict(self.fields, thread_id='', create_new=True, session_name='网页新会话'))
        status, task = request('POST', '/api/tasks', new_session, headers)
        self.assertEqual(status, 201)
        saved = json.loads(task)
        self.assertEqual((saved['create_new'], saved['session_name'], saved['thread_id']),
                         (True, '网页新会话', ''))
        with patch('scheduler_app.server.choose_folder', side_effect=[None, str(self.root)]):
            status, empty = request('POST', '/api/projects/pick', '{}', headers)
            self.assertEqual((status, json.loads(empty)), (200, None))
            status, project = request('POST', '/api/projects/pick', '{}', headers)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(project)['path'], str(self.root))
        with patch('scheduler_app.codex.list_projects',
                   return_value=[{'id': 'p1', 'name': '已有项目', 'path': str(self.root)}]):
            status, imported = request('POST', '/api/projects/import-codex', '{}', headers)
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(imported)['skipped']), 1)
        self.assertEqual(json.loads(imported)['added'], [])

    def test_web_launcher_opens_the_existing_service(self):
        scheduler = self.open_scheduler()
        self.addCleanup(scheduler.close)
        server = create_server(scheduler, 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with patch('sys.argv', ['server', '--data-dir', str(self.data), '--open']), \
                patch.object(web_server, 'open_dashboard') as launch:
            web_server.main()
        launch.assert_called_once_with(web_server.address(server))

    def test_confirming_exact_desktop_turn_corrects_past_review_without_resending(self):
        scheduler = self.open_scheduler(execute=lambda *_: self.fail('unexpected submission'))
        self.addCleanup(scheduler.close)
        task = scheduler.update(self.fields)
        task.update(phase='review', result='review', turn_id='original-turn')
        scheduler._put(task)
        with patch.object(codex, 'verify_turn', return_value={'status': 'completed'}) as verify:
            corrected = scheduler.reconcile(task['id'])
        verify.assert_called_once_with('target-thread', 'original-turn')
        self.assertEqual((corrected['phase'], corrected['result'], corrected['enabled']), ('idle', 'completed', False))
        self.assertFalse(scheduler.step())

    def test_chatgpt_session_type_is_rejected(self):
        scheduler = self.open_scheduler()
        self.addCleanup(scheduler.close)
        with self.assertRaisesRegex(ValueError, '不支持的运行平台'):
            scheduler.update(dict(self.fields, kind='chatgpt'))

    def test_platform_catalog_lists_codex_and_placeholders(self):
        catalog = {item['id']: item for item in platforms.list_platforms()}
        self.assertTrue(catalog['codex']['implemented'])
        self.assertTrue(catalog['codex']['supports_reset_schedule'])
        self.assertFalse(catalog['workbuddy']['implemented'])
        self.assertFalse(catalog['dsh']['implemented'])
        self.assertFalse(catalog['workbuddy']['supports_reset_schedule'])
        self.assertEqual([item['id'] for item in catalog['codex']['menu']],
                         ['tasks', 'projects', 'logs'])
        self.assertEqual([item['id'] for item in catalog['workbuddy']['menu']],
                         ['tasks', 'logs'])
        self.assertEqual([item['id'] for item in catalog['dsh']['menu']],
                         ['tasks', 'logs'])
        self.assertNotIn('projects', [item['id'] for item in catalog['workbuddy']['menu']])
        with self.assertRaises(platforms.PlatformNotImplemented):
            platforms.get_platform('workbuddy').execute({}, None, None, None)

    def test_workbuddy_task_is_saved_as_paused_and_cannot_run_yet(self):
        scheduler = self.open_scheduler()
        self.addCleanup(scheduler.close)
        fields = dict(name='WorkBuddy 任务', prompt='测试', platform='workbuddy',
                      mode='once', when='2099-01-01T02:00', enabled=True)
        task = scheduler.update(fields)
        self.assertEqual(task['platform'], 'workbuddy')
        self.assertFalse(task['enabled'])
        self.assertIn('尚未实现', task['message'])
        with self.assertRaisesRegex(ValueError, '尚未实现'):
            scheduler.toggle(task['id'])
        with self.assertRaisesRegex(ValueError, '尚未实现'):
            scheduler.enqueue(task['id'])
        with self.assertRaisesRegex(ValueError, '暂不支持额度重置'):
            scheduler.update(dict(fields, mode='reset', when='', window='primary'))

    def test_old_codex_tasks_gain_platform_on_startup(self):
        scheduler = self.open_scheduler()
        task = scheduler.update(self.fields)
        task.pop('platform', None)
        task['kind'] = 'codex'
        scheduler._put(task)
        scheduler.close()
        scheduler = self.open_scheduler()
        self.addCleanup(scheduler.close)
        saved = scheduler.state()['tasks'][0]
        self.assertEqual(saved['platform'], 'codex')

    def test_legacy_chatgpt_tasks_are_removed_on_startup(self):
        scheduler = self.open_scheduler()
        task = scheduler.update(self.fields)
        task['kind'] = 'chatgpt'
        scheduler._put(task)
        scheduler.close()
        scheduler = self.open_scheduler()
        self.addCleanup(scheduler.close)
        state = scheduler.state()
        self.assertEqual(state['tasks'], [])
        self.assertTrue(any(event['result'] == 'removed' for event in state['events']))

    def test_events_store_project_thread_and_conversation_metadata(self):
        scheduler = self.open_scheduler()
        self.addCleanup(scheduler.close)
        scheduler.update(self.fields)
        event = scheduler.state()['events'][0]
        self.assertEqual((event['project'], event['thread_id'], event['conversation'], event['platform']),
                         (str(self.root), 'target-thread', '夜间任务', 'codex'))
        scheduler.update(dict(self.fields, name='新任务', thread_id='', create_new=True,
                              session_name='新会话名', enabled=False))
        event = scheduler.state()['events'][0]
        self.assertEqual((event['project'], event['thread_id'], event['conversation'], event['platform']),
                         (str(self.root), '', '新会话名', 'codex'))
        scheduler.update(dict(name='WorkBuddy 占位', prompt='测试', platform='workbuddy',
                              mode='once', when='2099-01-01T02:00', enabled=False))
        event = scheduler.state()['events'][0]
        self.assertEqual((event['project'], event['thread_id'], event['conversation'], event['platform']),
                         ('', '', 'WorkBuddy 占位', 'workbuddy'))

    def test_legacy_events_backfill_project_and_conversation_on_startup(self):
        scheduler = self.open_scheduler()
        task = scheduler.update(self.fields)
        scheduler.close()
        connection = sqlite3.connect(self.data / 'scheduler.sqlite3')
        connection.execute('DROP TABLE events')
        connection.execute('''
            CREATE TABLE events (
                id INTEGER PRIMARY KEY, at REAL NOT NULL, task_id TEXT NOT NULL,
                name TEXT NOT NULL, result TEXT NOT NULL, message TEXT NOT NULL
            )
        ''')
        connection.execute('INSERT INTO events (at, task_id, name, result, message) VALUES (?, ?, ?, ?, ?)',
                           (time.time(), task['id'], task['name'], 'saved', '旧记录'))
        connection.commit()
        connection.close()
        scheduler = self.open_scheduler()
        self.addCleanup(scheduler.close)
        event = scheduler.state()['events'][0]
        self.assertEqual((event['project'], event['thread_id'], event['conversation'], event['platform']),
                         (str(self.root), 'target-thread', '夜间任务', 'codex'))

    def test_dashboard_uses_an_available_port_and_checks_the_instance_record(self):
        scheduler = self.open_scheduler()
        self.addCleanup(scheduler.close)
        with socket.socket() as occupied:
            occupied.bind(('127.0.0.1', 0))
            occupied.listen()
            preferred = occupied.getsockname()[1]
            with patch.object(web_server, 'PORT', preferred):
                server = create_server(scheduler)
            self.assertNotEqual(server.server_port, preferred)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.assertEqual(web_server.existing_dashboard(self.data), web_server.address(server))
        self.assertIsNone(web_server.existing_dashboard(self.root / 'other-profile'))


class CodexTests(unittest.TestCase):
    def test_codex_project_list_reads_project_roots_and_filters_missing_paths(self):
        project = str(Path.cwd())
        missing = str(Path(project).parent / 'codex-missing-project-for-test')
        rows = [
            {'id': 'p1', 'name': '项目 A', 'roots': [{'path': project}, {'path': missing}], 'recencyAt': 123},
            {'id': 'p2', 'name': '重复路径', 'roots': [{'path': project}], 'recencyAt': 100},
        ]
        calls = []

        class Server:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def pages(self, method, params):
                calls.append((method, params))
                return iter(rows)

        with patch('scheduler_app.codex.AppServer', Server):
            projects = codex.list_projects()
        self.assertEqual(projects, [{'id': 'p1', 'name': '项目 A', 'path': project, 'recencyAt': 123}])
        self.assertEqual(calls[0][0], 'project/list')
        self.assertEqual((calls[0][1]['sortKey'], calls[0][1]['sortDirection']),
                         ('recencyAt', 'desc'))

    def test_transient_interrupted_projection_can_finish_normally(self):
        elapsed = 0

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        turn = {'id': 'original-turn'}
        readings = [dict(turn, status='interrupted'), dict(turn, status='interrupted'),
                    dict(turn, status='completed')]
        accepted = []
        with patch.object(codex, 'queued_turn', side_effect=readings), \
                patch.object(codex.time, 'monotonic', side_effect=lambda: elapsed), \
                patch.object(codex.time, 'sleep', side_effect=advance):
            codex.observe_desktop_turn(None, 'target-thread', 'message-id', accepted.append)
        self.assertEqual(accepted, ['original-turn'])

    def test_desktop_owner_is_distinct_from_cli_using_the_same_binary(self):
        package = Path('Program Files', 'WindowsApps', 'OpenAI.Codex_1_x64', 'app')
        process = lambda path, parent: {'ExecutablePath': str(path), 'ParentProcessId': parent}
        processes = {10: process(package / 'ChatGPT.exe', 1),
                     20: process(package / 'resources' / 'codex.exe', 10),
                     30: process(package / 'resources' / 'codex.exe', 2)}
        self.assertTrue(is_desktop_process(20, processes))
        self.assertFalse(is_desktop_process(30, processes))

    def test_remaining_quota_uses_window_duration_and_does_not_guess_missing_usage(self):
        limits = {'primary': {'windowDurationMins': 10080, 'usedPercent': 64},
                  'secondary': {'windowDurationMins': 300, 'usedPercent': 86.5}}
        primary, weekly = codex.quota_summary(limits)['windows']
        self.assertEqual((primary['label'], primary['remainingPercent']), ('5小时剩余额度', 13.5))
        self.assertEqual((weekly['label'], weekly['remainingPercent']), ('周剩余额度', 36))
        unreported = codex.quota_summary({'primary': {'windowDurationMins': 15, 'usedPercent': 65}})
        self.assertEqual([window['remainingPercent'] for window in unreported['windows']], [None, None])

    def test_checked_session_and_model_limits(self):
        project = str(Path.cwd())
        task = dict(project=project, thread_id='selected-thread', prompt='继续',
                    model='selected-model', mode='reset', quota_blocked=False)
        requests = []
        native_queue = {}

        class Server:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def request(self, method, params=None, **_):
                requests.append((method, params))
                if method == 'account/rateLimits/read':
                    return {'rateLimits': {'primary': {'usedPercent': 10}}}
                if method == 'thread/read':
                    return {'thread': {'id': 'selected-thread', 'cwd': project, 'model': 'selected-model'}}
                if method == 'thread/queue/add':
                    native_queue.update(params)
                    return {'queuedSubmission': {'id': 'queue-receipt',
                                                 'clientUserMessageId': params['clientUserMessageId']}}
                if method == 'thread/turns/list':
                    return {'data': [{'id': 'older-turn', 'status': 'failed', 'items': [
                        {'type': 'userMessage', 'clientId': 'unrelated'}]},
                        {'id': 'new-turn', 'status': 'completed', 'items': [
                            {'type': 'userMessage', 'clientId': native_queue['clientUserMessageId']}]}]}
                raise AssertionError(method)

        with patch('scheduler_app.codex.AppServer', Server), patch('scheduler_app.codex.open_desktop') as open_desktop, \
                patch('scheduler_app.codex.require_desktop_owner') as require_owner:
            codex.run_task(task, lambda receipt: self.assertEqual(receipt, 'queue-receipt'),
                           lambda turn: self.assertEqual(turn, 'new-turn'))
            with self.assertRaisesRegex(RuntimeError, '不属于该项目'):
                codex.run_task(dict(task, project=str(Path(project).parent)), self.fail, self.fail)
            open_desktop.assert_called_once_with('selected-thread')
            require_owner.assert_called_once_with('selected-thread')
            require_owner.side_effect = RuntimeError('会话由独立 CLI 持有')
            with self.assertRaisesRegex(RuntimeError, '独立 CLI'):
                codex.run_task(task, self.fail, self.fail)
        adds = [params for method, params in requests if method == 'thread/queue/add']
        self.assertEqual(len(adds), 1)
        self.assertEqual(adds[0]['threadId'], 'selected-thread')
        self.assertNotIn('model', adds[0])
        self.assertEqual(codex.retry_at({'primary': {'usedPercent': 100, 'resetsAt': 300},
                                       'secondary': {'usedPercent': 100, 'resetsAt': 800}}, 100), 800)

    def test_model_difference_switches_via_codex_resume_before_queue(self):
        project = str(Path.cwd())
        task = dict(project=project, thread_id='selected-thread', prompt='继续',
                    model='selected-model', mode='reset', quota_blocked=False)
        current_model = ['old-model']
        requests = []
        native_queue = {}

        class Server:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def pages(self, method, params):
                requests.append((method, params))
                if method == 'model/list':
                    return iter([{'id': 'selected-model', 'model': 'selected-model',
                                  'displayName': 'Selected Model'}])
                raise AssertionError(method)

            def request(self, method, params=None, **_):
                requests.append((method, params))
                if method == 'account/rateLimits/read':
                    return {'rateLimits': {'primary': {'usedPercent': 10}}}
                if method == 'thread/read':
                    return {'thread': {'id': 'selected-thread', 'cwd': project, 'name': '目标会话',
                                       'model': current_model[0], 'canAcceptDirectInput': True}}
                if method == 'thread/resume':
                    current_model[0] = params['model']
                    return {'model': params['model'], 'thread': {'id': 'selected-thread',
                                                                 'model': params['model']}}
                if method == 'thread/queue/add':
                    native_queue.update(params)
                    return {'queuedSubmission': {'id': 'queue-receipt',
                                                 'clientUserMessageId': params['clientUserMessageId']}}
                if method == 'thread/turns/list':
                    return {'data': [{'id': 'new-turn', 'status': 'completed', 'items': [
                        {'type': 'userMessage', 'clientId': native_queue['clientUserMessageId']}]}]}
                raise AssertionError(method)

        with patch('scheduler_app.codex.AppServer', Server), \
                patch('scheduler_app.codex.open_desktop'), \
                patch('scheduler_app.codex.require_desktop_owner'), \
                patch('scheduler_app.codex.switch_desktop_model') as switch_ui:
            codex.run_task(task, lambda receipt: self.assertEqual(receipt, 'queue-receipt'),
                           lambda turn: self.assertEqual(turn, 'new-turn'))
        switch_ui.assert_not_called()
        self.assertIn(('thread/resume', {'threadId': 'selected-thread', 'model': 'selected-model',
                                         'excludeTurns': True}), requests)
        self.assertEqual(current_model, ['selected-model'])
        self.assertEqual(native_queue['threadId'], 'selected-thread')

    def test_active_desktop_session_switches_model_in_ui_when_resume_is_blocked(self):
        project = str(Path.cwd())
        task = dict(project=project, thread_id='selected-thread', prompt='继续',
                    model='selected-model', mode='reset', quota_blocked=False)
        current_model = ['old-model']
        events = []
        native_queue = {}

        class Server:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def pages(self, method, params):
                events.append((method, params))
                if method == 'model/list':
                    return iter([{'id': 'selected-model', 'model': 'selected-model',
                                  'displayName': 'Selected Model'},
                                 {'id': 'old-model', 'model': 'old-model', 'displayName': 'Old Model'}])
                raise AssertionError(method)

            def request(self, method, params=None, **_):
                events.append((method, params))
                if method == 'account/rateLimits/read':
                    return {'rateLimits': {'primary': {'usedPercent': 10}}}
                if method == 'thread/read':
                    return {'thread': {'id': 'selected-thread', 'cwd': project, 'name': '目标会话',
                                       'model': current_model[0], 'canAcceptDirectInput': True}}
                if method == 'thread/resume':
                    raise codex.RpcError('thread/resume：thread selected-thread already has an active writer')
                if method == 'thread/queue/add':
                    native_queue.update(params)
                    return {'queuedSubmission': {'id': 'queue-receipt',
                                                 'clientUserMessageId': params['clientUserMessageId']}}
                if method == 'thread/turns/list':
                    return {'data': [{'id': 'new-turn', 'status': 'completed', 'items': [
                        {'type': 'userMessage', 'clientId': native_queue['clientUserMessageId']}]}]}
                raise AssertionError(method)

        def switch_ui(title, model_id, model_name, known_names):
            events.append(('switch-ui', title, model_id, model_name, tuple(known_names)))
            current_model[0] = model_id
            return model_name

        with patch('scheduler_app.codex.AppServer', Server), \
                patch('scheduler_app.codex.open_desktop'), \
                patch('scheduler_app.codex.require_desktop_owner'), \
                patch('scheduler_app.codex.switch_desktop_model', side_effect=switch_ui) as switch_mock:
            codex.run_task(task, lambda receipt: self.assertEqual(receipt, 'queue-receipt'),
                           lambda turn: self.assertEqual(turn, 'new-turn'))
        switch_mock.assert_called_once()
        self.assertLess([event[0] for event in events].index('thread/resume'),
                        [event[0] for event in events].index('switch-ui'))
        self.assertLess([event[0] for event in events].index('switch-ui'),
                        [event[0] for event in events].index('thread/queue/add'))
        switched = next(event for event in events if event[0] == 'switch-ui')
        self.assertEqual(switched[1:4], ('目标会话', 'selected-model', 'Selected Model'))
        self.assertIn('Old Model', switched[4])

    def test_new_project_session_is_created_named_and_handed_to_desktop(self):
        project = str(Path.cwd())
        task = dict(project=project, thread_id='', create_new=True, session_name='夜间新会话',
                    prompt='开始任务', model='selected-model', mode='reset', quota_blocked=False)
        events = []
        native_queue = {}

        class Server:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def pages(self, method, params):
                events.append((method, params))
                return iter(())

            def request(self, method, params=None, **_):
                events.append((method, params))
                if method == 'account/rateLimits/read':
                    return {'rateLimits': {'primary': {'usedPercent': 10}}}
                if method == 'thread/start':
                    return {'thread': {'id': 'created-thread', 'cwd': project}, 'model': 'selected-model'}
                if method == 'thread/name/set':
                    return {}
                if method == 'thread/read':
                    return {'thread': {'id': 'created-thread', 'cwd': project,
                                       'model': 'selected-model', 'canAcceptDirectInput': True}}
                if method == 'thread/queue/add':
                    native_queue.update(params)
                    return {'queuedSubmission': {'id': 'queue-receipt',
                                                 'clientUserMessageId': params['clientUserMessageId']}}
                if method == 'thread/turns/list':
                    return {'data': [{'id': 'new-turn', 'status': 'completed', 'items': [
                        {'type': 'userMessage', 'clientId': native_queue['clientUserMessageId']}]}]}
                raise AssertionError(method)

        def save_thread(thread_id):
            events.append(('save-thread', thread_id))

        def open_desktop(thread_id):
            events.append(('open-desktop', thread_id))

        def require_owner(thread_id):
            events.append(('desktop-owner', thread_id))

        with patch('scheduler_app.codex.AppServer', Server), \
                patch('scheduler_app.codex.open_desktop', side_effect=open_desktop), \
                patch('scheduler_app.codex.require_desktop_owner', side_effect=require_owner):
            codex.run_task(task, lambda receipt: self.assertEqual(receipt, 'queue-receipt'),
                           lambda turn: self.assertEqual(turn, 'new-turn'), save_thread)

        names = [name for name, _ in events]
        self.assertLess(names.index('thread/start'), names.index('thread/name/set'))
        self.assertLess(names.index('thread/name/set'), names.index('save-thread'))
        self.assertLess(names.index('save-thread'), names.index('open-desktop'))
        self.assertLess(names.index('open-desktop'), names.index('desktop-owner'))
        self.assertLess(names.index('desktop-owner'), names.index('thread/queue/add'))
        self.assertIn(('save-thread', 'created-thread'), events)
        self.assertIn(('open-desktop', 'created-thread'), events)
        started = next(params for method, params in events if method == 'thread/start')
        self.assertEqual((started['cwd'], started['model'], started['ephemeral']),
                         (project, 'selected-model', False))
        named = next(params for method, params in events if method == 'thread/name/set')
        self.assertEqual((named['threadId'], named['name']), ('created-thread', '夜间新会话'))
        self.assertEqual(native_queue['threadId'], 'created-thread')

    def test_new_session_is_not_created_while_quota_is_exhausted(self):
        project = str(Path.cwd())
        task = dict(project=project, thread_id='', create_new=True, session_name='夜间新会话',
                    prompt='开始任务', model='', mode='reset', quota_blocked=False)
        requests = []

        class Server:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def request(self, method, params=None, **_):
                requests.append((method, params))
                if method == 'account/rateLimits/read':
                    return {'rateLimits': {'primary': {'usedPercent': 100,
                                                       'windowDurationMins': 300,
                                                       'resetsAt': time.time() + 300}}}
                raise AssertionError(method)

        with patch('scheduler_app.codex.AppServer', Server):
            with self.assertRaises(codex.QuotaWait):
                codex.run_task(task, self.fail, self.fail, self.fail)
        self.assertEqual([method for method, _ in requests], ['account/rateLimits/read'])


class CodexUITests(unittest.TestCase):
    def test_desktop_model_switch_uses_stdin_payload_and_reports_success(self):
        output = b'CODEX_MODEL_STAGE|selecting\nCODEX_MODEL_SWITCHED|GPT-6.2 Sol\n'
        result = subprocess.CompletedProcess([], 0, output, b'')
        with patch.object(codex_ui.os, 'name', 'nt'), \
                patch.object(codex_ui.subprocess, 'run', return_value=result) as run:
            label = codex_ui.switch_desktop_model('目标会话', 'gpt-6.2-sol', 'GPT-6.2-Sol',
                                                  ['GPT-6.3-Astra', 'GPT-6.2-Sol'])
        self.assertEqual(label, 'GPT-6.2 Sol')
        script, payload = run.call_args.kwargs['input'].splitlines()
        self.assertEqual(base64.b64decode(script).decode(), codex_ui.MODEL_SWITCH_SCRIPT)
        decoded = json.loads(base64.b64decode(payload).decode())
        self.assertEqual((decoded['threadTitle'], decoded['modelId'], decoded['modelName']),
                         ('目标会话', 'gpt-6.2-sol', 'GPT-6.2-Sol'))
        self.assertEqual(decoded['knownNames'], ['GPT-6.3-Astra', 'GPT-6.2-Sol'])
        self.assertNotIn('目标会话', ' '.join(run.call_args.args[0]))

    def test_desktop_model_switch_failure_includes_stage_and_diagnostic(self):
        output = 'CODEX_MODEL_STAGE|activating\nCODEX_MODEL_ERROR|未找到目标会话\n'.encode()
        result = subprocess.CompletedProcess([], 1, output, b'')
        with patch.object(codex_ui.os, 'name', 'nt'), \
                patch.object(codex_ui.subprocess, 'run', return_value=result):
            with self.assertRaisesRegex(codex_ui.ModelSwitchError, '定位并激活目标 Codex 会话.*未找到目标会话'):
                codex_ui.switch_desktop_model('目标会话', 'gpt-6.2-sol', 'GPT-6.2-Sol', [])


if __name__ == '__main__':
    unittest.main()
