"""Xiaodiss client. Only the two order reads carry the session token."""
import hashlib
import json
import re
import time
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import requests

import vault
from alpha import ApiError, Unmatched, identifier, money, norm, now
from auth import TIMEOUT, direct
from erp_login import from_chrome

ORIGIN = 'https://xiaodiss.com'
LOGIN = ORIGIN + '/CRUD/CRUD-Co-Auth-login.do'
LIST = ORIGIN + '/CRUD/CRUD-Co-OM-getOrderList.do'
LOGS = ORIGIN + '/CRUD/CRUD-PM-OM-findOrderLogs.do'
ORDER_PAGE = ORIGIN + '/co/work/om/orderList'
IMAGE_HOST = 'xdobs.obs.cn-south-1.myhuaweicloud.com'
FORMAT = '%Y-%m-%d %H:%M:%S'


class Expired(ApiError):
    pass


def request(url, **fields):
    method = 'GET' if url == LOGS else 'POST'
    params = {'params' if method == 'GET' else 'data': {**fields, '_os': 1}}
    try:
        with direct() as http:
            response = http.request(method, url, headers={'Referer': ORDER_PAGE},
                                    **params, timeout=TIMEOUT, allow_redirects=False)
        if response.status_code in (301, 302, 401, 403):
            raise Expired('小递会话失效或无权访问')
        if response.status_code != 200:
            raise ApiError(f'小递返回 HTTP {response.status_code}')
        data = response.json(parse_float=str)
    except (requests.RequestException, ValueError):
        raise ApiError('小递请求中断或响应无法解析') from None
    if not isinstance(data, dict) or data.get('success') is not True:
        if isinstance(data, dict) and re.search('登录|登陆|token', str(data.get('msg')), re.I):
            raise Expired('小递会话已过期')
        raise ApiError('小递未接受本次请求')
    return data.get('result')


def password_login(user, password):
    # Match the desktop client protocol. Never persist these password equivalents.
    def digest(text):
        return hashlib.md5(text.encode('utf-8'), usedforsecurity=False).hexdigest()
    result = request(LOGIN, lgiName=user, lgiPwd=digest(password), lgiPwd2=digest(password + 'xd'))
    return result.get('tokenId') if isinstance(result, dict) else None


def browser_token(socket):
    rejected = set()
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        try:
            event = json.loads(socket.recv(timeout=5))
        except TimeoutError:
            continue
        if event.get('method') != 'Network.requestWillBeSent':
            continue
        req = event['params']['request']
        url = urlsplit(req['url'])
        if url.scheme != 'https' or url.netloc != 'xiaodiss.com' or not url.path.startswith('/CRUD/'):
            continue
        for part in [req.get('postData', ''), url.query]:
            token = parse_qs(part).get('tokenId', [''])[0]
            if token and token not in ('null', 'undefined') and token not in rejected:
                try:
                    page(token, now().date(), 1)
                except Expired:
                    rejected.add(token)
                    continue
                return token
    raise ApiError('请在专用 Chrome 完成小递登录并打开订单列表')


def page(token, day, index):
    data = request(LIST, tokenId=token, afterSaleStatus=-1, afterSaleTypes=0,
                   startDate=(day - timedelta(days=1)).isoformat(), endDate=day.isoformat(),
                   orderStatusIds='', page=index, rows=50, sidx='pfgStatusId', sord='desc')
    if not isinstance(data, dict) or not isinstance(data.get('rows'), list) or 'records' not in data:
        raise ApiError('小递订单列表格式变化')
    return data


def login(day):
    user, pwd = vault.credentials('xiaodi')
    cache = vault.read('xiaodi-session')
    if cache.get('user', '') == user and cache.get('token'):
        try:
            return cache['token'], page(cache['token'], day, 1)
        except Expired:
            pass
    if user and pwd:
        try:
            token = password_login(user, pwd)
            if token:
                first = page(token, day, 1)
                vault.write('xiaodi-session', dict(user=user, token=token))
                return token, first
        except ApiError:
            pass
    token = from_chrome(ORDER_PAGE, browser_token, '小递闪送')
    first = page(token, day, 1)
    vault.write('xiaodi-session', dict(user=user, token=token))
    return token, first


def paid(row):
    return str(row.get('pfgStatusId')) == '2' and row.get('pfgStatusName') in ('已收付', '已收款')


def orders(day, token, first):
    results, seen = [], set()
    index, data = 1, first
    while True:
        rows = data['rows']
        for row in rows:
            key = str(row.get('orderId'))
            if not identifier(key) or key in seen:
                raise ApiError('订单编号无效或翻页重复，请刷新后重试')
            seen.add(key)
            if paid(row):
                results.append(row)
        if not rows or not all(map(paid, rows)) or len(seen) >= int(data['records']):
            return results
        index += 1
        data = page(token, day, index)


def receipt_event(token, row):
    events = request(LOGS, orderId=row['orderId'], tokenId=token)
    if not isinstance(events, list):
        raise ApiError('轨迹格式变化')
    hits = [e for e in events if e.get('opTypeName') == '商户二维码收款']
    if len(hits) != 1:
        raise Unmatched('无商户二维码收款轨迹或有多次收款')
    e = hits[0]
    try:
        stamp = datetime.strptime(e['opTime'], FORMAT)
        created = datetime.strptime(row['createTime'], FORMAT)
    except (ValueError, TypeError, KeyError):
        raise Unmatched('收款或下单时间不明确') from None
    if stamp < created or stamp > now().replace(tzinfo=None):
        raise Unmatched('收款时间异常')
    customer, amount = norm(row.get('sendCname')), money(row.get('paymentForGoods'))
    if not customer or amount <= 0:
        raise Unmatched('送货客户为空或货款非正数')
    return dict(order=str(row['orderId']), customer=customer, amount=f'{amount:.2f}',
                time=stamp.strftime(FORMAT), hint=norm(e.get('opText'))), e.get('opImg')


def download(url):
    if not isinstance(url, str) or not re.fullmatch(
            r'https://' + re.escape(IMAGE_HOST) + r'/logs/[A-Za-z0-9_/-]+\.(?:jpe?g|png)', url, re.I):
        raise Unmatched('缺图、多图或凭证地址异常')
    try:
        with direct() as http, http.get(url, timeout=TIMEOUT, stream=True, allow_redirects=False) as r:
            if r.status_code != 200:
                raise Unmatched('收款图片无法下载')
            image = bytearray()
            for chunk in r.iter_content(65536):
                image.extend(chunk)
                if len(image) > 20 * 1024 * 1024:
                    raise Unmatched('收款图片超出 20 MB')
    except requests.RequestException:
        raise Unmatched('收款图片下载中断') from None
    if image.startswith(b'\xff\xd8\xff') and image.rstrip().endswith(b'\xff\xd9'):
        return bytes(image), '.jpg'
    if image.startswith(b'\x89PNG\r\n\x1a\n') and image.endswith(b'IEND\xaeB\x60\x82'):
        return bytes(image), '.png'
    raise Unmatched('凭证图片格式异常')
