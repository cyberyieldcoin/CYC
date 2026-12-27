#!/usr/bin/env python3
"""组装 CYC Core 1.0.27 Windows x64 发布包（Bitcoin Core Windows 包模式）。

不改 Mac 包：独立脚本、独立产物 CYC-Core-1.0.27-win64.zip。
捆绑官方 python.org embeddable Python（免安装），下载校验和写死核对。
用法：python3 build_windows_package.py [embed-zip 路径]
  默认 /tmp/cyc-win/python-3.13.17-embed-amd64.zip，不存在则从
  python.org 官方地址下载并核 SHA-256。
启动器 CYC-Qt.exe 用 mingw-w64 交叉编译 win-launcher.c（带蓝 CY 图标），
是 WebView2 原生窗口外壳：运行时用系统自带 Evergreen 运行时不捆绑，
只在 exe 旁放微软官方 WebView2Loader.dll（来源/哈希见
src/third_party/webview2/README.md，构建时校验写死哈希）。
"""
import hashlib, os, shutil, subprocess, sys, urllib.request, zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
DIST_NAME = 'CYC-Core-1.0.27-win64'
DIST = os.path.join(ROOT, DIST_NAME)
ZIP = os.path.join(ROOT, DIST_NAME + '.zip')
ICON = os.path.expanduser('~/workspace/cyc-coin/cyc-icon.png')
WHITEPAPER = os.path.expanduser('~/workspace/cyc-coin/whitepaper.md')

PY_VERSION = '3.13.17'
PY_EMBED_NAME = f'python-{PY_VERSION}-embed-amd64.zip'
PY_EMBED_URL = f'https://www.python.org/ftp/python/{PY_VERSION}/{PY_EMBED_NAME}'
# python.org 官方发布页公布的 SHA-256（2026-12-24 核对一致）
PY_EMBED_SHA256 = ('9e35319bffedab8b36ad44d8f377cb4f'
                   '1733bcec257a0b6d04d94f01486ddb38')

# WebView2 SDK（微软官方 NuGet Microsoft.Web.WebView2 1.0.7443.33，
# 2026-12-24 审计；nupkg SHA-256 a570cb0767db31c525040c4f889aa32ced
# bd71ff92d5fc2e0e98b85f9530d44b）。只 vendor 头文件 + x64 Loader DLL，
# 运行时用系统 Evergreen 不捆绑。升级须重新审计并同步改这里与
# src/third_party/webview2/README.md。
WEBVIEW2_DIR = os.path.join(ROOT, 'src', 'third_party', 'webview2')
WEBVIEW2_SHA256 = {
    'WebView2.h': ('730fa7bf0c90f0f3caebff4a2fd3827'
                   'afa894c67bbc8fe06ffff0037183c9198'),
    'WebView2Loader.dll': ('dd047a017443d2464760e48a135908e9'
                           '5a87d4b2a08e12e2b60ce54d94596044'),
}

