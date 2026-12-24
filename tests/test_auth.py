import sys
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import auth


class Authentication(unittest.TestCase):
    def test_cache_then_password_then_browser(self):
        for checks, expected, browser in [([True], 'cached', 0), ([False, True], 'pwd', 0),
                                          ([False, False, True], 'chrome', 1)]:
            with patch.object(auth.vault, 'credentials', return_value=('user', 'pass')), \
                 patch.object(auth.vault, 'read', return_value=dict(user='user', headers='cached')), \
                 patch.object(auth.vault, 'write') as save, \
                 patch.object(auth, 'valid', side_effect=checks), \
                 patch.object(auth, 'password_login', return_value='pwd') as login, \
                 patch.object(auth, 'from_chrome', return_value='chrome') as fallback:
                self.assertEqual(auth.alpha_headers(), expected)
                self.assertEqual(login.call_count, int(expected != 'cached'))
                self.assertEqual(save.call_count, int(expected != 'cached'))
                self.assertEqual(fallback.call_count, browser)

    def test_login(self):
        with patch.object(auth, 'direct') as direct:
            client = direct.return_value.__enter__.return_value
            client.get.return_value = Mock(status_code=200, content=b'<input name="_xsrf" value="test">')
            client.cookies.get_dict.return_value = {'erp_token': 'dummy'}
            first = Mock(status_code=200)
            first.json.return_value = {'Msg': 'online', 'PendingLoginProof': 'pending'}
            second = Mock(status_code=200)
            second.json.return_value = {'Msg': ''}
            home = Mock(status_code=200, content=b'window.alphaPageIdentity = {uid:"1",proof:"abc"};')
            client.post.side_effect = [first, second, home]
            result = auth.password_login('user', 'password')
            self.assertEqual(result['X-Alpha-Page-Identity'], 'abc')
            self.assertEqual(result['Cookie'], 'erp_token=dummy')
            login, confirm, entry = client.post.call_args_list
            self.assertEqual(login.kwargs['params']['action'], 'Login')
            self.assertEqual(confirm.kwargs['params']['action'], 'Logined')
            self.assertEqual(confirm.kwargs['data']['PendingLoginProof'], 'pending')
            self.assertEqual(entry.kwargs['data']['_xsrf'], 'test')

    def test_sms_challenge(self):
        with patch.object(auth, 'direct') as direct:
            client = direct.return_value.__enter__.return_value
            client.get.return_value = Mock(status_code=200, content=b'')
            client.post.return_value.status_code = 200
            client.post.return_value.json.return_value = {'Msg': '请输入手机验证码'}
            self.assertIsNone(auth.password_login('user', 'password'))
            client.post.assert_called_once()
