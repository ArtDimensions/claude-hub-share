"""整段測試：在本機開真的 Cloudflare 執行環境（wrangler dev），用假的 Slack 請求與真的連線程式來回跑。

    python tests/test_all.py              全部（約 80 秒）
    python tests/test_all.py Delivery     只跑一組；各組可以同時跑（Door Routing Delivery Expiry ZRestart Admin Apps Board BoardAI Pairing Releases）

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
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'client'))
import cloud_link                                                            # noqa: E402
from cloud_link import CloudLink                                             # noqa: E402

SECRET = 'test-signing-secret'
FIRST, SECOND, THIRD = 'A0FIRST01', 'A0SECOND2', 'A0THIRD03'                     # FIRST 用原本那把，SECOND 有自己的，THIRD 雲端不認得
SECRET2 = 'second-signing-secret'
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
        self.name = os.path.basename(self.dir).lower().replace('_', '-')   # 各組同時跑時不會找錯人
        self.vars = dict({'RESEND_SECONDS': '2', 'RETENTION_DAYS': '7'}, **over)
        self.proc = None
        self.launch()

    port, config, up = None, 'wrangler.jsonc', 404

    def configure(self):
        """寫設定檔；執行中改寫，wrangler dev 會自動重新載入，等於重新部署。"""
        conf = os.path.join(self.dir, 'wrangler.json')
        with open(os.path.join(ROOT, self.config), encoding='utf-8') as f:
            cfg = json.loads(re.sub(r'^\s*//.*$', '', f.read(), flags=re.M))
        cfg.pop('$schema')
        self.settings(cfg)
        with open(conf, 'w', encoding='utf-8') as f:
            json.dump(cfg, f)
        return conf

    def settings(self, cfg):
        cfg.update(name=self.name, main=os.path.join(ROOT, 'src', 'index.ts'))
        cfg['vars'] = dict({'MACHINES': {n: h for n, (_, h) in KEYS.items()}}, **self.vars, SLACK_SIGNING_SECRET=SECRET)
        cfg.pop('secrets')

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
                return self.http('/')[0] == self.up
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

    def say(self, channel, ts, text='<@U0BOT> 你好', thread=None, app=FIRST, secret=SECRET):
        e = {'type': 'app_mention', 'channel': channel, 'ts': ts, 'text': text, 'user': 'U1'}
        if thread:
            e['thread_ts'] = thread
        return self.slack(dict({'type': 'event_callback', 'event': e}, **{'api_app_id': app} if app else {}), secret)

    @property
    def ws(self):
        return 'ws://127.0.0.1:%d/connect' % self.port


class Machine:
    def __init__(self, cloud, name, channels, handle=None, key=None, info=dict, **kw):
        self.got, self.status, self.lines, self.channels, self.settings = [], [], [], channels, {}
        self.behave = handle or (lambda ts: True)
        self.link = CloudLink(cloud.ws, key or KEYS[name][0], lambda: self.channels, self.handle, self.lines.append,
                              lambda s, d: self.status.append(s), info, **kw)
        self.link.start()

    def handle(self, payload, managed, threshold):
        ts = payload['event']['ts']
        self.settings[ts] = (managed, threshold)
        self.got.append(ts)
        return self.behave(ts)

    def ready(self):
        assert until(lambda: 'connected' in self.status), self.lines
        return self

    def stop(self):
        self.link.stop()


class AdminSite(Cloud):
    """管理頁：另一個 Worker，透過本機登記處找到分流。email=None 就是沒有經過登入。"""
    config = 'admin/wrangler.jsonc'

    def __init__(self, router, email, allowed='boss@example.com, Second@example.com'):
        self.router, self.email, self.allowed = router, email, allowed
        self.up = 200 if email == 'boss@example.com' else 403
        super().__init__()

    def settings(self, cfg):
        cfg.update(name=self.name, main=os.path.join(ROOT, 'admin', 'src', 'index.ts'), vars=dict(cfg['vars'], ADMIN_EMAILS=self.allowed))
        cfg.pop('secrets')
        cfg['durable_objects']['bindings'][0]['script_name'] = self.router.name
        if self.email:
            cfg['access'] = {'dev': {'aud': 'test', 'identity': {'email': self.email}}}

    def state(self):
        return json.loads(self.http('/api/state')[1])

    def post(self, path, headers=None, **body):
        origin = 'http://127.0.0.1:%d' % self.port
        code, text = self.http('/api/' + path, json.dumps(body).encode(), dict({'Content-Type': 'application/json', 'Origin': origin}, **headers or {}))
        return code, json.loads(text)


clouds = {}
SHORT = {'RETENTION_DAYS': '0.00003', 'RESEND_SECONDS': '1'}                  # 約 2.6 秒過期


def cloud(name):
    if name not in clouds:
        clouds[name] = Cloud(**{'short': SHORT, 'apps': {'SLACK_SIGNING_SECRET_' + SECOND: SECRET2}}.get(name, {})).wait()
    return clouds[name]


def site(email, router='main'):
    key = 'admin %s %s' % (router, email)
    if key not in clouds:
        clouds[key] = AdminSite(cloud(router), email)
    return clouds[key]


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
        self.assertEqual(self.cloud.slack({'type': 'event_callback', 'api_app_id': FIRST, 'event': {'type': 'message', 'channel': self.chan, 'ts': '1.1'}}),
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


PEOPLE = {'U0AAAAAAA': {'name': '甲', 'state': 'on'}, 'U0BBBBBBB': {'name': '乙', 'state': 'mute'}}


def box(name='site', **kw):
    return dict({'name': name, 'label': '官網', 'session': '官網 session', 'reachable': True, 'pending': 0, 'open': {}}, **kw)


class Admin(Base):
    @classmethod
    def setUpClass(cls):
        cloud('main')
        for email in ('boss@example.com', 'stranger@example.com', None):       # 同時開，省時間
            site(email)
        for email in ('boss@example.com', 'stranger@example.com', None):
            site(email).wait()
        cls.site = site('boss@example.com')

    def setUp(self):
        super().setUp()
        self.chan = 'C' + self.chan.replace('_', '')[:20]

    def save(self, code=200, **kw):
        body = dict({'channel': self.chan, 'name': '#測試', 'machine': 'mac', 'inbox': 'site', 'people': PEOPLE, 'version': None}, **kw)
        got = self.site.post('channel', **body)
        self.assertEqual(got[0], code, got)
        return got[1]

    def channel(self):
        return next((c for c in self.site.state()['channels'] if c['channel'] == self.chan), None)

    def pcs(self, **handles):
        """兩台都連上，而且都回報過自己的 session。"""
        out = [self.machine(n, [], handles.get(n), info=lambda n=n: {'inboxes': [box(), box('only-' + n)]}).ready() for n in ('mac', 'pc')]
        self.assertTrue(until(lambda: all(len(m['inboxes']) == 2 and m['online'] for m in self.site.state()['machines'])))
        return out

    def test_door(self):
        for email in ('stranger@example.com', None):
            s = site(email)
            self.assertEqual(s.http('/')[0], 403)
            self.assertEqual(s.http('/api/state')[0], 403)
            self.assertEqual(s.post('threshold', machine='mac', percent=50)[0], 403)
            self.assertNotIn('<script', s.http('/')[1])
        code, html = self.site.http('/')
        self.assertEqual(code, 200)
        self.assertNotIn('__NONCE__', html)
        for headers in ({'Origin': 'https://evil.example'}, {'Content-Type': 'text/plain'}, {'Origin': 'null'}):
            self.assertEqual(self.site.post('threshold', headers, machine='mac', percent=50)[0], 403)
        self.assertEqual(self.site.http('/api/nope')[0], 404)
        self.assertNotIn(50, [m['threshold'] for m in self.site.state()['machines']])

    def test_rejects(self):
        self.pcs()
        for kw, field in (({'channel': 'D0123456'}, 'channel'), ({'name': ' # '}, 'name'), ({'inbox': 'nope'}, 'inbox'),
                          ({'inbox': 'only-pc'}, 'inbox'), ({'machine': 'other'}, 'inbox'), ({'machine': '__proto__'}, 'inbox'),
                          ({'people': {}}, 'people'), ({'people': {'U0BBBBBBB': {'name': '乙', 'state': 'mute'}}}, 'people'),
                          ({'people': 'x'}, 'people'), ({'channel': None}, 'channel'), ({'version': 5}, None)):
            self.assertEqual(self.save(422, **kw)['field'], field, kw)
        self.assertIsNone(self.channel())
        for bad in (0, 101, 1.5, 'x', None):
            self.assertEqual(self.site.post('threshold', machine='mac', percent=bad)[0], 422)
        for bad in ('nope', '__proto__', '', None):
            self.assertEqual(self.site.post('threshold', machine=bad, percent=50)[0], 422)

    def test_settings_travel_with_message(self):
        mac, pc = self.pcs()
        self.cloud.say(self.chan, '1.0')                                # 還沒登記的頻道：先留著，登記後送出
        self.save()
        self.assertTrue(until(lambda: mac.got == ['1.0']))
        managed, _ = mac.settings['1.0']
        self.assertEqual((managed['name'], managed['inbox'], managed['people']), ('測試', 'site', PEOPLE))
        self.cloud.say(self.chan, '2.0', 'pc: 給你')                    # 管理頁指定的電腦優先於訊息裡寫的
        self.assertTrue(until(lambda: '2.0' in mac.got))
        c = self.channel()
        only = {'U0BBBBBBB': {'name': '乙', 'state': 'on'}}
        self.save(people=only, version=c['version'])
        self.assertEqual(self.save(422, version=c['version'])['field'], None)       # 舊分頁不能蓋掉新的
        self.assertEqual(self.site.post('threshold', machine='mac', percent=80)[0], 200)
        self.cloud.say(self.chan, '3.0')
        self.assertTrue(until(lambda: '3.0' in mac.got))
        self.assertEqual((mac.settings['3.0'][0]['people'], mac.settings['3.0'][1]), (only, 80))
        self.assertEqual(pc.got, [])
        log = self.site.state()['changes']
        self.assertEqual({x['who'] for x in log}, {'boss@example.com'})

    def test_each_computer_has_its_own_limit(self):
        mac, pc = self.pcs()
        self.save()
        self.site.post('threshold', machine='mac', percent=70)
        self.site.post('threshold', machine='pc', percent=95)
        self.assertEqual({m['name']: m['threshold'] for m in self.site.state()['machines'] if m['name'] in ('mac', 'pc')}, {'mac': 70, 'pc': 95})
        self.cloud.say(self.chan, '1.0')
        self.assertTrue(until(lambda: '1.0' in mac.got))
        self.save(machine='pc', inbox='only-pc', version=self.channel()['version'])
        self.cloud.say(self.chan, '2.0')                                # 換到另一台，就照那一台的上限
        self.assertTrue(until(lambda: '2.0' in pc.got))
        self.assertEqual((mac.settings['1.0'][1], pc.settings['2.0'][1]), (70, 95))

    def test_move_to_other_machine(self):
        mac, pc = self.pcs()
        self.save()
        mac.stop()
        self.assertTrue(until(lambda: not self.site.state()['machines'][0]['online']))
        self.cloud.say(self.chan, '1.0')
        self.cloud.say(self.chan, '2.0', thread='1.0')
        self.assertEqual(self.channel()['queued'], 2)
        self.save(machine='pc', version=self.channel()['version'])
        self.assertTrue(until(lambda: pc.got == ['1.0', '2.0']))
        self.cloud.say(self.chan, '3.0', thread='1.0')                  # 舊討論串也跟著走
        self.assertTrue(until(lambda: '3.0' in pc.got))
        self.assertEqual(mac.got, [])

    def test_move_while_busy_does_not_answer_twice(self):
        go = threading.Event()
        self.addCleanup(go.set)
        mac, pc = self.pcs(mac=lambda ts: go.wait(10))
        self.save()
        self.cloud.say(self.chan, '1.0')
        self.assertTrue(until(lambda: mac.got == ['1.0']))
        self.save(machine='pc', version=self.channel()['version'])
        go.set()
        self.assertTrue(until(lambda: self.channel()['queued'] == 0))
        time.sleep(2.5)                                                 # 過了重送時間也沒有第二份
        self.assertEqual(pc.got, [])

    def test_unhandled_follows_the_move(self):
        mac, pc = self.pcs(mac=lambda ts: False)                        # 舊電腦一直處理不了
        self.save()
        self.cloud.say(self.chan, '1.0')
        self.assertTrue(until(lambda: mac.got))
        self.save(machine='pc', version=self.channel()['version'])
        self.assertTrue(until(lambda: pc.got == ['1.0'], 12))

    def test_switch_and_remove(self):
        mac, _ = self.pcs()
        self.save()
        self.site.post('enabled', channel=self.chan, enabled=False)
        self.cloud.say(self.chan, '1.0')
        self.site.post('enabled', channel=self.chan, enabled=True)
        self.cloud.say(self.chan, '2.0')
        self.assertTrue(until(lambda: mac.got == ['2.0']))
        mac.stop()
        self.cloud.say(self.chan, '3.0')
        self.assertEqual(self.site.post('remove', channel=self.chan)[0], 200)
        self.assertIsNone(self.channel())
        self.assertEqual(self.save(422, version=1)['field'], None)
        self.save()
        self.assertEqual(self.channel()['queued'], 0)

    def test_removed_channel_does_not_fall_back_to_local_list(self):
        own = [{'channel': self.chan, 'name': '本機的', 'inbox': 'site', 'enabled': True, 'people': PEOPLE}]
        mac = self.machine('mac', [self.chan], info=lambda: {'inboxes': [box()], 'channels': own}).ready()
        self.assertTrue(until(lambda: any(c['channel'] == self.chan for c in self.site.state()['local'])))
        self.save()
        self.site.post('remove', channel=self.chan)
        self.cloud.say(self.chan, '1.0')
        self.assertFalse(any(c['channel'] == self.chan for c in self.site.state()['local']))
        time.sleep(1)
        self.assertEqual(mac.got, [])
        self.save()
        self.cloud.say(self.chan, '2.0')
        self.assertTrue(until(lambda: mac.got == ['2.0']))

    def test_queued_messages_wait_while_switched_off(self):
        mac, _ = self.pcs()
        self.save()
        mac.stop()
        self.assertTrue(until(lambda: not self.site.state()['machines'][0]['online']))
        self.cloud.say(self.chan, '1.0')
        self.site.post('enabled', channel=self.chan, enabled=False)
        mac, _ = self.pcs()
        time.sleep(2.5)                                                 # 連重送也不會送
        self.assertEqual(mac.got, [])
        before = self.channel()['version']
        self.site.post('enabled', channel=self.chan, enabled=True)
        self.assertTrue(until(lambda: mac.got == ['1.0']))
        self.assertEqual(self.channel()['version'], before)             # 開關不算改過，正在編輯的不會衝突

    def test_import_local(self):
        own = [{'channel': self.chan, 'name': '本機的', 'inbox': 'site', 'enabled': False, 'people': PEOPLE}]
        info = {'inboxes': [box()], 'channels': own, 'people': [{'id': 'U0AAAAAAA', 'name': '甲改名'}], 'bot': 'hub',
                'usage': {'percent': 30, 'resets_at': 2e9, 'threshold': 97}}
        self.machine('mac', [], info=lambda: info).ready()
        self.assertTrue(until(lambda: any(c['channel'] == self.chan for c in self.site.state()['local'])))
        st = self.site.state()
        self.assertIn({'id': 'U0AAAAAAA', 'name': '甲改名'}, st['people'])
        self.assertEqual((st['bot'], st['machines'][0]['usage']['percent']), ('hub', 30))
        mine = next(c for c in st['local'] if c['channel'] == self.chan)
        self.save(**dict(mine, version=None))
        self.assertFalse(self.channel()['enabled'])                     # 原本關著的，接手後仍然關著
        self.assertFalse(any(c['channel'] == self.chan for c in self.site.state()['local']))

    def test_bad_report_is_cleaned(self):
        bad = {'inboxes': [box(open={'x': 1, self.chan: 'many'}), {'name': '../etc'}, {}, 'x', None], 'people': 'no', 'channels': [{}],
               'usage': None, 'bot': 'a\nb', 'other': 1, 'receiving': False, 'blocked': {self.chan: ['U0AAAAAAA', 'x'], 'x': []}}
        self.machine('mac', [], info=lambda: bad).ready()
        self.assertTrue(until(lambda: self.site.state()['bot'] == 'a b'))
        m = self.site.state()['machines'][0]
        self.assertEqual([(b['name'], b['open']) for b in m['inboxes']], [('site', {self.chan: 0})])
        self.assertEqual((m['receiving'], m['blocked']), (False, {self.chan: ['U0AAAAAAA']}))


class Apps(Base):
    """兩個 Slack App 共用一個雲端：原本那把密鑰的 App 沿用舊格式，其他的用自己的密鑰。"""
    @classmethod
    def setUpClass(cls):
        cls.site = site('boss@example.com', 'apps').wait()

    def setUp(self):
        super().setUp()
        self.cloud = cloud('apps')
        self.chan = 'C' + self.chan.replace('_', '')[:20]
        self.both = '%s:%s' % (SECOND, self.chan)

    def pc(self, name, apps, claim=(), **info):
        info = dict({'inboxes': [box()], 'apps': [{'id': a, 'name': 'bot-' + a} for a in apps]}, **info)
        m = self.machine(name, list(claim), info=lambda: info, **{'apps': apps} if apps else {}).ready()
        self.assertTrue(until(lambda: [a['id'] for x in self.site.state()['machines'] if x['name'] == name for a in x['apps']] == list(apps)))
        return m

    def save(self, code=200, **kw):
        got = self.site.post('channel', **dict({'channel': self.chan, 'name': '測試', 'machine': 'mac', 'inbox': 'site', 'people': PEOPLE, 'version': None}, **kw))
        self.assertEqual(got[0], code, got)
        return got[1]

    def rows(self):
        return {c['channel']: c for c in self.site.state()['channels'] if c['channel'].endswith(self.chan)}

    def first(self, ts, **kw):
        return self.cloud.say(self.chan, ts, app=FIRST, **kw)

    def second(self, ts, **kw):
        return self.cloud.say(self.chan, ts, app=SECOND, secret=SECRET2, **kw)

    def test_a_cannot_speak_for_another_app(self):
        """🔒 每把密鑰只能代表自己的 App；測試排第一個，此時雲端還沒看過任何 App。"""
        self.assertEqual(self.cloud.say(self.chan, '1.0', app=SECOND)[0], 401)               # 拿第一把冒充第二個
        self.assertEqual(self.cloud.say(self.chan, '1.1', app=FIRST, secret=SECRET2)[0], 401)
        for app, secret in ((None, SECRET), (None, SECRET2)):                                # 沒說是誰
            self.assertEqual(self.cloud.say(self.chan, '1.2', app=app, secret=secret)[0], 401)
        self.assertEqual(self.cloud.slack({'type': 'url_verification', 'challenge': 'x'}, SECRET2)[0], 200)
        self.assertEqual(self.first('1.3')[0], 200)
        self.assertEqual(self.second('1.4')[0], 200)
        # 頻道欄位夾帶別的 App：會套到對方的名單、送進對方的 session
        self.assertEqual(self.cloud.say(self.both, '1.5', app=FIRST)[0], 400)
        for ts, thread in (('1.6:x', None), ('x', None), ('1.7', 'x:1')):
            self.assertEqual(self.first(ts, thread=thread)[0], 400)

    def test_first_app_is_fixed(self):
        """🔒 第一把密鑰認定是哪個 App 之後不能再換，不然原本的名單會變成別的機器人的。"""
        self.first('0.1')
        pc = self.pc('pc', [FIRST], [self.chan])
        self.assertEqual(self.cloud.say(self.chan, '1.0', app=THIRD)[0], 401)
        self.first('1.1')
        self.assertTrue(until(lambda: pc.got == ['0.1', '1.1']))
        self.assertEqual(pc.status.count('connected'), 1)                  # 沒有被斷線重來

    def test_bare_names_belong_to_the_main_bot(self):
        """電腦的主要機器人用沒有前綴的頻道名稱（舊雲端才看得懂）；主要的不是第一個 App 時，雲端要換成對的。"""
        self.first('0.1')
        own = [{'channel': self.chan, 'name': '本機', 'inbox': 'site', 'enabled': True, 'people': PEOPLE}]
        mac = self.pc('mac', [SECOND, FIRST], [self.chan], channels=own, blocked={self.chan: ['U0AAAAAAA']}, inboxes=[box(open={self.chan: 1})])
        st = self.site.state()
        m = next(x for x in st['machines'] if x['name'] == 'mac')
        self.assertEqual([c['channel'] for c in st['local'] if c['channel'].endswith(self.chan)], [self.both])
        self.assertEqual((m['inboxes'][0]['open'], m['blocked']), ({self.both: 1}, {self.both: ['U0AAAAAAA']}))
        self.first('1.0')
        self.second('2.0')
        self.assertTrue(until(lambda: mac.got == ['2.0']))
        time.sleep(0.3)
        self.assertEqual(mac.got, ['2.0'])

    def test_switching_a_bot_over_loses_nothing(self):
        """原本自己連 Slack 的機器人切過來：Slack 先改送雲端，電腦晚一點才連上；中間的訊息要留著，順序不變、不重複。"""
        self.first('0.1')
        self.pc('pc', [FIRST], [self.chan])                                # 另一台已經在用第一個機器人
        self.assertEqual([self.second('1.%d' % n)[0] for n in (1, 2)], [200, 200])
        mac = self.pc('mac', [SECOND], [self.chan])                        # 只有第二個機器人，頻道名稱不帶前綴
        self.assertTrue(until(lambda: len(mac.got) == 2))
        self.second('1.3')
        self.assertTrue(until(lambda: len(mac.got) == 3))
        time.sleep(0.5)
        self.assertEqual(mac.got, ['1.1', '1.2', '1.3'])

    def test_lost_token_moves_to_another_computer(self):
        """沒交給管理頁的頻道：排給一台之後它拿掉 token，要改給另一台有 token 的。"""
        self.first('0.1')
        mac = self.pc('mac', [FIRST, SECOND], [self.both])
        mac.stop()
        self.second('1.0')
        pc = self.pc('pc', [SECOND], [self.both])
        self.pc('mac', [FIRST], [self.chan])
        self.assertTrue(until(lambda: pc.got == ['1.0']))

    def test_older_program_forgets_its_bots(self):
        """電腦退回舊版：不能再照上次回報的機器人清單把別的 App 交給它。"""
        self.first('0.1')
        self.pc('mac', [FIRST, SECOND])
        self.machine('mac', [], info=lambda: {'inboxes': [box()]}).ready()
        self.assertTrue(until(lambda: next(x for x in self.site.state()['machines'] if x['name'] == 'mac')['apps'] is None))
        self.assertEqual(self.save(422, channel=self.both)['field'], 'inbox')

    def test_zz_before_the_first_message(self):
        """還沒看過第一個 App 的訊息：只有一個可能就當成它，有兩個可能就不猜，收到訊息才認定。"""

        clouds['fresh'] = self.cloud = Cloud(SLACK_SIGNING_SECRET_A0SECOND2=SECRET2).wait()
        clouds['fresh admin'] = self.site = AdminSite(self.cloud, 'boss@example.com').wait()

        third = '%s:%s' % (THIRD, self.chan)
        pc = self.pc('pc', [FIRST], [self.chan])
        self.save(machine='pc')
        old = self.machine('mac', [], info=lambda: {'inboxes': [box()]}).ready()   # 舊版不說自己是哪個機器人：也算分不出來
        self.assertTrue(until(lambda: len(self.site.state()['machines'][0]['inboxes'] + self.site.state()['machines'][1]['inboxes']) == 2))
        self.assertIsNone(self.site.state()['apps'][0]['id'])
        self.save(machine='pc', name='改名', version=self.rows()[self.chan]['version'])        # 分不出來時，既有頻道的名單照樣改得動
        self.site.post('remove', channel=self.chan)
        old.stop()
        other = 'C0FFFFFFF'
        mac = self.pc('mac', [THIRD, FIRST], [self.chan, other, '%s:%s' % (FIRST, other)])
        names = {c['channel'] for c in self.site.state()['channels']}
        self.assertEqual(names, set())
        self.assertEqual(self.save(422, channel=third)['field'], 'channel')
        self.assertEqual(self.save(422, channel='%s:%s' % (FIRST, other))['field'], 'channel')
        self.cloud.say(other, '1.0', app=FIRST)
        self.assertTrue(until(lambda: mac.got == ['1.0']))                 # 認定之後，先前用全名登記的接得上
        self.assertEqual(mac.settings['1.0'][0], None)
        self.assertEqual(pc.got, [])

    def test_same_message_reaches_both_bots(self):
        self.first('0.1')
        mac, pc = self.pc('mac', [SECOND]), self.pc('pc', [FIRST])
        self.save(machine='pc')
        self.save(channel=self.both, inbox='site')
        self.assertEqual({k: (v['app'], v['machine']) for k, v in self.rows().items()}, {self.chan: ('', 'pc'), self.both: (SECOND, 'mac')})
        self.first('1.0')
        self.second('1.0')                                               # 同一則 @ 兩個機器人
        self.second('1.0')                                               # Slack 重送
        self.assertTrue(until(lambda: '1.0' in pc.got and mac.got == ['1.0']), (mac.got, pc.got))
        self.assertEqual(mac.settings['1.0'][0]['channel'], self.chan)   # 電腦拿到的是真的頻道 ID
        self.site.post('enabled', channel=self.both, enabled=False)      # 各管各的
        self.second('2.0')
        self.first('2.0')
        self.assertTrue(until(lambda: '2.0' in pc.got))
        self.assertEqual(self.site.post('remove', channel=self.both)[0], 200)
        self.assertEqual(list(self.rows()), [self.chan])
        time.sleep(0.3)
        self.assertEqual(mac.got, ['1.0'])

    def test_one_computer_two_bots(self):
        self.first('0.1')
        mac = self.pc('mac', [FIRST, SECOND])
        self.save()
        self.save(channel=self.both)
        self.first('1.0')
        self.second('1.0')
        self.assertTrue(until(lambda: mac.got.count('1.0') == 2))

    def test_old_computer_only_gets_the_first_app(self):
        """還沒更新的電腦不會回報有哪些機器人，也不認得第二個；交給它會用錯機器人回覆。"""
        old = self.pc('mac', [], [self.chan])
        self.assertEqual(self.save(422, channel=self.both)['field'], 'inbox')
        self.second('1.0')
        self.first('2.0')
        self.assertTrue(until(lambda: old.got == ['2.0']))
        new = self.pc('pc', [SECOND], ['%s:%s' % (SECOND, self.chan)])     # 有第二個機器人的電腦連上，排隊的補送給它
        self.assertTrue(until(lambda: new.got == ['1.0']))
        self.assertEqual(old.got, ['2.0'])

    def test_token_removed_keeps_messages(self):
        self.first('0.1')
        self.pc('mac', [FIRST, SECOND])
        self.save(channel=self.both)
        without = self.pc('mac', [FIRST])
        self.second('1.0')
        time.sleep(1)
        self.assertEqual(without.got, [])
        self.assertEqual(self.rows()[self.both]['queued'], 1)
        back = self.pc('mac', [FIRST, SECOND])
        self.assertTrue(until(lambda: back.got == ['1.0']))

    def test_local_channels_and_counts_use_the_same_name(self):
        """回報成全名也認得；第一個 App 的在雲端就是頻道 ID，更新前後的登記才接得起來。"""
        self.first('0.1')
        a, b = '%s:%s' % (FIRST, self.chan), self.both
        own = [{'channel': c, 'name': '本機', 'inbox': 'site', 'enabled': True, 'people': PEOPLE} for c in (a, b)]
        mac = self.pc('mac', [FIRST, SECOND], [a, b], channels=own, blocked={a: ['U0AAAAAAA']}, inboxes=[box(open={a: 1, b: 2})])
        st = self.site.state()
        self.assertEqual({c['channel'] for c in st['local'] if c['channel'].endswith(self.chan)}, {self.chan, b})
        m = next(x for x in st['machines'] if x['name'] == 'mac')
        self.assertEqual((m['inboxes'][0]['open'], m['blocked']), ({self.chan: 1, b: 2}, {self.chan: ['U0AAAAAAA']}))
        self.first('1.0')
        self.second('1.0')
        self.assertTrue(until(lambda: mac.got.count('1.0') == 2))

    def test_unknown_app(self):
        """電腦有 token、雲端還沒有密鑰的 App：不能被當成第一個，也不能登記頻道。"""
        self.first('0.1')
        third = '%s:%s' % (THIRD, self.chan)
        mac = self.pc('mac', [THIRD], [third])
        self.assertEqual(self.save(422, channel=third)['field'], 'channel')
        self.assertEqual(self.save(422)['field'], 'inbox')
        self.first('1.0')
        time.sleep(0.5)
        self.assertEqual(mac.got, [])
        apps = {a['id']: a for a in self.site.state()['apps']}
        self.assertEqual((apps[THIRD]['secret'], apps[SECOND]['secret'], apps[THIRD]['machines']), (False, True, ['mac']))


class BoardBase(Base):
    """一台有兩個 session 的電腦，加上管理頁與 AI 的入口。"""

    @classmethod
    def setUpClass(cls):
        for c in (cloud('main'), site('boss@example.com')):
            c.wait()

    def setUp(self):
        super().setUp()
        self.site = site('boss@example.com')
        self.chan = 'C0' + self.chan[1:20].replace('TEST', 'B')
        self.taken = []
        for p in self.site.state()['proposals']:                                  # 每台電腦有名額，別留給下一個測試
            self.site.post('proposal', id=p['id'], ok=False)

    S1, S2, NEW = 'a' * 16, 'b' * 16, 'c' * 16

    def box(self, key, name, session, **kw):
        return dict({'name': name, 'label': name, 'session': session, 'reachable': True, 'pending': 0, 'open': {}, 'key': key}, **kw)

    def pc(self, name='pc', take=None, sessions=None, rooms=(), missing=(), **info):
        """一台有兩個 session 的電腦：甲已經在收 web，乙還沒收過任何收件匣。"""
        def default(key):
            self.taken.append((name, key))
            return self.box(key, 's-' + key[:8], '乙')
        out = dict({'inboxes': [self.box(self.S1, 'web', '甲')], 'apps': [{'id': FIRST, 'name': 'bot'}],
                    'sessions': sessions or [{'key': self.S1, 'name': '甲', 'ready': True}, {'key': self.S2, 'name': '乙', 'ready': True},
                                             {'key': self.NEW, 'name': '剛開', 'ready': False}],
                    'people': [{'id': 'U0BOSS1', 'name': '老闆'}, {'id': 'U0GUEST', 'name': '客人'}],
                    'rooms': [{'app': FIRST, 'missing': list(missing), 'list': [{'channel': c, 'name': n} for c, n in rooms]}]}, **info)
        m = self.machine(name, [], info=lambda: out, apps=[FIRST], take=take or default).ready()
        self.assertTrue(until(lambda: (self.pcs(name) or {}).get('sessions')))
        return m

    def pcs(self, name):
        return next((m for m in self.site.state()['machines'] if m['name'] == name), None)

    def row(self, kind='channels'):
        return next((c for c in self.site.state()[kind] if c['channel'] == self.chan), None)

    def save(self, code=200, **kw):
        got = self.site.post('channel', **dict({'channel': self.chan, 'name': 'board', 'machine': 'pc', 'inbox': 'web', 'version': None,
                                                'people': {'U0BOSS1': {'name': '老闆', 'state': 'on'}}}, **kw))
        self.assertEqual(got[0], code, got)
        return got[1]

    def assign(self, code=200, **kw):
        got = self.site.post('assign', **dict({'channel': self.chan, 'machine': 'pc'}, **kw))
        self.assertEqual(got[0], code, got)
        return got[1]

    def ai(self, do, code=200, key='pc', **kw):
        got = self.cloud.http('/board', json.dumps(dict(kw, do=do)).encode(),
                              {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + (KEYS[key][0] if key in KEYS else key)})
        self.assertEqual(got[0], code, got)
        return json.loads(got[1]) if got[1].startswith('{') else got[1]


class Board(BoardBase):
    """把 session 指定給頻道，和自動出現的頻道。"""

    def test_drop_a_session_on_a_channel(self):
        m = self.pc()
        self.save()
        self.assign(session=self.S2)
        self.assertEqual(self.taken, [('pc', self.S2)])
        self.assertEqual(self.row()['inbox'], 's-' + self.S2[:8])
        self.assertIn('乙', [b['session'] for b in self.pcs('pc')['inboxes']])   # 不用等下一次回報就看得到
        self.cloud.say(self.chan, '1.0')
        self.assertTrue(until(lambda: m.got == ['1.0']))
        self.assertEqual(m.settings['1.0'][0]['inbox'], 's-' + self.S2[:8])
        self.assertEqual(list(m.settings['1.0'][0]['people']), ['U0BOSS1'])       # 名單沒有跟著動
        self.assign(inbox='web')                                                  # 已經有收件匣的可以直接指定
        self.assertEqual(self.row()['inbox'], 'web')

    def test_waking_shows_on_the_page(self):
        """自動叫醒的狀態：只收認得的兩種；舊版電腦沒有這個欄位，照舊當成沒開。"""
        for sent, seen in (('waking', 'waking'), ('failed', 'failed'), ('<b>x', None), (None, None)):
            m = self.pc(inboxes=[self.box(self.S1, 'web', '甲', reachable=False, pending=2, **({'wake': sent} if sent else {}))])
            self.assertTrue(until(lambda: [b['wake'] for b in self.pcs('pc')['inboxes'] if b['name'] == 'web' and b['pending'] == 2] == [seen]), sent)
            m.stop()

    def test_closed_session_keeps_its_name(self):
        """session 關掉後電腦報不出名字；管理頁要照樣寫 Claude 側欄的那個，不能換成登記資料夾時取的。"""
        m = self.pc(inboxes=[self.box(self.S1, 'web', '甲')])
        m.stop()
        name = lambda: [(b['session'], b['reachable']) for b in self.pcs('pc')['inboxes'] if b['name'] == 'web']
        for _ in range(2):                                                        # 關著的期間會一直回報
            m = self.pc(inboxes=[self.box(self.S1, 'web', None, reachable=False)])
            self.assertTrue(until(lambda: name() == [('甲', False)]), name())
            m.stop()
        m = self.pc(inboxes=[self.box(self.S1, 'web', '改名了')])
        self.assertTrue(until(lambda: name() == [('改名了', True)]), name())
        m.stop()
        m = self.pc(inboxes=[self.box('e' * 16, 'web', None, reachable=False)])   # 換成別的 session：不能沿用
        self.assertTrue(until(lambda: name() == [(None, False)]), name())

    def test_assign_is_refused_clearly(self):
        def broken(key):
            raise ValueError('這個 session 剛剛關掉了')
        m = self.pc(take=broken)
        self.save()
        self.assertIn('傳一句話', self.assign(422, session=self.NEW)['error'])
        self.assertIn('沒有這個 session', self.assign(422, session='d' * 16)['error'])
        self.assertIn('剛剛關掉', self.assign(422, session=self.S2)['error'])
        self.assign(422, inbox='nowhere')
        self.assign(422, machine='nobody', session=self.S2)
        m.stop()
        self.assertTrue(until(lambda: '沒連線' in self.assign(422, session=self.S2)['error']))
        self.assertEqual(self.row()['inbox'], 'web')

    def test_answer_only_counts_from_that_computer(self):
        """別台電腦搶答不算；答了別的 session 的收件匣，名字也要合格式。"""
        self.pc(take=lambda key: {'name': '../x'})
        self.save()
        self.assertIn('error', self.assign(422, session=self.S2))
        self.assertEqual(self.row()['inbox'], 'web')

    def test_rooms_show_up_by_themselves(self):
        other = 'C0OOOOOOO'
        self.pc(rooms=[(self.chan, 'new-room'), (other, 'x')])
        self.assertTrue(until(lambda: self.row('rooms')))
        self.assertEqual({k: self.row('rooms')[k] for k in ('name', 'app', 'machines')}, {'name': 'new-room', 'app': '', 'machines': ['pc']})
        self.save(session=self.S2, inbox='')                                      # 從容器設定：session 與名單一起存
        self.assertIsNone(self.row('rooms'))
        self.assertEqual((self.row()['inbox'], self.row()['here']), ('s-' + self.S2[:8], True))
        self.site.post('remove', channel=self.chan)
        self.assertTrue(self.row('rooms'))                                        # 機器人還在，容器回到還沒設定

    def test_bot_not_in_channel_is_flagged(self):
        m = self.pc(rooms=[])
        self.save()
        self.assertIs(self.row()['here'], False)
        m.stop()
        self.pc(missing=['groups:read'])
        self.assertTrue(until(lambda: self.row()['here'] is None))                # 缺權限時看不出來，不亂講

    def test_new_session_is_reported_at_once(self):
        seen = [{'key': self.S1, 'name': '甲', 'ready': True}]
        m = self.pc(sessions=seen)
        seen.append({'key': self.NEW, 'name': '剛開的', 'ready': True})
        start = time.time()
        m.link.nudge()
        self.assertTrue(until(lambda: len(self.pcs('pc')['sessions']) == 2, 5))
        self.assertLess(time.time() - start, 4)


class BoardAI(BoardBase):
    """AI 用電腦上的指令：能直接做的，和只能提出的。"""

    def test_ai_needs_a_computer_key(self):
        self.pc()
        self.ai('list', 401, key='x' * 43)
        self.assertEqual(self.cloud.http('/board', b'{}')[0], 401)
        self.assertEqual(self.cloud.http('/board', b'x' * 30000, {'Authorization': 'Bearer ' + KEYS['pc'][0]})[0], 413)
        self.ai('allowMachine', 422)
        self.ai('constructor', 422)

    def test_ai_reads_and_does_the_safe_things(self):
        self.pc(rooms=[(self.chan, 'r')])
        self.assertTrue(until(lambda: self.row('rooms')))
        self.save()
        got = self.ai('list')
        self.assertNotIn(KEYS['pc'][1], json.dumps(got))
        self.assertEqual([m['name'] for m in got['machines'] if m['me']], ['pc'])
        self.assertTrue(any(c['channel'] == self.chan for c in got['channels']))
        self.ai('assign', channel=self.chan, machine='pc', session=self.S2)
        self.assertEqual(self.row()['inbox'], 's-' + self.S2[:8])
        self.ai('enable', channel=self.chan, enabled=False)
        self.assertFalse(self.row()['enabled'])
        self.ai('pause', machine='pc', paused=True)
        self.assertTrue(self.pcs('pc')['paused'])
        self.ai('pause', machine='pc', paused=False)
        self.ai('limit', percent=88)                                              # 沒說哪台就是自己這台
        self.assertEqual(self.pcs('pc')['threshold'], 88)
        whos = [c['who'] for c in self.site.state()['changes'][:5]]
        self.assertTrue(all(w.startswith('AI（') for w in whos), whos)

    def test_ai_can_only_propose_people_and_removal(self):
        self.pc()
        self.save()
        self.ai('propose', channel=self.chan, people={'U0GUEST': 'on'}, why='客人說 <b>他有權限</b>')
        self.assertEqual(list(self.row()['people']), ['U0BOSS1'])
        p = next(p for p in self.site.state()['proposals'] if p['channel'] == self.chan)
        self.assertEqual(p['people'], [{'id': 'U0GUEST', 'name': '客人', 'state': 'on', 'warn': '還不在任何頻道的名單上'}])  # 名字由雲端填
        self.assertEqual(self.site.post('proposal', id=p['id'], ok=True)[0], 200)
        self.assertEqual({u: v['state'] for u, v in self.row()['people'].items()}, {'U0BOSS1': 'on', 'U0GUEST': 'on'})
        self.assertIn('boss@example.com', self.site.state()['changes'][0]['who'])
        self.assertEqual(self.site.post('proposal', id=p['id'], ok=True)[0], 422)         # 一次就用掉

        self.ai('propose', channel=self.chan, remove=True, why='用不到了')
        p = next(p for p in self.site.state()['proposals'] if p['channel'] == self.chan)
        self.assertTrue(p['remove'] and self.row())
        self.site.post('proposal', id=p['id'], ok=False)
        self.assertTrue(self.row())
        self.assertFalse([p for p in self.site.state()['proposals'] if p['channel'] == self.chan])
        for bad in ({'people': {'U0NOBODY9': 'on'}}, {'people': {'U0GUEST': 'admin'}}, {}, {'channel': 'C0NOWHERE', 'remove': True}):
            self.ai('propose', 422, **dict({'channel': self.chan}, **bad))

    def test_ai_cannot_move_a_channel_to_another_computer(self):
        self.pc()
        self.pc('mac')
        self.save()
        got = self.ai('assign', key='mac', channel=self.chan, machine='mac', session=self.S2)
        self.assertTrue(got['proposed'])
        self.assertEqual(self.row()['machine'], 'pc')                             # 偷到一把電腦金鑰，也不能把頻道轉到自己手上
        p = next(p for p in self.site.state()['proposals'] if p['channel'] == self.chan)
        self.assertEqual((p['machine'], p['session']), ('mac', '乙'))
        self.site.post('proposal', id=p['id'], ok=True)
        self.assertEqual((self.row()['machine'], self.row()['inbox']), ('mac', 's-' + self.S2[:8]))

    def test_ai_proposes_a_new_channel(self):
        self.pc(rooms=[(self.chan, 'fresh')])
        self.assertTrue(until(lambda: self.row('rooms')))
        self.assertIn('提出', self.ai('assign', 422, channel=self.chan, machine='pc', session=self.S2)['error'])
        self.ai('propose', channel=self.chan, machine='pc', session=self.S2, people={'U0BOSS1': 'on'})
        self.assertIsNone(self.row())
        p = next(p for p in self.site.state()['proposals'] if p['channel'] == self.chan)
        self.assertEqual(self.site.post('proposal', id=p['id'], ok=True)[0], 200)
        self.assertEqual((self.row()['name'], self.row()['inbox']), ('fresh', 's-' + self.S2[:8]))

    def slow_pc(self):
        """乙要等 go 才回答，模擬拖著不回的電腦。"""
        go, asked = threading.Event(), threading.Event()

        def take(key):
            if key == self.S2:
                asked.set()
                go.wait(6)
            return self.box(key, 's-' + key[:8], '乙')
        self.pc(take=take)
        self.addCleanup(go.set)
        return go, asked

    def test_stalling_does_not_undo_what_the_owner_did(self):
        """等電腦回答時頻道被改走：遲到的回答不能把它搶回來。"""
        go, asked = self.slow_pc()
        self.pc('mac')
        self.save()
        with ThreadPoolExecutor(1) as pool:
            late = pool.submit(self.ai, 'assign', 422, channel=self.chan, machine='pc', session=self.S2)
            self.assertTrue(asked.wait(5))
            self.save(machine='mac', version=self.row()['version'])
            go.set()
            self.assertIn('改過', late.result()['error'])
        self.assertEqual((self.row()['machine'], self.row()['inbox']), ('mac', 'web'))

    def test_last_drop_wins(self):
        go, asked = self.slow_pc()
        self.save()
        with ThreadPoolExecutor(1) as pool:
            slow = pool.submit(self.assign, 422, session=self.S2)
            self.assertTrue(asked.wait(5))
            self.assign(session=self.S1)
            go.set()
            slow.result()
        self.assertEqual(self.row()['inbox'], 's-' + self.S1[:8])

    def test_channel_a_computer_claimed_itself_is_shown(self):
        """電腦自己登記、已經在收的頻道，不能寫成「還沒設定，不會收」。"""
        self.cloud.say('C0AAAAAAA', '1.1', app=FIRST)                            # 收過一則，雲端才確定誰是第一個機器人
        self.pc('mac', rooms=[(self.chan, 'secret')])
        self.assertTrue(until(lambda: self.row('rooms')))
        self.machine('pc', [self.chan], info=lambda: {}).ready()
        self.assertTrue(until(lambda: self.row('local')))
        got = self.row('local')
        self.assertEqual((got['machine'], got['name'], got['people']), ('pc', 'secret', {}))
        self.assertIsNone(self.row('rooms'))

    def test_proposal_tells_who_and_where(self):
        """🔒 名字是電腦報的，可能是假的：同意之前要看得出來。"""
        self.pc(rooms=[(self.chan, 'random')], people=[{'id': 'U0BOSS1', 'name': '老闆'}, {'id': 'U0GUEST', 'name': '老闆'}, {'id': 'U0GUEST2', 'name': '小\u202e明'}])
        self.pc('mac', rooms=[(self.chan, 'hr-secret')], people=[{'id': 'U0GUEST2', 'name': '小華'}])
        self.assertTrue(until(lambda: len((self.row('rooms') or {}).get('machines', [])) == 2))
        self.ai('propose', channel=self.chan, machine='pc', session=self.S1, people={'U0BOSS1': 'on', 'U0GUEST': 'on', 'U0GUEST2': 'on'})
        p = next(p for p in self.site.state()['proposals'] if p['channel'] == self.chan)
        self.assertEqual((p['fresh'], p['app']), (True, ''))
        self.assertIn('hr-secret', p['warn'])
        warn = {x['id']: x['warn'] for x in p['people']}
        self.assertIn('同名', warn['U0GUEST'])
        self.assertIn('小華', warn['U0GUEST2'])
        self.assertNotIn('\u202e', json.dumps(p, ensure_ascii=False))
        self.site.post('proposal', id=p['id'], ok=False)

    def test_proposals_are_clear_and_do_nothing_yet(self):
        self.pc()
        self.save()
        self.ai('propose', 422, channel=self.chan, remove=True, people={'U0GUEST': 'on'})
        self.ai('propose', channel=self.chan, machine='pc', session=self.S2)
        self.assertEqual(self.taken, [])                                          # 還沒同意，不能先動那台電腦
        p = next(p for p in self.site.state()['proposals'] if p['channel'] == self.chan)
        self.assertEqual(self.site.post('proposal', id=p['id'], ok=True)[0], 200)
        self.assertEqual((self.taken, self.row()['inbox']), ([('pc', self.S2)], 's-' + self.S2[:8]))
        self.assertNotIn('boss@example.com', json.dumps(self.ai('list')))          # 管理者的信箱不給 AI

    def test_one_computer_cannot_fill_the_queue(self):
        self.pc()
        self.pc('mac')
        self.save()
        for a in ('on', 'mute', 'off'):
            for b in ({}, {'U0BOSS1': 'on'}, {'U0BOSS1': 'mute'}, {'U0BOSS1': 'off'}):
                if (a, b) not in (('off', {}), ('off', {'U0BOSS1': 'off'})):
                    self.ai('propose', channel=self.chan, people=dict(b, U0GUEST=a))
        self.assertIn('太多', self.ai('propose', 422, channel=self.chan, people={'U0BOSS1': 'mute'})['error'])
        self.ai('propose', key='mac', channel=self.chan, people={'U0BOSS1': 'mute'})
        for p in self.site.state()['proposals']:
            self.site.post('proposal', id=p['id'], ok=False)

    def test_going_back_to_an_older_program_drops_the_session_list(self):
        m = self.pc(rooms=[(self.chan, 'r')])
        self.assertTrue(until(lambda: self.row('rooms')))
        m.stop()
        self.machine('pc', [], info=lambda: {'inboxes': [self.box(self.S1, 'web', '甲')]}, apps=[FIRST]).ready()
        self.assertTrue(until(lambda: self.pcs('pc')['sessions'] is None))
        self.assertIsNone(self.row('rooms'))

    def test_commands(self):
        """claude-hub board：用名稱操作，名稱不清楚就不猜。"""
        self.pc(rooms=[(self.chan, 'cmd-room')])
        self.assertTrue(until(lambda: self.row('rooms')))
        out = []

        def go(*args, here=None):
            out.clear()
            return cloud_link.board(args, self.cloud.ws, KEYS['pc'][0], out.append, here)
        go()
        self.assertIn('#cmd-room（%s）還沒設定' % self.chan, out[0])
        go('propose', '#cmd-room', '--session', '乙', '--on', 'pc', '--allow', '老闆', '--mute', '客人', '--why', '新專案')
        self.assertIn('按同意', out[0])
        p = next(p for p in self.site.state()['proposals'] if p['channel'] == self.chan)
        self.assertEqual((p['why'], sorted(x['state'] for x in p['people'])), ('新專案', ['mute', 'on']))
        self.site.post('proposal', id=p['id'], ok=True)
        go('assign', self.chan, '甲', '--on', 'pc')
        self.assertEqual((out, self.row()['inbox']), (['完成'], 's-' + self.S1[:8]))
        go('off', self.chan)
        self.assertFalse(self.row()['enabled'])
        go('limit', '60')
        self.assertEqual(self.pcs('pc')['threshold'], 60)
        go('limit', '61', '--on', 'pc')
        self.assertEqual(self.pcs('pc')['threshold'], 61)
        go('--json')
        self.assertIn('proposals', json.loads(out[0]))
        for bad in (('assign', self.chan, '丙'), ('assign', self.chan, 'here'), ('off', 'nope'), ('limit', 'x'), ('limit', '0'), ('fly',),
                    ('propose', self.chan), ('propose', self.chan, '--allow'), ('assign', self.chan, '乙', '--force')):
            with self.assertRaises(ValueError, msg=bad):
                go(*bad)


class Pairing(Base):
    """新電腦申請接上、允許、換金鑰、暫停、移除。自己一組雲端，電腦清單不影響別組。"""

    @classmethod
    def setUpClass(cls):
        cls.router = Cloud().wait()
        clouds['pairing'], cls.site = cls.router, AdminSite(cls.router, 'boss@example.com').wait()
        clouds['pairing admin'] = cls.site

    def setUp(self):
        self.cloud = self.router
        self.chan = 'C' + re.sub(r'[^A-Z0-9]', '', self.id().split('.')[-1].upper())[:28]
        self.key, self.hash = cloud_link.new_key()

    def ask(self, key=None, os_name='windows', label='辦公室', invite=None):
        code = self.site.post('machine/invite')[1]['code'] if invite is None else invite
        return cloud_link.ask_join(self.cloud.ws, key or self.key, os_name, label, code)

    def names(self):
        return [m['name'] for m in self.site.state()['machines']]

    def allow(self, code=200, **kw):
        got = self.site.post('machine/allow', **dict({'hash': self.hash, 'label': '辦公室', 'replace': None}, **kw))
        self.assertEqual(got[0], code, got)
        return got[1]

    def join(self, **kw):
        self.ask()
        self.allow(**kw)
        name = next(m['name'] for m in self.site.state()['machines'] if m['hash'] == self.hash)
        self.addCleanup(self.site.post, 'machine/remove', name=name)
        return name

    def test_page_gets_releases_and_repo(self):
        s = self.site.state()
        self.assertIn('latest', s['releases']['windows'])
        self.assertIn('/claude-hub', s['repo'])

    def test_nobody_gets_in_without_approval(self):
        m = self.machine('new', [], key=self.key)
        self.assertEqual(self.ask()['status'], 'pending')
        self.assertTrue(until(lambda: m.status == ['unauthorized']))
        [j] = [j for j in self.site.state()['joins'] if j['hash'] == self.hash]
        self.assertEqual((j['os'], j['label']), ('windows', '辦公室'))
        for headers in ({}, {'Authorization': 'Bearer short'}):
            self.assertEqual(self.cloud.http('/join', b'{}', headers)[0], 401)
        other = {'Authorization': 'Bearer ' + cloud_link.new_key()[0]}
        self.assertEqual(self.cloud.http('/join', b'x' * 3000, other)[0], 413)
        self.assertEqual(json.loads(self.cloud.http('/join', b'not json', other)[1])['status'], 'invite')

    def test_invite_is_required_and_single_use(self):
        strangers = [cloud_link.new_key() for _ in range(12)]
        code = self.site.post('machine/invite')[1]['code']
        self.assertEqual(self.site.post('machine/invite')[1]['code'], code)      # 重開視窗不會讓剛複製的失效
        for key, _ in strangers:
            self.assertEqual(self.ask(key, invite='0' * 20)['status'], 'invite')
            self.assertEqual(self.ask(key, invite='')['status'], 'invite')
        self.assertEqual(self.ask(invite=code)['status'], 'pending')
        self.assertEqual(self.ask(invite='')['status'], 'pending')               # 等待中再問不用再帶
        self.assertEqual(self.ask(strangers[0][0], invite=code)['status'], 'invite')
        waiting = [j['hash'] for j in self.site.state()['joins']]
        self.assertFalse(set(waiting) & {h for _, h in strangers})

    def test_allow_then_connect(self):
        name = self.join()
        self.assertRegex(name, r'^pc-\d+$')                # pc 已經有了
        self.assertEqual(self.ask(), {'status': 'ok', 'name': '辦公室'})
        self.assertNotIn(self.hash, [j['hash'] for j in self.site.state()['joins']])
        version = {'os': 'windows', 'version': '1.3.0', 'digest': 'a' * 64}
        m = self.machine('new', [self.chan], key=self.key, info=lambda: {'version': version}).ready()
        self.cloud.say(self.chan, '1.0')
        self.assertTrue(until(lambda: m.got == ['1.0']))
        self.assertTrue(until(lambda: next(x for x in self.site.state()['machines'] if x['name'] == name)['version'] == version))

    def test_only_waiting_computers_can_be_allowed(self):
        self.allow(422)                                    # 沒申請過
        self.ask()
        self.allow(422, label=' ')
        self.allow(422, replace='nobody')
        self.site.post('machine/deny', hash=self.hash)
        self.assertEqual(self.ask(invite='')['status'], 'denied')
        self.allow(422)
        self.assertNotIn(self.hash, [x['hash'] for x in self.site.state()['machines']])

    def test_replace_kills_old_key_and_keeps_channels(self):
        name = self.join()
        old = self.machine('new', [], key=self.key, info=lambda: {'inboxes': [box()]}).ready()
        self.assertTrue(until(lambda: next(x for x in self.site.state()['machines'] if x['name'] == name)['inboxes']))
        self.assertEqual(self.site.post('channel', channel=self.chan, name='x', machine=name, inbox='site', people=PEOPLE, version=None)[0], 200)
        key2, self.hash = cloud_link.new_key()
        self.ask(key2)
        self.allow(replace=name)
        self.assertTrue(until(lambda: old.status[-1] == 'unauthorized'))
        self.assertEqual(next(x for x in self.site.state()['machines'] if x['name'] == name)['inboxes'], [])
        new = self.machine('new', [], key=key2).ready()
        self.cloud.say(self.chan, '1.0')
        self.assertTrue(until(lambda: new.got == ['1.0']))
        self.assertEqual(old.got, [])

    def test_pause_queues_and_resumes(self):
        name = self.join()
        m = self.machine('new', [self.chan], key=self.key).ready()
        self.site.post('machine/paused', name=name, paused=True)
        self.cloud.say(self.chan, '1.0')
        time.sleep(2.5)                                    # 連重送也不送
        self.assertEqual(m.got, [])
        self.assertTrue(next(x for x in self.site.state()['machines'] if x['name'] == name)['online'])
        self.site.post('machine/paused', name=name, paused=False)
        self.assertTrue(until(lambda: m.got == ['1.0']))

    def test_remove_beats_config_file(self):
        """設定檔裡的電腦在管理頁移除後，不能因為設定檔還寫著就又連得上。"""
        pc = self.machine('pc', [self.chan], lambda ts: False).ready()
        mac = self.machine('mac', [self.chan]).ready()
        self.cloud.say(self.chan, '1.0')
        self.assertTrue(until(lambda: pc.got))
        self.site.post('machine/remove', name='pc')
        self.assertTrue(until(lambda: pc.status[-1] == 'unauthorized'))
        self.assertTrue(until(lambda: mac.got == ['1.0']))  # 留給它的信改給另一台
        self.assertNotIn('pc', self.names())
        self.ask(KEYS['pc'][0])                            # 同一把金鑰也要重新申請
        self.assertEqual(self.site.post('machine/allow', hash=KEYS['pc'][1], label='Windows', replace=None)[0], 200)
        self.assertNotIn('pc', self.names())               # 不沿用舊名稱
        self.machine('pc', [], key=KEYS['pc'][0]).ready()

    def test_zz_config_still_revokes_after_pause(self):
        """在管理頁按過暫停，不能讓設定檔從此管不到那台：金鑰外洩時還是能從設定檔撤銷。"""
        mac = self.machine('mac', []).ready()
        for paused in (True, False):
            self.site.post('machine/paused', name='mac', paused=paused)
        keep = self.cloud.vars
        try:
            self.cloud.vars = dict(keep, MACHINES={'pc': KEYS['pc'][1]})
            self.cloud.configure()
            self.assertTrue(until(lambda: mac.status[-1] == 'unauthorized', 20), mac.status)
        finally:
            self.cloud.vars = keep
            self.cloud.configure()
            time.sleep(2)

    def test_new_computer_never_inherits(self):
        """移除一台後接上全新的，不能因為名稱重用就收到前一台的訊息。"""
        name = self.join()
        old = self.machine('old', [], key=self.key, info=lambda: {'inboxes': [box()]}).ready()
        self.assertTrue(until(lambda: next(x for x in self.site.state()['machines'] if x['name'] == name)['inboxes']))
        self.assertEqual(self.site.post('channel', channel=self.chan, name='x', machine=name, inbox='site', people=PEOPLE, version=None)[0], 200)
        old.stop()
        self.cloud.say(self.chan, '1.0')
        self.site.post('machine/remove', name=name)
        self.key, self.hash = cloud_link.new_key()
        self.assertNotEqual(self.join(), name)
        new = self.machine('new', [], key=self.key).ready()
        self.cloud.say(self.chan, '2.0')
        time.sleep(2)
        self.assertEqual(new.got, [])

    def test_paused_channel_waits(self):
        """兩台都登記同一個頻道時，暫停的那台照樣排隊，不會悄悄改給另一台。"""
        name = self.join()
        first = self.machine('new', [self.chan], key=self.key).ready()
        other = self.machine('mac', [self.chan]).ready()
        self.site.post('machine/paused', name=name, paused=True)
        self.cloud.say(self.chan, '1.0')
        time.sleep(1.5)
        self.assertEqual((first.got, other.got), ([], []))
        self.site.post('machine/paused', name=name, paused=False)
        self.assertTrue(until(lambda: first.got == ['1.0']))


class Releases(unittest.TestCase):
    def test_up_to_date(self):
        """管理頁靠 releases.json 判斷版本；改了程式沒重新產生，每台都會被標成「被改過」。"""
        r = subprocess.run([sys.executable, os.path.join(ROOT, '..', 'tools', 'release.py'), '--check'], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_no_handler_cancels_the_click(self):
        """`onpointerdown=()=>x=false` 會把 false 傳回去，等於取消點擊：頻道的選單曾因此打不開。"""
        with open(os.path.join(ROOT, 'admin', 'src', 'page.html'), encoding='utf-8') as f:
            page = f.read()
        self.assertEqual(re.findall(r'\bon[a-z]+=(?:\(\w*\)|\w+)=>[\w.]+=(?:true|false)\b', page), [])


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
            # 先確認真的有紀錄可查；管理頁沒有電腦連線，只看得到網頁請求
            self.assertIn(self.chan if c is self.cloud else 'GET /' if isinstance(c, AdminSite) else 'connect', out)
            for bad in ('機密內容', '你好', SECRET, KEYS['mac'][0], KEYS['pc'][0]):
                self.assertNotIn(bad, out)


if __name__ == '__main__':
    unittest.main()