README_WIN = '''# Cyber Yield Coin (CYC) Core 1.0.27 for Windows (64-bit)

CYC is an independent local test chain, not connected to the Bitcoin
network. Its coins have no real value and must not be publicly sold or
used to raise funds. The rules replicate Satoshi's original design
(2008 whitepaper + 2009 original implementation); later additions
(SegWit, Taproot, Lightning, mnemonic phrases, RBF, wallet encryption)
are intentionally not included.

Whitepaper: `doc/whitepaper.md`.

## Quick start

1. Unzip `CYC-Core-1.0.27-win64.zip` to a normal folder
   (for example your Desktop). Do not run it from inside the zip.
2. Double-click `CYC-Qt.exe`. If Windows SmartScreen says
   "Windows protected your PC", click **More info**, then **Run anyway**
   (the package is not code-signed).
3. The CYC Core wallet window opens (a native window, not a browser).
   The node connects to the built-in seed node and syncs the chain by
   itself; no address to type in, nothing to configure. The window
   uses the Microsoft Edge WebView2 Runtime that ships with Windows
   10/11; if it is missing, CYC-Qt says so and offers Microsoft's
   free Evergreen runtime download instead of opening a browser.
4. To mine: **Settings -> Mining...**, pick the thread count, start.
   Difficulty starts at the original launch difficulty 1 (about
   4.3 billion hashes per block on average) and retargets every
   2016 blocks toward 10 minutes per block. A mined coinbase needs
   **100 confirmations** before it can be spent. That is the original
   Bitcoin rhythm, not a fault.

No Python installation is needed: an official python.org embeddable
Python 3.13.17 (64-bit) is bundled in the `python\\` folder
(SHA-256 of the official embeddable zip:
`9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38`).
The bundled runtime is trimmed to the standard-library modules CYC
actually uses (unused extension modules such as sqlite3/tkinter-style
components are removed); the node, wallet, mining and CLI commands
are unaffected.

To stop the node: close the CYC Core window (it saves all data and
stops mining first), or run `stop` in the wallet console
(**Tools -> Console**), or `bin\\cyc-cli.bat stop` in a terminal.
Keep `WebView2Loader.dll` next to `CYC-Qt.exe`; it is part of the
wallet window.

## Data directory

```
%APPDATA%\\CYC\\
|-- blocks\\blocks.json          block tree (including fork blocks)
|-- chainstate\\utxo.json        UTXO set
|-- wallets\\default\\wallet.dat  wallet (private keys + keypool)
|-- cyc.conf                     configuration (sample: doc\\cyc.conf)
|-- debug.log                    log (contains no private keys)
|-- .cookie                      RPC authentication cookie
|-- mempool.dat / peers.dat / banlist.json
|-- webview2\\                    wallet-window cache (safe to delete)
```

The wallet is **unencrypted**, as in the original 2009 release:
whoever obtains `wallet.dat` can spend the coins, and losing the file
means losing the coins (there is no mnemonic recovery). Back it up
(**File -> Backup Wallet**) and keep the backup somewhere safe.
Never send `wallet.dat` or a private key to anyone.

## Package layout (like Bitcoin Core for Windows)

| Bitcoin | CYC |
| --- | --- |
| bitcoin-qt.exe | `CYC-Qt.exe` |
| bitcoind | `bin\\cycd.bat` |
| bitcoin-cli | `bin\\cyc-cli.bat` |
| bitcoin-tx | `bin\\cyc-tx.bat` |
| bitcoin-wallet | `bin\\cyc-wallet.bat` |
| bitcoin.conf | `cyc.conf` |
| `%APPDATA%\\Bitcoin` | `%APPDATA%\\CYC` |
| P2P 8333 / RPC 8332 | P2P 28333 / RPC 28332 |

All four commands support `--help` / `--version`.
`cycd` options: `-datadir -conf -rpcport -port -server -txindex
-addnode -dnsseed -seednode -wallet -lan -help -version`
(on Windows `-daemon` runs in the foreground; use `CYC-Qt.exe` for
the wallet window). `cyc-cli` supports `-datadir -rpcport`.

## Verify the package

`SHA256SUMS` lists the SHA-256 of every file in this package.
In PowerShell: `Get-FileHash .\\CYC-Qt.exe -Algorithm SHA256`
and compare with the matching line in `SHA256SUMS`.
'''

BAT = ('@echo off\r\nset PYTHONUTF8=1\r\nset PYTHONIOENCODING=utf-8\r\n'
       'set PYTHONDONTWRITEBYTECODE=1\r\n'
       '"%~dp0..\\python\\python.exe" "%~dp0..\\lib\\cyc\\{script}" %*\r\n')

