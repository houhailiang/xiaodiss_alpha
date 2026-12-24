import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit


ERP = 'https://chengkai.alperp.cn'
LOGIN_CHECK = ERP + '/api/browser/login?action=CheckPageIdentity'
TOKEN = re.compile(r'(?:^|;\s*)(erp_token=[^;\r\n]+)')


def session_headers(headers):
    headers = {k.lower(): v for k, v in headers.items()}
    token = TOKEN.search(headers.get('cookie', ''))
    page_identity = headers.get('x-alpha-page-identity', '')
    if token and re.fullmatch(r'[A-Za-z0-9._~+=/-]+', page_identity):
        return {
            'Cookie': token[1],
            'X-Alpha-Page-Identity': page_identity,
            'X-Requested-With': 'XMLHttpRequest',
            'Referer': ERP + '/',
        }
    return None


def from_clipboard():
    if os.name != "nt":
        raise RuntimeError("剪贴板复用仅支持 Windows，请使用专用 Chrome 登录")
    result = subprocess.run(
        ['powershell.exe', '-NoProfile', '-Command', 'Get-Clipboard -Raw'],
        capture_output=True, check=True, timeout=8,
    )
    source = result.stdout.decode('utf-8', errors='replace').strip()
    prefix = re.match(r'^fetch\("([^"]+)"\s*,\s*', source)
    if prefix is None or prefix[1] != LOGIN_CHECK:
        raise RuntimeError('剪贴板需要是当前 ERP 的 CheckPageIdentity 请求（Copy as fetch (Node.js)）')
    subprocess.run(['powershell.exe', '-NoProfile', '-Command', 'Set-Clipboard -Value " "'],
                   capture_output=True, check=True, timeout=8)
    try:
        options, _ = json.JSONDecoder().raw_decode(source[prefix.end():])
        headers = session_headers(options['headers'])
    except (KeyError, TypeError, ValueError):
        headers = None
    if not headers:
        raise RuntimeError('该请求缺少有效的 ERP token 或页面身份头')
    return headers


