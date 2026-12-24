"""Offline fixtures only. Run python -m unittest discover -s tests."""
from datetime import date
import itertools
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import alpha
import auth
from matching import match, prepare
import receipts as app
import xiaodi as xd


def row(i, amount):
    return {'__BillCollaborationPage': 'ChuHuoDan', 'State_ShouKuan': '0',
            'PENO': f'CH-{i}', 'VendorID': '3', 'BillID': str(i), 'CompanyName': '示例',
            'PEDate': '2026-01-01', 'TotalAmount': str(amount)}


def paid(i):
    return dict(orderId=i, pfgStatusId=2, pfgStatusName='已收付')


class Tests(unittest.TestCase):
    def test_single_first_and_ambiguous(self):
        rows = [row(1, 15), row(2, 5), row(3, 10)]
        self.assertEqual(match(rows, '示例', 15), rows[:1])
        for extra in [row(4, 15), row(4, 30) | {'VendorID': '9'}]:
            with self.assertRaises(alpha.Unmatched):
                match(rows + [extra], '示例', 15)
        with self.assertRaises(alpha.Unmatched):
            match(rows, '示例公司', 15)

    def test_exact_combinations(self):
        for amounts in ([1, 2, 3, 5, 5], [1, 2, 4, 8, 16], [1, 1, 1, 2, 2, 3]):
            rows = [row(i+1, a) for i, a in enumerate(amounts)]
            for target in range(1, sum(amounts)+2):
                combos = [c for size in range(1, len(rows)+1)
                          for c in itertools.combinations(rows, size)
                          if sum(int(r['TotalAmount']) for r in c) == target]
                singles = [c for c in combos if len(c) == 1]
                valid = singles or combos
                if len(valid) == 1:
                    self.assertCountEqual(match(rows, '示例', target), valid[0])
                else:
                    with self.assertRaises(alpha.Unmatched):
                        match(rows, '示例', target)

    def test_paging(self):
        data = dict(rows=[paid(i) for i in range(1, 51)], records=100)
        with patch.object(xd, 'page', return_value=dict(rows=[paid(51), dict(orderId=52)], records=100)) as p:
            self.assertEqual(len(xd.orders(date.today(), 'test', data)), 51)
            p.assert_called_once_with('test', date.today(), 2)
            data['rows'][2]['pfgStatusId'] = 1
            self.assertEqual(len(xd.orders(date.today(), 'test', data)), 49)
            self.assertEqual(p.call_count, 1)

    def test_form(self):
        with patch.object(xd, 'request', return_value=dict(rows=[], records=0)) as req:
            xd.page('test', date(2026, 1, 1), 1)
            params = req.call_args.kwargs
            self.assertEqual([params[k] for k in ('startDate', 'endDate', 'rows', 'sidx', 'sord')],
                             ['2025-12-31', '2026-01-01', 50, 'pfgStatusId', 'desc'])

    def test_proof(self):
        data = dict(ticket='test', amount='115', hint='支付宝收款')
        for proof, account in [('王成开', '兴业银行'), ('北方大厦支行', '中国银行'),
                               ('微信', '微信'), ('岑益锋', '支付宝')]:
            self.assertEqual(app.review(data, dict(data, evidence=proof), alpha.BANKS)[0], account)
        for bad in [dict(ticket='old'), dict(amount='111'), dict(evidence='微信 支付宝'), dict(evidence='银行')]:
            with self.assertRaises(alpha.Unmatched):
                app.review(data, dict(data, evidence='微信') | bad, alpha.BANKS)

    def test_skip_bad_images_and_multiple_logs(self):
        with patch.object(xd, 'request', return_value=[dict(opTypeName='商户二维码收款')]*2):
            with self.assertRaises(alpha.Unmatched):
                xd.receipt_event('test', paid(1))
        for bad in ['', 'https://localhost/logs/img.jpg', 'https://example.org/img.jpg']:
            with self.assertRaises(alpha.Unmatched):
                xd.download(bad)

    def fixture(self):
        rows = [row(1, '232.50'), row(2, '84.80')]
        stamp = '2026-01-01 11:12:13'
        header = dict(BillID=0, VendorID=3, Types=1, PENO='XSTZ-260101-001', CompanyName='示例',
                      CurrencyID='RMB', ExchangeRate=1, ChuHuoDan=2)
        bank = dict(BillID=12, AccountName='测试账户', BankName='测试银行')
        lines = [dict(ChuHuoDan=r['BillID'], ChuHuoDanNO=r['PENO'], CurrencyID='RMB',
                      ExchangeRate=1, HasPaid=r['TotalAmount'], Amount=r['TotalAmount']) for r in rows]
        item = dict(time=stamp, order='1', customer='示例', amount='317.30', shipments=['CH-1', 'CH-2'])
        return header, lines, rows, item, bank

    def test_batch(self):
        header, lines, rows, item, bank = self.fixture()
        top, detail = prepare((header, lines), rows, item, bank)
        self.assertEqual((top['PEDate'], top['PayAmount']), (item['time'], '317.30'))
        self.assertEqual([d['LAY_TABLE_INDEX'] for d in detail], [0, 1])
        lines[0].update(HasPaid=200, Amount=200)
        lines[1].update(HasPaid=117.30, Amount=117.30)
        with self.assertRaises(alpha.Unmatched):
            prepare((header, lines), rows, item, bank)

    def test_recovery(self):
        header, lines, rows, item, bank = self.fixture()
        top, detail = prepare((header, lines), rows, item, bank)
        for interrupt in [True, False]:
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                image = root / 'test.jpg'
                image.write_bytes(b'fixture')
                item['sha256'] = alpha.fingerprint(image)
                api = Mock()
                api.upload.return_value = 'test.jpg'
                ledger = app.Ledger(root)
                args = (api, ledger, item, bank, top, detail, image)
                if interrupt:
                    api.save.side_effect = alpha.ApiError('timeout')
                    with self.assertRaises(alpha.ApiError):
                        app.submit(*args)
                else:
                    api.save.return_value = ('5', top['PENO'], False)
                    api.notice_details.return_value = (dict(top, BillID=5), dict(rows=lines))
                    api.attachments.return_value = '<table class="filesTable"><a href="/test.jpg">test.jpg</a></table>'
                    with patch.object(app, 'emit'):
                        app.submit(*args)
                    lines[0]['HasPaid'] = 200
                    lines[1]['HasPaid'] = 117.30
                    with self.assertRaises(alpha.ApiError):
                        app.verify(api, ledger, ledger.states['1'])
                    lines[0]['HasPaid'] = '232.50'
                    lines[1]['HasPaid'] = '84.80'
                restored = app.Ledger(root)
                self.assertEqual(restored.states['1']['stage'], 'saving' if interrupt else 'verified')
                with self.assertRaises(alpha.Unmatched):
                    restored.check(item)
                self.assertEqual(api.save.call_count, 1)

    def test_xiaodi_cache(self):
        with patch.object(xd.vault, 'credentials', return_value=('u', 'pw')), \
             patch.object(xd.vault, 'read', return_value=dict(user='u', token='old')), \
             patch.object(xd.vault, 'write') as store, patch.object(xd, 'from_chrome') as chrome, \
             patch.object(xd, 'page', side_effect=[{}, xd.Expired(), {}]), \
             patch.object(xd, 'password_login', return_value='new') as login:
            self.assertEqual(xd.login(date.today())[0], 'old')
            login.assert_not_called()
            self.assertEqual(xd.login(date.today())[0], 'new')
            login.assert_called_once()
            store.assert_called_once()
            chrome.assert_not_called()


if __name__ == '__main__':
    unittest.main()
