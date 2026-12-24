#!/usr/bin/env python3
"""组装 CYC Core 1.0.0 Windows x64 发布包（Bitcoin Core Windows 包模式）。

不改 Mac 包：独立脚本、独立产物 CYC-Core-1.0.0-win64.zip。
捆绑官方 python.org embeddable Python（免安装），下载校验和写死核对。
用法：python3 build_windows_package.py [embed-zip 路径]
  默认 /tmp/cyc-win/python-3.13.17-embed-amd64.zip，不存在则从
  python.org 官方地址下载并核 SHA-256。
启动器 CYC-Qt.exe 用 mingw-w64 交叉编译 win-launcher.c（带蓝 CY 图标）。
"""
import hashlib, os, shutil, subprocess, sys, urllib.request, zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
DIST_NAME = 'CYC-Core-1.0.0-win64'
DIST = os.path.join(ROOT, DIST_NAME)
ZIP = os.path.join(ROOT, DIST_NAME + '.zip')
ICON = os.path.join(ROOT, 'src', 'cyc-coin.png')
WHITEPAPER = os.path.join(ROOT, 'doc', 'whitepaper.md')

PY_VERSION = '3.13.17'
PY_EMBED_NAME = f'python-{PY_VERSION}-embed-amd64.zip'
PY_EMBED_URL = f'https://www.python.org/ftp/python/{PY_VERSION}/{PY_EMBED_NAME}'
# python.org 官方发布页公布的 SHA-256（2026-12-24 核对一致）
PY_EMBED_SHA256 = ('9e35319bffedab8b36ad44d8f377cb4f'
                   '1733bcec257a0b6d04d94f01486ddb38')

README_WIN = '''# Cyber Yield Coin (CYC) Core 1.0.0 for Windows (64-bit)

CYC is an independent local test chain, not connected to the Bitcoin
network. Its coins have no real value and must not be publicly sold or
used to raise funds. The rules replicate Satoshi's original design
(2008 whitepaper + 2009 original implementation); later additions
(SegWit, Taproot, Lightning, mnemonic phrases, RBF, wallet encryption)
are intentionally not included.

Whitepaper: `doc/whitepaper.md`.

## Quick start

1. Unzip `CYC-Core-1.0.0-win64.zip` to a normal folder
   (for example your Desktop). Do not run it from inside the zip.
2. Double-click `CYC-Qt.exe`. If Windows SmartScreen says
   "Windows protected your PC", click **More info**, then **Run anyway**
   (the package is not code-signed).
3. Your browser opens the wallet interface automatically. The node
   connects to the built-in seed node and syncs the chain by itself;
   no address to type in, nothing to configure.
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

To stop the node: run `stop` in the wallet console
(**Tools -> Console**), or `bin\\cyc-cli.bat stop` in a terminal.
Closing the browser tab does not stop the node.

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
background operation). `cyc-cli` supports `-datadir -rpcport`.

## Verify the package

`SHA256SUMS` lists the SHA-256 of every file in this package.
In PowerShell: `Get-FileHash .\\CYC-Qt.exe -Algorithm SHA256`
and compare with the matching line in `SHA256SUMS`.
'''

BAT = ('@echo off\r\nset PYTHONUTF8=1\r\nset PYTHONIOENCODING=utf-8\r\n'
       'set PYTHONDONTWRITEBYTECODE=1\r\n'
       '"%~dp0..\\python\\python.exe" "%~dp0..\\lib\\cyc\\{script}" %*\r\n')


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
        raise SystemExit('缺 mingw-w64 交叉编译器，无法做真 .exe 启动器，停下来报告')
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
        f.write('1 VERSIONINFO\nFILEVERSION 1,0,0,0\nPRODUCTVERSION 1,0,0,0\n'
                'BEGIN\n  BLOCK "StringFileInfo"\n  BEGIN\n'
                '    BLOCK "040904b0"\n    BEGIN\n'
                '      VALUE "CompanyName", "Cyber Yield Coin"\n'
                '      VALUE "FileDescription", "Cyber Yield Coin (CYC) Core"\n'
                '      VALUE "FileVersion", "1.0.0"\n'
                '      VALUE "InternalName", "CYC-Qt"\n'
                '      VALUE "OriginalFilename", "CYC-Qt.exe"\n'
                '      VALUE "ProductName", "Cyber Yield Coin (CYC) Core"\n'
                '      VALUE "ProductVersion", "1.0.0"\n'
                '    END\n  END\n'
                '  BLOCK "VarFileInfo"\n  BEGIN\n'
                '    VALUE "Translation", 0x409, 1200\n  END\nEND\n')
    res = os.path.join(work, 'launcher.res')
    subprocess.run([windres, rc, '-O', 'coff', '-o', res],
                   check=True, cwd=work)
    subprocess.run([gcc, '-O2', '-mwindows', '-static-libgcc',
                    '-o', dst_exe,
                    os.path.join(ROOT, 'win-launcher.c'), res,
                    '-lws2_32', '-liphlpapi', '-lshell32'],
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
                 'cyc-miner-worker.py'):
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
    # 捆绑官方 embeddable Python
    with zipfile.ZipFile(embed) as z:
        z.extractall(pydir)
    # _pth 加 lib\cyc，让 cycd 能 import cyc_crypto（embeddable 隔离模式
    # 不自动加脚本目录，路径相对 _pth 所在目录）
    pth = os.path.join(pydir, 'python313._pth')
    lines = open(pth).read().splitlines()
    if '..\\lib\\cyc' not in lines:
        lines.append('..\\lib\\cyc')
    with open(pth, 'w', newline='\r\n') as f:
        f.write('\n'.join(lines) + '\n')
    # 启动器真 .exe（蓝 CY 图标）
    build_launcher(os.path.join(DIST, 'CYC-Qt.exe'))
    # 文档
    with open(os.path.join(DIST, 'README.md'), 'w', encoding='utf-8') as f:
        f.write(README_WIN)
    copy(WHITEPAPER, os.path.join(doc, 'whitepaper.md'))
    sys.path.insert(0, src)
    import cycd
    with open(os.path.join(doc, 'cyc.conf'), 'w', encoding='utf-8') as f:
        f.write(cycd.DEFAULT_CONF)
    with open(os.path.join(doc, 'README.md'), 'w', encoding='utf-8') as f:
        f.write('# CYC Core 1.0.0 documentation\n\n'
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
    with zipfile.ZipFile(ZIP, 'w', zipfile.ZIP_DEFLATED) as z:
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
