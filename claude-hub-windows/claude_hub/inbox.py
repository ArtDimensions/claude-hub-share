"""收件匣：把信送進「目前的收件 session」，送不到就排隊，等 session 開起來再送。

🏗️ 對應 Mac 版的 ~/.workbench-channel/wb_channel.py。Mac 版一個收件匣一支常駐程式；
   Windows 版全部收在同一支常駐程式裡，加收件匣不用多登記開機項目。

🎯 投遞方式：每個 Claude Code session 有自己的收訊口與通行碼（環境變數 CLAUDE_CODE_MESSAGING_SOCKET／_TOKEN），
   重開就會換。SessionStart hook 每次開機把「session ID → 通行碼」登記進來；
   送信時再用 session ID 去 ~/.claude/sessions/<pid>.json 查當下的收訊口。
🎯 只認 session ID、不認資料夾：同一個資料夾可能同時開好幾個 session，只有「目前收件的那一個」會收到。
"""
import glob
import os
import re
import threading
import time

from . import osdep, store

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
                'reachable': reason is None, 'reason': reason, 'pending': len(self.msgs)}


class Hub:
    """所有收件匣。登記表一改就自動重讀，加收件匣不用重啟。"""

    def __init__(self):
        self.lock = threading.RLock()   # 🔧 Slack 執行緒與主迴圈都會進來
        self.boxes, self.stamp = {}, None
        self.stopping = False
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
        box = self.box(req.get('inbox'))
        if cmd == 'send':
            return box.send(req.get('from'), req.get('text'))
        if cmd == 'status':
            return box.status()
        if cmd in ('register', 'ping', 'handover') and req.get('token'):
            box.register(req.get('sessionId'), req.get('token'), req.get('socket'), req.get('cwd'), req.get('source'))
        if cmd == 'register':
            return {'ok': True, 'current': box.current}
        if cmd == 'handover':
            old, reason = box.handover(req.get('sessionId'))
            return {'ok': True, 'previous': old, 'heldBecause': reason, 'pending': len(box.msgs)}
        if cmd == 'ping':
            reason = box.send_to(req.get('sessionId'), '[claude-hub 測試] 這則是從本機收件匣送進來的測試訊息。看到就代表投遞成功，不用回覆。')
            return {'ok': reason is None, 'error': reason}
        raise ValueError('不認得的指令：%s' % cmd)

    def scan_late_registers(self):
        """常駐程式沒開時，hook 會把登記留成檔案；開起來後補登記並刪掉（裡面有通行碼）。"""
        for p in glob.glob(os.path.join(glob.escape(store.path('register')), '*.json')):
            try:
                self.handle(store.load_json(p, {}) or {})
            except (ValueError, OSError) as e:
                store.log('補登記失敗：%s' % e)
            try:
                os.remove(p)
            except OSError:
                pass

    def tick(self):
        self.reload()
        self.scan_late_registers()
        with self.lock:
            for box in self.boxes.values():
                try:
                    box.flush()
                except Exception as e:   # noqa: BLE001 —— 一個收件匣出錯不能拖累其他的
                    store.log('[%s] tick 錯誤：%r' % (box.name, e))
