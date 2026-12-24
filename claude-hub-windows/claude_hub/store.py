"""資料層：路徑、JSON 讀寫、收件匣登記、用量閘門、未結案討論串。

🏗️ 對應 Mac 版的 ~/.claude-hub/hub.py；用量閘門與未結案討論串的判斷邏輯與 Mac 版相同。
資料夾（預設 %USERPROFILE%\\.claude-hub）：
   inboxes.json   收件匣登記表：名稱 → 顯示名稱、哪些資料夾的 session 可以收
   sessions.json  開過的 session 的通行碼；從管理頁指定 session 時要用
   slack.json     頻道登記表：頻道 ID → 收件匣、名單、開關、用量門檻
   data/<收件匣>/  mailbox.jsonl（信件與送達紀錄）、current.json（目前收件 session）、tokens.json、未結案討論串
   control.json   常駐程式目前的埠與密鑰（每次啟動換新）
   hub.log        只有中繼資料，不記訊息內容
"""
import datetime
import json
import os
import threading
import time

from . import osdep

TZ_NAME = 'Asia/Taipei'
WEEKDAYS = '一二三四五六日'
HOME = osdep.hub_home


def path(*parts):
    return os.path.join(HOME(), *parts)


def INBOXES():
    return path('inboxes.json')


def SLACK():
    return path('slack.json')


def SESSIONS():
    """這台所有 session 的通行碼。🔒 跟各收件匣的 tokens.json 一樣只留在本機。"""
    return path('sessions.json')


def USAGE():
    return path('usage.json')


def CONTROL():
    return path('control.json')


def LOG():
    return path('hub.log')


def load_json(p, default=None, seconds=2.0):
    """🔧 utf-8-sig：Windows 記事本存檔可能加 BOM。檔案不存在或格式壞掉回 default；被別人鎖住則稍等再讀。"""
    def read():
        with open(p, encoding='utf-8-sig') as f:
            return json.load(f)
    try:
        return osdep.retry_permission(read, seconds)
    except (FileNotFoundError, ValueError):
        return default


def load_config(p, default):
    """設定檔專用：檔案存在卻讀不懂就停下來。🔒 不能當成空的，否則下一次存檔會把整份名單蓋掉。"""
    if not os.path.exists(p):
        return default
    data = load_json(p)
    if not isinstance(data, dict):
        raise SystemExit('%s 讀不懂（多半是手改時少了引號或多了逗號，或沒有存成 UTF-8）。先修好，沒有改動任何東西' % p)
    return data


def save_json(p, data):
    # 🔧 先寫暫存再改名：常駐程式、hook、指令列可能同時讀寫
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = '%s.%d.%d.tmp' % (p, os.getpid(), threading.get_ident())
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w', encoding='utf-8', newline='\n') as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    osdep.retry_permission(lambda: os.replace(tmp, p))


def append_jsonl(p, obj):
    os.makedirs(os.path.dirname(p), exist_ok=True)

    def write():
        with open(p, 'a', encoding='utf-8', newline='\n') as f:
            f.write(json.dumps(obj, ensure_ascii=False) + '\n')
    osdep.retry_permission(write)


