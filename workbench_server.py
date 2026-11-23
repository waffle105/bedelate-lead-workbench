"""Run the shared workbench on one computer, optionally for phones on its LAN."""

import argparse
import base64
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import socket
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from facebook_search import Apify, ProviderError, normalized_name, page_url, safe_url


ROOT = Path(__file__).resolve().parent
APP_FILE = ROOT / '海外获客试点原型.html'
MAX_BODY = 8 * 1024 * 1024
LOCAL_HOSTS = {'127.0.0.1', 'localhost', '::1'}


def lan_addresses():
    addresses = set()
    try:
        addresses.update(socket.gethostbyname_ex(socket.gethostname())[2])
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            route.connect(('192.0.2.1', 80))
            addresses.add(route.getsockname()[0])
    except OSError:
        pass
    return sorted(address for address in addresses if not address.startswith(('127.', '169.254.')) and address != '0.0.0.0')


def website_key(row):
    return (urlsplit(safe_url(row.get('website'))).hostname or '').removeprefix('www.')


def merge_results(workspace, new_rows):
    seen_pages = {page_url(row.get('source')).casefold() for row in workspace['leads']} - {''}
    seen_companies = {(normalized_name(row['name']), website_key(row)) for row in workspace['leads'] + workspace['existing'] if row.get('name') and website_key(row)}
    added = 0
    for lead in new_rows:
        source = page_url(lead.get('source')).casefold()
        domain = website_key(lead)
        company = (normalized_name(lead['name']), domain)
        if source and source not in seen_pages and (not domain or company not in seen_companies):
            workspace['leads'].append(lead)
            added += 1
            seen_pages.add(source)
            if domain:
                seen_companies.add(company)
    return added


class Workbench:
    def __init__(self, directory, provider=None, lan=False, public_host='', password=''):
        self.directory = directory
        self.state_file = directory / 'workspace.json'
        self.state = json.loads(self.state_file.read_text(encoding='utf-8')) if self.state_file.exists() else {'revision': 0, 'workspace': None}
        self.provider = provider
        self.lan = lan
        self.public_host = public_host
        self.password = password or (secrets.token_urlsafe(16) if lan else '')
        self.addresses = lan_addresses() if lan else []
        self.lock = threading.RLock()
        self.job = None

    def shared_state(self):
        with self.lock:
            return json.loads(json.dumps(self.state))

    def save(self, workspace):
        state = {'revision': self.state['revision'] + 1, 'workspace': workspace}
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = self.state_file.with_suffix('.tmp')
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(self.state_file)
        self.state = state

    def replace(self, revision, workspace):
        with self.lock:
            if revision != self.state['revision']:
                return False
            self.save(workspace)
            return True

    def current_job(self):
        with self.lock:
            return self.job.copy() if self.job else None

    def start(self, terms, limit):
        with self.lock:
            if not self.provider:
                return HTTPStatus.SERVICE_UNAVAILABLE, {'error': '服务端尚未配置 Apify 访问令牌。'}
            if self.state['workspace'] is None:
                return HTTPStatus.CONFLICT, {'error': '工作台正在初始化，请稍后重试。'}
            if self.job and self.job['status'] == 'running':
                return HTTPStatus.ACCEPTED, {'job': self.current_job()}
            self.job = {'status': 'running', 'message': '正在创建检索任务…', 'keywordCount': len(terms)}
            threading.Thread(target=self.run, args=(self.provider, terms, limit), daemon=True).start()
            return HTTPStatus.ACCEPTED, {'job': self.current_job()}

    def run(self, provider, terms, limit):
        def progress(message):
            with self.lock:
                self.job['message'] = message

        try:
            rows, warnings = provider.search(terms, limit, progress)
            with self.lock:
                workspace = self.shared_state()['workspace']
                added = merge_results(workspace, rows)
                self.save(workspace)
                message = f'筛出 {len(rows)} 家候选企业，本批新增 {added} 家。'
                if warnings:
                    message += ' 本次部分阶段未完成：' + ' '.join(warnings)
                self.job.update(status='complete', message=message, found=len(rows), added=added, revision=self.state['revision'], warnings=warnings)
        except ProviderError as exc:
            with self.lock:
                self.job.update(status='failed', message=str(exc))
        except Exception:
            logging.exception('Workbench search failed')
            with self.lock:
                self.job.update(status='failed', message='检索任务未完成，请查看服务端日志。')


