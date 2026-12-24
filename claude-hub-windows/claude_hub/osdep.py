"""所有跟作業系統有關的東西都集中在這一支，其他模組不直接碰平台 API。

🏗️ Mac 與 Windows 的對應：
   Unix socket（session 收訊口） → 具名管道 \\\\.\\pipe\\…（Claude Code 在 Windows 上就是開這個）
   鑰匙圈                        → Windows 認證管理員（都用 keyring 套件）
   fcntl.flock                   → msvcrt.locking
   os.kill(pid, 0)               → OpenProcess。⚠️ Windows 的 0 是 CTRL_C_EVENT，照抄 Mac 寫法會對那個程式送 Ctrl-C。
   launchd                       → 「啟動」資料夾捷徑（當掉重開都由 cli.supervise 負責）
控制用的連線兩邊一樣：127.0.0.1 的隨機埠，加雙向 HMAC（見 control.py）。
"""
import contextlib
import errno
import json
import os
import plistlib
import socket
import subprocess
import sys
import threading
import time

IS_WIN = sys.platform == 'win32'
IS_MAC = sys.platform == 'darwin'
OS_NAME = 'mac' if IS_MAC else 'windows'          # 回報給管理頁的
KEYRING_SERVICE = 'claude-hub' if IS_MAC else 'claude-hub-windows'
VAULT = 'Mac 的鑰匙圈' if IS_MAC else 'Windows 認證管理員'
AGENT = 'claude-hub.daemon'                       # launchd 的名稱
PIPE_PREFIX = '\\\\.\\pipe\\'
PIPE_LOCAL = 'local\\'
POST_TIMEOUT = 5


class PendingWrite(OSError):
    """逾時了，但寫入的執行緒還卡在管道上：之後可能寫完，也可能失敗。結果看 state，先不要重送。"""

    def __init__(self, thread, state):
        super().__init__('session 的收訊口沒有回應，還在等它收下')
        self.thread, self.state = thread, state


def hub_home():
    """程式資料夾。🔒 Mac 上從「程式裝在哪」推出來，不猜 ~/.claude-hub：
    那裡可能是另一套程式，猜錯會兩套寫到同一個資料夾。"""
    path = os.environ.get('CLAUDE_HUB_HOME')
    if path:
        return os.path.abspath(path)
    if IS_WIN:
        return os.path.join(os.path.expanduser('~'), '.claude-hub')
    if os.path.basename(sys.prefix) == 'venv':
        return os.path.dirname(sys.prefix)
    raise SystemExit('不知道資料要放哪：用 install.sh 裝好的那支來跑，或先設 CLAUDE_HUB_HOME')


def claude_dir():
    return os.environ.get('CLAUDE_CONFIG_DIR') or os.path.join(os.path.expanduser('~'), '.claude')


def norm(path):
    # 🔧 Windows 路徑不分大小寫、斜線方向也可能不同；比對前先統一
    return os.path.normcase(os.path.realpath(path or ''))


# ───────────────────────── 檔案 ─────────────────────────

def keep_private():
    """🔒 之後建立的檔案只有本人能讀。Mac 的家目錄，同一台的其他使用者可能進得來，信件與通行碼不能放著給人看；
    Windows 的使用者資料夾本來就有權限保護。"""
    if not IS_WIN:
        os.umask(0o077)


def retry_permission(fn, seconds=2.0):
    """🔧 Windows 上別的行程正開著同一個檔（含防毒掃描）時，讀取與改名會短暫 PermissionError；稍等再試。
    試到時限仍失敗就照實拋出：當成「檔案是空的」再寫回去會把原本的資料蓋掉。"""
    deadline = time.time() + seconds
    while True:
        try:
            return fn()
        except PermissionError:
            if time.time() >= deadline:
                raise
            time.sleep(0.05)


