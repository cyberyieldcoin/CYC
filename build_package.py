#!/usr/bin/env python3
"""组装 CYC Core 1.0.27 发布包（Bitcoin Core 发行包模式）。"""
import hashlib, os, shutil, stat, zipfile
ROOT = os.path.dirname(os.path.abspath(__file__))
DIST_NAME = 'CYC-Core-1.0.27-arm64-apple-darwin'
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
umask 077
unset PYTHONPATH PYTHONHOME PYTHONSTARTUP PYTHONUSERBASE
unset DYLD_LIBRARY_PATH DYLD_FRAMEWORK_PATH DYLD_INSERT_LIBRARIES
unset LD_PRELOAD LD_LIBRARY_PATH CYC_OPENCL_LIB
export PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1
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
BIN_HASH_FILE="$CACHE_DIR/mac-shell-bin.sha256"
mkdir -p "$CACHE_DIR" || { alert "CYC Core 无法启动" "无法创建缓存目录 ~/Library/Application Support/CYC-Qt，请检查磁盘空间和权限后重试。"; exit 1; }
chmod 700 "$CACHE_DIR" 2>/dev/null
SRC_HASH=$(/usr/bin/shasum -a 256 "$SHELL_SRC" 2>/dev/null | awk '{print $1}')
if [ -z "$SRC_HASH" ]; then
  alert "CYC Core 无法启动" "读取原生窗口源码失败。请重新解压后再打开 CYC-Qt。钱包和链数据不会丢。"
  exit 1
fi
BIN_OK=0
if [ -x "$SHELL_BIN" ] && [ ! -L "$SHELL_BIN" ] && [ "$(cat "$HASH_FILE" 2>/dev/null)" = "$SRC_HASH" ]; then
  CUR_BIN_HASH=$(/usr/bin/shasum -a 256 "$SHELL_BIN" 2>/dev/null | awk '{print $1}')
  if [ -n "$CUR_BIN_HASH" ] && [ "$CUR_BIN_HASH" = "$(cat "$BIN_HASH_FILE" 2>/dev/null)" ]; then
    BIN_OK=1
  fi
fi
if [ "$BIN_OK" != "1" ]; then
  osascript -e 'display notification "首次启动正在准备原生窗口，请稍候…" with title "CYC Core"' 2>/dev/null
  TMP_BIN=$(mktemp "$CACHE_DIR/.CYC-Core.tmp.XXXXXX") || exit 1
  if ! /usr/bin/xcrun swiftc -target arm64-apple-macos11.3 -o "$TMP_BIN" "$SHELL_SRC" -framework Cocoa -framework WebKit >"$CACHE_DIR/compile.log" 2>&1; then
    rm -f "$TMP_BIN"
    alert "CYC Core 原生窗口编译失败" "请确认已安装 Apple 命令行工具（终端执行 xcode-select --install），然后重新打开 CYC-Qt。日志在 ~/Library/Application Support/CYC-Qt/compile.log。钱包和链数据不会丢。"
    exit 1
  fi
  chmod 700 "$TMP_BIN"
  mv -f "$TMP_BIN" "$SHELL_BIN"
  printf '%s\n' "$SRC_HASH" > "$HASH_FILE"
  /usr/bin/shasum -a 256 "$SHELL_BIN" 2>/dev/null | awk '{print $1}' > "$BIN_HASH_FILE"
  chmod 600 "$HASH_FILE" "$BIN_HASH_FILE" 2>/dev/null
fi
# 单实例靠 Swift 侧 flock（pgrep 子串可伪造，已删）。
# 旧节点处理：健康则复用开窗；占内部通道但界面失效的旧 CYC 节点自动结束重启；
# 非 CYC 程序占用则明确报错，绝不误杀、绝不开浏览器冒充。
port_open() {
  /usr/bin/python3 -c "import socket; s=socket.socket(); s.settimeout(1); s.connect(('127.0.0.1',28332))" 2>/dev/null
}
node_current() {
  # 带本机 UI 令牌验明是当前版节点；旧版/冒充进程一律不算健康。
  /usr/bin/python3 -c "
import os,urllib.request,sys
tok=''
try:
    tok=open(os.path.expanduser('~/Library/Application Support/CYC/.ui-token')).read().strip()
except Exception:
    pass
req=urllib.request.Request('http://127.0.0.1:28332/api/whoami',headers={'X-CYC-Token':tok})
try:
    body=urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=3).read().decode(errors='ignore')
except Exception:
    body=''
