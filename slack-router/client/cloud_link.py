"""雲端分流的連線程式，Mac 與 Windows 共用同一份（Python 3.9 以上，需要 websocket-client）。

連線：主動連到雲端、把 Slack 的原始 payload 交給 handle()、處理成功才向雲端確認收下；另外回報這台的 session 狀態給管理頁。
名單、用量上限、👀、回覆都留在各台原本的收件程式；檔案最後是兩台都要用的設定換算。
"""
import collections
import hashlib
import json
import os
import queue
import random
import secrets
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

PING_EVERY = 30
DEAD_AFTER = 75          # 這麼久沒收到任何東西就當作斷線
READY_WITHIN = 20        # 報到後這麼久沒得到回應就重連
MAX_BACKOFF = 60
JOIN_EVERY = 5
JOIN_WAIT = 900


def new_key():
    """產生這台電腦的金鑰。回傳（金鑰, SHA-256）：金鑰存進系統金鑰庫，只有 SHA-256 需要交給雲端。"""
    key = secrets.token_urlsafe(32)
    return key, key_hash(key)


def key_hash(key):
    return hashlib.sha256(key.encode()).hexdigest()


def check_url(url):
    """🔒 只准加密連線，免得金鑰在網路上明文傳送；本機測試例外。"""
    u = urlsplit(url)
    local = u.scheme == 'ws' and u.hostname in ('127.0.0.1', 'localhost')
    if (u.scheme == 'wss' or local) and u.hostname and '@' not in u.netloc:
        return url
    raise ValueError('雲端網址要以 wss:// 開頭')


# ───────── 申請接上雲端 ─────────

def pair_code(key):
    """畫面與管理頁各顯示一次，用來確認是同一台。"""
    h = key_hash(key)[:8].upper()
    return h[:4] + '-' + h[4:]


def router_url(admin):
    """管理頁網址 → 雲端分流的連線網址。兩個 Worker 名稱固定、在同一個子網域。"""
    u = urlsplit(admin)
    if u.scheme == 'https' and u.netloc.startswith('claude-hub-admin.') and '@' not in u.netloc:
        return 'wss://slack-router.%s/connect' % u.netloc.split('.', 1)[1]
    raise ValueError('要貼管理頁的網址：https://claude-hub-admin.….workers.dev')


