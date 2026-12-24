"""Select full unpaid shipments and reconcile every line with the chosen documents."""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
import re

from alpha import ApiError, TOP_FIELDS, Unmatched, identifier, money, norm, now
from xiaodi import FORMAT


def half_sums(rows, target):
    sums = {0: [()]}
    for row in rows:
        amount = int(money(row['TotalAmount']) * 100)
        for total, paths in sorted(sums.items(), reverse=True):
            if total + amount <= target:
                new = sums.setdefault(total + amount, [])
                new.extend([path + (row,) for path in paths][:2 - len(new)])
    return sums


def match(rows, customer, amount, recent=20):
    amount = money(amount)
    candidates = []
    for row in rows:
        if (row.get('__BillCollaborationPage') != 'ChuHuoDan'
                or str(row.get('State_ShouKuan')) != '0'
                or not norm(row.get('PENO')).startswith('CH-')
                or norm(row.get('CompanyName')) != norm(customer)):
            continue
        if not identifier(row.get('BillID')) or not identifier(row.get('VendorID')):
            raise Unmatched('缺失出货单或客户 ID')
        if money(row['TotalAmount']) > 0:
            candidates.append(row)
    if not candidates:
        raise Unmatched('无同名客户的未收款、未通知出货单')
    if (len({str(r['VendorID']) for r in candidates}) != 1
            or len({str(r['BillID']) for r in candidates}) != len(candidates)
            or len({r['PENO'] for r in candidates}) != len(candidates)):
        raise Unmatched('同名客户 ID 不唯一或出货记录重复')
    singles = [r for r in candidates if money(r['TotalAmount']) == amount]
    if len(singles) > 1:
        raise Unmatched('多张同额出货单，无法唯一匹配')
    if singles:
        return singles
    if not 2 <= recent <= 32:
        raise ValueError('组合范围应为 2 至 32 张')
    candidates.sort(key=lambda r: (str(r['PEDate']), int(r['BillID'])), reverse=True)
    pool = candidates[:recent]
    target = int(amount * 100)
    mid = len(pool) // 2
    left, right = half_sums(pool[:mid], target), half_sums(pool[mid:], target)
    found = None
    for total, paths in left.items():
        for a in paths:
            for b in right.get(target - total, []):
                if found is not None:
                    raise Unmatched('多组出货单合计相同')
                found = a + b
    if not found:
        raise Unmatched('单张及近期组合金额均不匹配')
    return list(found)


def prepare(draft, rows, item, bank):
    data, lines = draft
    stamp = datetime.strptime(item['time'], FORMAT)
    peno = re.fullmatch(r'XSTZ-([0-9]{6})-[0-9]+', str(data.get('PENO') or ''))
    if not peno or peno[1] not in {now().strftime('%y%m%d'), stamp.strftime('%y%m%d')}:
        raise ApiError('草稿申请单号无效')
    by_id = {str(r['BillID']): r for r in rows}
    if (not lines or not isinstance(lines, list) or str(data.get('BillID')) != '0'
            or str(data.get('Types')) != '1' or data.get('CurrencyID') != 'RMB'
            or money(data.get('ExchangeRate')) != 1 or str(data.get('ChuHuoDan')) not in by_id
            or norm(data.get('CompanyName')) != item['customer']
            or {str(r['VendorID']) for r in rows} != {str(data.get('VendorID'))}):
        raise Unmatched('草稿客户、来源或币种异常')
    totals = defaultdict(Decimal)
    for line in lines:
        key = str(line.get('ChuHuoDan'))
        if (key not in by_id or line.get('ChuHuoDanNO') != by_id[key]['PENO']
                or line.get('CurrencyID') != 'RMB' or money(line.get('ExchangeRate')) != 1
                or money(line.get('HasPaid')) != money(line.get('Amount'))):
            raise Unmatched('草稿来源、币种或冲账金额异常')
        totals[key] += money(line['Amount'])
    amount = money(item['amount'])
    if (amount <= 0 or sum(totals.values()) != amount
            or totals != {k: money(r['TotalAmount']) for k, r in by_id.items()}):
        raise Unmatched('草稿明细与各出货单或小递货款不一致')
    top = {field: data.get(field, '') for field in TOP_FIELDS}
    top.update(KaiDan='', HistoryID='', PayAmount_YuShou='0', isSameCurrencyID='1',
               isFiles='', Types1='1', Balance='', ExchangeRate='1.0000', PEDate=item['time'],
               PayAmount=f'{amount:.2f}', BankID=bank['BillID'],
               BankID_text=f"{bank['BankName']}【{bank['AccountName']}】")
    return top, [dict(line, LAY_TABLE_INDEX=i) for i, line in enumerate(lines)]
