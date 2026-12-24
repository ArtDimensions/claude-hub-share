"""把兩支 hook 寫進 Claude Code 的使用者設定（~/.claude/settings.json），以及移除。

🎯 用 exec 形式（command＋args）：直接啟動程式，不經過 Git Bash、PowerShell 或 shell，沒有引號與編碼問題。
   官方說明：https://code.claude.com/docs/en/hooks
🔒 只動自己那兩支；其他設定原樣保留，改之前先備份。設定檔壞掉時拒絕動手，不會拿空的蓋過去。
"""
import json
import os
import shutil
import sys
import time

from . import osdep, store

EVENTS = {'SessionStart': ('hook-register', 10), 'Stop': ('hook-stop', 15)}


def settings_path():
    return os.path.join(osdep.claude_dir(), 'settings.json')


def exe_path():
    name = 'claude-hub.exe' if osdep.IS_WIN else 'claude-hub'
    return os.path.join(os.path.dirname(sys.executable), name)


def _load(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding='utf-8-sig') as f:
            raw = f.read()
        data = json.loads(raw) if raw.strip() else {}
    except ValueError as e:
        raise SystemExit('%s 不是合法的 UTF-8 JSON（%s），先修好再裝，這次沒有改動任何東西' % (path, e))
    if not isinstance(data, dict):
        raise SystemExit('%s 的格式不對，這次沒有改動任何東西' % path)
    return data


def _mine(hook):
    return any(a in ('hook-register', 'hook-stop') for a in hook.get('args') or []) \
        and 'claude-hub' in str(hook.get('command'))


def _strip(data):
    hooks = data.get('hooks') or {}
    for event in list(hooks):
        groups = []
        for g in hooks[event]:
            if not any(_mine(h) for h in g.get('hooks') or []):
                groups.append(g)
                continue
            rest = [h for h in g['hooks'] if not _mine(h)]
            if rest:
                groups.append(dict(g, hooks=rest))
        if groups:
            hooks[event] = groups
        else:
            del hooks[event]
    if not hooks:
        data.pop('hooks', None)
    return data


def _save(path, data):
    if os.path.islink(path):
        path = os.path.realpath(path)      # 🔧 有人把設定檔連結到別處管理：改內容，不要把連結換成一般檔案
    backup = None
    if os.path.exists(path):
        # 🔒 安裝時會在同一秒改好幾次：備份不能互相蓋掉，否則使用者的原檔就沒了
        name = backup = '%s.bak-claude-hub-%s' % (path, time.strftime('%Y%m%d-%H%M%S'))
        n = 1
        while os.path.exists(backup):
            n += 1
            backup = '%s-%d' % (name, n)
        shutil.copy2(path, backup)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.claude-hub.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write('\n')
    osdep.retry_permission(lambda: os.replace(tmp, path))
    return backup


def install():
    path = settings_path()
    data = _strip(_load(path))
    hooks = data.setdefault('hooks', {})
    for event, (arg, timeout) in EVENTS.items():
        hooks.setdefault(event, []).append(
            {'hooks': [{'type': 'command', 'command': exe_path(), 'args': [arg], 'timeout': timeout}]})
    return path, _save(path, data)


def uninstall():
    path = settings_path()
    if not os.path.exists(path):
        return path, None
    return path, _save(path, _strip(_load(path)))


def installed():
    try:
        hooks = _load(settings_path()).get('hooks') or {}
    except SystemExit:
        return {}
    return {event: [h.get('command') for g in hooks.get(event) or [] for h in g.get('hooks') or [] if _mine(h)]
            for event in EVENTS}


# ───────────────────────── Mac：週用量與自動叫醒外掛 ─────────────────────────

PLUGINS = 'CLAUDE_CODE_PLUGIN_DIRS'


def mod_path():
    return store.path('usage-mod')


def install_mod(source, enable=True):
    """複製外掛、填進實際路徑，再讓 Claude 載入。設定裡已經有別人的值時不改，回傳那個值。
    更新時 enable=False，只換檔案：設定裡沒有它，可能是使用者自己停用的。
    🎯 寫在 settings.json 的 env：從 Dock 打開的 Claude 讀不到終端機的環境變數。"""
    data = _load(settings_path())           # 設定檔壞掉就先停，不要裝到一半
    shutil.rmtree(mod_path(), ignore_errors=True)
    shutil.copytree(source, mod_path())
    # 🔧 路徑會放進 TypeScript 的單引號字串
    exe, home = (p.replace('\\', '\\\\').replace("'", "\\'") for p in (exe_path(), store.HOME()))
    for name in ('register.ts', 'wake.ts'):
        path = os.path.join(mod_path(), 'hooks', name)
        with open(path, encoding='utf-8') as f:
            text = f.read()
        with open(path, 'w', encoding='utf-8') as f:
            f.write(text.replace('__CLAUDE_HUB_EXE__', exe).replace('__CLAUDE_HUB_HOME__', home))
    old = (data.get('env') or {}).get(PLUGINS)
    if not enable or mod_path() in (old or '').split(os.pathsep):
        return None
    if not old:
        _save(settings_path(), dict(data, env=dict(data.get('env') or {}, **{PLUGINS: mod_path()})))
        return None
    return old


def uninstall_mod():
    data = _load(settings_path())
    paths = ((data.get('env') or {}).get(PLUGINS) or '').split(os.pathsep)
    if mod_path() in paths:
        rest = os.pathsep.join(p for p in paths if p and p != mod_path())
        env = {k: v for k, v in data['env'].items() if k != PLUGINS}
        if rest:
            env[PLUGINS] = rest
        data.pop('env')
        _save(settings_path(), dict(data, env=env) if env else data)
    shutil.rmtree(mod_path(), ignore_errors=True)
