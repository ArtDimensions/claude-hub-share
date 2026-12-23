"""測試：不連 Slack、不碰真正的 Claude 設定。Windows 與 Mac 都能跑。
執行：python -m unittest discover -s tests -v（要先裝好套件）
"""
import errno
import io
import json
import os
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
from claude_hub.inbox import Hub  # noqa: E402

PROJ = os.path.join(TMP, '專案 甲')
os.makedirs(os.path.join(PROJ, 'sub'))
os.makedirs(PROJ + '2')
os.makedirs(os.path.join(TMP, 'claude', 'sessions'))
RESET = 1796796000   # 2026-12-09T06:00:00Z ＝ 台北 12/9（三）14:00
IS_WIN = sys.platform == 'win32'


def run_cli(*args, stdin=''):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch('sys.stdin', io.StringIO(stdin)), mock.patch('sys.stdout', out), mock.patch('sys.stderr', err):
        try:
            code = cli.main(list(args))
        except SystemExit as e:
            code = e.code
    return code, out.getvalue(), err.getvalue()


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
        with mock.patch.object(R, 'web_client', lambda: self.web):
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
        with mock.patch.object(R, 'web_client', lambda: self.web), \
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

    def start(self, tokens=('cloud-key', 'bot-token')):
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
        self.web.auth_test = lambda: {'user_id': 'U_BOT', 'team': 'T'}
        slack_sdk = mock.Mock(WebClient=lambda token: self.web)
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
        url, key, channels, handle, _, on_status = link.a
        self.assertEqual((url, key, link.on), ('wss://x.example/connect', 'cloud-key', ['start']))
        self.assertIn('C_REG', channels())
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


class RealDaemon(Base):
    def test_start_send_stop(self):
        def hub(*a, **kw):
            return subprocess.run([sys.executable, '-m', 'claude_hub', *a], capture_output=True, encoding='utf-8',
                                  timeout=30, **kw)
        self.assertEqual(hub('start').returncode, 0)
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
