"""剛裝好的 claude-hub 真的能用嗎：背景程式、hook、金鑰庫、送信進 session、自動啟動。

⚠️ 只在全新的電腦上跑（GitHub 的測試機）。會寫入假的 token 與收件匣，不要在自己的電腦上執行。
    python tests/fresh_install.py          裝好之後
    python tests/fresh_install.py --gone   移除之後
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time

WIN = sys.platform == 'win32'
HOME = os.path.expanduser('~')
HUB = os.path.join(HOME, '.claude-hub')
BIN = os.path.join(HUB, 'venv', 'Scripts' if WIN else 'bin')
EXE, PY = (os.path.join(BIN, n + ('.exe' if WIN else '')) for n in ('claude-hub', 'python'))
SETTINGS = os.path.join(HOME, '.claude', 'settings.json')
AGENT = os.path.join(HOME, 'Library', 'LaunchAgents', 'claude-hub.daemon.plist')


def run(*args, stdin='', env=None):
    r = subprocess.run(args, input=stdin, capture_output=True, encoding='utf-8', env=dict(os.environ, **(env or {})), timeout=60)
    print('$', *[os.path.basename(args[0]), *args[1:]], '→', r.returncode, r.stdout.strip()[:600], r.stderr.strip()[:600])
    return r


def check(ok, what):
    print('[OK]' if ok else '[X]', what)
    if not ok:
        sys.exit(1)


def until(fn, seconds=20):
    end = time.time() + seconds
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.3)
    return False


def settings():
    with open(SETTINGS, encoding='utf-8') as f:
        return json.load(f)


def gone():
    check(not os.path.exists(EXE), '程式已移除')
    check('claude-hub' not in json.dumps(settings()), 'settings.json 沒有殘留')
    check(os.path.exists(os.path.join(HUB, 'inboxes.json')), '設定還在')
    if not WIN:
        check(not os.path.exists(AGENT), '不再自動啟動')
        check(subprocess.run(['launchctl', 'print', 'gui/%d/claude-hub.daemon' % os.getuid()], capture_output=True).returncode != 0, 'launchd 沒有殘留')
        check(subprocess.run(['security', 'find-generic-password', '-s', 'claude-hub'], capture_output=True).returncode != 0, '鑰匙圈沒有殘留')


def main():
    check('常駐程式：在跑' in run(EXE, 'status').stdout, '背景程式在跑')
    hooks = settings()['hooks']
    check(set(hooks) >= {'SessionStart', 'Stop'}, 'hook 已裝')

    # 金鑰庫：另一個行程讀得到、而且跟存的一樣（只比對，不印）
    code = "from claude_hub import osdep; osdep.set_token('bot-token', 'xoxb-fake-test'); print(osdep.VAULT)"
    check(run(PY, '-X', 'utf8', '-c', code).returncode == 0, '存得進金鑰庫')
    code = "import sys; from claude_hub import osdep; sys.exit(osdep.get_token('bot-token') != 'xoxb-fake-test')"
    check(run(PY, '-c', code).returncode == 0, '讀得回來')

    if not WIN:
        check(os.stat(HUB).st_mode & 0o077 == 0, '資料夾只有本人能讀')
        info = subprocess.run(['launchctl', 'print', 'gui/%d/claude-hub.daemon' % os.getuid()], capture_output=True, text=True).stdout
        check('state = running' in info, '由 launchd 帶著跑')
        check(run(EXE, 'stop').returncode == 0, '停得下來')
        time.sleep(3)
        check('沒在跑' in run(EXE, 'status').stdout, '自己停的不會又被叫起來')
        check(run(EXE, 'start').returncode == 0, '再啟動')
        check(settings()['env']['CLAUDE_CODE_PLUGIN_DIRS'] == os.path.join(HUB, 'usage-mod'), '外掛已登記')

    # 真的送一則進去：照 Claude 的方式跑 hook，收訊口是真的 Unix socket（Windows 的管道由 test_wire_format 測）
    proj = tempfile.mkdtemp()
    check(run(EXE, 'inbox', 'add', 'box', '--folder', proj).returncode == 0, '登記收件匣')
    if WIN:
        return
    sid, got = 'fresh-%d' % os.getpid(), []
    addr = os.path.join(tempfile.mkdtemp(dir='/tmp'), 's')
    server = socket.socket(socket.AF_UNIX)
    server.bind(addr)
    server.listen()

    def listen():
        while True:
            conn, _ = server.accept()
            with conn, conn.makefile(encoding='utf-8') as f:
                got.append(f.read())
    threading.Thread(target=listen, daemon=True).start()
    cards = os.path.join(HOME, '.claude', 'sessions')
    os.makedirs(cards, exist_ok=True)
    with open(os.path.join(cards, sid + '.json'), 'w') as f:
        json.dump({'pid': os.getpid(), 'sessionId': sid, 'cwd': proj, 'messagingSocketPath': addr}, f)
    hook = hooks['SessionStart'][-1]['hooks'][0]
    r = run(hook['command'], *hook['args'], stdin=json.dumps({'session_id': sid, 'cwd': proj, 'source': 'startup'}),
            env={'CLAUDE_CODE_SESSION_ID': sid, 'CLAUDE_CODE_MESSAGING_TOKEN': 'T', 'CLAUDE_CODE_MESSAGING_SOCKET': addr})
    check(r.returncode == 0, 'hook 跑得起來')
    run(EXE, 'handover', 'box', env={'CLAUDE_CODE_SESSION_ID': sid, 'CLAUDE_CODE_MESSAGING_TOKEN': 'T', 'CLAUDE_CODE_MESSAGING_SOCKET': addr})
    run(EXE, 'send', 'box', '-', stdin='中文 👀 測試')
    check(until(lambda: any('中文 👀 測試' in x for x in got)), '信送進 session')


if __name__ == '__main__':
    if os.environ.get('CI') != 'true':      # 🔒 會覆蓋真的 token，不能在有人用的電腦上跑
        sys.exit('這支只在 GitHub 的測試機上跑')
    gone() if '--gone' in sys.argv else main()
