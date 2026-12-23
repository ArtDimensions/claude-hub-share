"""把兩支 hook 寫進 Claude Code 的使用者設定（~/.claude/settings.json），以及移除。

🎯 用 exec 形式（command＋args）：Windows 上直接啟動 .exe，不經過 Git Bash 或 PowerShell，沒有引號與編碼問題。
   官方說明：https://code.claude.com/docs/en/hooks
🔒 只動自己那兩支；其他設定原樣保留，改之前先備份。設定檔壞掉時拒絕動手，不會拿空的蓋過去。
"""
import json
import os
import shutil
import sys
import time

from . import osdep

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
    backup = None
    if os.path.exists(path):
        backup = '%s.bak-claude-hub-%s' % (path, time.strftime('%Y%m%d-%H%M%S'))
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
