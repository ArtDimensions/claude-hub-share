"""claude-hub：Slack 頻道 ↔ 本機 Claude Code session。

設定
  claude-hub inbox add <收件匣> --folder "<專案資料夾>" [--label "顯示名稱"]
  claude-hub inbox remove <收件匣>
  claude-hub slack login                         輸入 Slack 的兩把 token，存進 Windows 認證管理員
  claude-hub slack logout                        從認證管理員移除
  claude-hub slack channel add <頻道ID> --name <頻道名> --inbox <收件匣> --allow <使用者ID>[,<使用者ID>…] [--policy "…"]
  claude-hub slack channel remove|on|off <頻道ID>
  claude-hub slack on|off                        Slack 收件總開關
  claude-hub slack mute|unmute <頻道ID> <使用者ID>
  claude-hub slack threshold <百分比>            週用量到這個數字就先擋 Slack
  claude-hub slack cloud key                     產生這台電腦的雲端金鑰，印出要交給雲端的識別碼
  claude-hub slack cloud on <wss://…/connect>    改由雲端分流收信
  claude-hub slack cloud off                     改回直接連 Slack
日常
  claude-hub status                              常駐程式、Slack 連線、每個收件匣與頻道的狀態
  claude-hub handover [收件匣]                   （在 Claude session 裡跑）由這個 session 收件
  claude-hub reply <頻道ID>:<ts> --done|--open "還欠什麼"  (- | --file 檔案 | "內容")
  claude-hub threads [收件匣]                    未結案的討論串
  claude-hub mark [收件匣] <頻道ID>:<ts> --done "為什麼不用回"|--open "還欠什麼"
  claude-hub send <收件匣> [--from 名稱] (- | "內容")   從本機送一則進去（測試用）
  claude-hub doctor [--ping]                     檢查安裝；--ping 送一則測試訊息進目前的 session
  claude-hub logs [行數]
常駐程式與 hook
  claude-hub start|stop                          在背景啟動／停止
  claude-hub install-hooks|uninstall-hooks
  claude-hub usage | usage-write --percent N --resets-at ISO
"""
import datetime
import json
import os
import subprocess
import sys
import time

from . import __version__, control, hooks, osdep, relay, store
from .inbox import NAME_RE, Hub, registry_entry

TICK = 2.0


def say(*lines):
    print('\n'.join(str(x) for x in lines))


def fail(msg, code=2):
    print(msg, file=sys.stderr)
    return code


def take(args, flag):
    if flag in args:
        i = args.index(flag)
        val = args[i + 1] if i + 1 < len(args) else ''
        del args[i:i + 2]
        return val
    return None


def utf8_streams():
    # 🔧 Windows 的管道預設用系統字碼頁（繁中是 cp950），中文與表情符號會壞；一律改成 UTF-8。
    #    背景執行（claude-hubw）時這三個是 None。
    for s in (sys.stdin, sys.stdout, sys.stderr):
        if s is not None and hasattr(s, 'reconfigure'):
            s.reconfigure(encoding='utf-8', errors='replace')


# ───────────────────────── 常駐程式 ─────────────────────────

def serve():
    lock = osdep.file_lock(store.path('serve.lock'), blocking=False)
    try:
        lock.__enter__()
    except OSError:
        return fail('已經有一支在跑了', 0)
    try:
        return _serve()
    finally:
        lock.__exit__(None, None, None)


def _serve():
    hub = Hub()
    server = control.Server()
    slack = relay.Relay(hub)
    store.log('serve pid=%d v%s inboxes=%s' % (os.getpid(), __version__, ','.join(sorted(hub.boxes))))
    last = 0
    try:
        while not hub.stopping:
            server.serve_one(hub.handle, TICK)
            if time.time() - last < TICK:
                continue
            last = time.time()
            for job in (hub.tick, slack.tick):
                try:
                    job()
                except (Exception, SystemExit) as e:   # noqa: BLE001 —— 一次出錯不能讓常駐程式掛掉
                    store.log('tick 錯誤：%r' % e)
    finally:
        slack.close()
        try:
            os.remove(store.CONTROL())
        except OSError:
            pass
        store.log('serve 結束')
    return 0


