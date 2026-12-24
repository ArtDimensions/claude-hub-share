"""收件匣：把信送進「目前的收件 session」，送不到就排隊，等 session 開起來再送。

🏗️ 對應 Mac 版的 ~/.workbench-channel/wb_channel.py。Mac 版一個收件匣一支常駐程式；
   Windows 版全部收在同一支常駐程式裡，加收件匣不用多登記開機項目。

🎯 投遞方式：每個 Claude Code session 有自己的收訊口與通行碼（環境變數 CLAUDE_CODE_MESSAGING_SOCKET／_TOKEN），
   重開就會換。SessionStart hook 每次開機把「session ID → 通行碼」登記進來；
   送信時再用 session ID 去 ~/.claude/sessions/<pid>.json 查當下的收訊口。
🎯 只認 session ID、不認資料夾：同一個資料夾可能同時開好幾個 session，只有「目前收件的那一個」會收到。
"""
import contextlib
import glob
import os
import re
import threading
import time

from . import osdep, store, wake
from .cloud_link import session_key

MAX_TEXT = 200000
BATCH_CHARS = 150000       # 多則待送合併成一則，避免觸發 Claude Code 的爆量限制
NAME_RE = re.compile(r'^[a-z0-9_-]{1,32}$')


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def registry_entry(sid):
    """session ID 目前活著的登記卡。同一個 ID 可能留有舊行程的卡，只取還活著的。"""
    best = None
    for f in glob.glob(os.path.join(glob.escape(osdep.claude_dir()), 'sessions', '*.json')):
        try:
            d = store.load_json(f, None)
        except OSError:
            continue
        if not isinstance(d, dict) or d.get('sessionId') != sid or not osdep.pid_alive(d.get('pid')):
            continue
        if best is None or (d.get('updatedAt') or 0) > (best.get('updatedAt') or 0):
            best = d
    return best


def live_sessions(cache={}):   # noqa: B006 —— 故意共用：沒變過的登記卡不用重讀，每兩秒會跑一次
    """開著的 session：session ID → 登記卡。只算人在用的，背景跑一次就結束的不算。"""
    seen, out = {}, {}
    for f in glob.glob(os.path.join(glob.escape(osdep.claude_dir()), 'sessions', '*.json')):
        try:
            stamp = os.stat(f).st_mtime_ns
            old = cache.get(f)
            seen[f] = old if old and old[0] == stamp else (stamp, store.load_json(f, None, 0))
        except OSError:
            continue
        d = seen[f][1]
        # 登記卡是 Claude Code 寫的，格式哪天變了就略過那張，不能連累別的
        text = lambda k: isinstance(d.get(k), str) and d[k]   # noqa: B023,E731
        if not isinstance(d, dict) or not text('sessionId') or not text('messagingSocketPath') or d.get('kind', 'interactive') != 'interactive':
            continue
        when = lambda c: c.get('updatedAt') if isinstance(c.get('updatedAt'), (int, float)) else 0   # noqa: E731
        best = out.get(d['sessionId'])
        if (best is None or when(d) > when(best)) and osdep.pid_alive(d.get('pid')):
            out[d['sessionId']] = d
    cache.clear()
    cache.update(seen)
    return out


def waker():
    """自動叫醒的規則與紀錄（wake.py，與 Mac 同一份）。"""
    return wake.Wake(store.path('wake.json'))


def sleeping():
    """負責收信、但沒開著的 session。🔒 只有這些可以叫醒。"""
    reg = store.registry()
    return {store.current_session(store.inbox(n, reg)) for n in reg['inboxes']} - {None} - set(live_sessions())


def wake_receiver(name):
    """剛有信進了這個收件匣；收信的 session 沒開就請 App 打開它。"""
    sid = store.current_session(store.inbox(name))
    if sid in sleeping():
        waker().ask(sid)


def wake_state(sid):
    """'waking'、'failed' 或 None（開著，或沒叫過）。"""
    return waker().state(sid) if sid and sid not in live_sessions() else None


