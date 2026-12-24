"""測試：不連 Slack、不碰真正的 Claude 設定。Windows 與 Mac 都能跑。
執行：python -m unittest discover -s tests -v（要先裝好套件）
"""
import errno
import glob
import io
import json
import os
import plistlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TMP = tempfile.mkdtemp(prefix='chub-', dir=None if sys.platform == 'win32' else '/tmp')
os.environ['CLAUDE_HUB_HOME'] = os.path.join(TMP, 'hub')
os.environ['CLAUDE_HUB_NO_SLACK'] = '1'   # 🔒 測試不讀真的 token、不連 Slack
os.environ['CLAUDE_CONFIG_DIR'] = os.path.join(TMP, 'claude')
for k in ('CLAUDE_CODE_SESSION_ID', 'CLAUDE_CODE_MESSAGING_TOKEN', 'CLAUDE_CODE_MESSAGING_SOCKET'):
    os.environ.pop(k, None)

from claude_hub import cli, control, hooks, osdep, relay as R, store  # noqa: E402
from claude_hub.inbox import Hub, Inbox  # noqa: E402

PROJ = os.path.join(TMP, '專案 甲')
os.makedirs(os.path.join(PROJ, 'sub'))
os.makedirs(PROJ + '2')
os.makedirs(os.path.join(TMP, 'claude', 'sessions'))
RESET = 1796796000   # 2026-12-09T06:00:00Z ＝ 台北 12/9（三）14:00
IS_WIN = sys.platform == 'win32'


class Terminal(io.StringIO):
    def isatty(self):
        return True


def run_cli(*args, stdin='', tty=False):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch('sys.stdin', (Terminal if tty else io.StringIO)(stdin)), mock.patch('sys.stdout', out), mock.patch('sys.stderr', err):
        try:
            code = cli.main(list(args))
        except SystemExit as e:
            code = e.code
    return code, out.getvalue(), err.getvalue()


def run_cli_in(folder):
    """從指定的資料夾啟動背景程式，跟使用者在專案裡打 claude-hub start 一樣。"""
    old = os.getcwd()
    os.chdir(folder)
    try:
        return run_cli('start')[0]
    finally:
        os.chdir(old)


class FakeSession:
    """假的 Claude session：登記卡＋收訊口（投遞那一步換成記在記憶體）。"""

    def __init__(self, sid, addr=None):
        self.sid, self.got = sid, []
        self.addr = addr or ('\\\\.\\pipe\\fake-' if IS_WIN else '/tmp/fake-') + sid
        self.card = os.path.join(TMP, 'claude', 'sessions', sid + '.json')
        self.up()

    def up(self, addr=None):
        self.addr = addr or self.addr
        store.save_json(self.card, {'pid': os.getpid(), 'sessionId': self.sid, 'name': '測試 ' + self.sid,
                                    'messagingSocketPath': self.addr, 'updatedAt': 1})

    def down(self):
        os.remove(self.card)

    def reg(self, token='tok'):
        return {'cmd': 'register', 'inbox': 'box', 'sessionId': self.sid, 'token': token, 'socket': self.addr, 'cwd': PROJ}


class Base(unittest.TestCase):
    def setUp(self):
        import shutil
        shutil.rmtree(store.HOME(), ignore_errors=True)
        for f in os.listdir(os.path.join(TMP, 'claude', 'sessions')):
            os.remove(os.path.join(TMP, 'claude', 'sessions', f))
        self.assertEqual(run_cli('inbox', 'add', 'box', '--folder', PROJ, '--label', '甲')[0], 0)
        self.assertEqual(run_cli('slack', 'channel', 'add', 'C_REG', '--name', '#測試頻道', '--inbox', 'box',
                                 '--allow', 'U_OK,U_2')[0], 0)
        self.posts = []

        def fake_post(addr, token, text):
            self.posts.append((addr, token, text))
        p = mock.patch.object(osdep, 'post_to_session', fake_post)
        p.start()
        self.addCleanup(p.stop)


class Folders(Base):
    def test_lookup(self):
        f = store.inbox_for_cwd
        self.assertEqual(f(PROJ), 'box')
        self.assertEqual(f(os.path.join(PROJ, 'sub')), 'box')
        self.assertIsNone(f(PROJ + '2'))     # 名稱相近的資料夾不算
        self.assertIsNone(f(TMP))

    def test_windows_path_case_and_slash(self):
        import ntpath
        with mock.patch.object(osdep, 'norm', lambda p: ntpath.normcase(ntpath.normpath(p))), \
                mock.patch.object(store.os, 'sep', '\\'):
            reg = {'inboxes': {'a': {'folders': ['C:\\Work\\Site']}, 'b': {'folders': ['C:\\Work\\Site\\docs']}}}
            self.assertEqual(store.inbox_for_cwd('c:/work/site/src', reg), 'a')
            self.assertEqual(store.inbox_for_cwd('C:\\WORK\\site\\docs\\x', reg), 'b')
            self.assertIsNone(store.inbox_for_cwd('C:\\Work\\Site2', reg))

    def test_bom_config(self):
        with open(store.SLACK(), 'r+', encoding='utf-8') as f:
            raw = f.read()
        with open(store.SLACK(), 'w', encoding='utf-8-sig') as f:   # 記事本存檔
            f.write(raw)
        self.assertIn('C_REG', R.load_config()['channels'])


class Delivery(Base):
    def test_queue_claim_handover(self):
        hub, a, b = Hub(), FakeSession('sid-a'), FakeSession('sid-b')
        r = hub.send('box', 'slack', '先來的信')
        self.assertFalse(r['delivered'])
        hub.handle(a.reg('ta'))                          # 第一個登記的直接接手，排隊的信送出
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0][:2], (a.addr, 'ta'))
        self.assertIn('先來的信', self.posts[0][2])
        hub.handle(b.reg('tb'))                          # 第二個只登記、不搶
        self.assertTrue(hub.send('box', 'slack', '第二封')['delivered'])
        self.assertEqual(self.posts[-1][0], a.addr)
        r = hub.handle({'cmd': 'handover', 'inbox': 'box', 'sessionId': 'sid-b'})
        self.assertEqual((r['ok'], r['previous']), (True, 'sid-a'))
        hub.send('box', 'slack', '第三封')
        self.assertEqual(self.posts[-1][:2], (b.addr, 'tb'))

    def test_restart_keeps_queue_and_no_duplicates(self):
        hub, a = Hub(), FakeSession('sid-a')
        hub.handle(a.reg())
        hub.send('box', 'slack', '已送')
        a.down()
        hub.send('box', 'slack', '離線時來的')
        n = len(self.posts)
        hub2 = Hub()                                     # 常駐程式重開
        hub2.tick()
        self.assertEqual(len(self.posts), n)
        a.up(a.addr + '-new')                            # session 重開，收訊口換了
        hub2.tick()
        self.assertEqual(len(self.posts), n, '通行碼還是舊的，不能送')
        hub2.handle(a.reg('new'))
        self.assertEqual(len(self.posts), n + 1)
        self.assertIn('離線時來的', self.posts[-1][2])
        self.assertNotIn('已送', self.posts[-1][2])
        hub2.tick()
        self.assertEqual(len(self.posts), n + 1)

    def test_late_register_file(self):
        a = FakeSession('sid-a')
        env = {'CLAUDE_CODE_SESSION_ID': 'sid-a', 'CLAUDE_CODE_MESSAGING_TOKEN': 'T', 'CLAUDE_CODE_MESSAGING_SOCKET': a.addr}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(run_cli('hook-register', stdin=json.dumps({'cwd': PROJ, 'session_id': 'sid-a'}))[0], 0)
        folder = store.path('register')
        self.assertEqual(len(os.listdir(folder)), 1)
        hub = Hub()
        hub.tick()
        self.assertEqual(os.listdir(folder), [])
        self.assertEqual(hub.boxes['box'].current, 'sid-a')

    def test_new_inbox_without_restart(self):
        hub = Hub()
        run_cli('inbox', 'add', 'later', '--folder', PROJ + '2')
        self.assertTrue(hub.send('later', 'local', 'hi')['ok'])


class Control(Base):
    def serve(self, handle):
        srv = control.Server()
        stop = threading.Event()

        def loop():
            while not stop.is_set():
                srv.serve_one(handle, 0.1)
        t = threading.Thread(target=loop)
        t.start()
        self.addCleanup(lambda: (stop.set(), t.join(), srv.sock.close()))
        return srv

    def test_roundtrip_and_auth(self):
        seen = []
        srv = self.serve(lambda r: seen.append(r) or {'ok': True, 'echo': r['x']})
        self.assertEqual(control.call({'x': '中文 👀 ' + 'a' * 200000})['echo'][:4], '中文 👀')
        info = store.load_json(store.CONTROL())
        store.save_json(store.CONTROL(), dict(info, secret='wrong'))   # 不知道密鑰：不送內容
        with self.assertRaises(OSError):
            control.call({'x': 1})
        self.assertEqual(len(seen), 1)
        with socket.create_connection(('127.0.0.1', info['port'])) as s:   # 亂送：不執行
            s.settimeout(3)
            s.sendall(b'abc\n')
            s.recv(4096)
            s.sendall('錯 {"x": 1}\n'.encode())
            while s.recv(4096):
                pass
        self.assertEqual(len(seen), 1)
        store.save_json(store.CONTROL(), info)
        self.assertTrue(control.call({'x': 2})['ok'])
        self.assertEqual(srv.sock.getsockname()[0], '127.0.0.1')


class FakeWeb:
    def __init__(self):
        self.posts, self.ephemerals, self.reactions = [], [], []

    def conversations_replies(self, channel, ts, limit):
        return {'messages': [{'ts': '1.0', 'user': 'U_M', 'text': '背景'}, {'ts': '2.0', 'user': 'U_OK', 'text': 'x'}]}

    def conversations_history(self, channel, latest, inclusive, limit):
        return {'messages': []}

    def chat_postMessage(self, channel, text, thread_ts=None):
        self.posts.append((channel, text, thread_ts))
        return {'ok': True, 'ts': '5.5'}

    def chat_postEphemeral(self, channel, user, text, thread_ts=None):
        self.ephemerals.append((channel, user))
        return {'ok': True}

    def reactions_add(self, channel, timestamp, name):
        self.reactions.append((channel, timestamp, name))
        return {'ok': True}


def ev(**kw):
    e = {'type': 'app_mention', 'channel': 'C_REG', 'user': 'U_OK', 'text': '<@U_BOT> 進度？', 'ts': '1796637873.8246'}
    e.update(kw)
    return {'event': {k: v for k, v in e.items() if v is not None}}