def log(msg):
    try:
        p = LOG()
        if os.path.exists(p) and os.path.getsize(p) > 1_000_000:
            os.replace(p, p + '.1')
        with open(p, 'a', encoding='utf-8', newline='\n') as f:
            f.write('%s %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), msg))
    except OSError:
        pass


# ───────────────────────── 收件匣登記 ─────────────────────────

def registry():
    reg = load_config(INBOXES(), {'inboxes': {}})
    if not isinstance(reg.get('inboxes'), dict):
        raise SystemExit('claude-hub：%s 格式不對' % INBOXES())
    return reg


def inbox(name, reg=None):
    reg = reg or registry()
    box = reg['inboxes'].get(name)
    if not box:
        raise SystemExit('claude-hub：沒有收件匣「%s」（有：%s）' % (name, '、'.join(sorted(reg['inboxes'])) or '無'))
    return dict(box, name=name, home=path('data', name))


def inbox_for_cwd(cwd, reg=None):
    """session 資料夾 → 收件匣名稱（最長前綴優先，以路徑段比對）；不屬於任何收件匣回 None。"""
    reg = reg or registry()
    cwd = osdep.norm(cwd)
    best, best_len = None, -1
    for name, box in reg['inboxes'].items():
        for folder in box.get('folders') or []:
            folder = osdep.norm(folder)
            if (cwd == folder or cwd.startswith(folder.rstrip(os.sep) + os.sep)) and len(folder) > best_len:
                best, best_len = name, len(folder)
    return best


def current_session(box, seconds=2.0):
    return (load_json(os.path.join(box['home'], 'current.json'), {}, seconds) or {}).get('sessionId')


def inboxes_of_session(sid, reg=None):
    """這個 session 正在收哪些收件匣，不管它開在哪個資料夾。

    🎯 handover 可以在任何資料夾跑，所以「誰在收信」只能問 current.json。只用資料夾判斷的話，
       收件 session 重開後不會重新登記，信會一直排隊。
    🔧 每個 Claude session 開機和每輪結束都會跑：全部加起來最多等半秒，一個收件匣讀不到也不能拖累其他的。
    """
    out, deadline = [], time.time() + 0.5
    for name in (reg or registry())['inboxes'] if sid else ():
        try:
            if current_session({'home': path('data', name)}, max(0, deadline - time.time())) == sid:
                out.append(name)
        except Exception as e:   # noqa: BLE001
            log('[%s] 讀不到目前的收件 session：%s' % (name, type(e).__name__))
    return out


def inbox_here(cwd, sid):
    """指令沒寫收件匣時用哪個：資料夾對得到的優先；對不到就用這個 session 正在收的那個（剛好一個才算）。"""
    reg = registry()
    mine = inboxes_of_session(sid, reg)
    return inbox_for_cwd(cwd, reg) or (mine[0] if len(mine) == 1 else None)


# ───────────────────────── 用量閘門 ─────────────────────────

def usage_gate(cache, threshold, stale_hours, now=None):
    """→ (要擋, resets_at 或 None, 原因)。純函式，測試直接打這裡。

    🎯 週用量在同一個視窗內只增不減：舊快取若已達門檻，到 resets_at 前都仍成立，可以放心擋；
       舊快取若低於門檻且太久沒更新，視為未知、照常放行（寧可多叫醒一次，也不誤擋協作者）。
    """
    now = now or time.time()
    week = (cache or {}).get('seven_day') or {}
    used, resets = week.get('used_percentage'), week.get('resets_at')
    if not isinstance(used, (int, float)) or not isinstance(resets, (int, float)):
        return False, None, 'unknown'
    if resets <= now:
        return False, None, 'expired'
    if used >= threshold:
        return True, resets, 'over'
    if now - (cache.get('updated_at') or 0) > stale_hours * 3600:
        return False, resets, 'stale'
    return False, resets, 'ok'


def local_time(epoch):
    try:
        from zoneinfo import ZoneInfo
        return datetime.datetime.fromtimestamp(epoch, ZoneInfo(TZ_NAME))
    except Exception:   # noqa: BLE001 —— 系統缺時區資料時退回 UTC+8（台北無夏令時間）
        return datetime.datetime.fromtimestamp(epoch, datetime.timezone(datetime.timedelta(hours=8)))


def reset_label(epoch):
    """1796796000 → '12/9（三）14:00（台北時間）'。時間一律由資料換算，不寫死週三。"""
    t = local_time(epoch)
    return '%d/%d（%s）%s（台北時間）' % (t.month, t.day, WEEKDAYS[t.weekday()], t.strftime('%H:%M'))


# ───────────────────────── 未結案討論串 ─────────────────────────
# 🎯 為什麼要記帳：只靠記憶提醒，做完的那一刻通常在處理別的事，會忘記回原討論串。
#    - 轉進一則信 → 該串記成 unanswered。
#    - reply 必須帶 --done（答完）或 --open "還欠什麼"（只回了開始做），不帶就拒發。
#    - Stop hook：收件 session 要結束一輪時，有已送達卻沒回的串 → 擋；
#      這一輪是被別的 session 做完叫醒、而且有 open 的串 → 擋。
#    - mark：不用回的串不發訊息直接標記，必寫原因。
THREADS_FILE = 'open-threads.json'
MARKS_FILE = 'thread-marks.jsonl'
PREVIEW_CHARS = 80


def threads_path(box):
    return os.path.join(box['home'], THREADS_FILE)


def load_threads(box):
    data = load_json(threads_path(box), {})
    return data if isinstance(data, dict) else {}


def update_threads(box, fn):
    """🔧 常駐程式與 reply（另一支行程）會同時寫：用檔案鎖包住讀－改－寫。"""
    with osdep.file_lock(threads_path(box) + '.lock'):
        data = load_threads(box)
        fn(data)
        save_json(threads_path(box), data)
    return data


def thread_key(channel, thread):
    return '%s:%s' % (channel or '', thread)


def note_incoming(box, channel, thread, msg_ts, sender, msg_id, text, now=None):
    """relay 轉進一則信：這串變成 unanswered（之前標 open 的也一樣，新來的話還沒回）。"""
    now = now or time.time()
    preview = ' '.join((text or '').split())[:PREVIEW_CHARS]

    def fn(d):
        old = d.get(thread_key(channel, thread)) or {}
        d[thread_key(channel, thread)] = {'channel': channel, 'thread': thread, 'state': 'unanswered',
                                          'from': sender, 'msg_ts': msg_ts, 'msg_id': msg_id, 'preview': preview,
                                          'asked_at': now, 'note': old.get('note'), 'updated_at': now}
    return update_threads(box, fn)


def note_reply(box, channel, thread, state, note=None, now=None):
    """回覆成功後：done → 從帳本移除；open → 記下還欠什麼。channel 可空（收件匣只登記一個頻道時）。"""
    now = now or time.time()

    def fn(d):
        keys = [k for k, v in d.items() if v.get('thread') == thread and (not channel or v.get('channel') == channel)]
        if state == 'done':
            for k in keys:
                d.pop(k)
            return
        for k in keys or [thread_key(channel, thread)]:
            cur = d.get(k) or {'channel': channel, 'thread': thread, 'asked_at': now}
            cur.update(state='open', note=note, updated_at=now)
            d[k] = cur
    return update_threads(box, fn)


def mark_thread(box, channel, thread, state, why, now=None):
    """不發 Slack 訊息，直接標記一串。→ None 表示標好了；字串是拒絕的理由（帳本不動）。

    🔒 最新一則還沒送進 session 就拒絕：否則剛到、沒人看過的訊息會跟著舊的一起被結案，漏回又發生。
       檢查放在 update_threads 的鎖裡面，relay 剛好同時寫進新訊息也不會漏。
    """
    now = now or time.time()
    why = ' '.join((why or '').split())
    if not why:
        return '要寫原因'
    refused = []

    def fn(d):
        key = thread_key(channel, thread)
        cur = d.get(key)
        if not cur:
            refused.append('沒有這一串未結案的討論：%s' % key)
        elif cur.get('state') == 'unanswered' and cur.get('msg_id') not in delivered_ids(box):
            refused.append('這串有新訊息還沒送進 session，看過再標：%s' % key)
        else:
            # 🎯 先留紀錄再改帳本：結案會把那一列刪掉，原因只剩這裡查得到
            append_jsonl(os.path.join(box['home'], MARKS_FILE), {'at': now, 'thread': key, 'state': state, 'why': why,
                         'msg_id': cur.get('msg_id')})
            if state == 'done':
                d.pop(key)
            else:
                cur.update(state='open', note=why, updated_at=now)
    update_threads(box, fn)
    return refused[0] if refused else None


def delivered_ids(box):
    """已送進 session 的信件 ID（按 👀 與 stop-check 共用）。"""
    ids = set()
    try:
        with open(os.path.join(box['home'], 'mailbox.jsonl'), encoding='utf-8', errors='replace') as f:
            for line in f:
                if '"delivered"' in line:
                    try:
                        ids.update(json.loads(line).get('ids', []))
                    except ValueError:
                        pass
    except OSError:
        pass
    return ids


TAIL_BYTES = 4 * 1024 * 1024


def turn_inputs(transcript_path):
    """這一輪收到的非工具訊息（由新到舊），往回讀到上一輪的結尾（assistant stop_reason=end_turn）為止。
    🔧 對話紀錄可達數百 MB，只讀檔尾 4 MB。"""
    out = []
    try:
        with open(transcript_path, 'rb') as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - TAIL_BYTES))
            lines = f.read().split(b'\n')
    except (OSError, TypeError):
        return out
    for raw in reversed(lines):
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if d.get('type') == 'assistant' and (d.get('message') or {}).get('stop_reason') == 'end_turn':
            break
        if d.get('type') != 'user':
            continue
        content = (d.get('message') or {}).get('content')
        if isinstance(content, list):
            if any(isinstance(x, dict) and x.get('type') == 'tool_result' for x in content):
                continue
            content = ' '.join(x.get('text', '') for x in content if isinstance(x, dict))
        out.append({'text': content or '', 'origin': d.get('origin') or {}})
    return out