class Handler(BaseHTTPRequestHandler):
    timeout = 20

    @property
    def app(self):
        return self.server.workbench

    @property
    def is_local(self):
        return not self.app.public_host and self.client_address[0] in LOCAL_HOSTS and urlsplit('//' + self.headers.get('Host', '')).hostname in LOCAL_HOSTS

    def respond(self, status, payload, content_type='application/json; charset=utf-8', auth=False):
        body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Frame-Options', 'DENY')
        if auth:
            self.send_header('WWW-Authenticate', 'Basic realm="Lead Workbench", charset="UTF-8"')
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        host = self.headers.get('Host', '')
        allowed_hosts = {self.app.public_host} if self.app.public_host else LOCAL_HOSTS | set(self.app.addresses)
        try:
            hostname = urlsplit('//' + host).hostname
        except ValueError:
            hostname = None
        if hostname not in allowed_hosts:
            self.respond(HTTPStatus.FORBIDDEN, {'error': '请通过工作台的本机或局域网地址访问。'})
            return False
        if not self.is_local:
            code = base64.b64encode(f'workbench:{self.app.password}'.encode()).decode()
            if not self.app.password or not hmac.compare_digest(self.headers.get('Authorization', '').encode('utf-8'), ('Basic ' + code).encode()):
                self.respond(HTTPStatus.UNAUTHORIZED, {'error': '请输入工作台用户名和口令。'}, auth=True)
                return False
        if self.command in ('POST', 'PUT'):
            origin = self.headers.get('Origin')
            if origin and origin not in (f'http://{host}', f'https://{host}'):
                self.respond(HTTPStatus.FORBIDDEN, {'error': '此请求来源无法操作工作台。'})
                return False
        return True

    def read_json(self):
        if self.headers.get_content_type() != 'application/json':
            raise ValueError('请提交 JSON 数据。')
        length = int(self.headers.get('Content-Length', '0'))
        if length < 1 or length > MAX_BODY:
            raise ValueError('数据大小超出工作台单次保存范围。')
        data = json.loads(self.rfile.read(length))
        if not isinstance(data, dict):
            raise ValueError('数据格式有误。')
        return data

    def do_GET(self):
        if not self.allowed():
            return
        path = urlsplit(self.path).path
        if path in ('/', '/index.html'):
            self.respond(HTTPStatus.OK, APP_FILE.read_bytes(), 'text/html; charset=utf-8')
        elif path == '/api/state':
            self.respond(HTTPStatus.OK, self.app.shared_state())
        elif path == '/api/job':
            self.respond(HTTPStatus.OK, {'job': self.app.current_job()})
        elif path == '/api/config':
            info = {'ready': self.app.provider is not None, 'local': self.is_local}
            if self.is_local:
                info['urls'] = [f'http://{address}:{self.server.server_port}/' for address in self.app.addresses]
            self.respond(HTTPStatus.OK, info)
        elif path == '/api/mobile-access' and self.is_local and self.app.lan:
            self.respond(HTTPStatus.OK, {'username': 'workbench', 'password': self.app.password})
        else:
            self.respond(HTTPStatus.NOT_FOUND, {'error': '页面不存在。'})

    def do_PUT(self):
        if not self.allowed():
            return
        if urlsplit(self.path).path != '/api/state':
            self.respond(HTTPStatus.NOT_FOUND, {'error': '页面不存在。'})
            return
        try:
            data = self.read_json()
            workspace = data.get('workspace')
            if not isinstance(workspace, dict) or any(not isinstance(workspace.get(key), list) for key in ('leads', 'existing')):
                raise ValueError('企业清单格式有误。')
            for lead in workspace['leads'] + workspace['existing']:
                if not isinstance(lead, dict) or any(not isinstance(value, (str, bool, int)) for value in lead.values()):
                    raise ValueError('企业字段格式有误。')
            if not self.app.replace(data.get('revision'), workspace):
                self.respond(HTTPStatus.CONFLICT, {'error': '另一设备或检索任务已更新数据。本页修改仍在，可先导出备份后刷新。'})
                return
            self.respond(HTTPStatus.OK, {'revision': data['revision'] + 1})
        except (ValueError, TypeError) as exc:
            self.respond(HTTPStatus.BAD_REQUEST, {'error': str(exc) if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError) else '提交的工作台数据有误。'})
        except OSError:
            logging.exception('Unable to save workbench data')
            self.respond(HTTPStatus.INTERNAL_SERVER_ERROR, {'error': '服务端暂时无法保存。'})

    def do_POST(self):
        if not self.allowed():
            return
        path = urlsplit(self.path).path
        try:
            data = self.read_json()
            if path == '/api/config' and self.is_local:
                token = data.get('token')
                if not isinstance(token, str) or not 15 <= len(token) <= 160 or not token.isascii() or not all(char.isalnum() or char in '_-' for char in token):
                    raise ValueError('Apify 访问令牌格式有误。')
                self.app.provider = Apify(token)
                self.respond(HTTPStatus.OK, {'ready': True})
                return
            if path != '/api/search':
                self.respond(HTTPStatus.NOT_FOUND, {'error': '页面不存在。'})
                return
            terms = data.get('keywords')
            if not isinstance(terms, list) or not 1 <= len(terms) <= 40 or any(not isinstance(term, str) or not 1 <= len(term.strip()) <= 110 for term in terms):
                raise ValueError('请选择要检索的关键词。')
            limit = data.get('limit')
            if limit not in (30, 80, 150):
                raise ValueError('请选择有效的检索批量。')
            status, response = self.app.start(list(dict.fromkeys(term.strip() for term in terms)), limit)
            self.respond(status, response)
        except (ValueError, TypeError) as exc:
            self.respond(HTTPStatus.BAD_REQUEST, {'error': str(exc) if not isinstance(exc, json.JSONDecodeError) else '请求数据有误。'})

    def log_message(self, *_):
        pass