class Slack(Base):
    def setUp(self):
        super().setUp()
        self.web, self.hub, self.a = FakeWeb(), Hub(), FakeSession('sid-a')
        self.relay = R.Relay(self.hub)

    def go(self, now=None, **kw):
        return R.handle_payload(ev(**kw), R.load_config(), {'U_BOT', 'B_BOT'}, lambda u: None, self.relay.deliver,
                                web=self.web, bot_user_of=lambda b: 'U_OTHERBOT', now=now)

    def test_blocked(self):
        self.assertIn('unregistered', self.go(channel='C_X'))
        self.assertIn(' dm ', self.go(channel='D1', channel_type='im'))
        self.assertIn('self', self.go(user='U_BOT'))
        self.assertIn('not_allowed', self.go(user='U_NO'))
        self.go(user='U_NO', ts='2.2')
        self.assertEqual(self.web.ephemerals, [('C_REG', 'U_NO')])   # 一天只提示一次
        self.assertIn('not_allowed', self.go(user=None, bot_id='B_X'))
        run_cli('slack', 'mute', 'C_REG', 'U_OK')
        self.assertIn('muted', self.go())
        run_cli('slack', 'unmute', 'C_REG', 'U_OK')
        run_cli('slack', 'channel', 'off', 'C_REG')
        self.assertIn('channel_off', self.go())
        run_cli('slack', 'channel', 'on', 'C_REG')
        run_cli('slack', 'off')
        self.assertTrue(self.go().startswith('off'))
        self.assertEqual((self.posts, self.web.posts), ([], []))

    def test_full_round(self):
        # session 沒開：排隊、不按 👀
        self.assertIn('delivered=False', self.go())
        self.assertEqual(self.web.reactions, [])
        self.assertTrue(self.go().startswith('dup'))
        # session 開起來：送達、按 👀
        self.hub.handle(self.a.reg())
        R.flush_acks(self.web)
        self.assertEqual(self.web.reactions, [('C_REG', '1796637873.8246', 'eyes')])
        letter = self.posts[-1][2]
        self.assertIn('進度？', letter)
        self.assertIn('reply C_REG:1796637873.8246 --done', letter)
        # 沒回就想結束 → 擋；第二次只提醒
        hook = {'cwd': PROJ, 'session_id': 'sid-a', 'transcript_path': os.path.join(TMP, 'none')}
        self.assertEqual(json.loads(run_cli('hook-stop', stdin=json.dumps(hook))[1])['decision'], 'block')
        self.assertIn('systemMessage', json.loads(run_cli('hook-stop', stdin=json.dumps(dict(hook, stop_hook_active=True)))[1]))
        self.assertEqual(run_cli('hook-stop', stdin=json.dumps(dict(hook, session_id='other')))[1], '')
        # 回覆
        t = 'C_REG:1796637873.8246'
        with mock.patch.object(R, 'web_client', lambda app='': self.web):
            self.assertEqual(run_cli('reply', t, '內容')[0], 2)                      # 沒帶 --done／--open
            self.assertEqual(run_cli('reply', t, '--done', '--open', 'x', '內容')[0], 2)
            self.assertEqual(run_cli('reply', 'C_X:1', '--done', '內容')[0], 2)      # 沒登記的頻道
            with mock.patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'other'}):
                self.assertEqual(run_cli('reply', t, '--done', '內容')[0], 2)        # 別的 session 不能代發
            with mock.patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'sid-a'}):
                self.assertEqual(run_cli('reply', t, '--open', '還欠預覽', '-', stdin='收到 👌')[0], 0)
                self.assertIn('還欠預覽', run_cli('threads', 'box')[1])
                p = os.path.join(TMP, 'r.txt')
                with open(p, 'w', encoding='utf-8-sig') as f:
                    f.write('做好了')
                self.assertEqual(run_cli('reply', t, '--done', '--file', p)[0], 0)
        self.assertEqual([x[1] for x in self.web.posts], ['收到 👌', '做好了'])
        self.assertEqual(self.web.posts[0][2], '1796637873.8246')
        self.assertEqual(store.load_threads(store.inbox('box')), {})
        self.assertEqual(run_cli('hook-stop', stdin=json.dumps(hook))[1], '')

    def test_mark(self):
        self.go()
        t = 'C_REG:1796637873.8246'
        self.assertEqual(run_cli('mark', 'box', t, '--done', '只是告知')[0], 1)   # 還沒送進 session，不能結案
        self.hub.handle(self.a.reg())
        self.assertEqual(run_cli('mark', 'box', t, '--done')[0], 2)
        self.assertEqual(run_cli('mark', 'box', t, '--done', '只是告知')[0], 0)
        self.assertEqual(store.load_threads(store.inbox('box')), {})

    def test_usage_gate(self):
        now = time.time()
        iso = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now + 86400))
        run_cli('slack', 'threshold', '97')
        self.assertEqual(run_cli('usage-write', '--percent', '98', '--resets-at', iso)[0], 0)
        run_cli('usage-write', '--percent', '50', '--resets-at', iso)    # 舊讀數不覆蓋
        self.assertIn('usage_block notice=sent', self.go())
        self.assertIn('usage_block notice=skipped', self.go(ts='9.9', thread_ts='1796637873.8246'))
        self.assertEqual(len(self.web.posts), 1)
        self.assertIn('已達上限', self.web.posts[0][1])
        self.assertEqual(self.posts, [])
        self.assertEqual(store.usage_gate({'seven_day': {'used_percentage': 98, 'resets_at': now - 1}}, 97, 6, now)[0], False)
        self.assertEqual(store.reset_label(RESET), '12/9（三）14:00（台北時間）')

    def test_loop_guard_and_muted_context(self):
        self.hub.handle(self.a.reg())
        for i in range(21):
            r = self.go(ts='%d.5' % (100 + i), thread_ts='1.0')
        self.assertTrue(r.startswith('loopguard'))
        self.assertIn('[Slack 防迴圈]', self.posts[-1][2])
        run_cli('slack', 'mute', 'C_REG', 'U_M')
        self.go(ts='500.5', thread_ts='3.0')
        self.assertIn('暫停中', self.posts[-1][2])


class WindowsPieces(Base):
    """在別的系統上也能驗證 Windows 分支的邏輯（真正的系統呼叫用假的代替）。"""

    def test_address(self):
        with mock.patch.object(osdep, 'IS_WIN', True):
            self.assertTrue(osdep.valid_address('\\\\.\\pipe\\cc-123'))
            self.assertTrue(osdep.valid_address('\\\\.\\pipe\\LOCAL\\cc-msg-123'))
            for bad in ('\\\\server\\pipe\\LOCAL\\cc', '\\\\.\\pipe\\LOCAL\\', '\\\\.\\pipe\\LOCAL\\a\\b',
                        '\\\\.\\pipe\\LOCAL\\LOCAL\\a', '\\\\.\\pipe\\LOCAL\\a/b', '\\\\.\\pipe\\LOCAL\\..', '\\\\.\\pipe\\..',
                        '\\\\.\\UNC\\server\\pipe\\x',
                        '\\\\server\\pipe\\cc', '\\\\.\\pipe\\', '\\\\.\\pipe\\a\\b', '/tmp/x.sock', '', None):
                self.assertFalse(osdep.valid_address(bad), bad)

    def test_pipe_write_retries_busy_and_partial(self):
        p = os.path.join(TMP, 'pipe.bin')
        open(p, 'wb').close()
        calls = []

        class Slow:
            def __init__(self):
                self.f = open(p, 'r+b', buffering=0)

            def write(self, v):
                return self.f.write(bytes(v[:7]))      # 一次只收幾個位元組

            def fileno(self):
                return self.f.fileno()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.f.close()

        def opener(addr, mode, buffering):
            calls.append((addr, mode, buffering))
            if len(calls) < 3:
                raise OSError(errno.EINVAL, 'busy')
            return Slow()
        osdep._post_pipe('\\\\.\\pipe\\x', '內容很長 👀'.encode(), opener)
        with open(p, 'rb') as f:
            self.assertEqual(f.read().decode(), '內容很長 👀')
        self.assertEqual(calls[0], ('\\\\.\\pipe\\x', 'r+b', 0))

        def missing(*a, **k):
            raise FileNotFoundError(errno.ENOENT, 'x')
        t = time.time()
        with self.assertRaises(OSError):
            osdep._post_pipe('\\\\.\\pipe\\x', b'x', missing)
        self.assertLess(time.time() - t, 1)

    def test_sharing_violation_retry(self):
        n = []

        def fn():
            n.append(1)
            if len(n) < 3:
                raise PermissionError()
            return 'ok'
        self.assertEqual(osdep.retry_permission(fn), 'ok')
        with self.assertRaises(PermissionError):    # 一直讀不到要照實失敗，不能當成空檔
            osdep.retry_permission(lambda: (_ for _ in ()).throw(PermissionError()), seconds=0.1)

    def test_no_real_tokens_in_tests(self):
        with mock.patch.object(osdep, 'IS_WIN', True):
            self.assertIsNone(osdep._keyring())
        self.assertIsNone(osdep.get_token('bot-token'))

    def test_pid(self):
        self.assertTrue(osdep.pid_alive(os.getpid()))
        p = subprocess.Popen([sys.executable, '-c', ''])
        p.wait()
        self.assertFalse(osdep.pid_alive(p.pid))
        self.assertFalse(osdep.pid_alive(None))


class RealPost(unittest.TestCase):
    def test_wire_format(self):
        """真的開一個收訊口（Windows 用具名管道，其他用 Unix socket），確認送出的兩行。"""
        got = []
        if IS_WIN:
            from multiprocessing.connection import PipeListener
            addr = '\\\\.\\pipe\\LOCAL\\claude-hub-test-%d' % os.getpid()
            listener = PipeListener(addr)

            def srv():
                conn = listener.accept()
                buf = b''
                try:
                    while buf.count(b'\n') < 2:
                        buf += conn.recv_bytes()
                except (OSError, EOFError):
                    pass
                got.append(buf)
        else:
            addr = os.path.join(TMP, 's.sock')
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.bind(addr)
            s.listen(1)

            def srv():
                c, _ = s.accept()
                buf = b''
                while chunk := c.recv(65536):
                    buf += chunk
                got.append(buf)
                c.close()
                s.close()
        t = threading.Thread(target=srv, daemon=True)
        t.start()
        osdep.post_to_session(addr, 'TOK', '中文 👀 ' + 'x' * 100000)
        t.join(5)
        auth, msg = [json.loads(x) for x in got[0].decode().strip().split('\n')]
        self.assertEqual(auth, {'type': 'auth', 'token': 'TOK'})
        self.assertTrue(msg['message']['content'].startswith('中文 👀'))


