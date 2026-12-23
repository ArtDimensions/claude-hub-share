"""整段測試：在本機開真的 Cloudflare 執行環境（wrangler dev），用假的 Slack 請求與真的連線程式來回跑。

    python tests/test_all.py              全部（約 80 秒）
    python tests/test_all.py Delivery     只跑一組；四組可以同時跑

需要 npm install 過，以及 pip install websocket-client
"""
import hashlib
import hmac
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'client'))
import cloud_link                                                            # noqa: E402
from cloud_link import CloudLink                                             # noqa: E402

SECRET = 'test-signing-secret'
KEYS = {name: cloud_link.new_key() for name in ('mac', 'pc')}


def until(fn, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.03)
    return False


class Cloud:
    """一個本機的雲端；停掉再開會沿用同一份資料。"""

    def __init__(self, **over):
        self.dir = tempfile.mkdtemp(prefix='router-')
        self.vars = dict({'RESEND_SECONDS': '2', 'RETENTION_DAYS': '7'}, **over)
        self.proc = None
        self.launch()

    port = None

    def configure(self):
        """寫設定檔；執行中改寫，wrangler dev 會自動重新載入，等於重新部署。"""
        conf = os.path.join(self.dir, 'wrangler.json')
        with open(os.path.join(ROOT, 'wrangler.jsonc'), encoding='utf-8') as f:
            cfg = json.loads(re.sub(r'^\s*//.*$', '', f.read(), flags=re.M))
        cfg.pop('$schema')
        cfg.update(main=os.path.join(ROOT, 'src', 'index.ts'))
        cfg['vars'] = dict({'MACHINES': {n: h for n, (_, h) in KEYS.items()}}, **self.vars, SLACK_SIGNING_SECRET=SECRET)
        cfg.pop('secrets')
        with open(conf, 'w', encoding='utf-8') as f:
            json.dump(cfg, f)
        return conf

    def launch(self):
        if not self.port:                                  # 重開時沿用同一個網址
            with socket.socket() as s:
                s.bind(('127.0.0.1', 0))
                self.port = s.getsockname()[1]
        conf = self.configure()
        self.out = open(os.path.join(self.dir, 'out.log'), 'ab')
        self.proc = subprocess.Popen(
            ['node', os.path.join(ROOT, 'node_modules', 'wrangler', 'bin', 'wrangler.js'), 'dev', '-c', conf, '--ip', '127.0.0.1',
             '--port', str(self.port), '--inspector-port', '0', '--persist-to', os.path.join(self.dir, 'state'),
             '--show-interactive-dev-session=false'],
            cwd=ROOT, stdout=self.out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
            env=dict(os.environ, WRANGLER_SEND_METRICS='false', CI='1'))

    def wait(self):
        def up():
            try:
                return self.http('/')[0] == 404
            except OSError:
                return False
        if not until(up, 40):
            raise RuntimeError('wrangler dev 沒有起來：\n' + self.log()[-2000:])
        return self

    def halt(self):
        if self.proc:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
            self.out.close()
            self.proc = None

    def close(self):
        self.halt()
        shutil.rmtree(self.dir, ignore_errors=True)

    def log(self):
        with open(os.path.join(self.dir, 'out.log'), encoding='utf-8', errors='replace') as f:
            return f.read()

    def http(self, path, data=None, headers=None):
        req = urllib.request.Request('http://127.0.0.1:%d%s' % (self.port, path), data=data, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def slack(self, body, secret=SECRET, at=None):
        raw = json.dumps(body, ensure_ascii=False).encode()
        stamp = str(int(at or time.time()))
        sig = 'v0=' + hmac.new(secret.encode(), b'v0:' + stamp.encode() + b':' + raw, hashlib.sha256).hexdigest()
        return self.http('/slack/events', raw, {'Content-Type': 'application/json', 'X-Slack-Request-Timestamp': stamp,
                                                'X-Slack-Signature': sig})

    def say(self, channel, ts, text='<@U0BOT> 你好', thread=None):
        e = {'type': 'app_mention', 'channel': channel, 'ts': ts, 'text': text, 'user': 'U1'}
        if thread:
            e['thread_ts'] = thread
        return self.slack({'type': 'event_callback', 'event': e})

    @property
    def ws(self):
        return 'ws://127.0.0.1:%d/connect' % self.port


class Machine:
    def __init__(self, cloud, name, channels, handle=None, key=None):
        self.got, self.status, self.lines, self.channels = [], [], [], channels
        self.behave = handle or (lambda ts: True)
        self.link = CloudLink(cloud.ws, key or KEYS[name][0], lambda: self.channels, self.handle, self.lines.append,
                              lambda s, d: self.status.append(s))
        self.link.start()

    def handle(self, payload):
        ts = payload['event']['ts']
        self.got.append(ts)
        return self.behave(ts)

    def ready(self):
        assert until(lambda: 'connected' in self.status), self.lines
        return self

    def stop(self):
        self.link.stop()


clouds = {}
SHORT = {'RETENTION_DAYS': '0.00003', 'RESEND_SECONDS': '1'}                  # 約 2.6 秒過期


def cloud(name):
    if name not in clouds:
        clouds[name] = Cloud(**(SHORT if name == 'short' else {})).wait()
    return clouds[name]


def tearDownModule():
    for c in clouds.values():
        c.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.cloud = cloud('short' if isinstance(self, (Expiry, ZRestart)) else 'main')
        self.chan = 'C' + re.sub(r'[^A-Z0-9]', '', self.id().split('.')[-1].upper())[:28]   # 每個測試用自己的頻道

    def machine(self, *a, **kw):
        m = Machine(self.cloud, *a, **kw)
        self.addCleanup(m.stop)
        return m


class Door(Base):
    """大門：誰進得來。"""

    def test_signature(self):
        body = {'type': 'url_verification', 'challenge': 'abc'}
        self.assertEqual(self.cloud.slack(body), (200, '{"challenge":"abc"}'))
        self.assertEqual(self.cloud.slack(body, secret='wrong')[0], 401)
        self.assertEqual(self.cloud.slack(body, at=time.time() - 400)[0], 401)
        self.assertEqual(self.cloud.slack(body, at=time.time() + 400)[0], 401)
        self.assertEqual(self.cloud.http('/slack/events', b'{}')[0], 401)
        self.assertEqual(self.cloud.http('/slack/events', b'x' * (1024 * 1024 + 1))[0], 413)
        self.assertEqual(self.cloud.http('/slack/events')[0], 404)

    def test_machine_key(self):
        import websocket
        for headers in ([], ['Authorization: Bearer ' + cloud_link.new_key()[0]], ['X-Machine: mac'],
                        ['Authorization: Bearer ' + KEYS['mac'][1]]):          # 拿 SHA-256 冒充金鑰也不行
            with self.assertRaises(websocket.WebSocketBadStatusException) as cm:
                websocket.create_connection(self.cloud.ws, header=headers, timeout=5)
            self.assertEqual(cm.exception.status_code, 401)
        self.assertEqual(self.cloud.http('/connect')[0], 426)

    def test_bad_key_reported(self):
        m = self.machine('mac', [], key=cloud_link.new_key()[0])
        self.assertTrue(until(lambda: m.status == ['unauthorized']), m.lines)

    def test_url_must_be_encrypted(self):
        for bad in ('ws://localhost:x@example.com/connect', 'wss://a@example.com/connect', 'ws://example.com/connect', 'http://127.0.0.1:1/', 'ws://127.0.0.1.example.com/connect'):
            with self.assertRaises(ValueError):
                CloudLink(bad, 'k', list, lambda p: True)

    def test_ignores_other_events(self):
        m = self.machine('mac', [self.chan]).ready()
        self.assertEqual(self.cloud.slack({'type': 'event_callback', 'event': {'type': 'message', 'channel': self.chan, 'ts': '1.1'}}),
                         (200, 'ignored'))
        self.assertEqual(self.cloud.say('CNOBODY', '1.2')[0], 200)
        self.cloud.say(self.chan, '1.3')
        self.assertTrue(until(lambda: m.got == ['1.3']))


class Routing(Base):
    def test_rules(self):
        a, b, c = self.chan, self.chan + 'B', self.chan + 'C'
        mac = self.machine('mac', [a, c]).ready()
        pc = self.machine('pc', [b, c]).ready()
        say = self.cloud.say
        say(a, '1.0')                                      # 各自的頻道
        say(b, '2.0')
        say(c, '3.0')                                      # 兩台都登記：先登記的 mac
        say(c, '3.1', '<@U0BOT> pc: 換你')                  # 指定
        say(c, '3.2', '<@U0BOT> 繼續', thread='3.1')        # 同一串沿用
        say(c, '3.3', '<@U0BOT> MAC：換回來', thread='3.1')  # 全形冒號、大寫
        say(c, '3.4', '<@U0BOT> 繼續', thread='3.1')
        say(c, '3.5', '<@U0BOT> pc 版的圖跑掉了')            # 沒有冒號不算指定
        say(a, '1.1', '<@U0BOT> pc: 這頻道 pc 沒登記')       # 指定的那台收不到就走預設
        self.assertTrue(until(lambda: len(mac.got) + len(pc.got) == 9), (mac.got, pc.got))
        self.assertEqual(pc.got, ['2.0', '3.1', '3.2'])
        self.assertEqual(mac.got, ['1.0', '3.0', '3.3', '3.4', '3.5', '1.1'])

    def test_channel_moves_to_other_machine(self):
        mac = self.machine('mac', [self.chan]).ready()
        self.cloud.say(self.chan, '1.0')
        self.assertTrue(until(lambda: mac.got == ['1.0']))
        pc = self.machine('pc', [self.chan]).ready()
        mac.stop()
        self.machine('mac', []).ready()                    # mac 停用這個頻道
        self.cloud.say(self.chan, '1.1', thread='1.0')     # 舊討論串也跟著搬
        self.assertTrue(until(lambda: pc.got == ['1.1']))


    def test_channel_registered_later(self):
        """訊息比頻道登記早到：先留著，登記後送達；同一串之後也跟著那台。"""
        self.cloud.say(self.chan, '1.0', '<@U0BOT> pc: 早到的')
        mac = self.machine('mac', [self.chan]).ready()
        self.assertTrue(until(lambda: mac.got == ['1.0']))
        pc = self.machine('pc', [self.chan]).ready()
        self.cloud.say(self.chan, '1.1', thread='1.0')
        self.assertTrue(until(lambda: mac.got == ['1.0', '1.1']))
        self.assertEqual(pc.got, [])

    def raw(self, name, channels=None):
        import websocket
        ws = websocket.create_connection(self.cloud.ws, header=['Authorization: Bearer ' + KEYS[name][0]], timeout=5)
        self.addCleanup(ws.shutdown)
        if channels is not None:
            ws.send(json.dumps({'type': 'hello', 'channels': channels}))
        return ws

    def test_replaced_connection_cannot_change_channels(self):
        old = self.raw('mac')
        new = self.machine('mac', [self.chan]).ready()
        old.send(json.dumps({'type': 'hello', 'channels': []}))
        time.sleep(0.3)
        self.cloud.say(self.chan, '1.0')
        self.assertTrue(until(lambda: new.got == ['1.0'], 3))

    def test_cannot_ack_for_others(self):
        self.machine('mac', [self.chan]).ready().stop()
        self.cloud.say(self.chan, '1.0')
        pc = self.raw('pc', [])
        for i in range(1, 60):
            pc.send(json.dumps({'type': 'ack', 'id': i}))
        for junk in ('', '[]', 'null', '{"type":"ack","id":"1"}', '{"type":"hello","channels":[1,null,"bad id"]}'):
            pc.send(junk)
        time.sleep(0.5)
        mac = self.machine('mac', [self.chan]).ready()
        self.assertTrue(until(lambda: mac.got == ['1.0']))


class Delivery(Base):
    def test_offline_queue_in_order_and_dedup(self):
        self.machine('mac', [self.chan]).ready().stop()
        for i in range(5):
            self.cloud.say(self.chan, '1.%d' % i)
        self.cloud.say(self.chan, '1.0')                   # Slack 重送
        m = self.machine('mac', [self.chan]).ready()
        want = ['1.%d' % i for i in range(5)]
        self.assertTrue(until(lambda: m.got == want), m.got)
        time.sleep(3.5)                                    # 確認過的不會再送
        self.assertEqual(m.got, want)
        m.stop()
        again = self.machine('mac', [self.chan]).ready()
        time.sleep(0.5)
        self.assertEqual(again.got, [])

    def test_failure_is_resent_and_does_not_block(self):
        tries = []

        def flaky(ts):
            tries.append(ts)
            if ts == '1.0' and tries.count(ts) == 1:
                raise OSError('檔案被鎖住')
            return not (ts == '1.0' and tries.count(ts) == 2)
        m = self.machine('mac', [self.chan], flaky).ready()
        self.cloud.say(self.chan, '1.0')
        self.cloud.say(self.chan, '1.1')
        self.assertTrue(until(lambda: tries.count('1.0') == 3, 12), tries)
        self.assertEqual(tries[:2], ['1.0', '1.1'])
        time.sleep(3)
        self.assertEqual((tries.count('1.0'), tries.count('1.1')), (3, 1))
        self.assertIn('處理失敗：OSError', m.lines)

    def test_logging_and_exit_do_not_kill_threads(self):
        def bad_log(line):
            raise UnicodeEncodeError('cp1252', '字', 0, 1, '不支援')

        def handle(ts):
            if m.got.count(ts) == 1:
                raise SystemExit(1)
            return True
        m = self.machine('mac', [self.chan], handle)
        m.link._log = bad_log
        m.ready()
        self.cloud.say(self.chan, '1.0')
        self.assertTrue(until(lambda: m.got == ['1.0', '1.0'], 10), m.got)
        m.link._ws.sock.shutdown(socket.SHUT_RDWR)
        self.assertTrue(until(lambda: m.status.count('connected') == 2))

    def test_stop_finishes_current_work(self):
        m = self.machine('mac', [self.chan], lambda ts: time.sleep(1) or True).ready()
        self.cloud.say(self.chan, '1.0')
        self.cloud.say(self.chan, '1.1')
        self.assertTrue(until(lambda: m.got == ['1.0']))
        m.stop()
        after = self.machine('mac', [self.chan]).ready()
        self.assertTrue(until(lambda: after.got == ['1.1']), after.got)

    def test_no_answer_to_hello(self):
        from unittest import mock
        with mock.patch.object(cloud_link, 'READY_WITHIN', 0.5), \
                mock.patch.object(CloudLink, '_hello', lambda self, ws: setattr(self, '_waiting', time.time())):
            m = self.machine('mac', [])
            self.assertTrue(until(lambda: 'disconnected' in m.status), m.lines)

    def test_slow_work_not_repeated(self):
        """處理得比重送間隔久，也不會做兩次。"""
        m = self.machine('mac', [self.chan], lambda ts: time.sleep(5) or True).ready()
        self.cloud.say(self.chan, '1.0')
        time.sleep(7)
        self.assertEqual(m.got, ['1.0'])

    def test_drop_during_work(self):
        """處理到一半斷線：重連後補確認，不重做。"""
        go = threading.Event()
        m = self.machine('mac', [self.chan], lambda ts: go.wait(10)).ready()
        self.cloud.say(self.chan, '1.0')
        self.assertTrue(until(lambda: m.got == ['1.0']))
        m.link._ws.sock.shutdown(socket.SHUT_RDWR)
        self.assertTrue(until(lambda: 'disconnected' in m.status))
        go.set()
        self.assertTrue(until(lambda: m.status.count('connected') == 2), m.lines)
        time.sleep(2.5)
        m.stop()
        after = self.machine('mac', [self.chan]).ready()
        time.sleep(0.5)
        self.assertEqual((m.got, after.got), (['1.0'], []))

    def test_same_key_twice(self):
        first = self.machine('mac', [self.chan]).ready()
        second = self.machine('mac', [self.chan]).ready()
        self.assertTrue(until(lambda: first.status[-1] == 'replaced'), first.lines)
        self.cloud.say(self.chan, '1.0')
        self.assertTrue(until(lambda: second.got == ['1.0']))
        self.assertEqual(first.got, [])

    def test_channel_list_updates_while_connected(self):
        from unittest import mock
        with mock.patch.object(cloud_link, 'PING_EVERY', 0.2):
            m = self.machine('mac', []).ready()
            m.channels = [self.chan]
            self.assertTrue(until(lambda: m.status.count('connected') == 2), m.lines)
            m.channels = None                              # 設定檔壞掉：沿用上一份，不退掉頻道
            self.assertTrue(until(lambda: any('沿用上一份' in x for x in m.lines)))
            self.cloud.say(self.chan, '1.0')
            self.assertTrue(until(lambda: m.got == ['1.0']))
            self.assertEqual(m.status, ['connected', 'connected'])

    def test_dead_connection_noticed(self):
        from unittest import mock
        with mock.patch.object(cloud_link, 'PING_EVERY', 99), mock.patch.object(cloud_link, 'DEAD_AFTER', 0.5):
            m = self.machine('mac', []).ready()
            self.assertTrue(until(lambda: 'disconnected' in m.status), m.lines)
            self.assertTrue(any('TimeoutError' in x for x in m.lines))


class Expiry(Base):
    def test_expired_is_counted(self):
        self.machine('pc', [self.chan]).ready().stop()
        self.cloud.say(self.chan, '1.0')
        self.cloud.say(self.chan, '1.1')
        time.sleep(5)
        import websocket                                   # 剛報到就斷線：則數要留到下次再報
        ws = websocket.create_connection(self.cloud.ws, header=['Authorization: Bearer ' + KEYS['pc'][0]], timeout=5)
        ws.send(json.dumps({'type': 'hello', 'channels': [self.chan]}))
        time.sleep(0.3)
        ws.shutdown()
        m = self.machine('pc', [self.chan]).ready()
        self.assertTrue(until(lambda: any('有 2 則訊息已過保存期限' in x for x in m.lines)), m.lines)
        self.assertEqual(m.got, [])
        m.stop()
        self.assertFalse(any('保存期限' in x for x in self.machine('pc', [self.chan]).ready().lines))


class ZRestart(Base):
    def test_revoke_and_rebuild(self):
        cloud, keep = self.cloud, self.cloud.vars
        cloud.vars = dict(keep, RETENTION_DAYS='7')
        cloud.configure()
        time.sleep(2)
        pc = self.machine('pc', [self.chan], lambda ts: False).ready()
        self.cloud.say(self.chan, '1.0')
        self.assertTrue(until(lambda: pc.got == ['1.0']))
        cloud.vars['MACHINES'] = {'mac': KEYS['mac'][1]}    # 撤銷 pc
        cloud.configure()
        self.assertTrue(until(lambda: pc.status[-1] == 'unauthorized', 20), (pc.status, pc.lines))
        mac = self.machine('mac', [self.chan]).ready()     # 留給 pc 的信改由 mac 處理
        self.assertTrue(until(lambda: mac.got == ['1.0']), mac.got)
        for i in range(3):
            cloud.say(self.chan, '2.%d' % i)
        self.assertTrue(until(lambda: len(mac.got) == 4))
        cloud.halt()                                       # 雲端資料整個重建，編號從頭來
        shutil.rmtree(os.path.join(cloud.dir, 'state'))
        cloud.launch()
        cloud.wait()
        self.assertTrue(until(lambda: mac.status.count('connected') >= 2 and mac.status[-1] == 'connected', 40), mac.status)
        cloud.say(self.chan, '3.0')
        self.assertTrue(until(lambda: mac.got[-1] == '3.0'), mac.got)
        cloud.vars = keep

    def test_queue_survives_restart(self):
        """雲端重啟（例如重新部署）：佇列還在，電腦自己連回來。放最後跑，因為會換設定。"""
        self.cloud.halt()
        self.cloud.vars['RETENTION_DAYS'] = '7'
        self.cloud.launch()
        self.cloud.wait()
        self.machine('mac', [self.chan]).ready().stop()
        self.cloud.say(self.chan, '1.0', '<@U0BOT> 機密內容')
        self.cloud.halt()
        self.cloud.launch()
        self.cloud.wait()
        m = self.machine('mac', [self.chan]).ready()
        self.assertTrue(until(lambda: m.got == ['1.0']))
        for c in clouds.values():                          # 🔒 紀錄裡沒有訊息內容與金鑰
            out = '\n'.join(x.split('Ready on', 1)[1] for x in c.log().split('⛅️') if 'Ready on' in x)   # 略過啟動畫面
            self.assertIn(self.chan if c is self.cloud else 'connect', out)
            for bad in ('機密內容', '你好', SECRET, KEYS['mac'][0], KEYS['pc'][0]):
                self.assertNotIn(bad, out)


if __name__ == '__main__':
    unittest.main()
