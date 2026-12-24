import hashlib
import json
import mimetypes
import os
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from urllib.parse import unquote

import requests

from erp_login import ERP


PAGE = 'XSShouKuanTZ'
ZONE = timezone(timedelta(hours=8))
BANKS = {'微信': '微信(25.08.12)', '支付宝': '支付宝(25.08.12)',
         '兴业银行': '兴业银行深南支行', '中国银行': '中国银行股份有限公司深圳北方大厦支行'}
SAVE_FLAGS = dict(is_error='false', higher_edit='false', max_edit='false')
SEARCH = dict(BillDateType='all', BillDateType_text='所有日期', noshoukuan='on',
              noshoukuantz='on', DetailField='PartNo', DetailField_text='型号',
              RuKu_PENO='出货单', RuKu_PEDate='出货单', PayMoneyDate_text='应收',
              MainField='Tax', MainField_text='发票类型', no0ysk='on', noquankuan='on',
              CompanyType_text='按公司', OwnerType='OwnerID', OwnerType_text='拥有人',
              MainField2='CurrencyID', MainField2_text='币种')
TOP_FIELDS = ('XiaoShou ChuHuoDan BillID VendorID Types PENO PEDate OwnerID OwnerID_text '
              'PingTaiID PingTaiID_text CompanyName CurrencyID ExchangeRate UserId PayMethod '
              'DiscountAmt DeliveryCharge_YF Descr TaiTouID TaiTouID_text Tax Tax_text Files').split()


class ApiError(RuntimeError):
    pass


class Unmatched(ValueError):
    pass


def now():
    return datetime.now(ZONE)


def norm(value):
    return unicodedata.normalize('NFKC', '' if value is None else str(value)).strip()


def money(value):
    value = norm(value)
    if not re.fullmatch(r'-?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?', value):
        raise Unmatched('金额无法核对')
    try:
        amount = Decimal(value.replace(',', ''))
        if amount.is_finite() and amount == amount.quantize(Decimal('0.01')):
            return amount
    except (InvalidOperation, ValueError):
        pass
    raise Unmatched('金额无法核对')


def identifier(value):
    return re.fullmatch(r'[1-9][0-9]*', str(value or '')) is not None


def fields(key, values):
    return {f'{key}[{field}]': '' if value is None else str(value) for field, value in values.items()}


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


