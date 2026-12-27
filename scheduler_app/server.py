import argparse
import errno
import hmac
import json
import os
import secrets
import threading
import time
import webbrowser
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import VERSION, codex, platforms
from .folder_picker import choose_folder
from .scheduler import HOME, Scheduler, SchedulerBusy

PORT = 8766
APP_ID = 'codex-scheduler-dashboard'
LOCATION_FILE = 'dashboard.json'
MAX_BODY = 640_000
ASSETS = Path(__file__).with_name('static')
PAGES = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/app.css': ('app.css', 'text/css; charset=utf-8'),
    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
}


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def _send(self, data, content_type, status=HTTPStatus.OK):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'self'; style-src 'self'; "
                         "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, value, status=HTTPStatus.OK):
        self._send(json.dumps(value, ensure_ascii=False).encode(), 'application/json; charset=utf-8', status)

    def _trusted_request(self, write):
        host = f'127.0.0.1:{self.server.server_port}'
        if self.headers.get('Host') != host:
            return False
        origin = self.headers.get('Origin')
        if origin is not None and origin != f'http://{host}':
            return False
        return not write or hmac.compare_digest(
            self.headers.get('X-Scheduler-Token', '').encode(), self.server.token.encode())

    def _content_length(self):
        value = self.headers.get('Content-Length', '')
        return int(value) if value.isascii() and value.isdecimal() and len(value) <= 6 else 0

    def _body(self):
        size = self._content_length()
        if not 0 < size <= MAX_BODY or self.headers.get_content_type() != 'application/json':
            raise ValueError('请求内容为空、格式错误或过大。')
        data = json.loads(self.rfile.read(size))
        if not isinstance(data, dict):
            raise ValueError('请求内容必须是 JSON 对象。')
        return data

    def _handle(self, method):
        if not self._trusted_request(method != 'GET'):
            size = self._content_length()
            if 0 < size <= MAX_BODY:
                try:
                    self.rfile.read(size)
                except OSError:
                    return
            self._json({'error': '请求来源未授权。'}, HTTPStatus.FORBIDDEN)
            return
        url = urlsplit(self.path)
        path = url.path
        scheduler = self.server.scheduler
        try:
            if method == 'GET' and path in PAGES:
                filename, content_type = PAGES[path]
                content = (ASSETS / filename).read_bytes()
                if path == '/':
                    content = content.replace(b'__VERSION__', VERSION.encode()).replace(
                        b'__TOKEN__', self.server.token.encode())
                self._send(content, content_type)
            elif method == 'GET' and path == '/api/state':
                self._json(scheduler.state())
            elif method == 'GET' and path == '/api/info':
                self._json({'app': APP_ID, 'instance': self.server.instance, 'version': VERSION})
            elif method == 'GET' and path == '/api/models':
                self._json(codex.list_models())
            elif method == 'GET' and path == '/api/platforms':
                self._json(platforms.list_platforms())
            elif method == 'GET' and path == '/api/threads':
                project = parse_qs(url.query).get('project', [''])[0]
                self._json(codex.list_threads(project))
            elif method == 'GET' and path == '/api/quota':
                self._json(codex.quota_summary(codex.quota()))
            elif method == 'POST' and path == '/api/projects/pick':
                self._pick_project()
            elif method == 'POST' and path == '/api/projects/import-codex':
                self._body()
                self._json(scheduler.import_codex_projects())
            elif method == 'DELETE' and path.startswith('/api/projects/'):
                scheduler.remove_project(path.removeprefix('/api/projects/'))
                self._json({'ok': True})
            elif method == 'POST' and path == '/api/tasks':
                self._json(scheduler.update(self._body()), HTTPStatus.CREATED)
            elif path.startswith('/api/tasks/'):
                self._task(method, path.removeprefix('/api/tasks/').split('/'))
            else:
                self._json({'error': '页面不存在。'}, HTTPStatus.NOT_FOUND)
        except KeyError as error:
            self._json({'error': str(error).strip("'")}, HTTPStatus.NOT_FOUND)
        except (ValueError, RuntimeError, OSError) as error:
            self._json({'error': str(error)[:1000]}, HTTPStatus.BAD_REQUEST)

    def _pick_project(self):
        self._body()
        if not self.server.picker_lock.acquire(blocking=False):
            raise ValueError('系统目录选择器已打开。')
        try:
            directory = choose_folder()
            self._json(self.server.scheduler.add_project(directory) if directory else None)
        finally:
            self.server.picker_lock.release()

    def _task(self, method, parts):
        task_id = parts[0]
        scheduler = self.server.scheduler
        if len(parts) == 1 and method == 'PATCH':
            self._json(scheduler.update(self._body(), task_id))
        elif len(parts) == 1 and method == 'DELETE':
            scheduler.delete(task_id)
            self._json({'ok': True})
        elif len(parts) == 2 and method == 'POST' and parts[1] in ('run', 'toggle'):
            action = scheduler.enqueue if parts[1] == 'run' else scheduler.toggle
            self._json(action(task_id, self._body().get('confirmed') is True))
        elif len(parts) == 2 and method == 'POST' and parts[1] == 'reconcile':
            self._body()
            self._json(scheduler.reconcile(task_id))
        else:
            self._json({'error': '操作不存在。'}, HTTPStatus.NOT_FOUND)

    def do_GET(self):
        self._handle('GET')

    def do_POST(self):
        self._handle('POST')

    def do_PATCH(self):
        self._handle('PATCH')

    def do_DELETE(self):
        self._handle('DELETE')

    def log_message(self, *_):
        pass


