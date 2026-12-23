"""雲端分流的連線程式，Mac 與 Windows 共用同一份（Python 3.9 以上，需要 websocket-client）。

只負責三件事：主動連到雲端、把 Slack 的原始 payload 交給 handle()、處理成功才向雲端確認收下。
名單、用量上限、👀、回覆都留在各台原本的收件程式。
"""
import collections
import hashlib
import json
import queue
import random
import secrets
import threading
import time
from urllib.parse import urlsplit

PING_EVERY = 30
DEAD_AFTER = 75          # 這麼久沒收到任何東西就當作斷線
READY_WITHIN = 20        # 報到後這麼久沒得到回應就重連
MAX_BACKOFF = 60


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


class CloudLink:
    """handle(payload) 回傳 True 才會確認收下；回傳 False 或出錯，雲端會再送一次。

    channels() 回傳這台要收的頻道 ID；名單有變，下一次心跳就會告訴雲端。
    on_status(狀態, 說明) 的狀態：connected、disconnected、unauthorized（金鑰不對或被撤銷）、replaced。
    """

    def __init__(self, url, key, channels, handle, log=print, on_status=lambda status, detail: None):
        self.url, self.key = check_url(url), key
        self.channels, self.handle, self._log, self.on_status = channels, handle, log, on_status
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
                         for f, n in ((self._work, 'work'), (self._connect_forever, 'link'))]
        for t in self._threads:
            t.start()

    def stop(self, timeout=5):
        """先讓手上那則做完並確認收下，再斷線，免得下次重做。"""
        self._quit.set()
        self._jobs.put(None)
        for t in self._threads[:1]:
            t.join(timeout)
        self._stop.set()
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
        ws.send(json.dumps({'type': 'hello', 'channels': self._sent_channels}))

    def _receive(self, ws, msg):
        if msg.get('type') == 'ready':
            self._waiting, self._store = None, msg.get('store')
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
                self._jobs.put((key, msg['payload']))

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
            key, payload = job
            try:
                ok = self.handle(payload) is True
            except BaseException as e:   # noqa: BLE001 —— 一則出錯（含 SystemExit）不能讓後面的都停住
                self.log('處理失敗：%s' % type(e).__name__)
                ok = False
            with self._lock:
                self._busy.discard(key)
                if ok:
                    self._done.append(key)
            if ok:
                self._ack(key)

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