class Hooks(Base):
    def test_install_keeps_others(self):
        p = hooks.settings_path()
        mine = {'hooks': [{'type': 'command', 'command': 'other', 'timeout': 1}]}
        with open(p, 'w', encoding='utf-8-sig') as f:
            json.dump({'model': 'x', 'hooks': {'Stop': [mine], 'PreToolUse': [mine]}}, f)
        run_cli('install-hooks')
        run_cli('install-hooks')                                  # 重複安裝不會變兩份
        d = store.load_json(p)
        self.assertEqual(d['model'], 'x')
        self.assertEqual(len(d['hooks']['Stop']), 2)
        self.assertEqual(d['hooks']['SessionStart'][0]['hooks'][0]['args'], ['hook-register'])
        run_cli('uninstall-hooks')
        self.assertEqual(store.load_json(p)['hooks'], {'Stop': [mine], 'PreToolUse': [mine]})
        with open(p, 'w', encoding='utf-8') as f:
            f.write('{壞掉')
        self.assertIn('沒有改動', str(run_cli('install-hooks')[0]))
        with open(p, encoding='utf-8') as f:
            self.assertEqual(f.read(), '{壞掉')
        with open(p, 'wb') as f:                                  # 存成系統字碼頁
            f.write('{"a": "中文"}'.encode('cp950'))
        self.assertIn('沒有改動', str(run_cli('install-hooks')[0]))

    def test_hooks_never_fail(self):
        for cmd in ('hook-register', 'hook-stop'):
            for stdin in ('', '不是 json', '{}', json.dumps({'cwd': TMP})):
                self.assertEqual(run_cli(cmd, stdin=stdin)[:2], (0, ''))


class Hardening(Slack):
    """審查找到的問題，每一項一個測試。"""
    test_blocked = test_full_round = test_mark = test_usage_gate = test_loop_guard_and_muted_context = None

    def process(self, payload, **kw):
        self.relay.web = self.web
        return self.relay.process(payload, {'U_BOT'}, lambda u: None, lambda b: None, wait=0, **kw)

    def test_broken_config_is_never_overwritten(self):
        self.hub.handle(self.a.reg())
        self.assertTrue(self.process(ev()))
        with open(store.SLACK(), encoding='utf-8') as f:
            broken = f.read().replace('"U_2"', '"U_2",,')
        with open(store.SLACK(), 'w', encoding='utf-8') as f:
            f.write(broken)
        for cmd in (('slack', 'threshold', '95'), ('slack', 'off'), ('status',)):
            self.assertIn('讀不懂', str(run_cli(*cmd)[0]))
        with open(store.SLACK(), encoding='utf-8') as f:
            self.assertEqual(f.read(), broken)
        self.assertTrue(self.process(ev(ts='7.7', text='設定壞掉時來的')))    # 常駐程式沿用上一份
        self.assertIn('設定壞掉時來的', self.posts[-1][2])

    def hook(self, cmd, cwd, sid='sid-a', token='T', **more):
        env = {'CLAUDE_CODE_SESSION_ID': sid, 'CLAUDE_CODE_MESSAGING_TOKEN': token, 'CLAUDE_CODE_MESSAGING_SOCKET': self.a.addr}
        with mock.patch.dict(os.environ, env):
            code, out, _ = run_cli(cmd, stdin=json.dumps(dict(more, cwd=cwd, session_id=sid)))
        self.assertEqual(code, 0)
        return out

    def test_receiver_outside_folder_registers_after_restart(self):
        """收件的 session 開在別的資料夾，重開後要自己重新登記；沒在收件的照舊不登記。"""
        self.hub.handle(dict(self.a.reg('舊'), cmd='handover', cwd=TMP))
        self.a.up(self.a.addr + '-new')                                       # 重開：收訊口與通行碼都換了
        self.hook('hook-register', TMP, sid='別人')
        self.hub.tick()
        self.assertFalse(self.hub.send('box', 'slack', '重開後來的')['delivered'])
        self.hook('hook-register', TMP, token='新')
        self.hub.tick()
        self.assertEqual(self.posts[-1][:2], (self.a.addr, '新'))
        self.assertIn('重開後來的', self.posts[-1][2])
        self.assertEqual(sorted(self.hub.boxes['box'].tokens), ['sid-a'])
        self.assertEqual(self.hub.boxes['box'].current, 'sid-a')

    def test_receiver_in_another_inbox_folder_registers_both(self):
        """人在乙的資料夾、收的是甲的信：兩個都要登記，不能只顧資料夾那個。"""
        run_cli('inbox', 'add', 'yi', '--folder', PROJ + '2')
        self.hub.handle(dict(self.a.reg('舊'), cmd='handover', cwd=PROJ + '2'))
        self.hook('hook-register', PROJ + '2', token='新')
        self.hub.tick()
        for name in ('box', 'yi'):
            self.assertEqual(self.hub.box(name).tokens['sid-a']['token'], '新')

    def test_failed_register_is_kept_and_retried(self):
        """常駐程式有回應但登記沒成功（檔案被防毒鎖住）：要留一份再補，不能無聲消失。"""
        with mock.patch.object(control, 'call', lambda req, timeout: self.hub.handle(req)), \
                mock.patch.object(Inbox, 'register', side_effect=PermissionError('被防毒鎖住')):
            self.hook('hook-register', PROJ)
        self.assertIsNone(self.hub.box('box').current)
        self.hub.tick()
        self.assertEqual(self.hub.box('box').current, 'sid-a')

    def test_late_registers_oldest_first_and_bad_file_skipped(self):
        """同一個 session 留了兩份：較新的通行碼要贏，不看檔名順序。內容壞掉的跳過並刪掉，不能卡住送信。"""
        self.hub.handle(self.a.reg('最舊'))
        now = time.time()
        for new, old in (('a', 'b'), ('b', 'a')):
            for name, age, req in ((new, 10, self.a.reg('新')), (old, 20, self.a.reg('舊')),
                                   ('c', 30, dict(self.a.reg(), also=5)), ('d', 40, ['壞掉'])):
                p = store.path('register', name + '.json')
                store.save_json(p, req)
                os.utime(p, (now - age, now - age))
            self.hub.tick()
            self.assertEqual(self.hub.box('box').tokens['sid-a']['token'], '新')
            self.assertEqual(os.listdir(store.path('register')), [])

    def test_register_online_in_one_call(self):
        """常駐程式開著時，收幾個收件匣都只送一次；沒在收的不會因此接手。"""
        run_cli('inbox', 'add', 'yi', '--folder', PROJ + '2')
        run_cli('inbox', 'add', 'bing', '--folder', PROJ + '2')
        for name in ('box', 'yi'):
            self.hub.handle(dict(self.a.reg('舊'), cmd='handover', inbox=name, cwd=TMP))
        asked = []
        with mock.patch.object(control, 'call', lambda req, timeout: asked.append(req) or self.hub.handle(req)):
            self.hook('hook-register', TMP, token='新')
        self.assertEqual(len(asked), 1)
        self.assertEqual([self.hub.box(n).tokens['sid-a']['token'] for n in ('box', 'yi')], ['新', '新'])
        self.hub.handle(dict(asked[0], also=['box', 'bing', '沒有這個']))
        self.assertEqual((self.hub.box('bing').current, self.hub.box('bing').tokens), (None, {}))

    def test_one_bad_inbox_does_not_stop_others(self):
        run_cli('inbox', 'add', 'aa', '--folder', PROJ + '2')                 # 排在前面、壞掉的
        run_cli('inbox', 'add', 'zz', '--folder', PROJ + '2')
        self.hub.handle(self.a.reg())
        self.assertTrue(self.process(ev()))
        self.hub.handle(dict(self.a.reg(), cmd='handover', inbox='zz'))
        store.save_json(store.path('data', 'aa', 'current.json'), ['壞掉'])
        real = store.load_threads

        def locked(box):
            if box['name'] == 'zz':
                raise PermissionError('被防毒鎖住')
            return real(box)
        with mock.patch.object(store, 'load_threads', locked):
            self.assertEqual(json.loads(self.hook('hook-stop', PROJ))['decision'], 'block')
        self.hook('hook-register', PROJ, token='新')
        self.hub.tick()
        self.assertEqual([self.hub.box(n).tokens['sid-a']['token'] for n in ('box', 'zz')], ['新', '新'])

    def test_unreadable_files_do_not_slow_every_session(self):
        for i in range(6):
            run_cli('inbox', 'add', 'b%d' % i, '--folder', PROJ + '2')

        def locked(fn, seconds=2.0):
            time.sleep(seconds)
            raise PermissionError
        reg = store.registry()
        with mock.patch.object(osdep, 'retry_permission', locked):
            t = time.time()
            self.assertEqual(store.inboxes_of_session('sid-a', reg), [])
        self.assertLess(time.time() - t, 1)

    def test_receiver_outside_folder_is_reminded(self):
        """結案提醒跟著收件的 session 走，提醒裡的指令在哪個資料夾都能跑。"""
        self.hub.handle(dict(self.a.reg(), cmd='handover', cwd=TMP))
        self.assertTrue(self.process(ev()))
        out = json.loads(self.hook('hook-stop', TMP))
        self.assertEqual(out['decision'], 'block')
        self.assertIn('claude-hub mark box <頻道>:<串>', out['reason'])
        self.assertEqual(self.hook('hook-stop', TMP, sid='別人'), '')
        self.assertIn('1 串未結案', self.hook('hook-register', TMP))
        with mock.patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'sid-a'}), mock.patch.object(os, 'getcwd', lambda: TMP):
            self.assertIn('box：1 串未結案', run_cli('threads')[1])
        with mock.patch.object(os, 'getcwd', lambda: TMP):
            self.assertIn('請指定名稱', str(run_cli('threads')[0]))

    def test_transient_file_error_retried_once_only(self):
        self.hub.handle(self.a.reg())
        real, n = store.append_jsonl, []

        def flaky(p, obj):
            n.append(1)
            if len(n) == 1:
                raise PermissionError('防毒')
            real(p, obj)
        with mock.patch.object(store, 'append_jsonl', flaky):
            self.assertTrue(self.process(ev()))
        self.assertEqual(len(self.posts), 1)

    def test_bookkeeping_error_does_not_duplicate(self):
        self.hub.handle(self.a.reg())
        with mock.patch.object(store, 'note_incoming', side_effect=PermissionError()):
            self.assertTrue(self.process(ev()))
        self.assertEqual(len(self.posts), 1)
        with mock.patch.object(R, 'web_client', lambda app='': self.web), \
                mock.patch.object(store, 'note_reply', side_effect=PermissionError()):
            code, out, err = run_cli('reply', 'C_REG:1', '--done', 'ok')
        self.assertEqual(code, 0)
        self.assertIn('不要重發', err)

    def test_stuck_pipe_never_duplicates(self):
        self.hub.handle(self.a.reg())
        go, calls = threading.Event(), []

        class Pipe:
            def write(self, v):
                go.wait(5)
                return len(v)

            def fileno(self):
                raise OSError()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

        def post(addr, token, text):
            calls.append(text)
            osdep._post_pipe(addr, b'x', lambda *a, **k: Pipe(), timeout=0.05)
        with mock.patch.object(osdep, 'post_to_session', post):
            self.assertFalse(self.hub.send('box', 'slack', '卡住的')['delivered'])
            for _ in range(3):
                self.hub.tick()
            self.assertEqual(len(calls), 1)
            go.set()
            self.hub.boxes['box'].stuck[0].thread.join(2)
            self.hub.tick()
            self.assertEqual(len(calls), 1)
        self.assertEqual(self.hub.boxes['box'].pending(), [])

    def test_acks(self):
        self.hub.handle(self.a.reg())
        R.queue_ack('gone', 'm1', 'C_X', '1')            # 收件匣已移除，不能卡住別人
        self.go()
        self.assertEqual([r[0] for r in self.web.reactions], ['C_REG'])
        self.assertEqual(store.load_json(R.STATE())['pending_acks'], [])
        n = []
        with mock.patch.object(R, 'react', lambda *a: n.append(1) or 'ratelimited'):
            self.go(ts='8.8')
            R.flush_acks(self.web)
            R.flush_acks(self.web)
        self.assertEqual(len(n), 1)                      # 暫時錯誤隔一分鐘再試
        self.assertEqual(R.flush_acks(self.web, time.time() + 61), 1)
        with mock.patch.object(R, 'react', lambda *a: 'missing_scope'):
            self.go(ts='9.9')
        self.assertEqual(store.load_json(R.STATE())['pending_acks'], [])

    def test_failed_lookup_not_cached(self):
        web = mock.Mock()
        web.bots_info.side_effect = [OSError(), {'bot': {'user_id': 'U_B'}}]
        look = R.BotUsers(web)
        self.assertEqual([look('B1'), look('B1')], [None, 'U_B'])

    def test_torn_mailbox_line(self):
        with open(store.path('data', 'box', 'mailbox.jsonl'), 'ab') as f:
            f.write(b'{"kind": "msg", "text": "\xe4\xb8\n')
        self.assertTrue(Hub().send('box', 'slack', 'x')['ok'])
        store.delivered_ids(store.inbox('box'))


