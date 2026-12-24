import os
import subprocess
import sys
import venv
from pathlib import Path


def main():
    if sys.version_info < (3, 11):
        raise SystemExit('需要 Python 3.11 或更新版本')
    skill = Path(__file__).resolve().parent.parent
    environment = skill / '.venv'
    python = environment / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    if not python.is_file():
        venv.EnvBuilder(with_pip=True).create(environment)
    check = 'import requests, websockets; assert websockets.__version__.split(".")[0] == "15"'
    if subprocess.run([python, '-c', check], capture_output=True).returncode:
        subprocess.run(
            [python, '-m', 'pip', 'install', '-r', skill / 'requirements.txt'],
            check=True,
        )
    print(python)


if __name__ == '__main__':
    main()