class Inbox:
    def __init__(self, name, box, owner='使用者'):
        self.name, self.owner = name, owner
        self.box = dict(box, name=name, home=store.path('data', name))
        # 🔧 不指定 mode：新版 Python 在 Windows 會把 0o700 變成特殊權限，曾用系統管理員裝過的話，一般權限會讀不到
        os.makedirs(self.box['home'], exist_ok=True)
        self.tokens = store.load_json(self._p('tokens.json'), {}) or {}
        self.current = store.current_session(self.box)
        self.msgs, self.delivered = {}, set()
        try:
            with open(self._p('mailbox.jsonl'), encoding='utf-8', errors='replace') as f:
                for line in f:
                    try:
                        e = store.json.loads(line)
                    except ValueError:
                        continue
                    if e.get('kind') == 'msg':
                        self.msgs[e['id']] = e
                    elif e.get('kind') == 'delivered':
                        self.delivered.update(e.get('ids', []))
        except FileNotFoundError:
            pass
        # 🔧 已送達的內容不用留在記憶體；檔案裡仍有完整紀錄
        self.msgs = {k: v for k, v in self.msgs.items() if k not in self.delivered}
        self.last_reason = None
        self.stuck = None      # (PendingWrite, 那批信的 ID)：寫到一半卡住的投遞
        self.pending_write = None

    def _p(self, name):
        return os.path.join(self.box['home'], name)

    def pending(self):
        return sorted(self.msgs.values(), key=lambda m: m['at'])

    # ───────── session 登記與交接 ─────────
    def register(self, sid, token, sock, cwd, source):
        if not (sid and token and sock):
            raise ValueError('登記需要 session ID、通行碼、收訊位址')
        self.tokens[sid] = {'token': token, 'socket': sock, 'cwd': cwd, 'source': source, 'at': now(),
                            'at_epoch': time.time()}
        self._prune()
        store.save_json(self._p('tokens.json'), self.tokens)
        store.log('[%s] register %s source=%s' % (self.name, sid, source))
        # 🎯 還沒有人收件時，第一個登記的 session 直接接手；已經有人就不搶，要換人只能明確跑 handover
        if not self.current:
            self.handover(sid)
        elif sid == self.current:
            self.flush()

    def _prune(self):
        cutoff = time.time() - 7 * 86400
        for sid in list(self.tokens):
            if sid != self.current and self.tokens[sid].get('at_epoch', 0) < cutoff and registry_entry(sid) is None:
                del self.tokens[sid]

    def handover(self, sid):
        if sid not in self.tokens:
            raise ValueError('這個 session 還沒登記（SessionStart hook 沒跑？在那個 session 裡跑一次 claude-hub handover）')
        old, self.current = self.current, sid
        store.save_json(self._p('current.json'), {'sessionId': sid, 'at': now(), 'previous': old})
        store.log('[%s] handover %s → %s' % (self.name, old, sid))
        if old and old != sid:
            self.send_to(old, '[claude-hub] 收件匣 %s 已交接給 session %s，本 session 不再收到來信。不用回覆這則。'
                         % (self.name, sid))
        return old, self.flush()

    def resolve(self, sid):
        """→ (位址, 通行碼, 登記卡, None) 或 (None, None, 登記卡, 送不到的原因)。"""
        if not sid:
            return None, None, None, '還沒有收件 session'
        entry = registry_entry(sid)
        if entry is None:
            return None, None, None, 'session 目前沒在跑'
        sock, tok = entry.get('messagingSocketPath'), self.tokens.get(sid)
        if not sock:
            return None, None, entry, '登記卡上沒有收訊位址'
        if not tok:
            return None, None, entry, '這個 session 沒登記過通行碼（SessionStart hook 沒跑？）'
        # 🔒 session 重開後收訊口會換；還沒重新登記前，舊通行碼會被當成陌生人的信扣住而遺失，所以寧可等
        if tok.get('socket') != sock:
            return None, None, entry, '通行碼是舊的（session 重開後還沒重新登記）'
        return sock, tok['token'], entry, None

    def send_to(self, sid, text):
        sock, tok, _, reason = self.resolve(sid)
        if reason:
            return reason
        self.pending_write = None
        try:
            osdep.post_to_session(sock, tok, text)
        except OSError as e:
            self.pending_write = e if isinstance(e, osdep.PendingWrite) else None
            return '連不上 session 的收訊位址：%s' % e
        return None

    # ───────── 信件 ─────────
    def add(self, sender, text):
        if not NAME_RE.match(sender or ''):
            raise ValueError('寄件者名稱只能是小寫英數、底線、連字號，1～32 字')
        text = (text or '').strip()
        if not text:
            raise ValueError('內容是空的')
        if len(text) > MAX_TEXT:
            raise ValueError('內容超過 %d 字' % MAX_TEXT)
        m = {'kind': 'msg', 'id': 'm-%s-%s' % (time.strftime('%Y%m%d-%H%M%S'), os.urandom(3).hex()),
             'from': sender, 'text': text, 'at': now()}
        store.append_jsonl(self._p('mailbox.jsonl'), m)
        self.msgs[m['id']] = m
        return m

    def render(self, msgs):
        head = '[claude-hub／%s] 本機收件匣送來 %d 則（不是%s在對話框打的字）' % (self.name, len(msgs), self.owner)
        return '\n\n'.join([head] + ['──── #%s｜來自 %s｜%s ────\n%s' % (m['id'], m['from'], m['at'][11:16], m['text'])
                                     for m in msgs])

    def flush(self):
        """把待送的信送進收件 session。→ None 表示沒有待送或已送出；字串是送不到的原因。"""
        # 🔒 上一批還卡在管道裡時不能重送，否則 Claude 會收到好幾份；等它有結果再說
        if self.stuck:
            write, ids = self.stuck
            if write.thread.is_alive() and not write.state['written']:
                return str(write)
            self.stuck = None
            if write.state['written']:
                self.mark_delivered(ids)
        pend = self.pending()
        if not pend:
            return None
        batch, size = [], 0
        for m in pend:
            if batch and size + len(m['text']) > BATCH_CHARS:
                break
            batch.append(m)
            size += len(m['text'])
        reason = self.send_to(self.current, self.render(batch))
        if reason:
            if self.pending_write:
                self.stuck = (self.pending_write, [m['id'] for m in batch])
            if reason != self.last_reason:
                store.log('[%s] 待送 %d：%s' % (self.name, len(pend), reason))
                self.last_reason = reason
            return reason
        self.mark_delivered([m['id'] for m in batch])
        return None

    def mark_delivered(self, ids):
        # 🔧 先改記憶體再寫檔：寫檔失敗時最多是重啟後重送一次，不會在這次執行裡每兩秒重送
        self.delivered.update(ids)
        for i in ids:
            self.msgs.pop(i, None)
        self.last_reason = None
        try:
            store.append_jsonl(self._p('mailbox.jsonl'), {'kind': 'delivered', 'ids': ids, 'to': self.current, 'at': now()})
        except OSError as e:
            store.log('[%s] 送達紀錄寫不進去：%s' % (self.name, e))
        store.log('[%s] delivered %s → %s' % (self.name, ','.join(ids), self.current))

    def send(self, sender, text):
        m = self.add(sender, text)
        reason = self.flush()
        return {'ok': True, 'id': m['id'], 'delivered': m['id'] in self.delivered, 'heldBecause': reason}

    def status(self):
        _, _, entry, reason = self.resolve(self.current)
        return {'ok': True, 'current': self.current, 'currentName': (entry or {}).get('name'),
                'key': session_key(self.current) if self.current else None, 'reachable': reason is None, 'reason': reason, 'pending': len(self.msgs),
                'wake': wake_state(self.current)}