# ---------------------------------------------------------------------------
# 瘦身（2026-12-24 king 解锁授权：只砍用不上的 Python 标准库/冗余 pyd/dll，
# 共识/种子/界面/创世/启动器/bin/*.bat/%APPDATA%\CYC 一字不动，Mac 包不碰）
#
# 依据（三重核查，宁可保守）：
# 1. CYC 实际 import：argparse/base64/copy/hashlib/hmac/json/math/os/secrets/
#    socket/subprocess/sys/threading/time/traceback/tempfile/webbrowser/
#    http.server/urllib.parse（cycd）+ urllib.request/error（cyc-cli）
#    + 本地 cyc_crypto/gpu_miner，无动态 import；矿工子进程是内嵌 worker
#    代码写到 datadir 再用同一 python 启动（只用 base64/hashlib/json/sys）；
#    GPU worker（gpu_miner.py 物化到 datadir）用 ctypes 加载系统
#    OpenCL.dll，故 _ctypes.pyd/libffi-8.dll/ctypes 包必须保留（见下）。
# 2. Wine 下用捆绑 Python 3.13.17 真 import 上述全部模块并实操
#    （hashlib/secrets/tempfile/webbrowser.get/argparse 格式化/subprocess
#    子进程/ThreadingHTTPServer 绑定/socket 绑定）后 dump sys.modules，
#    得到真实传递闭包（email/html/mimetypes/ipaddress/ssl/selectors/
#    socketserver/shutil/shlex/gettext/locale/enum/datetime/random 等）。
# 3. 静态扫描保留模块的全部 import（含函数内懒 import），逐个判定：
#    - unicodedata.pyd 必须留：http.client 对 host 做 .encode('idna')
#      -> encodings.idna -> stringprep -> unicodedata，cyc-cli 每条 RPC
#      都走这条路；urllib.parse 规范化 netloc 也用它。不能砍。
#    - _hashlib/_ssl/libcrypto-3/libssl-3 必须留：hashlib 走 OpenSSL，
#      urllib.request 顶层 try import ssl（https handler 注册）。
#    - _socket/select 必须留：socket/socketserver/selectors/http.server。
#    - ast 保留：traceback 格式化 caret 锚点时懒 import ast，砍掉会让
#      报错路径二次崩；difflib+heapq 保留：argparse 错误建议路径保守保留
#      （difflib 依赖 heapq）；tokenize/token 保留：linecache 依赖；
#      calendar/_strptime 保留：datetime.strptime/email.utils 懒依赖。
#    - bz2/lzma 可砍：shutil 里是 try/except 可选导入，砍后仅
#      shutil 归档与 encodings 的 bz2 codec 不可用，CYC 都不用。
#    - ftplib/getpass（urllib.request 的 FTP/代理认证懒导入）、
#      tarfile/zipfile（shutil 归档函数）、logging（hashlib 缺算法
#      属性路径；hashlib.new 不走它，ripemd160 缺失由 cyc_crypto 纯
#      Python 兜底）、pathlib（json.tool）、statistics（random 自测）、
#      importlib/zipimport.pyc（zipimport 是 frozen builtin，zip 内的
#      .pyc 不可能是引导它的那份）等懒导入均不在 CYC 调用路径上，可砍。
#    - encodings 整包全留（任务定版），email/http/urllib/json/re/html/
#      collections 整包留（传递依赖子模块多，逐个拆风险大于收益）。
# 升级 Python 版本时：下面断言会因文件/模块清单变化直接失败，须重新核查
# 闭包后再更新白名单，不许静默带过。
# ---------------------------------------------------------------------------

# 删除的顶层文件 -> 理由（CYC 及其传递依赖均不 import）
PY_REMOVE_FILES = {
    '_asyncio.pyd': 'asyncio 未用（节点用 threading+socketserver）',
    '_bz2.pyd': 'bz2 未用（shutil 可选导入，try/except 兜底）',
    '_decimal.pyd': 'decimal 未用',
    '_elementtree.pyd': 'xml.etree 未用',
    '_lzma.pyd': 'lzma 未用（shutil 可选导入，try/except 兜底）',
    '_multiprocessing.pyd': 'multiprocessing 未用（挖矿用 subprocess）',
    '_overlapped.pyd': 'asyncio Windows 重叠 I/O，未用',
    '_queue.pyd': 'queue 未用',
    '_sqlite3.pyd': 'sqlite3 未用（链/钱包是 JSON 文件）',
    '_uuid.pyd': 'uuid 未用',
    '_wmi.pyd': 'platform WMI 查询，未用',
    '_zoneinfo.pyd': 'zoneinfo 未用',
    'pyexpat.pyd': 'xml.parsers.expat 未用',
    'sqlite3.dll': '_sqlite3 的依赖，随 _sqlite3 一起删',
    'winsound.pyd': 'winsound 未用',
    'python.cat': '签名目录文件，运行时不需要',
}