def create_server(scheduler, port=None):
    try:
        server = ThreadingHTTPServer(('127.0.0.1', PORT if port is None else port), Handler)
    except OSError as error:
        port_unavailable = error.errno == errno.EADDRINUSE or getattr(error, 'winerror', None) in (10013, 10048)
        if port is not None or not port_unavailable:
            raise
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.scheduler = scheduler
    server.token = secrets.token_urlsafe(32)
    server.instance = secrets.token_urlsafe(24)
    server.picker_lock = threading.Lock()
    location = scheduler.directory / LOCATION_FILE
    temporary = location.with_suffix('.tmp')
    try:
        temporary.write_text(json.dumps({'port': server.server_port, 'instance': server.instance}), encoding='utf-8')
        temporary.replace(location)
    except OSError:
        server.server_close()
        raise
    return server


def address(server):
    return f'http://127.0.0.1:{server.server_port}/'


def probe(port, route):
    connection = HTTPConnection('127.0.0.1', port, timeout=.5)
    try:
        connection.request('GET', route)
        response = connection.getresponse()
        return response.read(64_000) if response.status == 200 else b''
    except (OSError, HTTPException):
        return b''
    finally:
        connection.close()


def existing_dashboard(directory=HOME, port=PORT):
    location = Path(directory) / LOCATION_FILE
    try:
        record = json.loads(location.read_text(encoding='utf-8'))
        saved_port = record['port']
        if isinstance(saved_port, int) and 0 < saved_port < 65536:
            info = json.loads(probe(saved_port, '/api/info'))
            if info.get('app') == APP_ID and info.get('instance') == record['instance']:
                return f'http://127.0.0.1:{saved_port}/'
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass

    if Path(directory).resolve() == HOME.resolve() and 0 < port < 65536 and not probe(port, '/api/info'):
        page = probe(port, '/')
        if b'name="scheduler-token"' in page and '<title>Codex 任务管理器</title>'.encode() in page:
            return f'http://127.0.0.1:{port}/'
    return None


def wait_for_dashboard(directory=HOME, port=PORT):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        url = existing_dashboard(directory, port)
        if url:
            return url
        time.sleep(.2)
    return None


def open_dashboard(url):
    if os.name == 'nt':
        try:
            os.startfile(url)
            return
        except OSError:
            pass
    if not webbrowser.open(url, new=2):
        raise RuntimeError(f'无法打开默认浏览器，请手动打开 {url}')


def show_dashboard(url):
    try:
        open_dashboard(url)
    except (RuntimeError, OSError) as error:
        print(f'{error}  控制台地址  {url}', flush=True)
        return False
    return True


def main():
    parser = argparse.ArgumentParser(description=f'Codex 任务管理器 v{VERSION}')
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('--port', type=int, help=f'网页端口，默认优先使用 {PORT}')
    parser.add_argument('--data-dir', type=Path, default=HOME)
    parser.add_argument('--open', action='store_true', help='启动后打开浏览器')
    args = parser.parse_args()
    scheduler = None
    try:
        scheduler = Scheduler(args.data_dir)
        with create_server(scheduler, args.port) as server:
            scheduler.start()
            url = address(server)
            print(f'Codex 任务管理器 v{VERSION}  {url}', flush=True)
            if args.open:
                threading.Thread(target=show_dashboard, args=(url,), daemon=True).start()
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except SchedulerBusy as error:
        url = wait_for_dashboard(args.data_dir, PORT if args.port is None else args.port) if args.open else None
        if not url:
            parser.exit(1, f'{error} 未检测到可打开的管理页面。\n')
        print(f'使用已运行的任务管理器  {url}', flush=True)
        if not show_dashboard(url):
            parser.exit(1)
    except (OSError, RuntimeError) as error:
        parser.exit(1, f'{error}\n')
    finally:
        if scheduler:
            scheduler.close()


if __name__ == '__main__':
    main()
