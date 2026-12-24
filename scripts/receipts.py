"""Fetch evidence, reconcile a reviewed batch, submit once and verify."""
import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

import auth
import vault
import xiaodi
from alpha import (ApiError, AttachmentLinks, Erp, Unmatched, encoded, fingerprint,
                   identifier, lock_inbox, money, norm, now)
from matching import match, prepare


def emit(**fields):
    print(encoded(fields), flush=True)


def write_atomic(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


class Ledger:
    """Persist reservations before any upload, including ambiguous network failures."""
    def __init__(self, root):
        self.root = root / 'submitted'
        self.root.mkdir(exist_ok=True, mode=0o700)
        self.states = {p.stem: json.loads(p.read_text('utf8')) for p in self.root.glob('*.json')}

    def record(self, state, **changes):
        state.update(changes)
        key = state['order']
        write_atomic(self.root / (key + '.json'), encoded(state).encode())
        self.states[key] = state

    def check(self, item):
        for state in self.states.values():
            if (state['sha256'] == item['sha256']
                    or set(state['shipments']).intersection(item['shipments'])):
                raise Unmatched('图片或出货单已用于其他小递单，需核对')


def allocations(lines):
    amounts = {}
    for line in lines:
        number = line['ChuHuoDanNO']
        amounts[number] = amounts.get(number, 0) + money(line.get('HasPaid'))
    return {k: f'{v:.2f}' for k, v in amounts.items()}


def verify(api, ledger, state):
    bill_id = state.get('bill_id')
    if not bill_id:
        raise ApiError('上传或保存结果未知，请按申请单号核查，禁止自动重提')
    top, detail = api.notice_details(bill_id)
    actual_time = str(top.get('PEDate', '')).replace('T', ' ')[:19]
    lines = detail.get('rows') or []
    if (str(top.get('BillID')) != bill_id or top.get('PENO') != state['notice_no']
            or str(top.get('VendorID')) != state['vendor_id']
            or str(top.get('BankID')) != state['bank_id'] or top.get('CurrencyID') != 'RMB'
            or money(top.get('PayAmount')) != money(state['amount']) or actual_time != state['time']
            or allocations(lines) != state['allocations']
            or {line.get('ChuHuoDanNO') for line in lines} != set(state['shipments'])):
        raise ApiError('已保存，通知单详情待核对')
    links = AttachmentLinks(state['stored'])
    links.feed(api.attachments(state['notice_no'], bill_id))
    if not links.found:
        raise ApiError('已保存，附件待核对')
    ledger.record(state, stage='verified')


def submit(api, ledger, item, bank, top, lines, path):
    ledger.check(item)
    if item['order'] in ledger.states or fingerprint(path) != item['sha256']:
        raise Unmatched('订单已处理或图片内容发生变化')
    state = dict(item, allocations=allocations(lines), bank_id=str(bank['BillID']), vendor_id=str(top['VendorID']),
                 notice_no=top['PENO'])
    ledger.record(state, stage='uploading')
    stored = api.upload(path, top['PENO'])
    ledger.record(state, stored=stored, stage='saving')
    bill_id, number, warning = api.save(top, lines, stored)
    ledger.record(state, stage='saved', bill_id=bill_id, notice_no=number, warning=warning)
    verify(api, ledger, state)
    emit(order=item['order'], status='已保存并回查', notice=number, shipments=item['shipments'],
         amount=item['amount'], warning=warning)


def review(item, decision, banks):
    if not isinstance(decision, dict) or decision.get('ticket') != item['ticket']:
        raise Unmatched('缺少图片核对结果，或订单、凭证、匹配结果已变化')
    if money(decision.get('amount')) != money(item['amount']):
        raise Unmatched('图片实付金额与小递货款不一致')
    evidence = norm(decision.get('evidence'))
    if evidence not in {'兴业银行 王成开', '王成开', '北方大厦支行', '中国银行 北方大厦支行',
                        '微信', '微信 深圳市成凯电子有限公司', '深圳市成凯电子有限公司',
                        '支付宝', '支付宝 岑益锋', '岑益锋'}:
        raise Unmatched('图片收款方或支付渠道不明确')
    if '王成开' in evidence:
        account = '兴业银行'
    elif '北方大厦支行' in evidence:
        account = '中国银行'
    elif '支付宝' in evidence or '岑益锋' in evidence:
        account = '支付宝'
    else:
        account = '微信'
    if account not in banks:
        raise Unmatched('ERP 收款账户不存在或不唯一')
    return account, banks[account]


def plan(api, token, row, recent, folder, ledger):
    item, url = xiaodi.receipt_event(token, row)
    rows = match(api.receivables('', item['customer']), item['customer'], item['amount'], recent)
    item['shipments'] = [r['PENO'] for r in rows]
    image, ext = xiaodi.download(url)
    item['sha256'] = hashlib.sha256(image).hexdigest()
    ledger.check(item)
    source = [(str(r['BillID']), str(r['VendorID']), str(r['TotalAmount'])) for r in rows]
    item['ticket'] = hashlib.sha256(encoded([item, source]).encode()).hexdigest()
    path = folder / (item['sha256'] + ext)
    write_atomic(path, image)
    return item, rows, path


def conflicts(plans):
    counts = Counter(k for item, _, _ in plans for k in [item['sha256'], *item['shipments']])
    return {item['order'] for item, _, _ in plans
            if any(counts[k] > 1 for k in [item['sha256'], *item['shipments']])}


def run(api, ledger, args, decisions, rows, token, folder):
    plans = []
    errors = False
    for row in rows:
        key = str(row['orderId'])
        if key in ledger.states:
            state = ledger.states[key]
            if state['stage'] == 'saved':
                try:
                    verify(api, ledger, state)
                except (ApiError, Unmatched):
                    pass
            ok = state['stage'] == 'verified'
            errors |= not ok
            emit(order=key, status='已处理' if ok else '待核对，禁止重提',
                 notice=state['notice_no'], stage=state['stage'])
            continue
        try:
            plans.append(plan(api, token, row, args.recent, folder, ledger))
        except Unmatched as e:
            emit(order=key, status='跳过', reason=str(e))
    blocked = conflicts(plans)
    banks = api.banks() if plans and args.mode != 'scan' else {}
    for item, selected, path in plans:
        key = item['order']
        try:
            if key in blocked:
                raise Unmatched('本批多笔订单共用凭证或出货单')
            if args.mode == 'scan':
                emit(**item, image=str(path), status='待看图')
                continue
            if key not in decisions:
                emit(order=key, status='跳过', reason='未列入本次核对清单')
                continue
            account, bank = review(item, decisions[key], banks)
            if args.mode == 'submit':
                fresh = match(api.receivables('', item['customer']), item['customer'],
                              item['amount'], args.recent)
                for field in ('BillID', 'VendorID', 'PENO', 'TotalAmount'):
                    if [r[field] for r in fresh] != [r[field] for r in selected]:
                        raise Unmatched('提交前应收款发生变化')
            ids = ','.join(str(r['BillID']) for r in selected)
            top, lines = prepare(api.draft(ids), selected, item, bank)
            if args.mode == 'preview':
                emit(**item, status='可提交', account=account, bank=bank['BankName'])
            else:
                submit(api, ledger, item, bank, top, lines, path)
        except (Unmatched, ApiError) as e:
            if key in ledger.states:
                state = ledger.states[key]
                emit(order=key, status='待核对，禁止重提', notice=state['notice_no'],
                     stage=state['stage'], reason=str(e))
                return 2
            if isinstance(e, ApiError):
                raise
            emit(order=key, status='跳过', reason=str(e))
    for key in decisions.keys() - {str(row['orderId']) for row in rows}:
        emit(order=key, status='跳过', reason='不在近两天已收付订单内')
    return 2 if errors else 0


def main():
    parser = argparse.ArgumentParser(description='小递闪送 → 阿尔法销售收款通知')
    parser.add_argument('mode', choices=['scan', 'preview', 'submit', 'status'])
    parser.add_argument('--manifest', type=Path)
    parser.add_argument('--recent', type=int, default=20, choices=range(2, 33), metavar='2..32')
    args = parser.parse_args()
    decisions = {}
    if args.mode in ('preview', 'submit'):
        if not args.manifest:
            parser.error('请用 --manifest 指定核图清单')
        decisions = json.loads(args.manifest.read_text('utf-8-sig'), parse_float=str)
        if not isinstance(decisions, dict) or not decisions or not all(map(identifier, decisions)):
            parser.error('清单需为非空对象，以小递单号为键')
    root = vault.state_dir() / 'xiaodi'
    folder = root / 'images'
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / 'run.lock').open('a+b') as lock:
        lock_inbox(lock)
        ledger = Ledger(root)
        if args.mode == 'status':
            api = None
            try:
                for state in ledger.states.values():
                    if state['stage'] == 'saved':
                        api = api or Erp(auth.alpha_headers())
                        try:
                            verify(api, ledger, state)
                        except (Unmatched, ApiError):
                            pass
                    emit(**state)
            finally:
                if api:
                    api.http.close()
            return 2 if any(s['stage'] != 'verified' for s in ledger.states.values()) else 0
        day = now().date()
        token, first = xiaodi.login(day)
        rows = xiaodi.orders(day, token, first)
        emit(through=str(day), orders=first['records'], paid=len(rows))
        if not rows:
            return 0
        api = Erp(auth.alpha_headers())
        with closing(api.http):
            return run(api, ledger, args, decisions, rows, token, folder)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (RuntimeError, Unmatched) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
        print(f'本地文件或接口格式异常（{type(exc).__name__}），停止并核对状态', file=sys.stderr)
        sys.exit(2)