class Erp:
    def __init__(self, headers):
        self.http = requests.Session()
        self.http.trust_env = False
        self.http.headers.update(headers)
        self.http.headers['Accept'] = 'application/json, text/javascript, */*; q=0.01'

    def request(self, method, path, *, raw=False, **kwargs):
        try:
            response = self.http.request(method, ERP + path, timeout=(8, 30),
                                         allow_redirects=False, **kwargs)
        except requests.RequestException as exc:
            raise ApiError(f'ERP 请求中断（{type(exc).__name__}）') from None
        if response.status_code in (301, 302, 303, 307, 308, 401, 403):
            raise ApiError(f'ERP 要求重新认证或拒绝访问（HTTP {response.status_code}）')
        if response.status_code != 200:
            raise ApiError(f'ERP 返回 HTTP {response.status_code}')
        if raw:
            return response.content.decode('utf-8-sig', errors='replace')
        try:
            body = response.json()
        except ValueError:
            raise ApiError('ERP 返回了非 JSON 响应') from None
        if isinstance(body, dict) and (body.get('success') is False or body.get('msg') or
                                       body.get('Msg') or str(body.get('isLogin')).lower() == 'false'):
            raise ApiError('ERP 拒绝了请求或返回了业务提示，需核查原单')
        return body

    def banks(self):
        rows = self.request('GET', '/api/pay/bank/select', params={'BankName': '', 'formData': ''})
        if not isinstance(rows, list):
            raise ApiError('银行列表响应格式变化')
        accounts = {}
        for platform, label in BANKS.items():
            matches = [row for row in rows if norm(row.get('BankName')) == label and row.get('CurrencyID') == 'RMB']
            owner = {'兴业银行': '王成开', '中国银行': '深圳市成凯电子有限公司'}.get(platform)
            if owner:
                matches = [r for r in matches if norm(r.get('AccountName')) == owner]
            if len(matches) == 1 and identifier(matches[0].get('BillID')):
                accounts[platform] = matches[0]
        return accounts

    def receivables(self, number, customer):
        search = {**SEARCH, 'PENO': number, 'CompanyName': customer}
        rows = []
        for page in range(1, 101):
            data = self.request('POST', '/api/pay/yingshou/list',
                                params=dict(BillPage='YingShou', pageindex=page, pagesize=100),
                                data={**fields('searchData', search), 'searchData_More': '', 'formData': ''})
            if not isinstance(data, dict) or not isinstance(data.get('rows'), list) or not isinstance(data.get('total'), int):
                raise ApiError('应收列表响应格式变化')
            rows.extend(data['rows'])
            if len(rows) >= data['total']:
                return rows
            if not data['rows']:
                break
        raise ApiError('应收列表分页未取全')

    def draft(self, source_id):
        body = self.request('POST', '/api/sale/chuhuodan/view-build-xsshoukuantz',
                            params={'id': source_id}, data={'BillPage': 'ChuHuoDan', 'id': source_id})
        if not isinstance(body, list) or len(body) != 2 or not all(isinstance(item, dict) for item in body):
            raise ApiError('销售收款通知单取数响应格式变化')
        return body[0], body[1].get('rows')

    def attachments(self, peno, bill_id):
        params = dict(action='init_Bill_Files', BillPage=PAGE, PENO=peno, BillID=bill_id)
        body = self.request('POST', '/api/comm/attachments', params=params, raw=True,
                            data={k: v for k, v in params.items() if k != 'action'} | {'DownloadPENO': peno})
        if 'filesTable' not in body:
            raise ApiError('ERP 附件列表响应格式变化')
        return body

    def upload(self, path, peno):
        content_type = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
        with path.open('rb') as source:
            result = self.request('POST', '/api/uploader/attachments', raw=True,
                                  params=dict(BillPage=PAGE, BillID=0, PENO=peno),
                                  data=dict(para='', upload_type='order-pn-pic', id='WU_FILE_0',
                                            name=path.name, type=content_type, size=path.stat().st_size),
                                  files={'file': (path.name, source, content_type)})
        stored = result.strip()
        if not re.fullmatch(r'[a-zA-Z0-9\u4e00-\u9fa5_.-]+', stored) or not stored.lower().endswith(path.suffix.lower()):
            raise ApiError('上传响应未返回 ERP 已接受的附件文件名')
        return stored

    def notice_details(self, bill_id):
        lookup = dict(BillPage=PAGE, id=bill_id)
        detail = self.request('POST', '/api/comm/bill-operations',
                              params=dict(action='View', other_para='', **lookup), data=lookup)
        if not isinstance(detail, list) or len(detail) != 2 or not all(isinstance(part, dict) for part in detail):
            raise ApiError('收款通知详情响应格式变化')
        return detail

    def save(self, top, lines, stored):
        peno = top['PENO']
        params = dict(action='Save', BillID=0, **SAVE_FLAGS)
        body = self.request('POST', '/api/renshi/xsshoukuantz/operations', params=params, data={
            **fields('TopData', {**top, '_DraftFilePENOs': encoded([peno])}),
            'DetailData': encoded(lines), 'DetailData2': '[]', 'BillData[images]': stored + '$',
            'BillPage': PAGE, 'BillID': 0, **SAVE_FLAGS,
        })
        if not isinstance(body, dict) or not identifier(body.get('BillID')):
            raise ApiError('保存响应未返回有效通知单 ID')
        return str(body['BillID']), str(body.get('PENO') or peno), bool(body.get('PostCommitWarning'))


def fingerprint(path):
    with path.open('rb') as file:
        return hashlib.file_digest(file, 'sha256').hexdigest()


class AttachmentLinks(HTMLParser):
    def __init__(self, filename):
        super().__init__()
        self.filename_literal = filename
        self.filename = re.compile(r'(?<![\w.-])' + re.escape(filename) + r'(?![\w.-])')
        self.in_list = False
        self.depth = 0
        self.in_link = False
        self.found = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'table':
            if self.in_list or 'filesTable' in (attrs.get('class') or '').split():
                self.in_list = True
                self.depth += 1
        if self.in_list and tag in ('a', 'button'):
            self.in_link = any(attrs.get(k) for k in ('href', 'onclick', 'download'))
            values = (attrs.get(k) or '' for k in ('href', 'onclick', 'download', 'title', 'data-filename'))
            if any(self.filename.search(unquote(value)) for value in values):
                self.found = True

    def handle_data(self, data):
        if self.in_list and self.in_link and data.strip() == self.filename_literal:
            self.found = True

    def handle_endtag(self, tag):
        if tag in ('a', 'button'):
            self.in_link = False
        if tag == 'table' and self.in_list:
            self.depth -= 1
            self.in_list = self.depth > 0


def lock_inbox(lock):
    try:
        if os.name == 'nt':
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise RuntimeError('已有收款批次正在运行') from None