class Cloud(Slack):
    """雲端分流的接點；雲端本身的測試在 slack-router。"""
    test_blocked = test_full_round = test_mark = test_usage_gate = test_loop_guard_and_muted_context = None

    def start(self, tokens=('cloud-key', 'bot-token'), webs=None):
        from claude_hub import cloud_link
        made = []

        class Link:
            def __init__(self, *a):
                self.a, self.on = a, []
                made.append(self)

            def start(self):
                self.on.append('start')

            def stop(self):
                self.on.append('stop')

            def nudge(self):
                self.on.append('nudge')
        self.web.auth_test = lambda: {'user_id': 'U_BOT', 'bot_id': 'B_BOT', 'user': 'bot', 'team': 'T'}
        self.web.bots_info = lambda bot: {'bot': {'app_id': 'A0MAIN01'}}
        slack_sdk = mock.Mock(WebClient=lambda token: (webs or {}).get(token, self.web))
        with mock.patch.object(cloud_link, 'CloudLink', Link), mock.patch.dict(sys.modules, {'slack_sdk.web': slack_sdk}), \
                mock.patch.object(osdep, 'get_token', lambda a: a if a in tokens else None):
            self.relay.start()
        return made[0] if made else None

    def setUp(self):
        super().setUp()
        self.assertEqual(run_cli('slack', 'cloud', 'on', 'wss://x.example/connect')[0], 0)
        self.hub.handle(self.a.reg())

    def test_receive_and_ack(self):
        link = self.start()
        url, key, channels, handle, _, on_status, _, apps, _ = link.a
        self.assertEqual((url, key, link.on), ('wss://x.example/connect', 'cloud-key', ['start']))
        self.assertIn('C_REG', channels())                 # 主要機器人不帶前綴，舊雲端才看得懂
        self.assertEqual(apps, ['A0MAIN01'])
        self.assertIs(handle(ev()), True)
        self.assertEqual(len(self.posts), 1)
        self.assertIs(handle(ev()), True)                  # 雲端重送同一則：確認收下，但不再轉
        self.assertEqual(len(self.posts), 1)
        with mock.patch.object(self.relay, 'process', lambda *a: False):
            self.assertIs(handle(ev(ts='5.5')), False)
        on_status('unauthorized', '不認得')
        self.assertEqual(store.load_json(R.STATE())['status'], 'cloud_unauthorized')
        on_status('connected', '')
        self.assertEqual(store.load_json(R.STATE())['status'], 'connected')
        self.relay.close()
        self.assertEqual(link.on, ['start', 'stop'])

    MANAGED = {'channel': 'C_NEW', 'name': '新頻道', 'machine': 'pc', 'inbox': 'box', 'enabled': True, 'version': 1,
               'people': {'U_OK': {'name': '甲', 'state': 'on'}, 'U_M': {'name': '乙', 'state': 'mute'}}}

    def test_managed_channel(self):
        """管理頁設定的頻道：本機沒登記也能收，回覆認得，設定以每則訊息帶來的為準。"""
        link = self.start()
        handle, channels = link.a[3], link.a[2]
        self.assertIs(handle(ev(channel='C_NEW'), self.MANAGED, 80), True)
        self.assertEqual(len(self.posts), 1)
        cfg = store.load_json(store.SLACK())
        self.assertEqual((cfg['channels']['C_NEW']['allow_from'], cfg['channels']['C_NEW']['muted'], cfg['usage']['threshold']),
                         (['U_OK'], ['U_M'], 80))
        self.assertNotIn('C_NEW', channels())              # 分給誰由管理頁決定，本機不搶
        self.assertEqual(R.resolve_post_target(cfg, 'C_NEW', 'sid-a')['inbox'], 'box')
        self.assertIs(handle(ev(channel='C_NEW', user='U_M', ts='2.1'), self.MANAGED), True)
        moved = dict(self.MANAGED, people={'U_M': {'name': '乙', 'state': 'on'}})
        self.assertIs(handle(ev(channel='C_NEW', ts='2.2'), moved), True)
        self.assertEqual(len(self.posts), 1)               # 被暫停的、被移出名單的都沒有轉
        self.assertIs(handle(ev(channel='C_NEW', user='U_M', ts='2.3'), moved), True)
        self.assertEqual(len(self.posts), 2)
        for args in (('mute', 'C_NEW', 'U_M'), ('channel', 'off', 'C_NEW')):
            self.assertEqual(run_cli('slack', *args)[0], 2)
        self.assertEqual(run_cli('slack', 'channel', 'remove', 'C_NEW')[0], 0)

    def two_bots(self, **over):
        """主要機器人之外再加一個 A0TWO002。回傳（link, 第二個機器人的 Slack client）。"""
        cfg = store.load_json(store.SLACK())
        store.save_json(store.SLACK(), dict(cfg, bots={'A0TWO002': {'name': 'two'}}))
        two = mock.Mock()
        two.auth_test.return_value = {'user_id': 'U_TWO', 'bot_id': 'B_TWO', 'user': 'two'}
        two.bots_info.return_value = {'bot': {'app_id': 'A0TWO002'}}
        two.conversations_history.return_value = {'messages': []}
        two.configure_mock(**over)
        return self.start(('cloud-key', 'bot-token', 'bot-token:A0TWO002'), {'bot-token:A0TWO002': two}), two

    def test_second_bot(self):
        """同一則訊息 @ 兩個機器人：各收一次、各用自己的機器人按 👀 與回覆。"""
        link, two = self.two_bots()
        handle = link.a[3]
        self.assertEqual(link.a[7], ['A0MAIN01', 'A0TWO002'])
        first, second = dict(ev(channel='C_NEW'), api_app_id='A0MAIN01'), dict(ev(channel='C_NEW'), api_app_id='A0TWO002')
        self.assertIs(handle(first, self.MANAGED), True)
        self.assertIs(handle(second, dict(self.MANAGED, name='第二個', people={'U_M': {'name': '乙', 'state': 'on'}})), True)
        self.assertEqual(len(self.posts), 1)                            # 名單各自算：U_OK 不在第二個的名單
        self.assertEqual(two.chat_postEphemeral.call_args[1]['channel'], 'C_NEW')
        self.assertIs(handle(dict(second, event=dict(second['event'], user='U_M', ts='7.7')),
                             dict(self.MANAGED, people={'U_M': {'name': '乙', 'state': 'on'}})), True)
        self.assertEqual(len(self.posts), 2)
        self.assertIn('reply A0TWO002:C_NEW:7.7', self.posts[1][2])
        self.assertEqual(two.reactions_add.call_args[1], {'channel': 'C_NEW', 'timestamp': '7.7', 'name': 'eyes'})
        cfg = store.load_json(store.SLACK())
        self.assertEqual((cfg['channels']['C_NEW']['allow_from'], cfg['channels']['A0TWO002:C_NEW']['allow_from']), (['U_OK'], ['U_M']))
        info = link.a[6]()
        self.assertEqual([a['id'] for a in info['apps']], ['A0MAIN01', 'A0TWO002'])
        self.assertEqual(info['inboxes'][0]['open'], {'C_NEW': 1, 'A0TWO002:C_NEW': 1})
        with mock.patch.object(R, 'web_client', lambda app='': two if app == 'A0TWO002' else None):
            two.chat_postMessage.return_value = {'ts': '8.8'}
            R.post_reply(cfg, 'A0TWO002:C_NEW', '7.7', '好', 'sid-a')
            self.assertEqual(two.chat_postMessage.call_args[1]['channel'], 'C_NEW')
            with self.assertRaises(ValueError):                         # 缺主要機器人的 token：不能改用第二個回
                R.post_reply(cfg, 'C_NEW', '1.1', '好', 'sid-a')

    def test_reply_shows_what_is_left(self):
        """回覆下面自動帶用量：要打開才有；數字不可靠時不寫；加不上去也不能害回覆送不出去。"""
        cfg = store.load_json(store.SLACK())
        chan = next(iter(cfg['channels']))
        web, resets = mock.Mock(), time.time() + 3 * 86400
        web.chat_postMessage.return_value = {'ts': '8.8'}

        def reply(used=43, resets=resets, age=0):
            store.save_json(store.USAGE(), {'seven_day': {'used_percentage': used, 'resets_at': resets}, 'updated_at': time.time() - age})
            web.chat_postMessage.reset_mock()
            R.post_reply(R.load_config(), chan, '1.1', '好 *a*', 'sid-a', web)
            sent = web.chat_postMessage.call_args[1]
            self.assertEqual(sent['text'], '好 *a*')                    # 本文原封不動
            return sent.get('attachments')
        self.assertIsNone(reply())                                      # 沒打開
        self.assertEqual(run_cli('slack', 'usage-line', 'on')[0], 0)
        line = reply()[0]['blocks'][0]
        self.assertEqual(line['type'], 'context')
        self.assertIn('本週用量剩 57%', line['elements'][0]['text'])
        self.assertIn(store.reset_label(resets).split('（台北')[0], line['elements'][0]['text'])
        self.assertIn('剩 0%', reply(used=100)[0]['fallback'])
        self.assertIsNone(reply(age=7 * 3600))                          # 太久沒更新
        self.assertIsNone(reply(resets=time.time() - 60))               # 已經重置，還沒有新數字
        os.remove(store.USAGE())
        R.post_reply(R.load_config(), chan, '1.1', '好', 'sid-a', web)
        self.assertNotIn('attachments', web.chat_postMessage.call_args[1])

        class Refused(Exception):
            response = {'error': 'invalid_blocks'}
        web.chat_postMessage.side_effect = [Refused(), {'ts': '9.9'}]
        self.assertIsNone(reply())                                      # Slack 不收附加的那行：只送本文
        web.chat_postMessage.side_effect = Refused.__class__('Down', (Exception,), {'response': {'error': 'fatal_error'}})()
        with self.assertRaises(Exception):                              # 其他錯誤不重送，可能已經發出去了
            reply()
        self.assertEqual(web.chat_postMessage.call_count, 1)
        run_cli('slack', 'usage-line', 'off')
        self.assertFalse(R.load_config()['usage_in_reply'])

    def test_message_for_a_bot_without_token(self):
        handle = self.start().a[3]
        self.assertIs(handle(dict(ev(channel='C_NEW'), api_app_id='A0OTHER9'), self.MANAGED), False)
        self.assertNotIn('C_NEW', store.load_json(store.SLACK()).get('channels') or {})
        self.assertEqual(self.posts, [])

    @staticmethod
    def refusal(code):
        return type('Refused', (Exception,), {'response': {'error': code}})

    def test_bad_second_token(self):
        for code in ('token_revoked', 'missing_scope'):                 # 不能用：其他機器人照常
            link, _ = self.two_bots(**{'bots_info.side_effect': self.refusal(code)})
            self.assertEqual(link.a[7], ['A0MAIN01'])
            link.a[5]('connected', '')
            self.assertIn(code, store.load_json(R.STATE())['problems'][0])
        for error in (ConnectionError, self.refusal('ratelimited')):    # 等一下就會好：整份重試，不能當成沒有這個機器人
            with self.assertRaises(error):
                self.two_bots(**{'auth_test.side_effect': error})
        link, _ = self.two_bots(**{'bots_info.return_value': {'bot': {'app_id': 'A0ELSE77'}}})
        self.assertEqual(link.a[7], ['A0MAIN01'])                       # token 換成別的 App 的

    def test_main_bot_without_users_read(self):
        """以前不需要 users:read 也收得到信，更新後要照收，只是不回報有哪些機器人。"""
        web = mock.Mock()
        web.auth_test.return_value = {'user_id': 'U_BOT', 'bot_id': 'B_BOT', 'user': 'bot'}
        web.bots_info.side_effect = self.refusal('missing_scope')
        web.conversations_history.return_value = {'messages': []}
        link = self.start(webs={'bot-token': web})
        self.assertEqual((link.a[7], 'apps' in link.a[6]()), ([], False))
        self.assertIs(link.a[3](dict(ev(channel='C_NEW'), api_app_id='A0MAIN01'), self.MANAGED), True)
        self.assertEqual(len(self.posts), 1)
        link.a[5]('connected', '')
        self.assertIn('users:read', store.load_json(R.STATE())['problems'][0])

    def test_main_token_of_another_app(self):
        """🔒 主要 token 換成別的 App：停下來，不能拿原本的名單去收新機器人的信。"""
        import getpass
        from claude_hub import cloud_link
        self.start()
        self.assertEqual(store.load_json(store.SLACK())['main_app'], 'A0MAIN01')
        other = mock.Mock()
        other.auth_test.return_value = {'user_id': 'U_X', 'bot_id': 'B_X', 'user': 'x'}
        other.bots_info.return_value = {'bot': {'app_id': 'A0ELSE77'}}
        with self.assertRaises(cloud_link.SwitchedApp) as cm:
            self.start(webs={'bot-token': other})
        self.assertIn('slack login', cloud_link.slack_error(cm.exception))
        with mock.patch.object(other, 'bots_info', side_effect=self.refusal('missing_scope')), self.assertRaises(cloud_link.SwitchedApp):
            self.start(webs={'bot-token': other})          # 看不出是哪個 App 時，改看是不是同一個機器人
        kept = {}
        for answer, code, app in (('n', 1, 'A0MAIN01'), ('yes', 0, 'A0ELSE77')):
            typed = ['', 'xoxb-other']
            with mock.patch.object(osdep, 'set_token', kept.__setitem__), \
                    mock.patch.dict(sys.modules, {'slack_sdk.web': mock.Mock(WebClient=lambda token: other)}), \
                    mock.patch.object(getpass, 'getpass', lambda p: typed.pop(0)), mock.patch('builtins.input', lambda p: answer):
                self.assertEqual(run_cli('slack', 'login', tty=True)[0], code)
            self.assertEqual((store.load_json(store.SLACK())['main_app'], 'bot-token' in kept), (app, code == 0))
        self.start(webs={'bot-token': other})

    def test_odd_channel_names(self):
        """🔒 訊息裡的頻道夾帶別的 App：不收。雲端退回舊版時設定帶著前綴：不能重複加。"""
        link, _ = self.two_bots()
        self.assertIs(link.a[3](dict(ev(channel='A0TWO002:C_NEW'), api_app_id='A0MAIN01'), self.MANAGED), False)
        self.assertEqual(self.posts, [])
        two = dict(ev(channel='C_NEW'), api_app_id='A0TWO002')
        self.assertIs(link.a[3](two, dict(self.MANAGED, channel='A0TWO002:C_NEW')), True)
        self.assertEqual(len(self.posts), 1)
        self.assertIn('A0TWO002:C_NEW', store.load_json(store.SLACK())['channels'])

    def test_bot_commands(self):
        import getpass
        from claude_hub import cloud_link
        kept = {'bot-token': 'xoxb-main', 'cloud-key': 'k'}
        ids = {'xoxb-main': 'A0MAIN01', 'xoxb-two': 'A0TWO002'}
        typed = ['xoxb-main', 'nope', 'xoxb-two']
        with mock.patch.multiple(osdep, get_token=kept.get, set_token=kept.__setitem__, delete_token=lambda a: kept.pop(a, None)), \
                mock.patch.dict(sys.modules, {'slack_sdk.web': mock.Mock(WebClient=lambda token: token)}), \
                mock.patch.object(cloud_link, 'identify', lambda t: (ids[t], {'user': 'two'})), \
                mock.patch.object(getpass, 'getpass', lambda p: typed.pop(0)):
            self.assertEqual(run_cli('slack', 'bot', 'add')[0], 2)      # 🔒 Claude 代跑（不是終端機）：不收 token
            self.assertEqual([run_cli('slack', 'bot', 'add', tty=True)[0] for _ in range(2)], [2, 2])
            code, out = run_cli('slack', 'bot', 'add', tty=True)[:2]
            self.assertEqual((code, kept['bot-token:A0TWO002']), (0, 'xoxb-two'))
            self.assertNotIn('xoxb', out)                               # 🔒 token 不出現在畫面上
            self.assertIn('two（A0TWO002）：token 已存', run_cli('slack', 'bot')[1])
            self.assertEqual(run_cli('slack', 'bot', 'remove', 'A0TWO002')[0], 0)
            self.assertNotIn('bot-token:A0TWO002', kept)
            self.assertEqual(store.load_json(store.SLACK())['bots'], {})

    def test_missing_inbox_stays_in_cloud(self):
        handle = self.start().a[3]
        self.assertIs(handle(ev(channel='C_NEW'), dict(self.MANAGED, inbox='nope')), False)
        self.assertIs(handle(ev(channel='C_NEW'), self.MANAGED), True)
        self.assertEqual(len(self.posts), 1)
        with mock.patch.object(self.relay, 'deliver', lambda *a: (False, {})):
            self.assertIs(handle(ev(ts='3.3')), False)     # 沒存進收件匣就不能確認收下
        self.assertIs(handle(ev(ts='3.3')), True)
        self.assertEqual(len(self.posts), 2)

    def test_switch_off_keeps_in_cloud(self):
        link = self.start()
        run_cli('slack', 'off')
        self.assertIs(link.a[3](ev(channel='C_NEW'), self.MANAGED), False)
        self.assertIs(link.a[6]()['receiving'], False)
        run_cli('slack', 'on')
        self.assertIs(link.a[3](ev(channel='C_NEW'), self.MANAGED), True)
        self.assertEqual(len(self.posts), 1)

    def test_retries_do_not_trip_loop_guard(self):
        handle = self.start().a[3]
        with mock.patch.object(self.relay, 'deliver', lambda *a: (False, {})):
            for _ in range(25):
                self.assertIs(handle(ev()), False)
        self.assertIs(handle(ev()), True)
        self.assertEqual(len(self.posts), 1)

    def test_report(self):
        link = self.start()
        self.web.users_list = lambda **kw: {'members': [
            {'id': 'U_OK', 'profile': {'real_name': '甲'}}, {'id': 'U_GONE', 'deleted': True}, {'id': 'USLACKBOT'}, {'id': 'U_BOT'}]}
        link.a[3](ev())
        link.a[3](ev(channel='C_NEW', ts='4.4'), self.MANAGED)
        info = link.a[6]()
        self.assertEqual((info['people'], info['bot']), ([{'id': 'U_OK', 'name': '甲'}], 'bot'))
        self.assertEqual([c['channel'] for c in info['channels']], ['C_REG'])    # 已交給管理頁的不再回報
        self.assertEqual(info['inboxes'][0]['open'], {'C_REG': 1, 'C_NEW': 1})
        self.assertTrue(info['inboxes'][0]['reachable'])
        self.assertNotIn('進度', json.dumps(info, ensure_ascii=False))
        self.assertNotIn(PROJ, json.dumps(info))

    def test_shutdown_in_the_middle(self):
        handle = self.start().a[3]
        with mock.patch.object(self.relay, 'process', side_effect=lambda *a: R.mark_seen('C_REG:6.6') and sys.exit(1)):
            with self.assertRaises(SystemExit):
                handle(ev(ts='6.6'))
        self.assertIs(self.start().a[3](ev(ts='6.6')), True)
        self.assertEqual(len(self.posts), 1)

    def test_same_client_as_router(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        shared = os.path.join(here, '..', 'slack-router', 'client', 'cloud_link.py')
        if not os.path.exists(shared):
            self.skipTest('沒有 slack-router 資料夾')
        with open(shared, encoding='utf-8') as a, open(os.path.join(here, 'claude_hub', 'cloud_link.py'), encoding='utf-8') as b:
            self.assertEqual(a.read(), b.read())

    def test_only_enabled_channels(self):
        channels = self.start().a[2]
        run_cli('slack', 'channel', 'off', 'C_REG')
        self.assertNotIn('C_REG', channels())
        run_cli('slack', 'channel', 'on', 'C_REG')
        run_cli('slack', 'off')
        self.assertEqual(channels(), [])

    def test_missing_key(self):
        self.assertIsNone(self.start(tokens=('bot-token', 'app-token')))
        self.assertIn('slack cloud key', store.load_json(R.STATE())['problems'][0])

    def test_doctor_needs_only_what_the_mode_uses(self):
        def doctor(*tokens):
            with mock.patch.object(osdep, 'get_token', lambda a: a if a in tokens else None):
                return run_cli('doctor')[1]
        out = doctor('cloud-key', 'bot-token')             # 雲端分流：沒有 xapp- 也算齊
        self.assertIn('[OK] 雲端分流金鑰已存', out)
        self.assertIn('[OK] Slack token 已存', out)
        self.assertIn('[X]  Slack token 已存', doctor('cloud-key', 'app-token'))
        self.assertIn('[X]  雲端分流金鑰已存', doctor('bot-token'))
        run_cli('slack', 'cloud', 'off')                   # 直接連 Slack：兩種都要，不提雲端金鑰
        self.assertIn('[X]  Slack token 已存', doctor('cloud-key', 'bot-token'))
        out = doctor('app-token', 'bot-token')
        self.assertIn('[OK] Slack token 已存', out)
        self.assertNotIn('雲端分流金鑰', out)

    def test_join(self):
        """申請接上：等到允許才改收信方式；正直接連 Slack 的電腦只登記，不改。"""
        from claude_hub import cloud_link
        admin, router = 'https://claude-hub-admin.x.workers.dev', 'wss://slack-router.x.workers.dev/connect'
        for bad in ('http://claude-hub-admin.x.workers.dev', 'https://evil.example', 'https://claude-hub-admin.x@evil.example', ''):
            with self.assertRaises(ValueError):
                cloud_link.router_url(bad)
        for tokens, answers, code, url in (
                ({'bot-token': 'b'}, ['pending', OSError(), 'ok'], 0, router),
                ({'bot-token': 'b'}, ['pending', 'denied'], 1, None),
                ({'bot-token': 'b', 'app-token': 'a'}, ['ok'], 0, None)):
            run_cli('slack', 'cloud', 'off')
            kept, left, opened, asked = dict(tokens), list(answers), [], []

            def ask(url, key, *a):
                asked.append((url, key))
                x = left.pop(0)
                if isinstance(x, Exception):
                    raise x
                return {'status': x, 'name': 'Windows'}
            with mock.patch.object(osdep, 'get_token', kept.get), mock.patch.object(osdep, 'set_token', kept.__setitem__), \
                    mock.patch.object(cloud_link, 'ask_join', ask), mock.patch.object(cloud_link, 'JOIN_EVERY', 0), \
                    mock.patch('webbrowser.open', opened.append), mock.patch.object(cli, 'cmd_stop', lambda: 0), \
                    mock.patch.object(cli, 'cmd_start', lambda: 0):
                got, out = run_cli('slack', 'cloud', 'join', admin, 'code')[:2]
            self.assertEqual((got, store.load_config(store.SLACK(), {}).get('cloud_url')), (code, url), out)
            self.assertEqual(asked[0], (router, kept['cloud-key']))
            self.assertEqual(opened, [admin + '/?computer=' + cloud_link.key_hash(kept['cloud-key'])])
            self.assertNotIn(kept['cloud-key'], out)       # 🔒 金鑰不出現在畫面上

    def test_join_restarts_and_keeps_keys_apart(self):
        from claude_hub import cloud_link
        admin, router = 'https://claude-hub-admin.x.workers.dev', 'wss://slack-router.x.workers.dev/connect'
        store.save_json(store.SLACK(), {'cloud_url': router})          # 1.2 以前的設定：沒有記金鑰是給誰的
        kept, asked, starts = {'bot-token': 'b', 'cloud-key': 'k' * 43}, [], []

        def go(url, answer='ok', status='connected'):
            store.save_json(R.STATE(), {'status': status})
            with mock.patch.object(osdep, 'get_token', kept.get), mock.patch.object(osdep, 'set_token', kept.__setitem__), \
                    mock.patch.object(cloud_link, 'ask_join', lambda u, k, *a: asked.append((u, k)) or {'status': answer}), \
                    mock.patch('webbrowser.open'), mock.patch.object(cli, 'cmd_stop', lambda: 0), \
                    mock.patch.object(cli, 'cmd_start', lambda: starts.append(1) or 0):
                return run_cli('slack', 'cloud', 'join', url)
        self.assertEqual((go(admin)[0], starts), (0, [1]))
        self.assertEqual(asked[-1], (router, 'k' * 43))
        self.assertEqual((go(admin, status='cloud_unauthorized')[0], starts), (0, [1, 1]))
        n = len(asked)
        self.assertNotEqual(go('https://claude-hub-admin.other.workers.dev')[0], 0)       # 🔒 不會跟著改連別的雲端
        self.assertEqual((len(asked), store.load_config(store.SLACK(), {})['cloud_url']), (n, router))
        run_cli('slack', 'cloud', 'off')
        go('https://claude-hub-admin.other.workers.dev')
        other = asked[-1][1]
        self.assertNotEqual(other, 'k' * 43)                           # 🔒 換雲端就換金鑰
        run_cli('slack', 'cloud', 'off')
        with mock.patch.object(osdep, 'set_token', kept.__setitem__):
            run_cli('slack', 'cloud', 'on', router)                    # 用 on 換回來也一樣
        go(admin)
        self.assertNotEqual(asked[-1][1], other)
        run_cli('slack', 'cloud', 'off')

    def test_commands(self):
        import hashlib
        kept = {}
        with mock.patch.object(osdep, 'get_token', kept.get), mock.patch.object(osdep, 'set_token', kept.__setitem__):
            first, again, new = (run_cli('slack', 'cloud', 'key', *x)[1] for x in ((), (), ('--new',)))
        self.assertEqual(first, again)
        self.assertNotEqual(first, new)
        self.assertIn(hashlib.sha256(kept['cloud-key'].encode()).hexdigest(), new)
        self.assertNotIn(kept['cloud-key'], new)
        self.assertNotEqual(run_cli('slack', 'cloud', 'on', 'ws://x.example/connect')[0], 0)
        run_cli('slack', 'cloud', 'off')
        self.assertNotIn('cloud_url', store.load_config(store.SLACK(), {}))


class FromBoard(Cloud):
    """從管理頁把 session 指定給頻道。"""

    def key(self, sid):
        from claude_hub.cloud_link import session_key
        return session_key(sid)

    def seen(self, s, token='tok'):
        self.hub.handle({'cmd': 'seen', 'sessionId': s.sid, 'token': token, 'socket': s.addr, 'cwd': PROJ})

    def test_list_has_every_open_session_and_nothing_private(self):
        b, bg, gone = FakeSession('sid-b'), FakeSession('sid-bg'), FakeSession('sid-gone')
        store.save_json(bg.card, dict(store.load_json(bg.card), kind='background'))
        gone.down()
        got = self.hub.sessions()
        self.assertEqual([(s['name'], s['ready']) for s in got], [('測試 sid-a', True), ('測試 sid-b', False)])
        self.assertEqual({k for s in got for k in s}, {'key', 'name', 'ready'})
        self.assertNotIn('sid-b', [s['key'] for s in got])
        self.seen(b)
        self.assertTrue(self.hub.sessions()[1]['ready'])
        b.up(b.addr + '-2')                                      # 重開後收訊口換了，舊通行碼不能用
        self.assertFalse(self.hub.sessions()[1]['ready'])

    def test_receiver_is_reused_and_others_get_their_own(self):
        b = FakeSession('sid-b')
        self.seen(b, 'tb')
        self.assertEqual(self.hub.receive(self.key('sid-a')), 'box')      # 甲本來就在收 box
        name = self.hub.receive(self.key('sid-b'))
        self.assertTrue(name.startswith('s-'))
        self.assertEqual(self.hub.receive(self.key('sid-b')), name)       # 再指定一次還是同一個
        self.assertEqual(store.registry()['inboxes'][name]['folders'], [])
        self.assertEqual(self.hub.boxes['box'].current, 'sid-a')          # 沒有動到資料夾收件匣的人
        self.hub.send(name, 'slack', '給乙')
        self.assertEqual(self.posts[-1][:2], (b.addr, 'tb'))

    def test_survives_restart_of_session_and_daemon(self):
        b = FakeSession('sid-b')
        self.seen(b)
        name = self.hub.receive(self.key('sid-b'))
        hub = Hub()
        self.assertEqual(hub.boxes[name].current, 'sid-b')
        self.assertTrue([s for s in hub.sessions() if s['name'].endswith('sid-b')][0]['ready'])
        b.up(b.addr + '-2')
        self.assertFalse(hub.send(name, 'slack', '重開中')['delivered'])
        self.assertIn(name, store.inboxes_of_session('sid-b'))
        hub.handle(dict(b.reg('new'), inbox=None, also=[name]))
        self.assertEqual(self.posts[-1][1], 'new')

    def test_handed_over_inbox_is_not_taken_back(self):
        b, c = FakeSession('sid-b'), FakeSession('sid-c')
        self.seen(b)
        self.seen(c)
        name = self.hub.receive(self.key('sid-b'))
        self.hub.boxes[name].register('sid-c', 'tok', c.addr, PROJ, 'x')
        self.hub.boxes[name].handover('sid-c')
        self.assertEqual(self.hub.receive(self.key('sid-b')), name + '-2')
        self.assertEqual(self.hub.boxes[name].current, 'sid-c')

    def test_refusals(self):
        FakeSession('sid-b')
        for key, why in ((self.key('sid-b'), '傳一句話'), (self.key('nobody'), '關掉'), (None, '關掉'), ('sid-a', '關掉')):
            with self.assertRaisesRegex(ValueError, why):
                self.hub.receive(key)

    def test_odd_cards_do_not_stop_the_mail(self):
        """登記卡格式變了或壞掉：略過那張，排隊的信照送。"""
        for i, bad in enumerate(({'sessionId': 123}, {'name': ['x']}, {'pid': 10 ** 30}, {'updatedAt': 'x'}, {'messagingSocketPath': 5})):
            s = FakeSession('sid-odd%d' % i)
            store.save_json(s.card, dict(store.load_json(s.card), **bad))
        self.assertIn('測試 sid-a', [s['name'] for s in self.hub.sessions()])
        with mock.patch.object(self.hub, 'sessions', side_effect=TypeError('x')), mock.patch.object(self.hub.boxes['box'], 'flush') as flush:
            self.hub.tick()
        self.assertTrue(flush.called)

    def test_locked_session_file_does_not_block_registering(self):
        b, real = FakeSession('sid-b'), store.save_json

        def save(path, *a, **kw):
            if path == store.SESSIONS():
                raise PermissionError('鎖住了')
            return real(path, *a, **kw)
        with mock.patch.object(store, 'save_json', save):
            self.assertTrue(self.hub.handle(dict(b.reg('tb'), inbox='box', also=[]))['ok'])
        self.assertIn('sid-b', self.hub.boxes['box'].tokens)

    def test_removed_auto_inbox_does_not_bring_back_old_mail(self):
        b = FakeSession('sid-b')
        self.seen(b)
        name = self.hub.receive(self.key('sid-b'))
        b.down()
        self.hub.send(name, 'slack', '舊信')
        reg = store.registry()
        del reg['inboxes'][name]
        store.save_json(store.INBOXES(), reg)
        self.hub.reload()
        b.up(b.addr)
        self.posts.clear()
        self.hub.receive(self.key('sid-b'))
        self.assertFalse([p for p in self.posts if '舊信' in str(p)])

    def test_new_session_is_reported_at_once(self):
        link = self.start()
        self.hub.tick()
        link.on.clear()
        self.hub.tick()
        self.assertEqual(link.on, [])                            # 沒變就不吵
        b = FakeSession('sid-b')
        self.hub.tick()
        self.assertEqual(link.on, ['nudge'])
        self.seen(b)
        self.assertEqual(link.on, ['nudge', 'nudge'])
        b.down()
        self.hub.tick()
        self.assertEqual(len(link.on), 3)

    def test_take_answers_with_the_inbox(self):
        link = self.start()
        got = link.a[8](self.key('sid-a'))
        self.assertEqual((got['name'], got['key'], got['session']), ('box', self.key('sid-a'), '測試 sid-a'))

    def test_rooms(self):
        from claude_hub import cloud_link

        class Denied(Exception):
            response = {'error': 'missing_scope'}

        class Limited(Exception):
            response = {'error': 'ratelimited'}
        calls = []

        def convs(types, cursor=None, **kw):
            calls.append((types, cursor))
            if types == 'public_channel':
                raise Denied()
            return {'channels': [{'id': 'C0%s' % (cursor or 'A'), 'name': 'n'}], 'response_metadata': {'next_cursor': '' if cursor else 'B'}}
        rooms = cloud_link.Rooms(mock.Mock(users_conversations=convs), lambda m: None)
        want = {'missing': ['channels:read'], 'list': [{'channel': 'C0A', 'name': 'n'}, {'channel': 'C0B', 'name': 'n'}]}
        self.assertEqual(rooms(), want)
        n = len(calls)
        self.assertEqual((rooms(), len(calls)), (want, n))       # 一分鐘內不重查
        rooms.again = 0
        rooms.web = mock.Mock(users_conversations=mock.Mock(side_effect=Limited()))
        self.assertEqual(rooms(), want)                          # 限流時沿用上一份

    def test_hooks_introduce_every_session(self):
        got = []
        with mock.patch.object(control, 'call', lambda req, timeout=0: got.append((req['cmd'], req['sessionId'])) or {'ok': True}), \
                mock.patch.dict(os.environ, {'CLAUDE_CODE_MESSAGING_TOKEN': 'T', 'CLAUDE_CODE_MESSAGING_SOCKET': 'S'}):
            run_cli('hook-register', stdin=json.dumps({'cwd': TMP, 'session_id': 'sid-x'}))
            run_cli('hook-stop', stdin=json.dumps({'cwd': TMP, 'session_id': 'sid-x'}))
        self.assertEqual(got, [('seen', 'sid-x')] * 2)
        self.assertFalse(os.path.exists(store.path('register')))         # 常駐程式沒開也不留下不相干的通行碼
        with mock.patch.object(control, 'call', mock.Mock(side_effect=ConnectionRefusedError())), \
                mock.patch.dict(os.environ, {'CLAUDE_CODE_MESSAGING_TOKEN': 'T', 'CLAUDE_CODE_MESSAGING_SOCKET': 'S'}):
            self.assertEqual(run_cli('hook-register', stdin=json.dumps({'cwd': TMP, 'session_id': 'sid-x'}))[0], 0)
            self.assertFalse(os.path.exists(store.path('register')))


class AutoWake(Base):
    """有人 @、收信的 session 沒開：寫下要叫醒誰，由 mod 來領。"""

    SID = 'aaaaaaaa-0000-4000-8000-000000000001'
    LOCAL = 'local_22222222-0000-4000-8000-000000000001'
    real_soon = staticmethod(R.soon)

    def setUp(self):
        super().setUp()
        from claude_hub import wake
        app = os.path.join(store.HOME(), 'app')
        os.makedirs(app)
        store.save_json(os.path.join(app, self.LOCAL + '.json'), {'sessionId': self.LOCAL, 'cliSessionId': self.SID, 'isArchived': False})
        p = mock.patch.object(wake, 'app_folders', lambda: [app])
        p.start()
        self.addCleanup(p.stop)
        self.hub, self.session = Hub(), FakeSession(self.SID)
        self.hub.handle(self.session.reg())
        self.relay = R.Relay(self.hub)
        p = mock.patch.object(R, 'soon', lambda fn: fn())
        p.start()
        self.addCleanup(p.stop)

    def at(self, **kw):
        event = dict({'type': 'app_mention', 'channel': 'C_REG', 'user': 'U_OK', 'text': '進度？', 'ts': '1.1'}, **kw)
        return self.relay.process({'event': event}, {'U_BOT'}, lambda u: u, lambda b: b)

    def state(self):
        return self.hub.handle({'cmd': 'status', 'inbox': 'box'})['wake']

    def test_mention_wakes_the_receiver(self):
        self.session.down()
        self.assertTrue(self.at())
        self.assertEqual(self.state(), 'waking')
        self.assertEqual(self.relay.box_report('box')['wake'], 'waking')
        job = json.loads(run_cli('wake-claim')[1])
        self.assertEqual(job['session'], self.LOCAL)
        self.assertNotIn('進度', json.dumps(job, ensure_ascii=False))
        self.assertEqual(run_cli('wake-claim')[1].strip(), '')
        run_cli('wake-done', job['id'], 'failed')
        self.assertEqual(self.state(), 'failed')

    def test_only_allowed_mentions(self):
        """🔒 名單外的人、用量到上限時，都不能把 session 叫起來。"""
        self.session.down()
        self.at(user='U_STRANGER')
        store.save_json(store.USAGE(), {'seven_day': {'used_percentage': 99, 'resets_at': time.time() + 9999}, 'updated_at': time.time()})
        self.at(ts='1.2')
        self.assertIsNone(self.state())

    def test_open_session_is_left_alone(self):
        self.at()
        self.assertIsNone(self.state())
        self.assertEqual(len(self.posts), 1)

    def test_opened_before_anyone_claimed(self):
        self.session.down()
        self.at()
        self.session.up()
        self.assertEqual(run_cli('wake-claim')[1].strip(), '')
        self.assertIsNone(self.state())

    def test_trouble_waking_does_not_lose_mail(self):
        from claude_hub import inbox
        self.session.down()
        with mock.patch.object(inbox, 'waker', side_effect=OSError('磁碟滿了')):
            self.assertTrue(self.at())
        self.assertEqual(self.hub.handle({'cmd': 'status', 'inbox': 'box'})['pending'], 1)

    def test_waking_never_holds_up_the_mail(self):
        from claude_hub import inbox
        self.session.down()
        stuck = threading.Event()
        self.addCleanup(stuck.set)
        with mock.patch.object(R, 'soon', self.real_soon), mock.patch.object(inbox, 'wake_receiver', lambda name: stuck.wait(9)):
            t = time.time()
            self.assertTrue(self.at())
            self.assertLess(time.time() - t, 2)

    def test_no_thread_left(self):
        """系統開不出執行緒：不能當成沒處理完而重試，信會變好幾份。"""
        self.session.down()
        with mock.patch.object(R, 'soon', self.real_soon), mock.patch.object(R.threading, 'Thread', side_effect=RuntimeError('開不出來')):
            self.assertTrue(self.at())
        self.assertEqual(self.hub.handle({'cmd': 'status', 'inbox': 'box'})['pending'], 1)

    def test_wake_file_trouble_does_not_hide_sessions(self):
        from claude_hub import inbox
        told = []
        self.hub.on_change = lambda: told.append(1)
        with mock.patch.object(inbox.wake.Wake, 'settle', side_effect=PermissionError(13, '被佔用')):
            self.hub.tick()
        self.assertEqual(told, [1])

    def test_notice_trouble_does_not_open_the_loop_guard(self):
        sent, real = [], self.hub.send

        def send(name, who, text):
            if '防迴圈' in text:
                raise OSError('磁碟滿了')
            sent.append(text)
            return real(name, who, text)
        with mock.patch.object(self.hub, 'send', send):
            for n in range(R.ANY_TRIGGERS_PER_THREAD + 1):
                self.at(ts='2.%d' % n, thread_ts='2.0')
        self.assertEqual(len(sent), R.ANY_TRIGGERS_PER_THREAD)

    def test_closed_right_after_waking(self):
        """叫醒後馬上被關掉：常駐程式看過它開著，之後不能一直顯示叫醒失敗。"""
        self.session.down()
        self.at()
        run_cli('wake-claim')
        self.session.up()
        self.hub.tick()
        self.session.down()
        self.assertIsNone(self.state())


@unittest.skipIf(IS_WIN, '只有 Mac 會用到')
class Mac(Base):
    """在 Mac 上安裝要多做的事。不碰真的鑰匙圈、launchd 與 ~/Library。"""

    def setUp(self):
        super().setUp()
        self.calls, self.fail = [], ()
        self.agents = os.path.join(TMP, 'agents')
        shutil.rmtree(self.agents, ignore_errors=True)

        def launchctl(*a):
            self.calls.append(a[0])
            return a[0] not in self.fail
        for name, value in (('IS_MAC', True), ('agents_dir', lambda: self.agents), ('_launchctl', launchctl)):
            m = mock.patch.object(osdep, name, value)
            m.start()
            self.addCleanup(m.stop)

    def test_home_comes_from_where_it_is_installed(self):
        """🔒 沒有裝在 venv 裡、也沒指定資料夾就拒絕，不能猜到別套程式的資料夾。"""
        with mock.patch.dict(os.environ), mock.patch.object(sys, 'prefix', '/Users/你的帳號/.claude-hub/venv'):
            del os.environ['CLAUDE_HUB_HOME']
            self.assertEqual(osdep.hub_home(), '/Users/你的帳號/.claude-hub')
            with mock.patch.object(sys, 'prefix', '/usr/local'):
                self.assertRaises(SystemExit, osdep.hub_home)

    def test_token_goes_to_the_real_keychain_only(self):
        """🔒 不看使用者的 keyring 設定檔：那裡可能指到明文檔案。"""
        from keyring.backends import macOS
        with mock.patch.dict(os.environ):
            del os.environ['CLAUDE_HUB_NO_SLACK']
            self.assertIsInstance(osdep._keyring(), macOS.Keyring)
        self.assertIsNone(osdep._keyring())

    def test_autostart(self):
        self.assertEqual(run_cli('autostart', 'on')[0], 0)
        with open(osdep.agent_path(), 'rb') as f:
            job = plistlib.load(f)
        self.assertEqual(job['ProgramArguments'], [os.path.join(os.path.dirname(sys.executable), 'claude-hubw')])
        self.assertTrue(job['RunAtLoad'])
        self.assertEqual(job['KeepAlive'], {'SuccessfulExit': False})            # 自己停的不要又被叫起來
        self.assertEqual(job['EnvironmentVariables']['CLAUDE_CONFIG_DIR'], os.environ['CLAUDE_CONFIG_DIR'])
        self.assertIn('bootstrap', self.calls)
        self.assertTrue(osdep.agent_start())
        self.assertIn('kickstart', self.calls)
        self.assertEqual(run_cli('autostart', 'off')[0], 0)
        self.assertFalse(os.path.exists(osdep.agent_path()))
        self.assertFalse(osdep.agent_start())

    def test_autostart_failure_is_reported(self):
        self.fail = ('bootstrap',)
        with mock.patch.object(osdep.time, 'sleep'):
            code, _, err = run_cli('autostart', 'on')
        self.assertEqual(code, 1)
        self.assertIn('登入項目', err)

    def test_other_copy_is_left_alone(self):
        """別的資料夾裝的那份，start 不能把它叫起來，off 也不能拆掉它。"""
        os.makedirs(self.agents)
        for exe, home in (('/別的/venv/bin/claude-hubw', store.HOME()), (osdep.daemon_exe(), '/別的'), (osdep.daemon_exe(), None)):
            with open(osdep.agent_path(), 'wb') as f:
                plistlib.dump({'ProgramArguments': [exe], **({'WorkingDirectory': home} if home else {})}, f)
            self.assertFalse(osdep.agent_start())
            self.assertEqual(run_cli('autostart', 'off')[0], 1)
            self.assertEqual(run_cli('autostart', 'on')[0], 1)
            self.assertTrue(os.path.exists(osdep.agent_path()))
            self.assertEqual(self.calls, [])

    def test_files_are_private(self):
        """🔒 Mac 的家目錄同一台的其他使用者可能進得來：信件與通行碼只給本人讀。"""
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        shutil.rmtree(store.HOME(), ignore_errors=True)
        run_cli('inbox', 'add', 'box', '--folder', PROJ)
        store.append_jsonl(store.path('data', 'box', 'mailbox.jsonl'), {'a': 1})
        for p in (store.HOME(), store.path('data', 'box'), store.INBOXES(), store.path('data', 'box', 'mailbox.jsonl')):
            self.assertEqual(os.stat(p).st_mode & 0o077, 0, p)

    def test_linked_settings_stay_linked(self):
        """把設定檔連結到別處管理的人（dotfiles），存檔不能把連結換成一般檔案。"""
        real, path = os.path.join(TMP, 'dotfiles.json'), hooks.settings_path()
        with open(real, 'w') as f:
            f.write('{"model": "opus"}')
        if os.path.lexists(path):
            os.remove(path)
        os.symlink(real, path)
        self.addCleanup(os.remove, path)
        hooks.install()
        self.assertTrue(os.path.islink(path))
        with open(real) as f:
            self.assertEqual(json.load(f)['model'], 'opus')
        self.assertTrue(hooks.installed()['Stop'])

    def test_mod(self):
        src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'usage-mod')
        path = hooks.settings_path()
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        with open(path, 'w') as f:
            json.dump({'env': {'A': '1'}}, f)
        self.assertEqual(run_cli('mod', 'on', src)[0], 0)
        with open(path) as f:
            self.assertEqual(json.load(f)['env'], {'A': '1', 'CLAUDE_CODE_PLUGIN_DIRS': store.path('usage-mod')})
        for name in ('register.ts', 'wake.ts'):
            with open(store.path('usage-mod', 'hooks', name), encoding='utf-8') as f:
                text = f.read()
            self.assertNotIn('__CLAUDE_HUB', text)
            self.assertIn(hooks.exe_path(), text)
        self.assertEqual(run_cli('mod', 'off')[0], 0)
        with open(path) as f:
            self.assertEqual(json.load(f)['env'], {'A': '1'})
        self.assertFalse(os.path.exists(store.path('usage-mod')))
        with open(path, 'w') as f:
            json.dump({'env': {'CLAUDE_CODE_PLUGIN_DIRS': '/別的'}}, f)
        code, out, _ = run_cli('mod', 'on', src)
        self.assertEqual(code, 0)
        self.assertIn('沒有改', out)
        run_cli('mod', 'off')
        with open(path) as f:
            self.assertEqual(json.load(f)['env'], {'CLAUDE_CODE_PLUGIN_DIRS': '/別的'})

    def test_mod_stays_off_after_update(self):
        """使用者停用外掛後，更新只換檔案，不能又把它開回來。"""
        src, path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'usage-mod'), hooks.settings_path()
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        with open(path, 'w') as f:
            f.write('{}')
        self.assertEqual(run_cli('mod', 'update', src)[0], 0)
        with open(path) as f:
            self.assertEqual(json.load(f), {})
        self.assertTrue(os.path.exists(store.path('usage-mod', 'hooks', 'wake.ts')))
        with open(path, 'w') as f:                       # 照提示把路徑加進清單的人，不要每次都再提示
            json.dump({'env': {'CLAUDE_CODE_PLUGIN_DIRS': '/別的' + os.pathsep + store.path('usage-mod')}}, f)
        self.assertNotIn('沒有改', run_cli('mod', 'on', src)[1])
        run_cli('mod', 'off')
        with open(path) as f:
            self.assertEqual(json.load(f)['env'], {'CLAUDE_CODE_PLUGIN_DIRS': '/別的'})

    def test_autostart_off_keeps_receiving(self):
        """拆掉登記時，系統會把正在跑的一起關掉；只是不想登入時啟動的人，信還是要收。"""
        run_cli('autostart', 'on')
        self.assertFalse(os.path.exists(store.path('no-autostart')))
        busy = mock.patch.object(cli, 'running', lambda: None)               # 忙著送信、沒回應，但其實在跑
        with busy, mock.patch.object(cli, 'lock_free', side_effect=[False, True]), mock.patch.object(cli, 'cmd_start', return_value=0) as start:
            self.assertEqual(run_cli('autostart', 'off')[0], 0)
        start.assert_called_once()
        self.assertTrue(os.path.exists(store.path('no-autostart')))

    def test_speaks_mac(self):
        self.assertEqual(osdep.OS_NAME, 'mac')
        event = {'channel': 'C0AAAAAAA', 'ts': '1.1', 'user': 'U0AAAAAAA', 'text': 'hi'}
        letter = R.render(event, {'name': 'x'}, {'owner_name': '我'}, lambda u: u, [])
        self.assertIn("<<'EOF'", letter)
        self.assertNotIn('PowerShell', letter)