def chrome_binary():
    if os.name == 'nt':
        for loc in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA'):
            folder = os.environ.get(loc)
            if folder:
                exe = Path(folder) / 'Google/Chrome/Application/chrome.exe'
                if exe.is_file():
                    return exe
    elif sys.platform == 'darwin':
        app = Path('Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
        for prefix in (Path('/'), Path.home()):
            if (prefix / app).is_file():
                return prefix / app
    else:
        for name in ('google-chrome', 'google-chrome-stable', 'chromium'):
            exe = shutil.which(name)
            if exe:
                return Path(exe)
    raise RuntimeError('未找到 Google Chrome')


def profile_directory():
    if os.name == 'nt':
        state = Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData/Local'))
    elif sys.platform == 'darwin':
        state = Path.home() / 'Library/Application Support'
    else:
        state = Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local/state'))
    return state / 'Codex/ErpReceiptChrome'


def debug_port(profile):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        port = int((profile / 'DevToolsActivePort').read_text().splitlines()[0])
        base = f'http://127.0.0.1:{port}'
        with opener.open(base + '/json/version', timeout=1) as response:
            info = json.load(response)
        if info.get('webSocketDebuggerUrl', '').endswith(
            (profile / 'DevToolsActivePort').read_text().splitlines()[1]
        ):
            return opener, base
    except (OSError, ValueError, IndexError):
        pass
    return opener, None


def from_chrome(url=ERP + "/", waiter=None, label="ERP"):
    from websockets.exceptions import WebSocketException
    from websockets.sync.client import connect

    profile = profile_directory()
    opener, base = debug_port(profile)
    if not base:
        profile.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(
            [str(chrome_binary()), f'--user-data-dir={profile}',
             '--remote-debugging-port=0', '--remote-debugging-address=127.0.0.1',
             '--no-first-run', '--no-default-browser-check', 'about:blank'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 15
        while not base and time.monotonic() < deadline:
            time.sleep(0.3)
            opener, base = debug_port(profile)
    if not base:
        raise RuntimeError('收款专用 Chrome 无法连接')
    with opener.open(base + '/json/list', timeout=5) as response:
        tabs = json.load(response)
    target = next((tab for tab in tabs if tab.get('type') == 'page' and
                   (tab['url'] == 'about:blank' or tab['url'].startswith(url))), None)
    if not target:
        req = urllib.request.Request(base + '/json/new?about:blank', method='PUT')
        with opener.open(req, timeout=5) as response:
            target = json.load(response)
    socket_url = target['webSocketDebuggerUrl']
    if urlsplit(socket_url).hostname != '127.0.0.1':
        raise RuntimeError('Chrome 调试连接需要本机地址')
    print(f'请在打开的 {label} 页面完成登录。已登录时会自动继续。', flush=True, file=sys.stderr)
    try:
        with connect(socket_url, open_timeout=5, max_size=8 << 20, proxy=None) as socket:
            socket.send(json.dumps({'id': 1, 'method': 'Network.enable'}))
            while json.loads(socket.recv(timeout=5)).get('id') != 1:
                pass
            socket.send(json.dumps({'id': 2, 'method': 'Page.navigate', 'params': {'url': url}}))
            return (waiter or wait_for_session)(socket)
    except (OSError, WebSocketException, TimeoutError) as exc:
        raise RuntimeError(f'Chrome 连接中断（{type(exc).__name__}）') from None


def wait_for_session(socket):
    relevant = {}
    early_extra = {}
    verified_status = set()
    reading = {}
    rpc_id = 2
    deadline = time.monotonic() + 180
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            event = json.loads(socket.recv(timeout=min(10, remaining)))
        except TimeoutError:
            continue
        if event.get('id') in reading:
            headers = reading.pop(event['id'])
            result = event.get('result', {})
            try:
                body = result.get('body', '')
                if result.get('base64Encoded'):
                    body = base64.b64decode(body)
                if json.loads(body).get('Code') == 'OK':
                    return headers
            except (AttributeError, ValueError):
                pass
        if not event.get('method', '').startswith('Network.'):
            continue
        data = event['params']
        request_id = data.get('requestId')
        method = event['method']
        if method == 'Network.requestWillBeSent':
            request = data['request']
            if request['url'] == LOGIN_CHECK and request['method'] == 'POST':
                relevant[request_id] = {**request['headers'], **early_extra.pop(request_id, {})}
            else:
                early_extra.pop(request_id, None)
        elif method == 'Network.requestWillBeSentExtraInfo':
            if request_id in relevant:
                relevant[request_id].update(data['headers'])
            elif len(early_extra) < 128:
                # Keep only the app-specific identity head. It identifies an early ERP event.
                headers = {k.lower(): v for k, v in data['headers'].items()}
                if headers.get(':authority') == 'chengkai.alperp.cn' and headers.get(':path') == urlsplit(LOGIN_CHECK).path + '?action=CheckPageIdentity':
                    early_extra[request_id] = {k: headers[k] for k in ('cookie', 'x-alpha-page-identity') if k in headers}
        elif method == 'Network.responseReceived' and request_id in relevant:
            if data['response']['status'] == 200:
                verified_status.add(request_id)
        elif method in ('Network.loadingFinished', 'Network.loadingFailed') and request_id in relevant:
            headers = session_headers(relevant.pop(request_id))
            if method == 'Network.loadingFinished' and request_id in verified_status and headers:
                rpc_id += 1
                reading[rpc_id] = headers
                socket.send(json.dumps({'id': rpc_id, 'method': 'Network.getResponseBody',
                                        'params': {'requestId': request_id}}))
            verified_status.discard(request_id)
    raise RuntimeError('三分钟内没有收到 ERP 登录态校验请求，请完成登录后重试')