sys.exit(0 if ('\"1.0.27\"' in body) else 1)
" 2>/dev/null
}
stop_old_graceful() {
  /usr/bin/python3 -c "
import json,os,urllib.request
tok=''
try:
    tok=open(os.path.expanduser('~/Library/Application Support/CYC/.ui-token')).read().strip()
except Exception:
    pass
req=urllib.request.Request('http://127.0.0.1:28332/api/console',
    data=json.dumps({'method':'stop','params':[]}).encode(),
    headers={'Content-Type':'application/json','X-CYC-Token':tok})
try:
    urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=3).read()
except Exception:
    pass
" 2>/dev/null
}
if port_open && ! node_current; then
  OLD_PID=$(lsof -ti tcp:28332 -sTCP:LISTEN 2>/dev/null | head -1)
  OLD_CMD=""; OLD_UID=""; OLD_START=""
  if [ -n "$OLD_PID" ]; then
    OLD_CMD=$(ps -p "$OLD_PID" -o command= 2>/dev/null)
    OLD_UID=$(ps -p "$OLD_PID" -o uid= 2>/dev/null | tr -d ' ')
    OLD_START=$(ps -p "$OLD_PID" -o lstart= 2>/dev/null)
  fi
  case "$OLD_CMD" in
    *cycd.py*)
      if [ "$OLD_UID" != "$(id -u)" ]; then
        alert "CYC Core 无法启动" "内部通道被其他用户的程序占用。请退出占用程序后重新打开 CYC-Qt。钱包和链数据不会丢。"
        exit 1
      fi
      stop_old_graceful
      i=0
      while [ $i -lt 20 ] && port_open; do
        i=$((i+1)); sleep 0.5
      done
      if port_open; then kill "$OLD_PID" 2>/dev/null; fi
      i=0
      while [ $i -lt 20 ] && port_open; do
        i=$((i+1)); sleep 0.5
      done
      if port_open; then
        # 强杀前再确认 UID/命令/启动时间全一致，防 PID 复用误杀
        NOW_CMD=$(ps -p "$OLD_PID" -o command= 2>/dev/null)
        NOW_UID=$(ps -p "$OLD_PID" -o uid= 2>/dev/null | tr -d ' ')
        NOW_START=$(ps -p "$OLD_PID" -o lstart= 2>/dev/null)
        case "$NOW_CMD" in
          *cycd.py*)
            if [ "$NOW_UID" = "$(id -u)" ] && [ "$NOW_START" = "$OLD_START" ]; then
              kill -9 "$OLD_PID" 2>/dev/null; sleep 1
            fi ;;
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
  <key>CFBundleVersion</key><string>1.0.27</string>
  <key>CFBundleShortVersionString</key><string>1.0.27</string>
  <key>CFBundleExecutable</key><string>CYC-Qt</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>LSMinimumSystemVersion</key><string>11.3</string>
</dict>
</plist>
'''

def copy(src, dst, executable=False):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copyfile(src, dst)
    os.chmod(dst, 0o755 if executable else 0o644)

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
    plist = INFO_PLIST
    if not os.path.exists(os.path.join(app_res, 'AppIcon.icns')):
        plist = plist.replace(
            '  <key>CFBundleIconFile</key><string>AppIcon</string>\n', '')
    with open(os.path.join(DIST, 'CYC-Qt.app', 'Contents', 'Info.plist'), 'w') as f:
        f.write(plist)
    os.chmod(os.path.join(DIST, 'CYC-Qt.app', 'Contents', 'Info.plist'), 0o644)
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
        f.write('# CYC Core 1.0.27 documentation\n\n'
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
    # zip（显式权限 0644/0755，原子落盘）
    zip_tmp = ZIP + '.tmp'
    if os.path.exists(zip_tmp):
        os.remove(zip_tmp)
    with zipfile.ZipFile(zip_tmp, 'w', zipfile.ZIP_DEFLATED) as z:
        for base, _dirs, files in os.walk(DIST):
            if '__pycache__' in base:
                continue
            for name in sorted(files):
                path = os.path.join(base, name)
                arc = os.path.join(DIST_NAME, os.path.relpath(path, DIST))
                info = zipfile.ZipInfo(arc)
                mode = 0o100755 if os.access(path, os.X_OK) else 0o100644
                info.external_attr = mode << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(info, open(path, 'rb').read())
    os.replace(zip_tmp, ZIP)
    print(f'包目录 {DIST}')
    print(f'发布包 {ZIP} {os.path.getsize(ZIP)} 字节，SHA256SUMS {len(entries)} 条')

if __name__ == '__main__':
    main()