# 必须保留的顶层文件（删错任何一个节点就起不来，构建时断言存在）
PY_KEEP_FILES = {
    'python.exe',        # bin/*.bat 与矿工子进程（sys.executable）
    'pythonw.exe',       # CYC-Qt.exe 启动器拉起它
    'python3.dll', 'python313.dll', 'python313.zip', 'python313._pth',
    'LICENSE.txt',       # Python 许可证，保留
    '_ctypes.pyd',       # gpu_miner ctypes 加载系统 OpenCL.dll（GPU 挖矿）
    'libffi-8.dll',      # _ctypes 的依赖
    '_hashlib.pyd',      # hashlib -> OpenSSL
    '_socket.pyd',       # socket
    '_ssl.pyd',          # ssl（urllib.request 导入）
    'select.pyd',        # selectors/socketserver/http.server
    'unicodedata.pyd',   # idna/stringprep/urllib.parse，见上方核查
    'libcrypto-3.dll',   # _hashlib/_ssl 依赖
    'libssl-3.dll',      # _ssl 依赖
    'vcruntime140.dll', 'vcruntime140_1.dll',  # MSVC 运行时
}

# python313.zip 白名单：整包保留的标准库包
STDLIB_KEEP_PACKAGES = {
    'ctypes',       # gpu_miner 加载 OpenCL.dll（GPU 挖矿，含 util 子模块）
    'encodings',    # 任务定版全留（含 idna -> stringprep/unicodedata）
    'collections',  # threading/argparse/email 等传递依赖
    'email',        # urllib.request/http.client 解析 HTTP 头
    'http',         # http.server（界面/RPC）+ http.client（cyc-cli）
    'urllib',       # urllib.parse（cycd）+ urllib.request/error（cyc-cli）
    'json',         # 链/钱包/RPC 序列化
    're',           # argparse/email/http 等传递依赖
    'html',         # http.server 转义 + html.entities
}

# python313.zip 白名单：单文件模块（CYC 直接 import + 实测传递闭包
# + 上方注明的保守懒导入保留项；其余一律删除）
STDLIB_KEEP_MODULES = {
    '__future__', '_collections_abc', '_colorize', '_markupbase',
    '_py_abc', '_strptime', '_threading_local', '_weakrefset',
    '_compression',  # gzip 的依赖
    'abc', 'argparse', 'ast', 'base64', 'bisect', 'calendar', 'codecs',
    'contextlib', 'contextvars', 'copy', 'copyreg', 'datetime',
    'difflib', 'enum', 'fnmatch', 'functools', 'genericpath', 'gettext',
    'gzip',  # cycd 顶层 import（区块压缩同步）；2026-12-26 真机实锤：
             # 砍掉它节点 import 即死、pythonw 吞报错、窗口闪退
    'hashlib', 'heapq', 'hmac', 'io', 'ipaddress', 'keyword',
    'linecache', 'locale', 'mimetypes', 'ntpath', 'nturl2path',
    'numbers', 'operator', 'os', 'posixpath', 'quopri', 'random',
    'reprlib', 'secrets', 'selectors', 'shlex', 'shutil', 'signal',
    'socket', 'socketserver', 'ssl', 'stat', 'string', 'stringprep',
    'struct', 'subprocess',
    'sysconfig',  # ctypes/__init__.py 顶层 import sysconfig，缺它 GPU
                  # 挖矿在 Windows 上直接不可用（Wine 实测 2026-12-24）
    'tempfile', 'textwrap', 'threading',
    'uuid',  # gpu_miner.materialize_self 懒 import（GPU 挖矿启动路径，
             # _uuid.pyd 已删、uuid.py 纯 Python 兜底可用）
    'token', 'tokenize', 'traceback', 'types', 'warnings', 'weakref',
    'webbrowser',
}


