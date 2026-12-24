#!/usr/bin/env python3
"""组装 CYC Core 1.0.0 发布包（Bitcoin Core 发行包模式）。"""
import hashlib, os, shutil, stat, zipfile
ROOT = os.path.dirname(os.path.abspath(__file__))
DIST_NAME = 'CYC-Core-1.0.0-arm64-apple-darwin'
DIST = os.path.join(ROOT, DIST_NAME)
ZIP = os.path.join(ROOT, DIST_NAME + '.zip')
ICON = os.path.join(ROOT, 'src', 'cyc-coin.png')
WHITEPAPER = os.path.join(ROOT, 'doc', 'whitepaper.md')

LAUNCHER = '''#!/bin/sh
# CYC-Qt 启动器：检查 python3 真能运行，启动节点并打开浏览器界面。
DIR="$(cd "$(dirname "$0")" && pwd)"
export PYTHONDONTWRITEBYTECODE=1
if ! /usr/bin/python3 -c "import sys; sys.exit(0 if sys.version_info>=(3,8) else 1)" 2>/dev/null; then
  osascript -e 'display alert "CYC Core 需要 Python 3" message "请先在终端执行 xcode-select --install 安装 Apple 命令行工具，然后再打开 CYC-Qt。"' 2>/dev/null
  echo "需要 Python 3：请执行 xcode-select --install 后重试。" >&2
  exit 1
fi
# 节点已在运行则只打开界面（带时间戳防浏览器缓存旧占位页）
if /usr/bin/python3 -c "import socket; s=socket.socket(); s.settimeout(1); s.connect(('127.0.0.1',28332))" 2>/dev/null; then
  if /usr/bin/python3 -c "
import urllib.request,sys
try:
    body=urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://127.0.0.1:28332/',timeout=3).read().decode(errors='ignore')
except Exception:
    body=''
sys.exit(0 if ('Balances' in body) else 1)
" 2>/dev/null; then
    open "http://127.0.0.1:28332/?v=$(date +%s)"
  else
    # 旧节点占端口但界面是占位/失效（多为从已删旧文件夹启动）：
    # 找到占 28332 的进程，确认是 CYC 节点后自动结束它，再启动新节点。
    OLD_PID=$(lsof -ti tcp:28332 -sTCP:LISTEN 2>/dev/null | head -1)
    OLD_CMD=""
    if [ -n "$OLD_PID" ]; then
      OLD_CMD=$(ps -p "$OLD_PID" -o command= 2>/dev/null)
    fi
    case "$OLD_CMD" in
      *cycd.py*|*CYC-Qt*|*Python*|*python3*)
        kill "$OLD_PID" 2>/dev/null
        i=0
        while [ $i -lt 20 ]; do
          if ! /usr/bin/python3 -c "import socket; s=socket.socket(); s.settimeout(1); s.connect(('127.0.0.1',28332))" 2>/dev/null; then
            break
          fi
          i=$((i+1)); sleep 0.5
        done
        if /usr/bin/python3 -c "import socket; s=socket.socket(); s.settimeout(1); s.connect(('127.0.0.1',28332))" 2>/dev/null; then
          kill -9 "$OLD_PID" 2>/dev/null
          sleep 1
        fi
        ;;
      *)
        osascript -e 'display alert "CYC Core 端口被占用" message "28332 端口被其他程序占用，CYC 界面打不开。请打开「活动监视器」搜索 Python 并退出，再重新打开 CYC-Qt。钱包和链数据不会丢。"' 2>/dev/null
        open "http://127.0.0.1:28332/?v=$(date +%s)"
        exit 0
        ;;
    esac
    # 端口已释放，落到下面启动新节点
    if /usr/bin/python3 -c "import socket; s=socket.socket(); s.settimeout(1); s.connect(('127.0.0.1',28332))" 2>/dev/null; then
      osascript -e 'display alert "CYC Core 旧节点还占着端口" message "自动结束旧节点失败。请打开「活动监视器」搜索 Python 并退出，再重新打开 CYC-Qt。钱包和链数据不会丢。"' 2>/dev/null
      exit 1
    fi
  fi
  if /usr/bin/python3 -c "import socket; s=socket.socket(); s.settimeout(1); s.connect(('127.0.0.1',28332))" 2>/dev/null; then
    exit 0
  fi
fi
exec /usr/bin/python3 "$DIR/cycd.py" -open-browser
'''

INFO_PLIST = '''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>CYC-Qt</string>
  <key>CFBundleDisplayName</key><string>CYC-Qt</string>
  <key>CFBundleIdentifier</key><string>coin.cyberyield.cyc-qt</string>
  <key>CFBundleVersion</key><string>1.0.0</string>
  <key>CFBundleShortVersionString</key><string>1.0.0</string>
  <key>CFBundleExecutable</key><string>CYC-Qt</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
'''

