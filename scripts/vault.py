"""Private per-user state. Windows credentials and sessions use user-scoped DPAPI."""
import argparse
import ctypes
import getpass
import json
import os
import tempfile
from pathlib import Path

from erp_login import profile_directory


def state_dir():
    root = profile_directory().parent / 'ReceiptAccounts'
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def protect(data, decrypt=False):
    class Blob(ctypes.Structure):
        _fields_ = [('size', ctypes.c_uint32), ('data', ctypes.c_void_p)]

    buf = ctypes.create_string_buffer(data)
    src = Blob(len(data), ctypes.addressof(buf))
    dst = Blob()
    api = ctypes.windll.crypt32
    call = api.CryptUnprotectData if decrypt else api.CryptProtectData
    if not call(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise OSError('无法使用当前 Windows 用户保护或读取凭据')
    try:
        return ctypes.string_at(dst.data, dst.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dst.data))


def path_for(name):
    return state_dir() / (name + ('.dpapi' if os.name == 'nt' else '.json'))


def read(name):
    try:
        raw = path_for(name).read_bytes()
        value = json.loads(protect(raw, True) if os.name == 'nt' else raw)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def write(name, value):
    path = path_for(name)
    raw = json.dumps(value, ensure_ascii=False).encode()
    if os.name == 'nt':
        raw = protect(raw)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(raw)
    try:
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


def credentials(site):
    user = os.getenv(site.upper() + '_USERNAME')
    pwd = os.getenv(site.upper() + '_PASSWORD')
    if user or pwd:
        if not user or not pwd:
            raise RuntimeError('请同时配置账号和密码')
        return user, pwd
    data = read(site + '-account')
    return data.get('user', ''), data.get('password', '')


def configure(sites):
    p = argparse.ArgumentParser(description='本机收款登录设置')
    p.add_argument('site', choices=sites)
    p.add_argument('action', choices=['set', 'forget', 'logout'])
    args = p.parse_args()
    if args.action == 'set':
        user = input('登录账号：').strip()
        password = getpass.getpass('登录密码（不回显）：')
        if not user or not password:
            raise SystemExit('账号和密码不能为空')
        write(args.site + '-account', dict(user=user, password=password))
    elif args.action == 'forget':
        path_for(args.site + '-account').unlink(missing_ok=True)
    path_for(args.site + '-session').unlink(missing_ok=True)
    print('已更新本机配置，清除本地会话。')


if __name__ == '__main__':
    configure(['alpha', 'xiaodi'])