class Backup(Base):
    def test_first_backup_survives(self):
        """安裝時會連續改兩次設定，常在同一秒：使用者的原檔不能被第二份備份蓋掉。"""
        path = hooks.settings_path()
        for f in glob.glob(path + '*'):
            os.remove(f)
        self.addCleanup(lambda: [os.remove(f) for f in glob.glob(path + '*')])
        with open(path, 'w') as f:
            f.write('{"原檔": 1}')
        with mock.patch.object(hooks.time, 'strftime', return_value='20261224-210000'):
            hooks.install()
            hooks.install()
            hooks.install()
        backups = sorted(glob.glob(path + '.bak-*'))
        self.assertEqual(len(backups), 3)
        with open(backups[0], encoding='utf-8') as f:
            self.assertEqual(json.load(f), {'原檔': 1})


class RealDaemon(Base):
    def test_start_send_stop(self):
        def hub(*a, **kw):
            return subprocess.run([sys.executable, '-m', 'claude_hub', *a], capture_output=True, encoding='utf-8',
                                  timeout=30, **kw)
        self.addCleanup(hub, 'stop')                              # 開到一半失敗也要收掉，不留背景程式
        # 🔒 在別人給的專案裡啟動：那裡的 Python 檔不能被執行
        bad = os.path.join(TMP, 'bad')
        os.makedirs(bad, exist_ok=True)
        for name in ('datetime.py', 'json.py', 'plistlib.py'):
            with open(os.path.join(bad, name), 'w') as f:
                f.write('open(%r, "w").close()\n' % os.path.join(TMP, 'ran'))
        self.assertEqual(run_cli_in(bad), 0)
        self.assertFalse(os.path.exists(os.path.join(TMP, 'ran')))
        try:
            self.assertEqual(hub('serve').returncode, 0)          # 第二支自己讓開
            r = json.loads(hub('send', 'box', '-', input='中文 👀 測試').stdout)
            self.assertEqual((r['ok'], r['delivered']), (True, False))
            self.assertIn('待送 1', hub('status').stdout)
        finally:
            self.assertEqual(hub('stop').returncode, 0)
        self.assertFalse(os.path.exists(store.CONTROL()))
        self.assertIn('沒在跑', hub('stop').stdout)
        self.assertEqual(hub('start').returncode, 0)              # 停過之後還能再開
        self.assertIn('已停止', hub('stop').stdout)
        with open(store.path('serve.err'), encoding='utf-8') as f:
            self.assertEqual(f.read(), '')
        with open(store.path('data', 'box', 'mailbox.jsonl'), encoding='utf-8') as f:
            self.assertIn('中文 👀 測試', f.read())


if __name__ == '__main__':
    unittest.main()