def copy(src, dst, executable=False):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copyfile(src, dst)
    if executable:
        os.chmod(dst, 0o755)

def main():
    if os.path.exists(DIST):
        shutil.rmtree(DIST)
    src = os.path.join(ROOT, 'src')
    app_macos = os.path.join(DIST, 'CYC-Qt.app', 'Contents', 'MacOS')
    app_res = os.path.join(DIST, 'CYC-Qt.app', 'Contents', 'Resources')
    lib = os.path.join(DIST, 'lib', 'cyc')
    bin_dir = os.path.join(DIST, 'bin')
    doc = os.path.join(DIST, 'doc')
    for d in (app_macos, app_res, lib, bin_dir, doc):
        os.makedirs(d, exist_ok=True)
    # app 内含节点代码（自包含双击启动）
    for name in ('cycd.py', 'cyc_crypto.py', 'ui.html', 'cyc-miner-worker.py'):
        copy(os.path.join(src, name), os.path.join(app_macos, name))
        copy(os.path.join(src, name), os.path.join(lib, name))
    if os.path.exists(ICON):
        copy(ICON, os.path.join(app_macos, 'cyc-coin.png'))
        copy(ICON, os.path.join(lib, 'cyc-coin.png'))
        copy(ICON, os.path.join(app_res, 'cyc-coin.png'))
    old_icns = os.path.join(ROOT, 'CYC.app', 'Contents', 'Resources', 'AppIcon.icns')
    if os.path.exists(old_icns):
        copy(old_icns, os.path.join(app_res, 'AppIcon.icns'))
    with open(os.path.join(app_macos, 'CYC-Qt'), 'w') as f:
        f.write(LAUNCHER)
    os.chmod(os.path.join(app_macos, 'CYC-Qt'), 0o755)
    with open(os.path.join(DIST, 'CYC-Qt.app', 'Contents', 'Info.plist'), 'w') as f:
        f.write(INFO_PLIST)
    # bin 四命令
    copy(os.path.join(src, 'cycd-bin'), os.path.join(bin_dir, 'cycd'), True)
    copy(os.path.join(src, 'cyc-cli'), os.path.join(bin_dir, 'cyc-cli'), True)
    copy(os.path.join(src, 'cyc-tx'), os.path.join(bin_dir, 'cyc-tx'), True)
    copy(os.path.join(src, 'cyc-wallet'), os.path.join(bin_dir, 'cyc-wallet'), True)
    # 文档
    copy(os.path.join(ROOT, 'README.md'), os.path.join(DIST, 'README.md'))
    copy(WHITEPAPER, os.path.join(doc, 'whitepaper.md'))
    report = os.path.join(ROOT, 'TEST-REPORT.md')
    if os.path.exists(report):
        copy(report, os.path.join(doc, 'TEST-REPORT.md'))
    # doc/cyc.conf 示例（与节点默认配置一致）
    import sys
    sys.path.insert(0, src)
    import cycd
    with open(os.path.join(doc, 'cyc.conf'), 'w', encoding='utf-8') as f:
        f.write(cycd.DEFAULT_CONF)
    with open(os.path.join(doc, 'README.md'), 'w', encoding='utf-8') as f:
        f.write('# CYC Core 1.0.0 documentation\n\n'
                '- `whitepaper.md`: the CYC whitepaper\n'
                '- `cyc.conf`: sample configuration (like bitcoin.conf)\n'
                '- `TEST-REPORT.md`: full acceptance report\n'
                '- `../README.md`: install, original-design notes, wallet care\n')
    # SHA256SUMS
    entries = []
    for base, _dirs, files in os.walk(DIST):
        if '__pycache__' in base:
            continue
        for name in sorted(files):
            path = os.path.join(base, name)
            rel = os.path.relpath(path, DIST)
            if rel == 'SHA256SUMS':
                continue
            digest = hashlib.sha256(open(path, 'rb').read()).hexdigest()
            entries.append(f'{digest}  {rel}')
    with open(os.path.join(DIST, 'SHA256SUMS'), 'w') as f:
        f.write('\n'.join(sorted(entries)) + '\n')
    # zip（保留可执行权限）
    if os.path.exists(ZIP):
        os.remove(ZIP)
    with zipfile.ZipFile(ZIP, 'w', zipfile.ZIP_DEFLATED) as z:
        for base, _dirs, files in os.walk(DIST):
            if '__pycache__' in base:
                continue
            for name in sorted(files):
                path = os.path.join(base, name)
                arc = os.path.join(DIST_NAME, os.path.relpath(path, DIST))
                info = zipfile.ZipInfo(arc)
                info.external_attr = (os.stat(path).st_mode & 0xFFFF) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(info, open(path, 'rb').read())
    print(f'包目录 {DIST}')
    print(f'发布包 {ZIP} {os.path.getsize(ZIP)} 字节，SHA256SUMS {len(entries)} 条')

if __name__ == '__main__':
    main()
