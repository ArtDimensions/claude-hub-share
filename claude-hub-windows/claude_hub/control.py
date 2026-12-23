"""常駐程式的控制通道：hook 與指令列透過 127.0.0.1 跟常駐程式說話。

🎯 為什麼不用具名管道：Python 標準函式庫沒有可限時的管道伺服器；本機 TCP 在 Windows 與 Mac 上行為一致，測得到。
🔒 埠與密鑰寫在使用者資料夾的 control.json（每次啟動換新）。同一台電腦的其他帳號連得到埠、讀不到密鑰。
   登記時會送出 session 通行碼，所以先由伺服器證明自己知道密鑰，再由客戶端送出內容（防止別的程式佔用舊埠冒充）。
"""
import hashlib
import hmac
import json
import os
import socket

from . import store

LIMIT = 4 * 1024 * 1024


def _mac(secret, *parts):
    return hmac.new(secret.encode(), '\n'.join(parts).encode('utf-8'), hashlib.sha256).hexdigest()


def _recv_line(s):
    buf = b''
    while not buf.endswith(b'\n'):
        chunk = s.recv(65536)
        if not chunk or len(buf) > LIMIT:
            raise OSError('連線中斷')
        buf += chunk
    return buf.decode('utf-8').rstrip('\n')


class Server:
    def __init__(self, path=None):
        self.path = path or store.CONTROL()
        self.secret = os.urandom(32).hex()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(16)
        store.save_json(self.path, {'port': self.sock.getsockname()[1], 'secret': self.secret, 'pid': os.getpid()})

    def serve_one(self, handle, timeout):
        """等一個請求最多 timeout 秒；處理完回傳。壞請求只關掉那條連線。"""
        self.sock.settimeout(timeout)
        try:
            conn, _ = self.sock.accept()
        except OSError:   # 逾時，或對方連上就斷
            return
        with conn:
            conn.settimeout(3)
            try:
                nonce_c = _recv_line(conn)
                nonce_s = os.urandom(16).hex()
                conn.sendall(('%s %s\n' % (nonce_s, _mac(self.secret, 'server', nonce_c))).encode())
                mac, _, body = _recv_line(conn).partition(' ')
                if not hmac.compare_digest(mac.encode(), _mac(self.secret, 'client', nonce_s, body).encode()):
                    return
                try:
                    resp = handle(json.loads(body))
                except (ValueError, KeyError, TypeError) as e:
                    resp = {'ok': False, 'error': str(e)}
                conn.sendall((json.dumps(resp, ensure_ascii=False) + '\n').encode('utf-8'))
            except (OSError, ValueError):
                return


def call(req, timeout=10):
    """→ 回應 dict；常駐程式沒在跑時丟 OSError。"""
    info = store.load_json(store.CONTROL(), None)
    if not info:
        raise ConnectionRefusedError('常駐程式沒在跑')
    with socket.create_connection(('127.0.0.1', info['port']), timeout=timeout) as s:
        nonce_c = os.urandom(16).hex()
        s.sendall((nonce_c + '\n').encode())
        nonce_s, _, mac = _recv_line(s).partition(' ')
        if not hmac.compare_digest(mac.encode(), _mac(info['secret'], 'server', nonce_c).encode()):
            raise ConnectionRefusedError('那個埠上的不是 claude-hub')
        body = json.dumps(req, ensure_ascii=False)
        s.sendall(('%s %s\n' % (_mac(info['secret'], 'client', nonce_s, body), body)).encode('utf-8'))
        return json.loads(_recv_line(s))
