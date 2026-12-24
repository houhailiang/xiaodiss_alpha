"""Alpha HTTPS authentication, shared by both receipt skills."""
import re
import secrets

import requests

import vault
from erp_login import ERP, LOGIN_CHECK, from_chrome, from_clipboard, session_headers

TIMEOUT = (8, 30)


def direct():
    session = requests.Session()
    session.trust_env = False
    return session


def valid(headers):
    if not headers or not session_headers(headers):
        return False
    try:
        with direct() as http:
            r = http.post(LOGIN_CHECK, headers=headers, allow_redirects=False, timeout=TIMEOUT)
        if r.status_code >= 500:
            raise RuntimeError('阿尔法服务暂不可用，保留会话')
        if r.status_code != 200:
            return False
        try:
            body = r.json()
        except ValueError:
            return False
        return isinstance(body, dict) and body.get('Code') == 'OK'
    except requests.RequestException:
        raise RuntimeError('阿尔法会话校验中断，未重复登录') from None


def page_headers(http, page):
    match = re.search(
        r'window\.alphaPageIdentity\s*=\s*\{[^{}]*?\bproof\s*:\s*["\x27]([^"\x27]+)',
        page.content.decode('utf-8-sig', 'replace'))
    token = http.cookies.get_dict().get('erp_token')
    if token and match and page.status_code == 200:
        return session_headers({'cookie': 'erp_token=' + token, 'x-alpha-page-identity': match[1]})


def password_login(user, password):
    with direct() as http:
        login = ERP + '/login'
        page = http.get(login, allow_redirects=False, timeout=TIMEOUT)
        if page.status_code != 200:
            return None
        xsrf = re.search(r'name="_xsrf"\s+value="([^"]+)"', page.content.decode('utf-8-sig', 'replace'))

        def stage(action, **extra):
            response = http.post(ERP + '/api/browser/login', params={'action': action},
                                 headers={'X-Requested-With': 'XMLHttpRequest', 'Referer': login},
                                 data=dict(personname=user, password=password, **extra),
                                 allow_redirects=False, timeout=TIMEOUT)
            if response.status_code == 200:
                data = response.json()
                if isinstance(data, dict) and isinstance(data.get('Msg'), str):
                    return data
            return None

        result = stage('Login', YZM_Code='')
        if not result or result.get('Mac'):
            return None
        if 'online' in result['Msg'] and result.get('PendingLoginProof'):
            result = stage('Logined', Mac=-1, PendingLoginProof=result['PendingLoginProof'])
        if not result or result['Msg']:
            return None
        # The normal login form posts a one-time entry value to the homepage.
        form = dict(ispost=1, entry_once='-'.join(str(secrets.randbits(32)) for _ in range(4)))
        if xsrf:
            form['_xsrf'] = xsrf[1]
        page = http.post(ERP + '/', data=form, headers={'Referer': login},
                         allow_redirects=False, timeout=TIMEOUT)
        if page.status_code in (302, 303) and page.headers.get('Location') in ('/', ERP + '/'):
            page = http.get(ERP + '/', allow_redirects=False, timeout=TIMEOUT)
        return page_headers(http, page)


def alpha_headers(clipboard=False):
    user, pwd = vault.credentials('alpha')
    cached = vault.read('alpha-session')
    if clipboard:
        headers = from_clipboard()
    else:
        headers = cached.get('headers')
        if cached.get('user', '') == user and valid(headers):
            return headers
        headers = None
        if user and pwd:
            try:
                headers = password_login(user, pwd)
            except (requests.RequestException, ValueError):
                pass
        if headers and valid(headers):
            vault.write('alpha-session', dict(user=user, headers=headers))
            return headers
        headers = from_chrome()
    if not valid(headers):
        raise RuntimeError('阿尔法登录未通过身份校验')
    vault.write('alpha-session', dict(user=user, headers=headers))
    return headers
