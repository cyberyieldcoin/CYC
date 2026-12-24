#!/usr/bin/env python3
"""组装 CYC Core 1.0.0 发布包（Bitcoin Core 发行包模式）。"""
import hashlib, os, shutil, stat, zipfile
ROOT = os.path.dirname(os.path.abspath(__file__))
DIST_NAME = 'CYC-Core-1.0.0-arm64-apple-darwin'
DIST = os.path.join(ROOT, DIST_NAME)
ZIP = os.path.join(ROOT, DIST_NAME + '.zip')
ICON = os.path.expanduser('~/workspace/cyc-coin/cyc-icon.png')
WHITEPAPER = os.path.expanduser('~/workspace/cyc-coin/whitepaper.md')

LAUNCHER = '''#!/bin/sh
# CYC-Qt 启动器：原生窗口外壳（WKWebView，源码 mac-shell.swift 随包）。
# 首次运行用系统 xcrun swiftc 编译外壳并缓存到
# ~/Library/Application Support/CYC-Qt/（避开 AppTranslocation 只读挂载），
# 之后直接运行缓存二进制；源码哈希变化自动重编。
# 不打开浏览器，界面不显示节点内部地址。缺命令行工具弹窗引导安装。
DIR="$(cd "$(dirname "$0")" && pwd)"
export PYTHONDONTWRITEBYTECODE=1
alert() {
  osascript -e "display alert \"$1\" message \"$2\"" 2>/dev/null
  echo "$1：$2" >&2
}
clt_alert() {
  alert "CYC Core 需要 Apple 命令行工具" "原生窗口和节点都需要它。请在终端执行 xcode-select --install 安装完成后，再重新打开 CYC-Qt。钱包和链数据不会丢。"
}
if [ ! -f "$DIR/cycd.py" ] || [ ! -f "$DIR/mac-shell.swift" ]; then
  alert "CYC Core 文件缺失" "请把解压出来的文件夹整个删掉，重新解压后再打开 CYC-Qt，不要和旧文件夹合并。钱包和链数据不在这个文件夹里，删掉不会丢币。"
  exit 1
fi
if ! /usr/bin/python3 -c "import sys; sys.exit(0 if sys.version_info>=(3,8) else 1)" 2>/dev/null; then
  clt_alert
  exit 1
fi
if ! /usr/bin/xcrun swiftc --version >/dev/null 2>&1; then
  clt_alert
  exit 1
fi
# 编译/复用原生外壳缓存
CACHE_DIR="$HOME/Library/Application Support/CYC-Qt"
SHELL_BIN="$CACHE_DIR/CYC Core"
SHELL_SRC="$DIR/mac-shell.swift"
HASH_FILE="$CACHE_DIR/mac-shell.sha256"
mkdir -p "$CACHE_DIR" || { alert "CYC Core 无法启动" "无法创建缓存目录 ~/Library/Application Support/CYC-Qt，请检查磁盘空间和权限后重试。"; exit 1; }
SRC_HASH=$(/usr/bin/shasum -a 256 "$SHELL_SRC" 2>/dev/null | awk '{print $1}')
if [ -z "$SRC_HASH" ]; then
  alert "CYC Core 无法启动" "读取原生窗口源码失败。请重新解压后再打开 CYC-Qt。钱包和链数据不会丢。"
  exit 1
fi
if [ ! -x "$SHELL_BIN" ] || [ "$(cat "$HASH_FILE" 2>/dev/null)" != "$SRC_HASH" ]; then
  osascript -e 'display notification "首次启动正在准备原生窗口，请稍候…" with title "CYC Core"' 2>/dev/null
  TMP_BIN="$CACHE_DIR/.CYC Core.tmp.$$"
  if ! /usr/bin/xcrun swiftc -o "$TMP_BIN" "$SHELL_SRC" -framework Cocoa -framework WebKit >"$CACHE_DIR/compile.log" 2>&1; then
    rm -f "$TMP_BIN"
    alert "CYC Core 原生窗口编译失败" "请确认已安装 Apple 命令行工具（终端执行 xcode-select --install），然后重新打开 CYC-Qt。日志在 ~/Library/Application Support/CYC-Qt/compile.log。钱包和链数据不会丢。"
    exit 1
  fi
  chmod +x "$TMP_BIN"
  mv -f "$TMP_BIN" "$SHELL_BIN"
  printf '%s\n' "$SRC_HASH" > "$HASH_FILE"
fi
# 单实例：外壳已在运行（含正在关窗停节点保存期间）直接提示，不重复开窗、
# 不误杀正在保存的节点。Swift 侧 flock 是第二道防线。
if /usr/bin/pgrep -f "Application Support/CYC-Qt/CYC Core" >/dev/null 2>&1; then
  alert "CYC Core 已在运行" "CYC Core 窗口已经打开。请切换到已有窗口，不要重复打开。"
  exit 0
fi
# 旧节点处理：健康则复用开窗；占内部通道但界面失效的旧 CYC 节点自动结束重启；
# 非 CYC 程序占用则明确报错，绝不误杀、绝不开浏览器冒充。
port_open() {
  /usr/bin/python3 -c "import socket; s=socket.socket(); s.settimeout(1); s.connect(('127.0.0.1',28332))" 2>/dev/null
}
node_healthy() {
  /usr/bin/python3 -c "
import urllib.request,sys
try:
    body=urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://127.0.0.1:28332/',timeout=3).read().decode(errors='ignore')
except Exception:
    body=''
sys.exit(0 if ('Balances' in body) else 1)
" 2>/dev/null
}
if port_open && ! node_healthy; then
  OLD_PID=$(lsof -ti tcp:28332 -sTCP:LISTEN 2>/dev/null | head -1)
  OLD_CMD=""
  if [ -n "$OLD_PID" ]; then
    OLD_CMD=$(ps -p "$OLD_PID" -o command= 2>/dev/null)
  fi
  case "$OLD_CMD" in
    *cycd.py*)
      kill "$OLD_PID" 2>/dev/null
      i=0
      while [ $i -lt 20 ] && port_open; do
        i=$((i+1)); sleep 0.5
      done
      if port_open; then
        # 强杀前再确认仍是同一个 CYC 节点进程
        NOW_CMD=$(ps -p "$OLD_PID" -o command= 2>/dev/null)
        case "$NOW_CMD" in
          *cycd.py*) kill -9 "$OLD_PID" 2>/dev/null; sleep 1 ;;
        esac
      fi
      if port_open; then
        alert "CYC Core 旧节点无法停止" "自动结束旧节点失败。请打开「活动监视器」搜索 Python 并退出，再重新打开 CYC-Qt。钱包和链数据不会丢。"
        exit 1
      fi
      ;;
    *)
      alert "CYC Core 无法启动" "另一个程序正在阻止 CYC Core 启动。请退出占用程序后重新打开 CYC-Qt。钱包和链数据不会丢。"
      exit 1
      ;;
  esac
fi
exec "$SHELL_BIN" --app-dir "$DIR" --icon "$DIR/cyc-coin.png"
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
  <key>LSMinimumSystemVersion</key><string>11.0</string>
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
    for name in ('cycd.py', 'cyc_crypto.py', 'ui.html', 'cyc-miner-worker.py',
                 'gpu_miner.py', 'metal-miner.swift'):
        copy(os.path.join(src, name), os.path.join(app_macos, name))
        copy(os.path.join(src, name), os.path.join(lib, name))
    # 原生窗口外壳源码随包（启动器首次运行用系统 swiftc 编译缓存）
    copy(os.path.join(src, 'mac-shell.swift'),
         os.path.join(app_macos, 'mac-shell.swift'))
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
