"""記下正式版的程式指紋，給管理頁判斷每台電腦是「最新版／可更新／被改過」。

    python3 tools/release.py            改了 Windows 或 Mac 的程式、也改了版本號之後跑，再部署管理頁
    python3 tools/release.py --check    只檢查有沒有忘了跑

⚠️ 已經有電腦裝過的版本，改程式一定要換版本號，否則那台會被標成「被改過」。
"""
import json
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'slack-router' / 'client'))
import cloud_link   # noqa: E402

OUT = ROOT / 'slack-router' / 'admin' / 'releases.json'
WIN, MAC, SHARED = ROOT / 'claude-hub-windows' / 'claude_hub', ROOT / 'claude-hub-mac' / 'cloud.py', \
    [ROOT / 'slack-router' / 'client' / n for n in ('cloud_link.py', 'wake.py')]


def version(path, name):
    return re.search(r"^%s = ['\"]([\d.]+)" % name, path.read_text(encoding='utf-8'), re.M).group(1)


def current():
    now = {'windows': (version(WIN / '__init__.py', '__version__'), cloud_link.code_digest(cloud_link.folder_code(str(WIN))))}
    if MAC.exists():                      # 分享版沒有 Mac
        now['mac'] = (version(MAC, 'VERSION'), cloud_link.code_digest([str(p) for p in [MAC, *SHARED]]))
    return now


def main():
    old = json.loads(OUT.read_text(encoding='utf-8')) if OUT.exists() else {}
    new = {}
    check = '--check' in sys.argv
    main_file = subprocess.run(['git', 'show', 'main:slack-router/admin/releases.json'], cwd=ROOT, capture_output=True)
    shipped = json.loads(main_file.stdout) if main_file.returncode == 0 else {}      # 分享版沒有 main 時就不比
    for os_name, (ver, digest) in current().items():
        known = [d for d, v in shipped.get(os_name, {}).get('digests', {}).items() if v == ver]
        if not check and known and digest not in known:
            # 🔧 main 上的版本已經有電腦在用；蓋掉它的指紋，那些電腦會被標成「被改過」
            sys.exit('%s %s 已經發布過，程式又改了：先改版本號' % (os_name, ver))
        past = {d: v for d, v in old.get(os_name, {}).get('digests', {}).items() if v != ver}
        new[os_name] = {'latest': ver, 'digests': dict(past, **{digest: ver})}
    if check:
        sys.exit(0 if new == {k: old.get(k) for k in new} else 'releases.json 沒跟上程式：改版本號後跑 python3 tools/release.py')
    OUT.write_text(json.dumps(new, indent=2) + '\n', encoding='utf-8')
    print({k: v['latest'] for k, v in new.items()})


if __name__ == '__main__':
    main()