def slim_python(pydir):
    """砍掉捆绑 Python 里 CYC 用不上的部分（可复现，白名单见上）。

    只动 python/ 目录：删冗余 .pyd/.dll/python.cat，并按白名单重写
    python313.zip。返回 (删文件省字节, zip 瘦身前字节, zip 瘦身后字节)。
    """
    removed_bytes = 0
    for name, reason in sorted(PY_REMOVE_FILES.items()):
        path = os.path.join(pydir, name)
        if not os.path.isfile(path):
            raise SystemExit(
                f'瘦身清单与 embeddable 包不符：{name} 不存在，'
                'Python 版本可能已变，须重新核查闭包后再打包')
        removed_bytes += os.path.getsize(path)
        os.remove(path)
        print(f'瘦身删 {name}（{reason}）')
    for name in sorted(PY_KEEP_FILES):
        if not os.path.isfile(os.path.join(pydir, name)):
            raise SystemExit(f'瘦身后缺必需文件 {name}，拒绝打包')
    # 按白名单重写标准库 zip（保留原条目名/时间戳，deflate 9 级）
    zip_path = os.path.join(pydir, 'python313.zip')
    before = os.path.getsize(zip_path)
    keep_top = STDLIB_KEEP_PACKAGES | STDLIB_KEEP_MODULES
    with zipfile.ZipFile(zip_path) as zin:
        infos = zin.infolist()
        available = set()
        for info in infos:
            top = info.filename.split('/')[0]
            available.add(top[:-4] if top.endswith('.pyc') else top)
        missing = keep_top - available
        if missing:
            raise SystemExit(
                f'白名单模块在 python313.zip 中不存在: {sorted(missing)}，'
                'Python 版本可能已变，须重新核查闭包后再打包')
        kept = [i for i in infos
                if (i.filename.split('/')[0][:-4]
                    if i.filename.split('/')[0].endswith('.pyc')
                    else i.filename.split('/')[0]) in keep_top]
        tmp_path = zip_path + '.slim'
        with zipfile.ZipFile(tmp_path, 'w', zipfile.ZIP_DEFLATED,
                             compresslevel=9) as zout:
            for info in kept:
                zi = zipfile.ZipInfo(info.filename, info.date_time)
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.external_attr = info.external_attr
                zout.writestr(zi, zin.read(info.filename))
    os.replace(tmp_path, zip_path)
    after = os.path.getsize(zip_path)
    print(f'瘦身 python313.zip: {before} -> {after} 字节'
          f'（条目 {len(infos)} -> {len(kept)}），'
          f'删顶层文件省 {removed_bytes} 字节（未压缩口径）')
    return removed_bytes, before, after


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def ensure_embed_zip(path):
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        print(f'下载官方 embeddable Python: {PY_EMBED_URL}')
        urllib.request.urlretrieve(PY_EMBED_URL, path)
    digest = sha256_file(path)
    if digest != PY_EMBED_SHA256:
        raise SystemExit(f'embeddable Python SHA-256 不符，拒绝打包:\n'
                         f'  实际 {digest}\n  官方 {PY_EMBED_SHA256}')
    print(f'embeddable Python {PY_VERSION} SHA-256 与 python.org 官方一致')
    return path