class Hub:
    """所有收件匣。登記表一改就自動重讀，加收件匣不用重啟。"""

    def __init__(self):
        self.lock = threading.RLock()   # 🔧 Slack 執行緒與主迴圈都會進來
        self.boxes, self.stamp = {}, None
        self.stopping = False
        self.lobby = store.load_json(store.SESSIONS(), {}) or {}
        self.on_change, self.last_seen = lambda: None, None     # session 開了、關了、改名時叫一聲
        self.reload()

    def reload(self):
        try:
            stamp = os.stat(store.INBOXES()).st_mtime_ns
        except OSError:
            stamp = 0
        if stamp == self.stamp:
            return
        try:
            reg = store.registry()['inboxes']
        except (SystemExit, OSError) as e:   # 改到一半存檔：沿用原本的，下一輪再讀
            store.log('登記表讀不到，沿用原本的：%s' % e)
            return
        owner = (store.load_json(store.SLACK(), {}) or {}).get('owner_name') or '使用者'
        with self.lock:
            for name, box in reg.items():
                if name not in self.boxes:
                    self.boxes[name] = Inbox(name, box, owner)
            for name in [n for n in self.boxes if n not in reg]:
                del self.boxes[name]
            self.stamp = stamp

    def box(self, name):
        self.reload()
        if name not in self.boxes:
            raise ValueError('沒有收件匣「%s」' % name)
        return self.boxes[name]

    def send(self, name, sender, text):
        with self.lock:
            return self.box(name).send(sender, text)

    def handle(self, req):
        with self.lock:
            return self._handle(req)

    def _handle(self, req):
        cmd = req.get('cmd')
        if cmd == 'stop':
            self.stopping = True
            return {'ok': True}
        if cmd == 'hello':
            return {'ok': True, 'pid': os.getpid(), 'inboxes': sorted(self.boxes)}
        if cmd == 'seen':
            self.remember(req)
            return {'ok': True}
        if cmd == 'register':
            return self._register(req)
        box = self.box(req.get('inbox'))
        if cmd == 'send':
            return box.send(req.get('from'), req.get('text'))
        if cmd == 'status':
            return box.status()
        if cmd in ('ping', 'handover') and req.get('token'):
            box.register(req.get('sessionId'), req.get('token'), req.get('socket'), req.get('cwd'), req.get('source'))
        if cmd == 'handover':
            old, reason = box.handover(req.get('sessionId'))
            return {'ok': True, 'previous': old, 'heldBecause': reason, 'pending': len(box.msgs)}
        if cmd == 'ping':
            reason = box.send_to(req.get('sessionId'), '[claude-hub 測試] 這則是從本機收件匣送進來的測試訊息。看到就代表投遞成功，不用回覆。')
            return {'ok': reason is None, 'error': reason}
        raise ValueError('不認得的指令：%s' % cmd)

    def _register(self, req):
        """inbox＝資料夾對應的收件匣（可能沒有）；also＝這個 session 本來就在收的。一個出錯不影響其他的。
        🔒 also 只更新通行碼：現在不是它在收的一律跳過，不會因此接手。"""
        try:
            self.remember(req)
        except Exception as e:   # noqa: BLE001 —— 管理頁暫時指定不到而已，不能擋住收件匣登記
            store.log('記不住 session 通行碼：%r' % e)
        folder, sid, problems = req.get('inbox'), req.get('sessionId'), []
        for name in dict.fromkeys(([folder] if folder else []) + list(req.get('also') or [])):
            try:
                box = self.box(name)
                if name == folder or box.current == sid:
                    box.register(sid, req.get('token'), req.get('socket'), req.get('cwd'), req.get('source'))
            except Exception as e:   # noqa: BLE001
                store.log('[%s] 登記失敗：%s' % (name, e))
                problems.append('%s：%s' % (name, e))
        return {'ok': not problems, 'error': '；'.join(problems) or None}

    # ───────── 管理頁要看、要指定的 session ─────────
    def remember(self, req):
        """記下這個 session 的通行碼，之後從管理頁指定時才送得進去。"""
        sid, token, sock = req.get('sessionId'), req.get('token'), req.get('socket')
        if not (sid and token and sock):
            return
        old = self.lobby.get(sid) or {}
        if (old.get('token'), old.get('socket')) == (token, sock):
            return
        self.lobby[sid] = {'token': token, 'socket': sock, 'cwd': req.get('cwd'), 'at_epoch': time.time()}
        live = live_sessions()
        for s in [s for s, t in self.lobby.items() if s != sid and s not in live and time.time() - t.get('at_epoch', 0) > 86400]:
            del self.lobby[s]
        store.save_json(store.SESSIONS(), self.lobby)
        self.on_change()

    def _pass(self, sid, entry):
        """送得進這個 session 的通行碼；收訊口換過就不算（見 Inbox.resolve）。"""
        for t in [self.lobby.get(sid)] + [b.tokens.get(sid) for b in self.boxes.values()]:
            if t and t.get('socket') == entry.get('messagingSocketPath'):
                return t
        return None

    def sessions(self):
        """給管理頁的清單。🔒 只有代號、名稱、能不能指定；不含 session ID、路徑與內容。"""
        with self.lock:
            return sorted(({'key': session_key(sid), 'name': str(d.get('name') or '沒有名字'), 'ready': self._pass(sid, d) is not None}
                           for sid, d in live_sessions().items()), key=lambda s: (s['name'], s['key']))

    def receive(self, key):
        """管理頁把這個 session 指定給頻道 → 它用的收件匣名稱。

        🎯 已經在收某個收件匣就沿用；沒有就建一個只屬於它的，不去換掉資料夾收件匣的人：
           那個收件匣可能還有別的頻道，使用者只想動一個頻道。不綁資料夾，session 重開時靠 session ID 接回來。
        """
        with self.lock:
            self.reload()
            sid, entry = next(((s, d) for s, d in live_sessions().items() if session_key(s) == key), (None, None))
            if not sid:
                raise ValueError('這個 session 剛剛關掉了')
            tok = self._pass(sid, entry)
            if not tok:
                raise ValueError('這個 session 還沒登記，先在那裡傳一句話')
            name = next((n for n in sorted(self.boxes) if self.boxes[n].current == sid), None)
            if not name:
                with osdep.file_lock(store.INBOXES() + '.lock'):
                    reg = store.registry()
                    base = name = 's-' + key[:8]
                    n = 1
                    # 已經交接給別人，或移除過、資料夾還在（裡面可能有沒送的舊信）：換一個名字
                    while name in reg['inboxes'] or os.path.exists(store.path('data', name)):
                        n += 1
                        name = '%s-%d' % (base, n)
                    reg['inboxes'][name] = {'label': str(entry.get('name') or name), 'folders': [], 'auto': True}
                    store.save_json(store.INBOXES(), reg)
                self.stamp = None
            box = self.box(name)
            box.register(sid, tok['token'], tok['socket'], tok.get('cwd'), 'board')
            if box.current != sid:                           # 以前同名的收件匣留下的紀錄
                box.handover(sid)
            return name

    def scan_late_registers(self):
        """常駐程式沒開時，hook 會把登記留成檔案；開起來後補登記並刪掉（裡面有通行碼）。"""
        def age(p):
            try:
                return os.path.getmtime(p)
            except OSError:
                return 0
        # 舊的先補：同一個 session 可能留了兩份，最後要留下最新的通行碼
        for p in sorted(glob.glob(os.path.join(glob.escape(store.path('register')), '*.json')), key=age):
            try:
                self.handle(store.load_json(p, {}) or {})
            except Exception as e:   # noqa: BLE001 —— 一份壞檔不能卡住後面的補登記與送信
                store.log('補登記失敗：%r' % e)
            try:
                os.remove(p)
            except OSError:
                pass

    def tick(self):
        self.reload()
        self.scan_late_registers()
        with contextlib.suppress(Exception):   # 只影響叫醒的記錄，不能擋住下面的清單與送信
            waker().settle(set(live_sessions()))
        try:
            now = (self.sessions(), {n: wake_state(b.current) for n, b in self.boxes.items()})
            if now != self.last_seen:
                self.last_seen = now
                self.on_change()
        except Exception as e:   # noqa: BLE001 —— 清單只是給管理頁看的，不能擋住下面的送信
            store.log('列不出 session：%r' % e)
        with self.lock:
            for box in self.boxes.values():
                try:
                    box.flush()
                except Exception as e:   # noqa: BLE001 —— 一個收件匣出錯不能拖累其他的
                    store.log('[%s] tick 錯誤：%r' % (box.name, e))