def create_server(host, port, app):
    server = ThreadingHTTPServer((host, port), Handler)
    server.workbench = app
    return server


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='贝德莱特海外获客工作台')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--lan', action='store_true', help='允许同一局域网内的手机访问')
    parser.add_argument('--open', action='store_true')
    args = parser.parse_args()
    token = os.environ.get('APIFY_TOKEN') or os.environ.get('APIFY_API_TOKEN')
    public_host = os.environ.get('WORKBENCH_PUBLIC_HOST', '').lower().strip()
    password = os.environ.get('WORKBENCH_PASSWORD', '')
    if public_host and (not re.fullmatch(r'(?:[a-z0-9-]+\.)+[a-z0-9-]+', public_host) or len(password) < 12):
        parser.error('网站部署需要有效域名，以及至少 12 个字符的 WORKBENCH_PASSWORD。')
    directory = Path(os.environ.get('WORKBENCH_DATA_DIR', str(ROOT / '.workbench')))
    app = Workbench(directory, Apify(token) if token else None, args.lan and not public_host, public_host, password if public_host else '')
    with create_server('0.0.0.0' if app.lan or public_host else '127.0.0.1', args.port, app) as server:
        local_url = f'http://127.0.0.1:{server.server_port}/'
        print(f'网站入口：https://{public_host}/' if public_host else f'电脑入口：{local_url}', flush=True)
        for address in app.addresses:
            print(f'同一 Wi-Fi 手机入口：http://{address}:{server.server_port}/', flush=True)
        if args.open and not public_host:
            threading.Thread(target=webbrowser.open, args=(local_url,), daemon=True).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