def copy(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copyfile(src, dst)


def build_launcher(dst_exe):
    gcc = shutil.which('x86_64-w64-mingw32-gcc')
    windres = shutil.which('x86_64-w64-mingw32-windres')
    if not gcc or not windres:
        # 无 mingw 时复用上一版已编译启动器（win-launcher.c 未改动），
        # 版本字符串等长替换；找不到旧 exe 才停。
        import glob, re
        cands = []
        for c in glob.glob(os.path.join(
                ROOT, 'CYC-Core-*-win64', 'CYC-Qt.exe')):
            m = re.search(r'CYC-Core-(\d+)\.(\d+)\.(\d+)-win64', c)
            if m and DIST_NAME not in c:
                cands.append((tuple(int(x) for x in m.groups()), c))
        if not cands:
            raise SystemExit('缺 mingw-w64 且无旧启动器可复用，停下来报告')
        cands.sort()
        old_ver = '.'.join(str(x) for x in cands[-1][0])
        if len(old_ver) != len('1.0.27'):
            raise SystemExit(f'旧启动器版本 {old_ver} 与 1.0.27 不等长，'
                             '二进制版本串不能等长替换，停下来报告')
        data = open(cands[-1][1], 'rb').read()
        # 等长替换 ascii 文件夹名与 utf16le FileVersion/ProductVersion
        n_ascii = data.count(old_ver.encode())
        n_utf16 = data.count(old_ver.encode('utf-16le'))
        data = data.replace(old_ver.encode(), b'1.0.27')
        data = data.replace(old_ver.encode('utf-16le'),
                            '1.0.27'.encode('utf-16le'))
        if old_ver.encode() in data or \
                old_ver.encode('utf-16le') in data:
            raise SystemExit('启动器旧版本串未替换干净，拒绝打包')
        with open(dst_exe, 'wb') as f:
            f.write(data)
        print(f'启动器复用 {cands[-1][1]}（无 mingw，{old_ver}->1.0.27 '
              f'等长替换 ascii {n_ascii} 处/utf16 {n_utf16} 处）')
        return
    # WebView2 SDK vendor 文件先核写死哈希，不符拒绝打包（防换文件）
    for name, expect in sorted(WEBVIEW2_SHA256.items()):
        path = os.path.join(WEBVIEW2_DIR, name)
        if not os.path.isfile(path) or sha256_file(path) != expect:
            raise SystemExit(
                f'WebView2 SDK 文件 {name} 缺失或 SHA-256 与审计记录不符，'
                '拒绝打包；见 src/third_party/webview2/README.md')
    work = '/tmp/cyc-win/launcher'
    os.makedirs(work, exist_ok=True)
    # 蓝 CY 图标 -> .ico（多尺寸 PNG 内嵌）
    from PIL import Image
    img = Image.open(ICON).convert('RGBA')
    ico = os.path.join(work, 'cyc.ico')
    img.save(ico, format='ICO',
             sizes=[(16, 16), (24, 24), (32, 32), (48, 48),
                    (64, 64), (128, 128), (256, 256)])
    rc = os.path.join(work, 'launcher.rc')
    with open(rc, 'w') as f:
        f.write('1 ICON "cyc.ico"\n')
        f.write('1 VERSIONINFO\nFILEVERSION 1,0,26,0\nPRODUCTVERSION 1,0,26,0\n'
                'BEGIN\n  BLOCK "StringFileInfo"\n  BEGIN\n'
                '    BLOCK "040904b0"\n    BEGIN\n'
                '      VALUE "CompanyName", "Cyber Yield Coin"\n'
                '      VALUE "FileDescription", "Cyber Yield Coin (CYC) Core"\n'
                '      VALUE "FileVersion", "1.0.27"\n'
                '      VALUE "InternalName", "CYC-Qt"\n'
                '      VALUE "OriginalFilename", "CYC-Qt.exe"\n'
                '      VALUE "ProductName", "Cyber Yield Coin (CYC) Core"\n'
                '      VALUE "ProductVersion", "1.0.27"\n'
                '    END\n  END\n'
                '  BLOCK "VarFileInfo"\n  BEGIN\n'
                '    VALUE "Translation", 0x409, 1200\n  END\nEND\n')
    res = os.path.join(work, 'launcher.res')
    subprocess.run([windres, rc, '-O', 'coff', '-o', res],
                   check=True, cwd=work)
    # WebView2 原生窗口外壳；Loader DLL 动态加载（缺运行时给友好报错，
    # 不链接 import lib）。-isystem 压微软头文件的 mingw 警告噪音。
    subprocess.run([gcc, '-O2', '-mwindows', '-static-libgcc',
                    '-Wall', '-Wextra', '-Wno-unused-parameter',
                    '-Wno-cast-function-type',
                    '-isystem', WEBVIEW2_DIR,
                    '-o', dst_exe,
                    os.path.join(ROOT, 'win-launcher.c'), res,
                    '-lws2_32', '-liphlpapi', '-lshell32',
                    '-lole32', '-lcomdlg32', '-luuid'],
                   check=True)
    print(f'启动器已编译: {dst_exe} {os.path.getsize(dst_exe)} 字节')


def main():
    embed = ensure_embed_zip(
        sys.argv[1] if len(sys.argv) > 1
        else f'/tmp/cyc-win/{PY_EMBED_NAME}')
    if os.path.exists(DIST):
        shutil.rmtree(DIST)
    src = os.path.join(ROOT, 'src')
    lib = os.path.join(DIST, 'lib', 'cyc')
    bin_dir = os.path.join(DIST, 'bin')
    doc = os.path.join(DIST, 'doc')
    pydir = os.path.join(DIST, 'python')
    for d in (lib, bin_dir, doc, pydir):
        os.makedirs(d, exist_ok=True)
    # 节点代码（与 Mac 包同一份源码，含 Windows datadir 适配）
    for name in ('cycd.py', 'cyc_crypto.py', 'ui.html',
                 'cyc-miner-worker.py', 'gpu_miner.py', 'metal-miner.swift'):
        copy(os.path.join(src, name), os.path.join(lib, name))
    for name, pyname in (('cyc-cli', 'cyc-cli.py'),
                         ('cyc-tx', 'cyc-tx.py'),
                         ('cyc-wallet', 'cyc-wallet.py')):
        copy(os.path.join(src, name), os.path.join(lib, pyname))
    copy(ICON, os.path.join(lib, 'cyc-coin.png'))
    # bin 四命令（.bat 包装，调用捆绑 Python）
    for bat, script in (('cycd.bat', 'cycd.py'),
                        ('cyc-cli.bat', 'cyc-cli.py'),
                        ('cyc-tx.bat', 'cyc-tx.py'),
                        ('cyc-wallet.bat', 'cyc-wallet.py')):
        with open(os.path.join(bin_dir, bat), 'w', newline='') as f:
            f.write(BAT.format(script=script))
    # 捆绑官方 embeddable Python，并按白名单瘦身（见文件上方核查说明）
    with zipfile.ZipFile(embed) as z:
        z.extractall(pydir)
    slim_python(pydir)
    # _pth 加 lib\cyc，让 cycd 能 import cyc_crypto（embeddable 隔离模式
    # 不自动加脚本目录，路径相对 _pth 所在目录）
    pth = os.path.join(pydir, 'python313._pth')
    lines = open(pth).read().splitlines()
    if '..\\lib\\cyc' not in lines:
        lines.append('..\\lib\\cyc')
    with open(pth, 'w', newline='\r\n') as f:
        f.write('\n'.join(lines) + '\n')
    # 启动器真 .exe（蓝 CY 图标，WebView2 原生窗口外壳）+ 官方
    # WebView2Loader.dll 放 exe 旁（运行时用系统 Evergreen 不捆绑）
    build_launcher(os.path.join(DIST, 'CYC-Qt.exe'))
    copy(os.path.join(WEBVIEW2_DIR, 'WebView2Loader.dll'),
         os.path.join(DIST, 'WebView2Loader.dll'))
    # 文档
    with open(os.path.join(DIST, 'README.md'), 'w', encoding='utf-8') as f:
        f.write(README_WIN)
    copy(WHITEPAPER, os.path.join(doc, 'whitepaper.md'))
    sys.path.insert(0, src)
    import cycd
    with open(os.path.join(doc, 'cyc.conf'), 'w', encoding='utf-8') as f:
        f.write(cycd.DEFAULT_CONF)
    with open(os.path.join(doc, 'README.md'), 'w', encoding='utf-8') as f:
        f.write('# CYC Core 1.0.27 documentation\n\n'
                '- `whitepaper.md`: the CYC whitepaper\n'
                '- `cyc.conf`: sample configuration (like bitcoin.conf)\n'
                '- `../README.md`: install and wallet care (Windows)\n')
    # SHA256SUMS（相对路径用正斜杠，与 Mac 包一致）
    entries = []
    for base, _dirs, files in os.walk(DIST):
        if '__pycache__' in base:
            continue
        for name in sorted(files):
            path = os.path.join(base, name)
            rel = os.path.relpath(path, DIST).replace(os.sep, '/')
            if rel == 'SHA256SUMS':
                continue
            entries.append(f'{sha256_file(path)}  {rel}')
    with open(os.path.join(DIST, 'SHA256SUMS'), 'w', newline='\n') as f:
        f.write('\n'.join(sorted(entries)) + '\n')
    if os.path.exists(ZIP):
        os.remove(ZIP)
    # 外层 zip 用 deflate 9 级（只改压缩率，不改任何文件内容）
    with zipfile.ZipFile(ZIP, 'w', zipfile.ZIP_DEFLATED,
                         compresslevel=9) as z:
        for base, _dirs, files in os.walk(DIST):
            if '__pycache__' in base:
                continue
            for name in sorted(files):
                path = os.path.join(base, name)
                arc = DIST_NAME + '/' + os.path.relpath(
                    path, DIST).replace(os.sep, '/')
                z.write(path, arc)
    print(f'包目录 {DIST}')
    print(f'发布包 {ZIP} {os.path.getsize(ZIP)} 字节，'
          f'SHA256SUMS {len(entries)} 条，包 SHA-256 {sha256_file(ZIP)}')


if __name__ == '__main__':
    main()
