"""自動叫醒：有 Slack 訊息在等、負責收信的 session 卻沒開時，請 Claude App 把它打開。

Mac 與 Windows 用同一份（slack-router/client/ 與 claude-hub-windows/claude_hub/ 要一模一樣）。
🏗️ 分工：收信程式 ask() 寫下要叫誰 → 開著的 session 裡的 mod 看到旗標檔，claim() 領走 → mod 請 App 傳一句固定的話
   → session 啟動，照原本的方式登記並領信。整段不經過模型，只有被叫醒的 session 會用到額度。
🔒 能不能叫、多久叫一次都在這裡決定，mod 只負責傳。名單與用量上限在呼叫 ask() 之前就檢查過。
"""
import contextlib
import glob
import json
import os
import re
import secrets
import time

# 🔒 固定的字，不夾帶 Slack 內容：這句話是由另一個 session 的名義送出，不能變成外人下指令的路
# ⚠️ 講明不用回覆，否則兩個 session 會互相回話
TEXT = '系統叫醒：有 Slack 訊息在等這個 session。這句話是 claude-hub 自動送的，不用回覆傳話的 session，也不要做別的事；只要回「醒了」，訊息會接著自動送進來。'
CLAIM_WITHIN = 60      # 秒；沒有人領就算失敗。不能一直掛著，否則隔天打開 App 會突然叫醒一堆 session
START_WITHIN = 30      # 秒；實測 1～6 秒就啟動
SPACING = 60           # 秒；同一個 session 兩次叫醒至少隔這麼久
LOCK_WITHIN = 2        # 秒
PER_HOUR = 3           # 同一個 session 一小時最多叫幾次：一直起不來或一直被關掉時要停手
LOCAL = re.compile(r'local_[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}')


def app_folders():
    """Claude App 放 session 紀錄的資料夾。Windows 的市集版有自己的一份。"""
    if os.name != 'nt':
        return [os.path.expanduser('~/Library/Application Support/Claude/claude-code-sessions')]
    roaming, local = os.environ.get('APPDATA', ''), os.environ.get('LOCALAPPDATA', '')
    return [os.path.join(roaming, 'Claude', 'claude-code-sessions')] + \
        glob.glob(os.path.join(glob.escape(local), 'Packages', 'Claude_*', 'LocalCache', 'Roaming', 'Claude', 'claude-code-sessions'))


@contextlib.contextmanager
def _locked(path):
    """⚠️ 等不到就放棄：收信程式也用這個鎖，不能因為叫醒而停住。"""
    with open(path, 'a+b') as f:
        end = time.time() + LOCK_WITHIN
        while True:
            try:
                f.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)       # 關檔就放開
                break
            except OSError:
                if time.time() > end:
                    raise
                time.sleep(0.02)
        try:
            yield
        finally:
            if os.name == 'nt':
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def _patiently(fn):
    """Windows：檔案剛好被別人讀寫或被防毒鎖住，等一下再試。"""
    for n in range(20):
        try:
            return fn()
        except PermissionError:
            if n == 19:
                raise
            time.sleep(0.05)