def supervise():
    """開機捷徑啟動的就是這支（claude-hubw.exe，沒有視窗）：看著常駐程式，當掉就 10 秒後重開；正常停止才結束。"""
    os.makedirs(store.HOME(), exist_ok=True)
    clear_stop()
    flags = subprocess.CREATE_NO_WINDOW if osdep.IS_WIN else 0
    while True:
        with open(store.path('serve.err'), 'ab') as err:
            code = subprocess.call([sys.executable, '-X', 'utf8', '-m', 'claude_hub', 'serve'],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                                   creationflags=flags, cwd=store.HOME())
        if code == 0 or os.path.exists(store.path('stop')):
            return 0
        store.log('常駐程式意外結束（%s），10 秒後重開；原因看 serve.err' % code)
        for _ in range(20):
            time.sleep(0.5)
            if os.path.exists(store.path('stop')):   # 等重開的空檔有人要求停止
                return 0


def clear_stop():
    try:
        os.remove(store.path('stop'))
    except OSError:
        pass


def running():
    try:
        return control.call({'cmd': 'hello'}, timeout=3)
    except (OSError, ValueError):
        return None


def cmd_start():
    if running():
        say('已經在跑了')
        return 0
    if osdep.IS_WIN:
        exe = os.path.join(os.path.dirname(sys.executable), 'claude-hubw.exe')
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        subprocess.Popen([exe], creationflags=flags, close_fds=True, cwd=store.HOME(),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.Popen([sys.executable, '-c', 'from claude_hub.cli import supervise; supervise()'],
                         start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    for _ in range(40):
        time.sleep(0.25)
        if running():
            say('常駐程式已啟動')
            return 0
    return fail('10 秒內沒有起來，看 %s 與 %s' % (store.LOG(), store.path('serve.err')), 1)


def lock_free():
    try:
        with osdep.file_lock(store.path('serve.lock'), blocking=False):
            return True
    except OSError:
        return False


def cmd_stop(seconds=30):
    """🎯 以執行鎖判斷是否真的停了：常駐程式忙著投遞時，控制埠可能幾秒沒回應，不能當成「沒在跑」。"""
    was_running = not lock_free()
    store.save_json(store.path('stop'), {'at': time.time()})   # 正在等重開的看門程式也會因此結束
    deadline = time.time() + seconds
    while not lock_free():
        if time.time() >= deadline:
            return fail('%d 秒內沒有停下來' % seconds, 1)
        try:
            control.call({'cmd': 'stop'}, timeout=5)
        except (OSError, ValueError):
            pass
        time.sleep(0.25)
    say('常駐程式已停止' if was_running else '常駐程式沒在跑')
    return 0


# ───────────────────────── hook ─────────────────────────

def session_env():
    return {'sessionId': os.environ.get('CLAUDE_CODE_SESSION_ID'),
            'token': os.environ.get('CLAUDE_CODE_MESSAGING_TOKEN'),
            'socket': os.environ.get('CLAUDE_CODE_MESSAGING_SOCKET')}


def hook_register():
    """SessionStart：依 session 的資料夾登記到對應收件匣。🔒 永遠回 0，出錯不能擋住 session 開機。"""
    try:
        data = json.loads(sys.stdin.read() or '{}')
        cwd = data.get('cwd') or os.getcwd()
        name = store.inbox_for_cwd(cwd)
        if not name:
            return 0
        req = dict(session_env(), cmd='register', inbox=name, cwd=cwd, source=data.get('source') or 'hook')
        req['sessionId'] = data.get('session_id') or req['sessionId']
        if not (req['sessionId'] and req['token'] and req['socket']):
            return 0
        try:
            control.call(req, timeout=4)
        except OSError:
            # 常駐程式沒開：留一份等它開起來補登記
            store.save_json(store.path('register', '%s-%s.json' % (name, req['sessionId'])), req)
        box = store.inbox(name)
        threads = list(store.load_threads(box).values())
        if threads and store.current_session(box) == req['sessionId']:
            say('Slack 收件匣 %s 還有 %d 串未結案（回覆時帶 --done 結案，或 --open "還欠什麼"）：' % (name, len(threads)),
                *[store.describe_thread(t) for t in threads])
    except (Exception, SystemExit) as e:   # noqa: BLE001
        store.log('hook-register 失敗：%r' % e)
    return 0


def hook_stop():
    """Stop：收件 session 還有該回沒回的串就擋下。🔒 任何錯誤都放行，hook 壞掉不能讓 session 結束不了。"""
    try:
        data = json.loads(sys.stdin.read() or '{}')
        name = store.inbox_for_cwd(data.get('cwd') or os.getcwd())
        if not name:
            return 0
        reason, notice = store.stop_decision(store.inbox(name), data.get('session_id'), data.get('transcript_path'),
                                             bool(data.get('stop_hook_active')))
    except (Exception, SystemExit) as e:   # noqa: BLE001
        store.log('hook-stop 失敗：%r' % e)
        return 0
    if reason:
        say(json.dumps({'decision': 'block', 'reason': reason}, ensure_ascii=False))
    elif notice:
        say(json.dumps({'systemMessage': notice}, ensure_ascii=False))
    return 0


# ───────────────────────── 設定 ─────────────────────────

def cmd_inbox(args):
    reg = store.registry()
    if args[:1] == ['add'] and len(args) >= 2:
        name, rest = args[1], args[2:]
        folder, label = take(rest, '--folder'), take(rest, '--label')
        if not NAME_RE.match(name):
            return fail('收件匣名稱只能是小寫英數、底線、連字號，1～32 字')
        if not folder or rest:
            return fail('用法：claude-hub inbox add <收件匣> --folder "<專案資料夾>" [--label "顯示名稱"]')
        folder = os.path.abspath(folder)
        if not os.path.isdir(folder):
            return fail('資料夾不存在：%s' % folder)
        box = reg['inboxes'].setdefault(name, {'label': label or name, 'folders': []})
        if label:
            box['label'] = label
        if osdep.norm(folder) not in [osdep.norm(f) for f in box['folders']]:
            box['folders'].append(folder)
        store.save_json(store.INBOXES(), reg)
        say('收件匣 %s：%s' % (name, '、'.join(box['folders'])), '之後在這個資料夾新開的 Claude session 會自動登記，第一個會直接收件。')
        return 0
    if args[:1] == ['remove'] and len(args) == 2:
        if args[1] not in reg['inboxes']:
            return fail('沒有收件匣「%s」' % args[1])
        used = [c for c, v in (relay.load_config()['channels']).items() if v.get('inbox') == args[1]]
        if used:
            return fail('還有頻道登記在這個收件匣，先移除：%s' % '、'.join(used))
        del reg['inboxes'][args[1]]
        store.save_json(store.INBOXES(), reg)
        say('已移除登記；信件紀錄還留在 %s' % store.path('data', args[1]))
        return 0
    return fail('用法：claude-hub inbox add|remove …（看 claude-hub help）')


def save_slack(cfg):
    store.save_json(store.SLACK(), cfg)


def cmd_slack(args):
    if not args:
        return fail('用法：claude-hub slack login|logout|channel|on|off|mute|unmute|threshold|cloud …')
    cmd, rest = args[0], args[1:]
    cfg = relay.load_config()
    chans = cfg['channels'] = dict(cfg.get('channels') or {})
    if cmd == 'login':
        return slack_login()
    if cmd == 'logout':
        gone = [a for a in ('app-token', 'bot-token', 'cloud-key') if osdep.delete_token(a)]
        say('已從認證管理員移除：%s' % ('、'.join(gone) or '（本來就沒有）'), '要讓已連上的常駐程式斷線，再跑 claude-hub stop。')
        return 0
    if cmd == 'cloud':
        return slack_cloud(cfg, rest)
    if cmd in ('on', 'off') and not rest:
        cfg['enabled'] = cmd == 'on'
        save_slack(cfg)
        say('Slack 收件：%s' % ('開' if cfg['enabled'] else '關'))
        return 0
    if cmd == 'threshold' and len(rest) == 1:
        try:
            pct = float(rest[0])
        except ValueError:
            return fail('要給數字')
        cfg['usage'] = dict(cfg['usage'], threshold=pct)
        save_slack(cfg)
        say('週用量到 %g%% 時先擋 Slack' % pct)
        return 0
    if cmd in ('mute', 'unmute') and len(rest) == 2 and rest[0] in chans:
        muted = [u for u in chans[rest[0]].get('muted') or [] if u != rest[1]] + ([rest[1]] if cmd == 'mute' else [])
        chans[rest[0]] = dict(chans[rest[0]], muted=muted)
        save_slack(cfg)
        say('#%s 暫停名單：%s' % (chans[rest[0]].get('name'), '、'.join(muted) or '無'))
        return 0
    if cmd == 'channel' and rest[:1] == ['add'] and len(rest) >= 2:
        cid, opts = rest[1], rest[2:]
        name, box, allow, policy = (take(opts, f) for f in ('--name', '--inbox', '--allow', '--policy'))
        users = [u for u in (allow or '').replace(' ', '').split(',') if u]
        if opts or not (name and box and users):
            return fail('用法：claude-hub slack channel add <頻道ID> --name <頻道名> --inbox <收件匣> --allow U…,U…')
        if not cid[:1] in 'CG' or not all(u[:1] in 'UW' for u in users):
            return fail('頻道 ID 是 C 開頭、使用者 ID 是 U 開頭（不是名字）')
        store.inbox(box)   # 沒有這個收件匣就停
        chans[cid] = dict(chans.get(cid) or {}, name=name.lstrip('#'), inbox=box, enabled=True, allow_from=users)
        if policy:
            chans[cid]['reply_policy'] = policy
        save_slack(cfg)
        say('#%s（%s）→ %s，名單 %d 人。記得在 Slack 把機器人加進這個頻道。' % (chans[cid]['name'], cid, box, len(users)))
        return 0
    if cmd == 'channel' and len(rest) == 2 and rest[0] in ('on', 'off', 'remove'):
        if rest[1] not in chans:
            return fail('沒有登記頻道 %s' % rest[1])
        name = chans[rest[1]].get('name')
        if rest[0] == 'remove':
            del chans[rest[1]]
        else:
            chans[rest[1]] = dict(chans[rest[1]], enabled=rest[0] == 'on')
        save_slack(cfg)
        say('#%s：%s' % (name, {'on': '開', 'off': '關', 'remove': '已移除登記'}[rest[0]]))
        return 0
    return fail('看不懂這個指令或頻道沒登記（看 claude-hub help）')


def slack_cloud(cfg, args):
    from . import cloud_link
    if args == ['key'] or args == ['key', '--new']:
        # 🔒 金鑰只存在這台的認證管理員，畫面上只印 SHA-256；雲端拿到它也無法反推金鑰
        key = None if '--new' in args else osdep.get_token('cloud-key')
        if not key:
            key, _ = cloud_link.new_key()
            osdep.set_token('cloud-key', key)
        say('這台電腦的識別碼（不是密碼，可以貼給 Claude）：', cloud_link.key_hash(key))
        return 0
    if args[:1] == ['on'] and len(args) == 2:
        try:
            cfg['cloud_url'] = cloud_link.check_url(args[1])
        except ValueError as e:
            return fail(str(e))
    elif args == ['off']:
        cfg.pop('cloud_url', None)
    else:
        return fail('用法：claude-hub slack cloud key｜on <wss://…/connect>｜off')
    save_slack(cfg)
    say('收信方式：%s' % ('雲端分流' if cfg.get('cloud_url') else '直接連 Slack'), '重開才會生效：claude-hub stop，再 claude-hub start')
    return 0


def slack_login():
    """🔒 用不顯示的輸入框，token 不會出現在畫面、指令紀錄或任何檔案。請自己在終端機跑，不要請 Claude 代打。"""
    import getpass
    if not sys.stdin or not sys.stdin.isatty():
        return fail('這個指令要自己在終端機視窗裡跑（貼上時畫面不會顯示）')
    for account, prefix, label in (('app-token', 'xapp-', 'App-Level Token（xapp- 開頭）'),
                                   ('bot-token', 'xoxb-', 'Bot User OAuth Token（xoxb- 開頭）')):
        hint = '；用雲端分流的不需要，直接按 Enter 跳過' if account == 'app-token' else ''
        value = getpass.getpass('貼上 %s，按 Enter%s：' % (label, hint)).strip()
        if not value and account == 'app-token':
            continue
        if not value.startswith(prefix):
            return fail('開頭應該是 %s，沒有存' % prefix)
        osdep.set_token(account, value)
        say('  已存進認證管理員')
    say('完成。常駐程式一分鐘內會自己連上；看 claude-hub status。')
    return 0


# ───────────────────────── 日常 ─────────────────────────

def cmd_status():
    say('常駐程式：%s' % ('在跑' if running() else '沒在跑（claude-hub start）'))
    cfg = relay.load_config()
    st = store.load_json(relay.STATE(), {}) or {}
    say('Slack：%s%s%s' % (st.get('status') or '還沒連過', '｜總開關關著' if not cfg.get('enabled', True) else '',
                          '｜' + '；'.join(st['problems']) if st.get('problems') else ''))
    blocked, resets, why = gate(cfg)
    say('收信方式：%s' % (cfg.get('cloud_url') or '直接連 Slack'))
    say('週用量閘門：%s（%s，門檻 %g%%）%s' % ('擋住' if blocked else '放行', why, cfg['usage'].get('threshold', 97),
                                       '，%s 重置' % store.reset_label(resets) if resets else ''))
    say('', '收件匣：')
    for name, box in store.registry()['inboxes'].items():
        try:
            s = control.call({'cmd': 'status', 'inbox': name})
            state = '%s｜%s｜待送 %d' % (s.get('currentName') or (s.get('current') or '還沒有人收件')[:8],
                                      '可送達' if s.get('reachable') else '不可送達：%s' % s.get('reason'), s.get('pending', 0))
        except OSError:
            state = '常駐程式沒回應'
        say('  %s（%s）｜%s' % (name, box.get('label'), state))
    say('', '頻道：')
    for cid, ch in cfg['channels'].items():
        say('  %s #%s → %s（%s，名單 %d 人%s）' % (cid, ch.get('name'), ch.get('inbox'), '開' if ch.get('enabled', True) else '關',
                                             len(ch.get('allow_from') or []),
                                             '，暫停 %d 人' % len(ch['muted']) if ch.get('muted') else ''))
    return 0


def gate(cfg):
    u = cfg.get('usage') or {}
    return store.usage_gate(store.load_json(store.USAGE(), {}), u.get('threshold', 97), u.get('stale_hours', 6))


def here(args):
    name = args[0] if args else store.inbox_for_cwd(os.getcwd())
    if not name:
        raise SystemExit('目前資料夾不屬於任何收件匣，請指定名稱（看 claude-hub status）')
    return name


def cmd_handover(args):
    name = here(args)
    env = session_env()
    if not all(env.values()):
        return fail('這裡不是 Claude Code session（或版本太舊，Windows 需要 2.1.234 以上）')
    r = control.call(dict(env, cmd='handover', inbox=name, cwd=os.getcwd(), source='handover'))
    if not r.get('ok'):
        return fail(r.get('error'), 1)
    say('收件匣 %s 由這個 session 收件。待送 %d 則。%s' % (name, r.get('pending', 0), r.get('heldBecause') or ''))
    return 0


def read_text(args):
    """內容來源：--file 檔案｜-（stdin）｜直接寫在後面。"""
    f = take(args, '--file')
    if f is not None:
        with open(f, encoding='utf-8-sig') as fh:
            return fh.read().strip()
    return (sys.stdin.read() if args in ([], ['-']) else ' '.join(args)).strip()


def cmd_reply(args):
    usage = '用法：claude-hub reply <頻道ID>:<ts> --done|--open "還欠什麼" (- | --file 檔案 | "內容")'
    args = list(args)
    done = '--done' in args
    if done:
        args.remove('--done')
    note = take(args, '--open')
    # 🎯 二選一必填：逼每次回覆都決定這串結案了沒
    if done == (note is not None) or (note is not None and not note.strip()):
        return fail('要帶 --done（這串答完了）或 --open "還欠什麼"（之後還要回結果），二選一。\n' + usage)
    if not args or ':' not in args[0]:
        return fail(usage)
    channel, _, ts = args.pop(0).rpartition(':')
    text = read_text(args)
    if not text:
        return fail('內容是空的')
    try:
        chan, r = relay.post_reply(relay.load_config(), channel, ts, text, os.environ.get('CLAUDE_CODE_SESSION_ID'))
    except ValueError as e:
        return fail(str(e))
    except Exception as e:   # noqa: BLE001 —— 只印錯誤碼，不印請求內容
        resp = getattr(e, 'response', None)
        return fail('Slack 沒收下：%s' % ((resp.get('error') if resp is not None else None) or type(e).__name__), 1)
    try:
        store.note_reply(store.inbox(chan['inbox']), channel, ts, 'done' if done else 'open', note)
    except Exception as e:   # noqa: BLE001 —— 已經發出去了；回報失敗會讓 Claude 再發一次
        print('已經發到 Slack，不要重發；只有結案紀錄沒寫成（%s），可用 claude-hub mark 補標' % e, file=sys.stderr)
    say(json.dumps({'ok': True, 'channel': chan.get('name'), 'ts': r.get('ts'), 'state': 'done' if done else 'open'},
                   ensure_ascii=False))
    return 0


def cmd_threads(args):
    name = here(args)
    threads = sorted(store.load_threads(store.inbox(name)).values(), key=lambda t: t.get('asked_at') or 0)
    say('%s：%s' % (name, '%d 串未結案' % len(threads) if threads else '沒有未結案的討論串'),
        *[store.describe_thread(t) for t in threads])
    return 0


def cmd_mark(args):
    usage = '用法：claude-hub mark [收件匣] <頻道ID>:<ts> --done "為什麼不用回"|--open "還欠什麼"'
    flags = [i for i, a in enumerate(args) if a in ('--done', '--open')]
    if len(flags) != 1 or flags[0] not in (1, 2) or len(args) != flags[0] + 2:
        return fail(usage)
    i = flags[0]
    channel, _, ts = args[i - 1].rpartition(':')
    if not channel or not ts:
        return fail(usage)
    refused = store.mark_thread(store.inbox(here(args[:1] if i == 2 else [])), channel, ts, args[i][2:], args[i + 1])
    if refused:
        return fail(refused, 1)
    say('%s:%s 已標 %s（沒有發 Slack 訊息）' % (channel, ts, args[i][2:]))
    return 0


def cmd_send(args):
    args = list(args)
    sender = take(args, '--from') or 'local'
    if not args:
        return fail('用法：claude-hub send <收件匣> [--from 名稱] (- | "內容")')
    r = control.call({'cmd': 'send', 'inbox': args.pop(0), 'from': sender, 'text': read_text(args)})
    say(json.dumps(r, ensure_ascii=False))
    return 0 if r.get('ok') else 1


def cmd_usage_write(args):
    """用量 mod 呼叫。同一週用量只增不減：同一個重置時間若已記了更高的數字，這筆是舊讀數，不覆蓋。"""
    args = list(args)
    try:
        pct = float(take(args, '--percent'))
        resets = datetime.datetime.fromisoformat(take(args, '--resets-at').replace('Z', '+00:00')).timestamp()
    except (ValueError, TypeError, AttributeError):
        return fail('用法：claude-hub usage-write --percent 72 --resets-at 2026-12-30T06:00:00Z')
    now = time.time()
    if not 0 <= pct <= 100 or not now < resets < now + 8 * 86400:
        return fail('數值不合理（百分比 0～100、重置時間要在未來 8 天內），不寫入')
    old = (store.load_json(store.USAGE(), None) or {}).get('seven_day') or {}
    if abs((old.get('resets_at') or 0) - resets) < 3600 and (old.get('used_percentage') or 0) > pct:
        say('已有更高的讀數 %g%%，不覆蓋' % old['used_percentage'])
        return 0
    store.save_json(store.USAGE(), {'seven_day': {'used_percentage': pct, 'resets_at': resets}, 'updated_at': now})
    say('已寫入：週用量 %g%%，%s 重置' % (pct, store.reset_label(resets)))
    return 0


def cmd_logs(args):
    n = int(args[0]) if args and args[0].isdigit() else 30
    try:
        with open(store.LOG(), encoding='utf-8') as f:
            say(*[line.rstrip('\n') for line in f.readlines()[-n:]])
    except FileNotFoundError:
        say('還沒有紀錄')
    return 0


def cmd_doctor(args):
    """逐項檢查；在 Claude session 裡跑才查得到 session 那幾項。"""
    bad = []

    def check(ok, label, hint=''):
        say('%s %s%s' % ('[OK]' if ok else '[X] ', label, '' if ok or not hint else '\n       → ' + hint))
        if not ok:
            bad.append(label)
        return ok

    say('claude-hub %s｜Python %s｜%s' % (__version__, sys.version.split()[0], sys.platform), '')
    up = check(bool(running()), '常駐程式在跑', 'claude-hub start；還是不行就看 %s' % store.path('serve.err'))
    inst = hooks.installed()
    for event in hooks.EVENTS:
        cmds = inst.get(event) or []
        check(any(os.path.exists(c or '') for c in cmds), '%s hook 已裝' % event, 'claude-hub install-hooks，然後重開 Claude')
    # 🎯 要跟 relay.start() 的需求一致：雲端分流用 cloud-key 收信，不需要 xapp- token，缺它不算錯
    cloud = bool(relay.load_config().get('cloud_url'))
    if cloud:
        check(bool(osdep.get_token('cloud-key')), '雲端分流金鑰已存', 'claude-hub slack cloud key')
    check(bool(osdep.get_token('bot-token') and (cloud or osdep.get_token('app-token'))), 'Slack token 已存',
          '自己開終端機跑 claude-hub slack login（還沒要接 Slack 可先略過）')
    st = store.load_json(relay.STATE(), {}) or {}
    check(up and st.get('status') == 'connected', 'Slack 已連線', '；'.join(st.get('problems') or []) or '一分鐘內會自動重試')
    env = session_env()
    say('')
    if not env['sessionId']:
        say('[--] 不在 Claude session 裡，略過 session 檢查。請 Claude 在專案資料夾跑一次：claude-hub doctor --ping')
        return 1 if bad else 0
    ok = check(bool(env['socket'] and env['token']), 'session 有收訊口與通行碼', 'Claude Code 要 2.1.234 以上；WSL 裡的 session 不行')
    if ok:
        check(osdep.valid_address(env['socket']), '收訊口是本機位址')
        entry = registry_entry(env['sessionId'])
        if check(entry is not None, '找得到 session 登記卡', '應該在 %s' % os.path.join(osdep.claude_dir(), 'sessions')):
            check(entry.get('messagingSocketPath') == env['socket'], '登記卡上的收訊口與 session 一致')
    name = store.inbox_for_cwd(os.getcwd())
    check(bool(name), '這個資料夾屬於收件匣：%s' % name if name else '這個資料夾屬於某個收件匣',
          'claude-hub inbox add <名稱> --folder "%s"' % os.getcwd())
    if up and name:
        s = control.call({'cmd': 'status', 'inbox': name})
        check(s.get('current') == env['sessionId'], '目前由這個 session 收件', '要換過來就跑 claude-hub handover')
        if '--ping' in args and ok:
            r = control.call(dict(env, cmd='ping', inbox=name, cwd=os.getcwd(), source='doctor'))
            if check(r.get('ok'), '測試訊息已送進這個 session', r.get('error') or ''):
                say('       → 接下來應該會看到一則「[claude-hub 測試]…」；沒看到就是送出了但 Claude 沒收下')
    return 1 if bad else 0


def main(argv=None):
    utf8_streams()
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd, args = (argv[0], argv[1:]) if argv else ('help', [])
    table = {
        'serve': lambda: serve(), 'start': cmd_start, 'stop': cmd_stop, 'status': cmd_status,
        'hook-register': hook_register, 'hook-stop': hook_stop,
        'inbox': lambda: cmd_inbox(args), 'slack': lambda: cmd_slack(args), 'handover': lambda: cmd_handover(args),
        'reply': lambda: cmd_reply(args), 'threads': lambda: cmd_threads(args), 'mark': lambda: cmd_mark(args),
        'send': lambda: cmd_send(args), 'doctor': lambda: cmd_doctor(args), 'logs': lambda: cmd_logs(args),
        'usage-write': lambda: cmd_usage_write(args),
    }
    if cmd == 'usage':
        say(json.dumps({'cache': store.load_json(store.USAGE(), None), 'gate': gate(relay.load_config())}, ensure_ascii=False))
        return 0
    if cmd in ('install-hooks', 'uninstall-hooks'):
        path, backup = hooks.install() if cmd == 'install-hooks' else hooks.uninstall()
        say('%s %s%s' % ('已寫入' if cmd == 'install-hooks' else '已移除', path, '（原檔備份：%s）' % backup if backup else ''))
        return 0
    if cmd not in table:
        say(__doc__)
        return 0 if cmd in ('help', '-h', '--help') else 2
    try:
        return table[cmd]()
    except OSError as e:
        if cmd in ('handover', 'send', 'doctor') and not running():
            return fail('常駐程式沒在跑，先跑 claude-hub start', 1)
        return fail('失敗：%s' % e, 1)


if __name__ == '__main__':
    sys.exit(main())