@contextlib.contextmanager
def file_lock(path, blocking=True):
    """跨行程互斥鎖；blocking=False 搶不到時丟 OSError。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    f = open(path, 'a+b')
    try:
        if IS_WIN:
            import msvcrt
            deadline = time.time() + 10
            while True:
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if not blocking or time.time() >= deadline:
                        raise
                    time.sleep(0.05)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        try:
            yield
        finally:
            if IS_WIN:
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        f.close()


# ───────────────────────── 行程 ─────────────────────────

def pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if not 0 < pid < 2 ** 31:            # 超過系統上限會丟例外，不是「沒在跑」
        return False
    if not IS_WIN:
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.OpenProcess.argtypes, k.OpenProcess.restype = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.WaitForSingleObject.restype = wintypes.DWORD
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k.OpenProcess(0x00100000, False, pid)   # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() == 5          # 拒絕存取＝行程在，只是沒權限
    try:
        return k.WaitForSingleObject(handle, 0) == 0x102   # WAIT_TIMEOUT＝還沒結束
    finally:
        k.CloseHandle(handle)


# ───────────────────────── 投遞進 Claude Code session ─────────────────────────

def valid_address(address):
    # 🔒 Windows 只接受本機管道：\\別台電腦\pipe\… 會把通行碼送出這台電腦
    if not address:
        return False
    if IS_WIN:
        name = address[len(PIPE_PREFIX):]
        # 🔧 Claude Code 在 Windows 上實際開的是 \\.\pipe\LOCAL\cc-msg-…，管道名稱前多一層 LOCAL。
        # 🔒 只多放行這一層：開頭仍必須是 \\.\（本機），指向別台電腦或其他子路徑的位址照樣擋
        if name.lower().startswith(PIPE_LOCAL):
            name = name[len(PIPE_LOCAL):]
        return address.lower().startswith(PIPE_PREFIX) and name not in ('', '.', '..') \
            and '\\' not in name and '/' not in name
    return address.startswith('/')


def post_to_session(address, token, text):
    """把一則文字送進 session 的收訊口：先一行 auth，再一行 user 訊息。送不進去就丟 OSError。"""
    if not valid_address(address):
        raise OSError('收訊位址不是本機位址')
    payload = (json.dumps({'type': 'auth', 'token': token}) + '\n' +
               json.dumps({'type': 'user', 'message': {'role': 'user', 'content': text}}, ensure_ascii=False) + '\n'
               ).encode('utf-8')
    if IS_WIN:
        _post_pipe(address, payload)
    else:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(POST_TIMEOUT)
        try:
            s.connect(address)
            s.sendall(payload)
            s.shutdown(socket.SHUT_WR)
        finally:
            s.close()


def _post_pipe(address, payload, opener=open, timeout=POST_TIMEOUT + 1):
    """🔧 管道的讀寫沒有逾時可設，所以放進執行緒、由外面限時，session 卡住時不會把整個常駐程式拖住。
    全部寫完之後才逾時的，當成已送達：重送會讓同一封信出現兩次。"""
    state = {'written': False, 'error': None}

    def work():
        try:
            deadline = time.time() + POST_TIMEOUT
            while True:
                try:
                    f = opener(address, 'r+b', buffering=0)
                    break
                except OSError as e:
                    # 管道忙線（ERROR_PIPE_BUSY）經 C 執行階段轉成 EINVAL；稍等再連。找不到管道則立刻失敗。
                    if e.errno != errno.EINVAL or time.time() >= deadline:
                        raise
                    time.sleep(0.05)
            with f:
                view = memoryview(payload)
                while view:
                    view = view[f.write(view) or 0:]
                state['written'] = True
                try:
                    os.fsync(f.fileno())   # FlushFileBuffers：等對方讀完再關
                except OSError:
                    pass
        except Exception as e:   # noqa: BLE001 —— 原樣交回主執行緒
            state['error'] = e

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout)
    if state['written']:
        return
    if state['error']:
        raise state['error'] if isinstance(state['error'], OSError) else OSError(str(state['error']))
    raise PendingWrite(t, state)


# ───────────────────────── Slack token ─────────────────────────

def _keyring():
    """🔒 只用系統金鑰庫；測試時（CLAUDE_HUB_NO_SLACK）不碰，免得測試用的常駐程式拿真的 token 連上 Slack，
    把正式那支該收的訊息分走。"""
    if not (IS_WIN or IS_MAC) or os.environ.get('CLAUDE_HUB_NO_SLACK'):
        return None
    if IS_MAC:
        # 🔒 直接指定鑰匙圈：讓 keyring 自己挑的話，使用者的設定檔可能把它指到明文檔案
        from keyring.backends import macOS
        return macOS.Keyring()
    import keyring
    return keyring


def get_token(account):
    """🔒 回傳值只交給 Slack client，不印、不存檔。"""
    kr = _keyring()
    try:
        return (kr.get_password(KEYRING_SERVICE, account) or None) if kr else None
    except Exception:   # noqa: BLE001
        return None


def set_token(account, value):
    kr = _keyring()
    if not kr:
        raise OSError('這裡不能存 token（只支援 Windows 認證管理員與 Mac 的鑰匙圈）')
    kr.set_password(KEYRING_SERVICE, account, value)


def delete_token(account):
    kr = _keyring()
    try:
        kr.delete_password(KEYRING_SERVICE, account)
        return True
    except Exception:   # noqa: BLE001 —— 本來就沒有
        return False


# ───────────────────────── Mac：登入時自動啟動 ─────────────────────────

def agents_dir():
    return os.path.expanduser('~/Library/LaunchAgents')


def agent_path():
    return os.path.join(agents_dir(), AGENT + '.plist')


def daemon_exe():
    return os.path.join(os.path.dirname(sys.executable), 'claude-hubw')


def _launchctl(*args):
    return subprocess.run(['/bin/launchctl', *args], capture_output=True).returncode == 0


def agent_owner():
    """登記的是哪一份 claude-hub；沒登記回 None。
    🎯 同一支程式指定了別的資料夾（例如裝好後跑測試）也算另一份，不能把正式那份叫起來。"""
    try:
        with open(agent_path(), 'rb') as f:
            job = plistlib.load(f)
        exe, home = job['ProgramArguments'][0], job['WorkingDirectory']
        return exe if norm(home) == norm(hub_home()) else '%s（資料夾 %s）' % (exe, home)
    except FileNotFoundError:
        return None
    except Exception:   # noqa: BLE001 —— 讀不懂就當成別人的，不去動它
        return '（讀不懂的設定檔）'


def agent_install():
    """登入時自動啟動，並立刻啟動。回傳有沒有成功。"""
    job = {'Label': AGENT, 'ProgramArguments': [daemon_exe()], 'WorkingDirectory': hub_home(),
           # 🎯 自己停的（結束碼 0）不要重開；看門程式被強制結束才由系統拉起來
           'RunAtLoad': True, 'KeepAlive': {'SuccessfulExit': False}, 'ProcessType': 'Background',
           # 🔧 launchd 不會帶終端機的環境變數：編碼與 Claude 設定資料夾要寫進來
           'EnvironmentVariables': dict({'PYTHONUTF8': '1'}, **{k: os.environ[k] for k in ('CLAUDE_HUB_HOME', 'CLAUDE_CONFIG_DIR')
                                                               if os.environ.get(k)})}
    os.makedirs(agents_dir(), exist_ok=True)
    with open(agent_path(), 'wb') as f:
        plistlib.dump(job, f)
    _launchctl('bootout', 'gui/%d/%s' % (os.getuid(), AGENT))
    for _ in range(10):                  # 舊的還沒收完時會失敗，稍等再試
        if _launchctl('bootstrap', 'gui/%d' % os.getuid(), agent_path()):
            return True
        time.sleep(0.5)
    return False


def agent_start():
    """交給 launchd 啟動；不是這一份登記的就不動，回 False。"""
    if not IS_MAC or agent_owner() != daemon_exe():
        return False
    target = 'gui/%d' % os.getuid()
    _launchctl('bootstrap', target, agent_path())        # 已經登記過會失敗，不影響
    return _launchctl('kickstart', '%s/%s' % (target, AGENT))


def agent_remove():
    """回傳系統是不是正帶著它跑（是的話，正在跑的會一起被關掉）。"""
    loaded = _launchctl('bootout', 'gui/%d/%s' % (os.getuid(), AGENT))
    os.remove(agent_path())
    return loaded