def ask_join(router, key, os_name, label, invite):
    url = check_url(router).replace('ws', 'http', 1)[:-len('connect')] + 'join'
    req = urllib.request.Request(url, json.dumps({'os': os_name, 'label': label, 'invite': invite}).encode(),
                                 {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json', 'User-Agent': 'claude-hub'})
    with NO_REDIRECT.open(req, timeout=15) as r:
        return json.loads(r.read())


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):   # 🔒 金鑰不能跟著轉址送到別的地方
        return None


NO_REDIRECT = urllib.request.build_opener(NoRedirect)


def join(admin, router, key, os_name, label, invite, say, open_page, sleep=time.sleep):
    """向雲端申請，等人在管理頁允許。接上了回傳 True。"""
    nope = {'denied': '管理頁拒絕了這台。按錯的話，到管理頁按「接上電腦」拿新的一行再跑',
            'invite': '邀請碼不對、過期或用過了。到管理頁按「接上電腦」，複製新的一行再跑'}
    warned = False
    page, deadline, told = admin.rstrip('/') + '/?computer=' + key_hash(key), time.time() + JOIN_WAIT, False
    while time.time() < deadline:
        try:
            got = ask_join(router, key, os_name, label, invite)
        except urllib.error.HTTPError as e:
            if e.code < 500 and e.code != 429:
                say('雲端不接受（%d）。確認管理頁網址，雲端也要是 1.3 以上的版本' % e.code)
                return False
            got, trouble = {}, '雲端回應 %d' % e.code
        except (OSError, ValueError) as e:     # 斷網、雲端重啟：繼續等
            got, trouble = {}, type(e).__name__
        status = got.get('status')
        if not status and not warned:
            say('連不上雲端（%s），繼續試…' % trouble)
            warned = True
        if status == 'ok':
            say('這台已經接上雲端，名稱是「%s」' % got.get('name'))
            if not told:
                open_page(page)                # 讓管理頁認得現在用的是哪一台
            return True
        if status in nope:
            say(nope[status])
            return False
        if not told and status == 'pending':
            told = True
            say('已送出申請，比對碼：%s' % pair_code(key),
                '到管理頁確認比對碼一樣，再按「允許」。用手機或別台電腦也可以：', admin, '等待中…（最多 15 分鐘）')
            open_page(page)
        sleep(JOIN_EVERY)
    say('沒有等到允許。確認網路和網址後再跑一次' if not told else '等太久了。到管理頁按「接上電腦」，複製新的一行再跑')
    return False


# ───────── 版本 ─────────

def code_digest(paths):
    """程式檔案的指紋。🔧 換行先統一：同一份程式在 Windows 上取出來可能是 CRLF。"""
    h = hashlib.sha256()
    for p in sorted(paths, key=os.path.basename):
        with open(p, 'rb') as f:
            h.update(os.path.basename(p).encode() + b'\0' + f.read().replace(b'\r\n', b'\n') + b'\0')
    return h.hexdigest()


def folder_code(folder):
    return [os.path.join(folder, n) for n in os.listdir(folder) if n.endswith('.py') and not n.startswith('._')]


class CloudLink:
    """handle(payload, managed, threshold) 回傳 True 才會確認收下；回傳 False 或出錯，雲端會再送一次。

    managed 是管理頁上這個頻道當下的設定（沒在管理頁設定過就是 None），threshold 是管理頁設的週用量上限（或 None）。
    info() 回傳要給管理頁看的狀態（格式見雲端的 settings.ts），有變才送；可以慢，不影響收信。
    channels() 回傳這台要收的頻道 ID；名單有變，下一次心跳就會告訴雲端。
    apps 是這台有 token 的機器人（App ID）；雲端只會把這些機器人的訊息交過來。
    take(代號) 是管理頁要把某個 session 指定給頻道：回傳它用的收件匣（格式同 info 的 inboxes），做不到就丟 ValueError。
    on_status(狀態, 說明) 的狀態：connected、disconnected、unauthorized（金鑰不對或被撤銷）、replaced。
    """

    def __init__(self, url, key, channels, handle, log=print, on_status=lambda status, detail: None, info=dict, apps=None,
                 take=None):
        self.url, self.key = check_url(url), key
        self.channels, self.handle, self._log, self.on_status = channels, handle, log, on_status
        self.info, self._info_due = info, threading.Event()
        self.apps, self.take = apps, take
        self._quit, self._stop = threading.Event(), threading.Event()       # 不再接新的／斷線
        self._ws, self._sent_channels, self._store, self._waiting = None, None, None, None
        self._jobs, self._lock = queue.Queue(), threading.Lock()
        self._busy, self._done = set(), collections.deque(maxlen=2000)
        self._threads = []

    def log(self, line):
        """🔧 寫紀錄失敗（檔案被鎖、編碼不支援）不能弄死收信的執行緒。"""
        try:
            self._log(line)
        except Exception:   # noqa: BLE001
            pass

    def start(self):
        import websocket   # noqa: F401 —— 沒裝就在這裡報錯，不要死在背景執行緒裡
        self._threads = [threading.Thread(target=f, daemon=True, name='cloud-' + n)
                         for f, n in ((self._work, 'work'), (self._connect_forever, 'link'), (self._report_info, 'info'))]
        for t in self._threads:
            t.start()

    def nudge(self):
        """狀態剛變（例如新開了 session）：馬上回報，不等下一輪。"""
        self._info_due.set()

    def stop(self, timeout=5):
        """先讓手上那則做完並確認收下，再斷線，免得下次重做。"""
        self._quit.set()
        self._jobs.put(None)
        for t in self._threads[:1]:
            t.join(timeout)
        self._stop.set()
        self._info_due.set()
        self._close()
        for t in self._threads[1:]:
            t.join(timeout)

    # ---- 連線 ----

    def _connect_forever(self):
        import websocket
        fails = 0
        while not self._stop.is_set():
            started, status, why = time.time(), 'disconnected', ''
            try:
                self._session(websocket)
            except websocket.WebSocketBadStatusException as e:
                status, why = ('unauthorized', '雲端不認得這台的金鑰') if e.status_code == 401 else (status, 'HTTP %s' % e.status_code)
            except Closed as e:
                status, why = CLOSE_REASONS.get(e.args[0], (status, '雲端關閉連線 %s' % e.args[0]))
            except Exception as e:   # noqa: BLE001 —— 斷網、睡眠、雲端重啟都會到這裡，一律重連
                why = type(e).__name__
            finally:
                self._close()
            if self._stop.is_set():
                return
            fails = 0 if time.time() - started > MAX_BACKOFF else fails + 1
            self._report(status, why)
            # 🔧 金鑰不對或被別人頂掉時慢慢重試，免得兩邊一直互搶
            wait = MAX_BACKOFF if status != 'disconnected' else min(MAX_BACKOFF, 2 ** min(fails, 6)) * random.uniform(0.5, 1)
            self._stop.wait(wait)

    def _session(self, websocket):
        ws = websocket.create_connection(self.url, timeout=15, header=['Authorization: Bearer ' + self.key],
                                         redirect_limit=0)
        self._ws = ws
        self._hello(ws)
        ws.settimeout(1)
        # 🎯 用牆上時鐘：電腦睡醒後會立刻發現太久沒收到東西，馬上重連
        last_rx = last_ping = time.time()
        while not self._stop.is_set():
            now = time.time()
            if now - last_rx > DEAD_AFTER or now < last_rx - 5:      # 後者是時鐘被往回調
                raise TimeoutError('太久沒有回應')
            if self._waiting and now - self._waiting > READY_WITHIN:
                raise TimeoutError('報到沒有回應')
            if now - last_ping > PING_EVERY:
                last_ping = now
                ws.send('ping')
                if self._channel_list() != self._sent_channels:
                    self._hello(ws)
            try:
                op, data = ws.recv_data()
            except websocket.WebSocketTimeoutException:
                continue
            last_rx = time.time()
            if op == websocket.ABNF.OPCODE_CLOSE:
                raise Closed(int.from_bytes(data[:2], 'big'))
            if op == websocket.ABNF.OPCODE_TEXT and data != b'pong':
                self._receive(ws, json.loads(data.decode('utf-8')))

    def _channel_list(self):
        try:
            return sorted(set(self.channels()))
        except Exception as e:   # noqa: BLE001 —— 設定檔改到一半：沿用上一份，不要把頻道全部退掉
            self.log('讀不到頻道清單，沿用上一份：%s' % type(e).__name__)
            if self._sent_channels is None:
                raise
            return self._sent_channels

    def _hello(self, ws):
        self._sent_channels = self._channel_list()
        self._waiting = time.time()
        ws.send(json.dumps(dict({'type': 'hello', 'channels': self._sent_channels}, **dict({'apps': self.apps} if self.apps else {}, **{'take': True} if self.take else {}))))

    def _receive(self, ws, msg):
        if msg.get('type') == 'ready':
            self._waiting, self._store = None, msg.get('store')
            self._info_due.set()
            self._report('connected', '排隊 %d 則' % msg.get('queued', 0))
            if msg.get('expired'):
                self.log('離線太久，有 %d 則訊息已過保存期限' % msg['expired'])
                ws.send(json.dumps({'type': 'expired_ack', 'n': msg['expired']}))
        elif msg.get('type') == 'event':
            # 🔧 編號只在同一份佇列裡唯一；雲端資料重建後會從 1 重來，所以連佇列代號一起記
            key = (self._store, msg['id'])
            with self._lock:
                done, busy = key in self._done, key in self._busy
                if not done and not busy:
                    self._busy.add(key)
            if done:
                self._ack(key)             # 上次處理完、確認沒送到
            elif not busy:
                self._jobs.put((key, (msg['payload'], msg.get('managed'), msg.get('threshold'))))

        elif msg.get('type') == 'take':
            # 🔧 另開執行緒：建收件匣要寫檔、可能要等鎖，不能拖到心跳
            threading.Thread(target=self._take, args=(ws, msg), daemon=True, name='cloud-take').start()

    def _take(self, ws, msg):
        out = {'type': 'taken', 'id': msg.get('id')}
        try:
            if not self.take:
                raise ValueError('這台電腦的程式還不支援從管理頁指定')
            out['inbox'] = self.take(msg.get('session'))
        except ValueError as e:
            out['error'] = str(e)
        except (Exception, SystemExit) as e:   # noqa: BLE001
            self.log('指定 session 失敗：%r' % e)
            out['error'] = '那台電腦存不進去，看它的 log'
        try:
            ws.send(json.dumps(out))
        except Exception:   # noqa: BLE001 —— 斷線了；雲端等不到就會請人再試
            pass
        self.nudge()

    def _close(self):
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.close(timeout=1)
            except Exception:   # noqa: BLE001
                pass

    def _report(self, status, detail):
        self.log('雲端分流 %s %s' % (status, detail))
        try:
            self.on_status(status, detail)
        except Exception as e:   # noqa: BLE001
            self.log('狀態寫入失敗：%s' % type(e).__name__)

    # ---- 處理 ----

    def _work(self):
        """🎯 一次處理一則、照順序；處理慢也不影響心跳。"""
        while True:
            job = self._jobs.get()
            if job is None or self._quit.is_set():
                return
            key, args = job
            try:
                ok = self.handle(*args) is True
            except BaseException as e:   # noqa: BLE001 —— 一則出錯（含 SystemExit）不能讓後面的都停住
                self.log('處理失敗：%s' % type(e).__name__)
                ok = False
            with self._lock:
                self._busy.discard(key)
                if ok:
                    self._done.append(key)
            if ok:
                self._ack(key)

    def _report_info(self):
        """🎯 自己一條執行緒：查 session 狀態要問別的程式，慢了也不能拖到心跳。"""
        sent_to, sent = None, {}
        while not self._stop.is_set():
            self._info_due.wait(PING_EVERY)
            self._info_due.clear()
            ws = self._ws
            if ws is None or self._waiting is not None or self._stop.is_set():
                continue
            if ws is not sent_to:                    # 換了連線就整份重送
                sent_to, sent = ws, {}
            try:
                now = {k: json.dumps(v, ensure_ascii=False, sort_keys=True) for k, v in self.info().items()}
                new = {k: v for k, v in now.items() if sent.get(k) != v}
                if new:
                    ws.send(json.dumps({'type': 'info', 'parts': {k: json.loads(v) for k, v in new.items()}}))
                    sent.update(new)
            except (Exception, SystemExit) as e:   # noqa: BLE001 —— 管理頁看到舊狀態，好過收信停掉
                self.log('狀態回報失敗：%s' % type(e).__name__)

    def _ack(self, key):
        ws = self._ws
        try:
            if ws is not None and key[0] == self._store:
                ws.send(json.dumps({'type': 'ack', 'id': key[1]}))
        except Exception:   # noqa: BLE001 —— 斷線了；重連後雲端會再送，那時直接補確認
            pass


class Closed(Exception):
    """雲端主動關閉；參數是關閉代碼。"""


CLOSE_REASONS = {4000: ('replaced', '另一個程式用同一把金鑰連線'), 4001: ('unauthorized', '這台的金鑰已被撤銷')}


# ───────── 多個機器人 ─────────

# 等一下就會好的錯；沒有 Slack 錯誤碼的（斷網之類）也算
PASSING = {'ratelimited', 'internal_error', 'fatal_error', 'service_unavailable', 'request_timeout'}


class SwitchedApp(Exception):
    """🔒 主要機器人的 token 換成了別的 App。照用的話，原本的頻道名單會整份變成新機器人的，所以先停下來問。"""

    def __init__(self, old, new, name, how):
        super().__init__(new)
        self.response = {'error': '主要機器人的 token 換成了另一個 Slack App（%s → %s %s）。要換過去，請自己跑：%s' % (old, name, new or '缺 users:read 權限，看不出是哪個', how)}


def split_channel(key):
    """本機的頻道名稱 → (App ID, 頻道 ID)。主要機器人的就是頻道 ID，App ID 是空字串；其他的是「App ID:頻道 ID」。"""
    app, _, cid = key.rpartition(':')
    return app, cid


def slack_error(e):
    resp = getattr(e, 'response', None)
    return (resp.get('error') if resp is not None and hasattr(resp, 'get') else None) or type(e).__name__


def identify(web):
    """這個 token 是哪個機器人。回傳（App ID, auth.test 的回答）。"""
    me = web.auth_test()
    return web.bots_info(bot=me['bot_id'])['bot']['app_id'], me


class Bot:
    def __init__(self, web, prefix, alone=False):
        self.web, self.prefix = web, prefix
        try:
            self.app, me = identify(web)
        except Exception as e:   # noqa: BLE001
            # 🔧 以前不需要 users:read 也能收信；只有一個機器人時照舊收，不因為更新就停掉
            if not alone or slack_error(e) != 'missing_scope':
                raise
            self.app, me = None, web.auth_test()
        self.user_id, self.name = me.get('user_id'), me.get('user')
        self.self_ids = {self.user_id, me.get('bot_id')} - {None}


class Bots:
    """這台電腦的所有機器人。對收信程式來說就像一個 Slack client：頻道用本機的名稱，這裡換成對的 token 與真的頻道 ID。

    🎯 頻道名稱帶著機器人，設定、去重、討論串、👀、回覆就都分得開，收信程式不必到處多傳一個參數。
    tokens：App ID → token；主要機器人的鍵是空字串，一定要有。client(token) 回傳 Slack client。
    cfg 記著上次的主要機器人（main_app、main_user）；how 是換成另一個時要跑的指令。
    """

    def __init__(self, tokens, client, log=print, cfg=None, how=''):
        self.problems, self.bots = [], {}
        for key in sorted(tokens):                       # 空字串排最前面
            try:
                bot = Bot(client(tokens[key]), key + ':' if key else '', len(tokens) == 1)
            except Exception as e:   # noqa: BLE001
                # 🔧 多加的那個不能用，不能連累其他機器人；等一下就會好的往外丟，整份重試
                if not key or getattr(e, 'response', None) is None or slack_error(e) in PASSING:
                    raise
                self.problems.append('機器人 %s 不能用（%s），先不收它的訊息' % (key, slack_error(e)))
                continue
            app, user = (cfg or {}).get('main_app'), (cfg or {}).get('main_user')
            # 看不出是哪個 App 時改比機器人的使用者 ID
            if not key and app and (bot.app != app if bot.app else bot.user_id != user):
                raise SwitchedApp(app, bot.app, bot.name, how)
            if key and bot.app != key or bot.app in self.apps:
                self.problems.append('機器人 %s 的 token 屬於 %s，沒有使用' % (key, bot.app))
                continue
            self.bots[key] = bot
        self.main = self.bots['']
        if not self.main.app:
            self.problems.append('機器人缺 users:read 權限，看不出是哪個 App；先照只有一個機器人的方式收信')
        for p in self.problems:
            log(p)

    @property
    def apps(self):
        """主要的排最前面：雲端把沒有前綴的頻道當成它的。"""
        return [b.app for b in self.bots.values() if b.app]

    def of(self, payload):
        """這則是給哪個機器人的；沒有它的 token 就回 None，不能用別的機器人回。"""
        app = payload.get('api_app_id')
        if ':' in str((payload.get('event') or {}).get('channel')):
            return None                        # 🔒 Slack 不會送這種頻道名稱；照收會寫到別的機器人的名單
        return self.main if not app or not self.main.app else next((b for b in self.bots.values() if b.app == app), None)

    def localize(self, bot, payload, managed):
        """把訊息與設定裡的頻道換成本機的名稱。"""
        event = payload.get('event') or {}
        payload = dict(payload, event=dict(event, channel=bot.prefix + str(event.get('channel') or '')))
        return payload, dict(managed, channel=bot.prefix + split_channel(managed['channel'])[1]) if managed else managed

    def mine(self, channels):
        """要跟雲端登記的頻道。🎯 名稱照本機的，主要機器人不帶前綴，雲端退回舊版時才看得懂。"""
        return [c for c in channels if split_channel(c)[0] in self.bots]

    def report(self, out):
        """給管理頁的狀態，附上有哪些機器人。"""
        out = dict(out, bot=self.main.name)
        if self.main.app:
            out['apps'] = [{'id': b.app, 'name': b.name} for b in self.bots.values()]
        return out

    def members(self, log=print):
        """各機器人看得到的成員合成一份。"""
        ours = set().union(*(b.self_ids for b in self.bots.values()))
        each = [Members(b.web, ours, log) for b in self.bots.values()]

        def people():
            got = [p for p in (m() for m in each) if p is not None]
            return list({p['id']: p for ps in got for p in ps}.values()) if got else None
        return people

    def rooms(self, log=print):
        """每個機器人在哪些頻道，給管理頁自動列出來。"""
        each = [(b.app, Rooms(b.web, log)) for b in self.bots.values() if b.app]
        return lambda: [dict(r, app=app) for app, r in ((app, rooms()) for app, rooms in each) if r]

    def __getattr__(self, name):
        # 🔒 只轉有指定頻道的呼叫；沒有頻道就分不出要用哪個機器人
        def call(channel, **kw):
            app, cid = split_channel(channel)
            return getattr(self.bots[app].web, name)(channel=cid, **kw)
        if name.startswith('_') or 'bots' not in self.__dict__:
            raise AttributeError(name)
        return call


# ───────── 兩台都要用的設定換算 ─────────

def local_config(managed, old=None, reply_policy=None):
    """管理頁的頻道設定 → 本機的格式。🔧 存一份在本機，回覆時才認得這個頻道；本機獨有的欄位照留。"""
    people = managed.get('people') or {}
    # 🔒 local_muted：只在這台暫停的人。管理頁的設定每則都會重寫 muted，寫在那裡會被蓋掉
    held = (old or {}).get('local_muted') or []
    out = dict(old or {}, name=managed['name'], inbox=managed['inbox'], enabled=managed.get('enabled', True), cloud=True,
               allow_from=[u for u, p in people.items() if p['state'] == 'on'],
               allow_from_names={u: p['name'] for u, p in people.items()},
               muted=[u for u, p in people.items() if p['state'] == 'mute' and u not in held] + held)
    if reply_policy:
        out.setdefault('reply_policy', reply_policy)
    return out


def own_channels(cfg):
    """這台自己登記的頻道（不含管理頁設定過的）。"""
    return {c: v for c, v in (cfg.get('channels') or {}).items() if not v.get('cloud')}


def report_channels(cfg):
    out = []
    for cid, v in own_channels(cfg).items():
        names = v.get('allow_from_names') or {}
        people = {u: {'name': names.get(u, u), 'state': 'on'} for u in v.get('allow_from') or []}
        people.update({u: {'name': names.get(u, u), 'state': 'mute'} for u in v.get('muted') or []})
        out.append({'channel': cid, 'name': v.get('name') or cid, 'inbox': v.get('inbox'), 'enabled': v.get('enabled', True),
                    'people': people})
    return out


def report_blocked(cfg):
    return {c: v['local_muted'] for c, v in (cfg.get('channels') or {}).items() if v.get('local_muted')}


def report_usage(cache, threshold):
    week = (cache or {}).get('seven_day') or {}
    return {'percent': week.get('used_percentage'), 'resets_at': week.get('resets_at'), 'threshold': threshold}


def open_counts(threads):
    """未結案討論串 → 每個頻道幾串。🔒 只報數字，內容留在本機。"""
    return dict(collections.Counter(t.get('channel') for t in threads.values() if t.get('channel')))


def session_key(sid):
    """session 在雲端的代號。🔒 session ID 只留在本機；同一個 session 重開後不變。"""
    return hashlib.sha256(('claude-hub session ' + sid).encode()).hexdigest()[:16]


class Rooms:
    """機器人在哪些頻道；一分鐘查一次。公開與私人頻道的權限是分開的，缺一個時另一種照樣列。"""

    KINDS = (('private_channel', 'groups:read'), ('public_channel', 'channels:read'))

    def __init__(self, web, log=print):
        self.web, self.log, self.got, self.again = web, log, None, 0

    def __call__(self):
        if time.time() < self.again:
            return self.got
        self.again = time.time() + 60
        found, missing = {}, []
        try:
            for kind, scope in self.KINDS:
                cursor = None
                while len(found) < 500:
                    try:
                        r = self.web.users_conversations(types=kind, exclude_archived=True, limit=200, cursor=cursor)
                    except Exception as e:   # noqa: BLE001
                        if slack_error(e) != 'missing_scope':
                            raise
                        missing.append(scope)
                        break
                    found.update({c['id']: c.get('name') or c['id'] for c in r.get('channels') or []})
                    cursor = (r.get('response_metadata') or {}).get('next_cursor')
                    if not cursor:
                        break
            if missing:
                self.again = time.time() + 600           # 要人去 Slack 加權限，不用一直問
            self.got = {'missing': missing, 'list': [{'channel': c, 'name': n} for c, n in sorted(found.items())]}
        except Exception as e:   # noqa: BLE001 —— 限流或斷網：沿用上一份，頻道才不會忽然消失
            self.log('讀不到機器人的頻道：%s' % slack_error(e))
        return self.got


class Members:
    """Slack 工作區的成員，給管理頁挑名單用；六小時才重查一次。"""

    def __init__(self, web, self_ids, log=print):
        self.web, self.self_ids, self.log = web, self_ids, log
        self.people, self.again = None, 0

    def __call__(self):
        if time.time() >= self.again:
            self.again = time.time() + 600           # 失敗的話十分鐘後再試
            try:
                found, cursor = [], None
                while len(found) < 500:
                    r = self.web.users_list(limit=200, cursor=cursor)
                    for u in r.get('members') or []:
                        if not u.get('deleted') and u['id'] != 'USLACKBOT' and u['id'] not in self.self_ids:
                            p = u.get('profile') or {}
                            found.append({'id': u['id'], 'name': p.get('real_name') or p.get('display_name') or u.get('name') or u['id']})
                    cursor = (r.get('response_metadata') or {}).get('next_cursor')
                    if not cursor:
                        break
                self.people, self.again = found, time.time() + 6 * 3600
            except Exception as e:   # noqa: BLE001
                self.log('讀不到 Slack 成員：%s' % type(e).__name__)
        return self.people


# ───────── AI 用的指令：claude-hub board ─────────

BOARD_HELP = """管理頁的內容，用指令看與改（給 AI 用；人用管理頁比較方便）
  board                                          看 session、頻道、等著同意的修改；加 --json 是完整資料
  board assign <頻道> <session> [--on <電腦>]     把 session 指定給頻道；session 寫名稱、代號，或 here（這個 session）
  board on|off <頻道>                            開關頻道
  board pause|resume <電腦>                      暫停或恢復一台電腦收信
  board limit <百分比> [--on <電腦>]              一台電腦的週用量上限，沒寫就是這台
只能提出，要使用者在管理頁按同意：
  board propose <頻道> [--allow 人] [--mute 人] [--drop 人] [--session <session> [--on <電腦>]] [--remove] [--why "原因"]
  把頻道換到另一台電腦也會變成提出。人寫名字或 Slack 使用者 ID，可以重複給。"""


def board_call(url, key, body):
    """url 是連線網址（wss://…/connect）；同一個雲端的 /board。"""
    target = check_url(url).replace('ws', 'http', 1)[:-len('connect')] + 'board'
    req = urllib.request.Request(target, json.dumps(body).encode(),
                                 {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json', 'User-Agent': 'claude-hub'})
    try:
        with NO_REDIRECT.open(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 422:
            return json.loads(e.read())
        raise ValueError({401: '雲端不認得這台的金鑰', 404: '雲端還是舊版，沒有這個功能'}.get(e.code, '雲端回應 %s' % e.code))
    except OSError as e:
        raise ValueError('連不上雲端：%s' % type(e).__name__)


def choose(what, text, rows, *names):
    """用代號或名稱找一個；找不到或不只一個就說清楚，不要猜。"""
    text = (text or '').strip()
    hits = [r for r in rows if text and text in [str(r.get(n)) for n in names]]
    if len(hits) == 1:
        return hits[0]
    have = '、'.join('%s（%s）' % (r.get(names[-1]), r.get(names[0])) for r in (hits or rows)[:30]) or '沒有'
    raise ValueError('%s「%s」%s：%s' % (what, text, '不只一個，改用括號裡的代號' if hits else '找不到，目前有', have))


def board_sessions(state):
    out = []
    for m in state['machines']:
        shown = m.get('label') or m['name']
        if m.get('sessions') is None:                    # 舊版電腦只報收件匣
            out += [{'id': b['name'], 'name': b.get('session') or b['label'], 'machine': m['name'], 'on': shown, 'pick': {'inbox': b['name']}} for b in m['inboxes']]
        else:
            out += [{'id': s['key'], 'name': s['name'], 'machine': m['name'], 'on': shown, 'ready': s['ready'], 'pick': {'session': s['key']}} for s in m['sessions']]
    return out


def board_text(state):
    names = {m['name']: m.get('label') or m['name'] for m in state['machines']}
    boxes = {(m['name'], b['name']): b.get('session') or b['label'] for m in state['machines'] for b in m['inboxes']}
    out = ['頻道：']
    for c in state['channels']:
        on = [p['name'] for p in c['people'].values() if p['state'] == 'on']
        out.append('  #%s（%s）%s → %s：%s｜可以 @：%s' % (c['name'], c['channel'], '' if c['enabled'] else '［關著］', names.get(c['machine'], c['machine']),
                                                boxes.get((c['machine'], c['inbox']), c['inbox']), '、'.join(on)))
    out += ['  #%s（%s）還沒設定' % (r['name'], r['channel']) for r in state['rooms']]
    out.append('session：')
    out += ['  %s（%s）在 %s%s' % (s['name'], s['id'], s['on'], '' if s.get('ready', True) else '｜先在那個 session 傳一句話才能指定') for s in board_sessions(state)]
    if state['proposals']:
        out.append('等使用者在管理頁同意：%d 項' % len(state['proposals']))
    return '\n'.join(out)


def board(args, url, key, say, here=None):
    """回傳結束代碼。here 是目前這個 session 的 ID。"""
    args = list(args)
    flags = {f: [] for f in ('--allow', '--mute', '--drop', '--session', '--on', '--why')}
    rest, remove, raw = [], False, False
    while args:
        a = args.pop(0)
        if a in flags:
            if not args:
                raise ValueError('%s 後面要寫內容' % a)
            flags[a].append(args.pop(0))
        elif a in ('--remove', '--json'):
            remove, raw = remove or a == '--remove', raw or a == '--json'
        elif a.startswith('--'):
            raise ValueError('不認得 %s\n%s' % (a, BOARD_HELP))
        else:
            rest.append(a)
    cmd, rest = (rest[0], rest[1:]) if rest else ('list', [])
    if (cmd, len(rest)) not in (('list', 0), ('assign', 2), ('on', 1), ('off', 1), ('pause', 1), ('resume', 1), ('limit', 1), ('propose', 1)):
        raise ValueError(BOARD_HELP)
    state = board_call(url, key, {'do': 'list'})
    if cmd == 'list':
        say(json.dumps(state, ensure_ascii=False, indent=1) if raw else board_text(state))
        return 0

    def machine(text):
        return choose('電腦', text, [dict(m, label=m.get('label') or m['name']) for m in state['machines']], 'name', 'label')['name']

    def session(text):
        rows = board_sessions(state)
        if flags['--on']:
            on = machine(flags['--on'][-1])
            rows = [s for s in rows if s['machine'] == on]
        if text == 'here':
            if not here:
                raise ValueError('here 只能在 Claude 的 session 裡用')
            text = session_key(here)
        s = choose('session', text, rows, 'id', 'name')
        return dict(s['pick'], machine=s['machine'])

    if cmd in ('pause', 'resume'):
        body = {'do': 'pause', 'machine': machine(rest[0]), 'paused': cmd == 'pause'}
    elif cmd == 'limit':
        body = {'do': 'limit', 'percent': int(rest[0]) if rest[0].isdigit() else 0}
        if flags['--on']:
            body['machine'] = machine(flags['--on'][-1])
    else:
        chan = choose('頻道', rest[0].lstrip('#'), state['channels'] + (state['rooms'] if cmd == 'propose' else []), 'channel', 'name')['channel']
        body = {'do': {'on': 'enable', 'off': 'enable'}.get(cmd, cmd), 'channel': chan}
        if cmd in ('on', 'off'):
            body['enabled'] = cmd == 'on'
        elif cmd == 'assign':
            body.update(session(rest[1]))
        else:
            people = {choose('人', who, state['people'], 'id', 'name')['id']: to
                      for flag, to in (('--allow', 'on'), ('--mute', 'mute'), ('--drop', 'off')) for who in flags[flag]}
            body.update(people=people, remove=remove, why=' '.join(flags['--why']))
            if flags['--session']:
                body.update(session(flags['--session'][-1]))
    got = board_call(url, key, body)
    if not got.get('ok'):
        raise ValueError(got.get('error') or '雲端沒有接受')
    say('已提出，等使用者在管理頁按同意才會生效' if got.get('proposed') else '完成')
    return 0
