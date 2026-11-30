"""隔離環境内で実行する補助プログラム。監査フックだけで安全を保証するものではありません。"""
import json
import os
from pathlib import Path
import sys


def audit(event, args):
    if event in ('socket.connect', 'subprocess.Popen', 'os.system', 'os.fork', 'os.forkpty', 'os.posix_spawn') or event.startswith(('os.exec', 'os.spawn')):
        raise PermissionError('通信・別プログラムの起動は禁止されています。')


def main():
    script = Path(sys.argv[1])
    code = compile(script.read_text(encoding='utf-8'), str(script), 'exec')
    scope = {'__name__': '__main__', '__file__': str(script),
             'INPUTS': json.loads(os.environ.get('INPUTS', '[]')),
             'OUTPUT_DIR': os.environ.get('OUTPUT_DIR', str(Path.cwd()))}
    sys.addaudithook(audit)
    exec(code, scope)


if __name__ == '__main__':
    main()