def woken_by_completion(inputs):
    """這一輪是不是被「別的 session 做完一輪」或「別的 session 傳話」叫醒。Slack 來信（也是 peer）不算。"""
    for m in inputs:
        o = m['origin']
        if '<side-sessions-event' in m['text']:
            return True
        if o.get('kind') == 'peer' and str(o.get('from') or '').startswith('local_'):
            return True
    return False


def describe_thread(t, now=None):
    now = now or time.time()
    mins = int((now - (t.get('updated_at') or t.get('asked_at') or now)) / 60)
    age = '%d 分鐘' % mins if mins < 120 else '%d 小時' % (mins // 60)   # 後面接「前」
    who = t.get('from') or '?'
    if t.get('state') == 'open':
        return '  - %s:%s（%s，%s前標 open：%s）' % (t.get('channel'), t.get('thread'), who, age, t.get('note') or '未寫')
    return '  - %s:%s（%s，%s前：%s）' % (t.get('channel'), t.get('thread'), who, age, t.get('preview') or '')


def stop_decision(box, session_id, transcript_path, stop_hook_active, now=None):
    """→ (要擋的理由 或 None, 給使用者看的提醒 或 None)。純邏輯，測試直接打這裡。"""
    if not session_id or current_session(box) != session_id:
        return None, None   # 🎯 只有收件 session 要負責回信；其他 session（含實作 session）不擋
    threads = list(load_threads(box).values())
    if not threads:
        return None, None
    delivered = delivered_ids(box)
    unanswered = [t for t in threads if t.get('state') == 'unanswered' and t.get('msg_id') in delivered]
    pending = [t for t in threads if t.get('state') == 'open']
    must = unanswered + (pending if pending and woken_by_completion(turn_inputs(transcript_path)) else [])
    if not must:
        return None, None
    lines = []
    if unanswered:
        lines += ['Slack 有已送達、還沒回過任何話的討論串：'] + [describe_thread(t, now) for t in unanswered]
    if must[len(unanswered):]:
        lines += ['這一輪是被別的 session 做完或回報叫醒的，下面這些串你答應過之後要回：'] + \
                 [describe_thread(t, now) for t in must[len(unanswered):]]
    lines += ['', '該回的就在原串回（claude-hub reply <頻道>:<串> --done 或 --open "還欠什麼"）；'
              '不用回的（對方只是確認或告知）、或還不能回的（還在等實作、預覽還沒驗），不發訊息直接標記：'
              'claude-hub mark %s <頻道>:<串> --done "為什麼不用回" 或 --open "還欠什麼"。' % box['name']]
    reason = '\n'.join(lines)
    if stop_hook_active:
        # 🔧 已經被擋過一次還是要結束：不再擋（避免迴圈），改成只在畫面上提醒
        return None, 'Slack 還有 %d 串未結案：%s' % (len(must), '、'.join('%s（%s）' % (t.get('thread'), t.get('from') or '?')
                                                              for t in must))
    return reason, None