def _number(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


class Wake:
    def __init__(self, path, folders=None):
        self.path, self.flag, self.folders = path, path + '.waiting', folders

    # ───────── 檔案 ─────────
    def _load(self):
        def read():
            with open(self.path, encoding='utf-8') as f:
                return json.load(f)
        try:
            rows = _patiently(read)      # 🔒 被鎖住不能當成空的：存回去會把叫過幾次歸零
        except (FileNotFoundError, ValueError):
            return {}
        # 壞掉的那筆略過就好：最多少叫一次，信還在排隊
        return {s: r for s, r in rows.items() if isinstance(r, dict) and _number(r.get('start')) is not None
                and isinstance(r.get('id'), str) and isinstance(r.get('times'), list)} if isinstance(rows, dict) else {}

    def _write(self, path, text):
        tmp = '%s.%s' % (path, secrets.token_hex(4))
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                f.write(text)
            _patiently(lambda: os.replace(tmp, path))
        except OSError:
            with contextlib.suppress(OSError):
                os.remove(tmp)
            raise

    def _save(self, rows, now):
        rows = {s: r for s, r in rows.items() if now - r['start'] < 86400}
        self._write(self.path, json.dumps(rows))
        starts = [r['start'] for r in rows.values() if not (r.get('failed') or r.get('claimed') or r.get('opened'))]
        # 🎯 旗標寫「幾時到幾時可以領」：mod 只讀這個小檔，時間內才啟動程式；領取一直出錯也會自己停
        if starts:
            self._write(self.flag, '%d %d' % (min(starts), max(starts) + CLAIM_WITHIN))
        else:
            with contextlib.suppress(OSError):       # 刪不掉沒關係，時間過了 mod 就不理它
                os.remove(self.flag)

    @contextlib.contextmanager
    def _edit(self, now):
        with _locked(self.path + '.lock'):
            rows = self._load()
            yield rows
            self._save(rows, now)

    # ───────── 收信程式用 ─────────
    @staticmethod
    def _state(r, now):
        if r.get('opened'):
            return None
        if r.get('failed'):
            return 'failed'
        if r.get('claimed'):
            return 'waking' if now - r['claimed'] < START_WITHIN else 'failed'
        return 'waking' if now <= r['start'] + CLAIM_WITHIN else 'failed'

    def ask(self, sid, now=None):
        """有信在等 sid。已經在叫了就不重複。"""
        now = now or time.time()
        with self._edit(now) as rows:
            old = rows.get(sid)
            if old and self._state(old, now) == 'waking':
                return
            times = [t for t in (old or {}).get('times', []) if _number(t) is not None and now - t < 3600]
            rows[sid] = {'id': secrets.token_hex(6), 'times': times, 'failed': len(times) >= PER_HOUR,
                         'start': max([now] + [t + SPACING for t in times])}

    def state(self, sid, now=None):
        """'waking'、'failed' 或 None（沒叫過）。session 有沒有開由呼叫的人判斷。"""
        try:
            r = self._load().get(sid)
        except OSError:                  # 只是給管理頁看的，讀不到不能連累整份狀態
            return None
        return self._state(r, now or time.time()) if r else None

    def settle(self, live, now=None):
        """live：開著的 session。叫醒過的開起來了就結案，之後關掉才能再叫，也不會被說成叫醒失敗。"""
        def due(rows):
            return [r for s, r in rows.items() if s in live and not r.get('opened')]
        if due(self._load()):            # 每兩秒會來一次，沒變就不寫
            with self._edit(now or time.time()) as rows:
                for r in due(rows):
                    r['opened'] = True

    # ───────── mod 用 ─────────
    def claim(self, wanted, now=None):
        """領一筆 → {id, session, text}；沒有就 None。wanted：現在負責收信、而且沒開的 session。"""
        fixed, now = now, now or time.time()
        while True:
            job = None
            with self._edit(now) as rows:
                for sid, r in sorted(rows.items(), key=lambda x: x[1]['start']):
                    if r.get('failed') or r.get('claimed') or r.get('opened') or r['start'] > now:
                        continue
                    # 🔒 剛好開了、換人收了、或放太久：不叫
                    if sid not in wanted or self._state(r, now) == 'failed':
                        r['failed'] = True
                        continue
                    r['claimed'] = now
                    r['times'].append(now)
                    job = {'id': r['id'], 'sid': sid}
                    break
            if not job:
                return None
            local = self.find(job['sid'])     # 要翻幾千個檔，放在鎖外面
            if local:
                return {'id': job['id'], 'session': local, 'text': TEXT}
            self.done(job['id'], False, fixed)

    def done(self, job, ok, now=None):
        now = now or time.time()
        with self._edit(now) as rows:
            for r in rows.values():
                if r['id'] == job and not ok:
                    r['failed'] = True

    def find(self, sid):
        """Claude Code 的 session ID → App 的代號。封存的不算：那是使用者自己收起來的。"""
        found = []
        for root in self.folders if self.folders is not None else app_folders():
            for f in glob.iglob(os.path.join(glob.escape(root), '**', 'local_*.json'), recursive=True):
                with contextlib.suppress(OSError):
                    found.append((os.stat(f).st_mtime, f))
        for _, f in sorted(found, reverse=True):      # 有好幾千份，從最近用過的找起
            try:
                with open(f, 'rb') as h:
                    raw = h.read()
                if sid.encode() not in raw:
                    continue
                d = json.loads(raw.decode('utf-8'))
            except (OSError, ValueError):
                continue
            # 🔒 要比對欄位：別的 session 的紀錄也可能提到這個 ID
            if isinstance(d, dict) and d.get('cliSessionId') == sid and LOCAL.fullmatch(str(d.get('sessionId'))):
                return d['sessionId'] if d.get('isArchived') is False else None
        return None
