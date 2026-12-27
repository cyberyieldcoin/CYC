#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows 发布包验收（Linux 上可跑的结构/完整性检查）。

运行：cd ~/workspace/cyc-node && python3 build_windows_package.py \
      && python3 tests/windows_package_tests.py
注意：这不是 Windows 真机运行验证；真机双击/SmartScreen/挖矿
需在真实 Windows 上确认。
"""
import hashlib, os, re, sys, zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIST_NAME = 'CYC-Core-1.0.15-win64'
DIST = os.path.join(ROOT, DIST_NAME)
ZIP = os.path.join(ROOT, DIST_NAME + '.zip')
RESULTS = []


def check(name, cond, detail=''):
    RESULTS.append(bool(cond))
    print(('PASS ' if cond else 'FAIL ') + name +
          (' ' + str(detail) if detail else ''))


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def main():
    check('win包zip存在', os.path.isfile(ZIP),
          f'{os.path.getsize(ZIP) if os.path.isfile(ZIP) else 0}字节')
    # 结构完整
    required = [
        'CYC-Qt.exe', 'WebView2Loader.dll', 'README.md', 'SHA256SUMS',
        'bin/cycd.bat', 'bin/cyc-cli.bat', 'bin/cyc-tx.bat',
        'bin/cyc-wallet.bat',
        'lib/cyc/cycd.py', 'lib/cyc/cyc_crypto.py', 'lib/cyc/ui.html',
        'lib/cyc/cyc-miner-worker.py', 'lib/cyc/gpu_miner.py',
        'lib/cyc/metal-miner.swift', 'lib/cyc/cyc-cli.py',
        'lib/cyc/cyc-tx.py', 'lib/cyc/cyc-wallet.py',
        'lib/cyc/cyc-coin.png',
        'python/python.exe', 'python/pythonw.exe', 'python/python313.dll',
        'python/python3.dll', 'python/python313.zip',
        'python/python313._pth', 'python/LICENSE.txt',
        'doc/whitepaper.md', 'doc/cyc.conf', 'doc/README.md',
    ]
    missing = [r for r in required
               if not os.path.isfile(os.path.join(DIST, *r.split('/')))]
    check('包结构完整', not missing, f'missing={missing}')
    # 启动器是真 PE 可执行文件（MZ + PE 签名，x86-64）
    exe = open(os.path.join(DIST, 'CYC-Qt.exe'), 'rb').read()
    pe_off = int.from_bytes(exe[0x3c:0x40], 'little')
    machine = int.from_bytes(exe[pe_off + 4:pe_off + 6], 'little')
    check('CYC-Qt.exe为x86-64 PE', exe[:2] == b'MZ'
          and exe[pe_off:pe_off + 4] == b'PE\0\0' and machine == 0x8664,
          f'{len(exe)}字节 machine={machine:#x}')
    # WebView2 原生窗口外壳：官方 Loader DLL 在 exe 旁且哈希与审计一致
    # （Microsoft.Web.WebView2 1.0.4443.33 x64），运行时不捆绑
    loader = os.path.join(DIST, 'WebView2Loader.dll')
    check('WebView2Loader.dll为官方审计哈希',
          os.path.isfile(loader) and sha256_file(loader) ==
          'dd047a017443d2464760e48a135908e95a87d4b2a08e12e2b60ce54d94596044',
          f'{os.path.getsize(loader) if os.path.isfile(loader) else 0}字节')
    # 外壳含原生窗口标题与运行时缺失报错文案（不偷偷开浏览器冒充）
    check('CYC-Qt.exe含窗口标题与运行时缺失文案',
          'CYC Core - Wallet'.encode('utf-16-le') in exe
          and b'Microsoft Edge WebView2 Runtime' in exe
          and b'was not found on this computer' in exe)
    # _pth 含 lib\cyc（embeddable 隔离模式 import 路径）
    pth = open(os.path.join(DIST, 'python', 'python313._pth')).read()
    check('_pth含lib\\cyc路径', '..\\lib\\cyc' in pth, pth.replace('\n', '|'))
    # bat 包装指向捆绑 Python 与 lib 脚本
    bat = open(os.path.join(DIST, 'bin', 'cyc-cli.bat'), 'rb').read()
    check('bat包装指向捆绑Python', b'python\\python.exe' in bat
          and b'lib\\cyc\\cyc-cli.py' in bat and b'\r\n' in bat)
    # SHA256SUMS 全对且覆盖全部文件
    lines = open(os.path.join(DIST, 'SHA256SUMS')).read().strip().splitlines()
    bad, covered = [], set()
    for line in lines:
        digest, rel = line.split('  ', 1)
        covered.add(rel)
        if sha256_file(os.path.join(DIST, *rel.split('/'))) != digest:
            bad.append(rel)
    all_files = set()
    for base, _dirs, files in os.walk(DIST):
        for name in files:
            rel = os.path.relpath(os.path.join(base, name), DIST)
            all_files.add(rel.replace(os.sep, '/'))
    check('SHA256SUMS校验全对', not bad, f'{len(lines)}条 bad={bad}')
    check('SHA256SUMS覆盖全部文件', covered == all_files - {'SHA256SUMS'},
          f'covered={len(covered)} files={len(all_files)}')
    # zip 内容与目录一致
    with zipfile.ZipFile(ZIP) as z:
        names = set(z.namelist())
    expect = {DIST_NAME + '/' + r for r in all_files}
    check('zip内容与目录一致', names == expect,
          f'zip={len(names)} expect={len(expect)}')
    # 无钱包/私钥/个人信息/__pycache__
    text_ext = ('.py', '.html', '.md', '.bat', '.conf', '._pth', '.txt')
    leaks = []
    wif_re = re.compile(r'\b[5KL][1-9A-HJ-NP-Za-km-z]{50,51}\b')
    for rel in sorted(all_files):
        if '__pycache__' in rel or rel.endswith('wallet.dat'):
            leaks.append(rel)
            continue
        if rel.endswith(text_ext) and not rel.startswith('python/'):
            body = open(os.path.join(DIST, *rel.split('/')),
                        encoding='utf-8', errors='ignore').read()
            if wif_re.search(body):
                leaks.append(rel + ':WIF形私钥')
    check('包内无wallet.dat/私钥/__pycache__', not leaks, str(leaks))
    # UI 无 test 字样、种子地址在代码内
    ui = open(os.path.join(DIST, 'lib', 'cyc', 'ui.html'),
              encoding='utf-8').read()
    check('ui.html无test字样',
          not re.search(r'test|regtest|no real value|测试', ui, re.I))
    code = open(os.path.join(DIST, 'lib', 'cyc', 'cycd.py'),
                encoding='utf-8').read()
    check('种子地址与getaddr在包内代码',
          '43.136.33.228:28333' in code and 'getaddr' in code)
    check('Windows datadir为%APPDATA%\\CYC',
          "os.environ.get('APPDATA')" in code)
    # README 英文免责与 SmartScreen 步骤
    readme = open(os.path.join(DIST, 'README.md'), encoding='utf-8').read()
    check('README含免责与SmartScreen步骤',
          'no real value' in readme and 'SmartScreen' in readme
          and 'Run anyway' in readme and '%APPDATA%' in readme)
    check('README为原生窗口口径（非浏览器）',
          'native window, not a browser' in readme
          and 'WebView2 Runtime' in readme
          and 'Your browser opens' not in readme)
    # 瘦身（2026-12-24）：冗余 pyd/dll 已删、必需运行时齐全。
    # unicodedata.pyd 必须在：http.client 对 host 做 idna 编码 ->
    # stringprep -> unicodedata，cyc-cli 每条 RPC 都走。
    removed = ['_asyncio.pyd', '_bz2.pyd', '_decimal.pyd',
               '_elementtree.pyd', '_lzma.pyd', '_multiprocessing.pyd',
               '_overlapped.pyd', '_queue.pyd', '_sqlite3.pyd', '_uuid.pyd',
               '_wmi.pyd', '_zoneinfo.pyd', 'pyexpat.pyd',
               'sqlite3.dll', 'winsound.pyd', 'python.cat']
    still = [r for r in removed
             if os.path.exists(os.path.join(DIST, 'python', r))]
    check('瘦身冗余pyd/dll已删', not still, f'still={still}')
    kept = ['_ctypes.pyd', 'libffi-8.dll',  # gpu_miner OpenCL ctypes
            '_hashlib.pyd', '_socket.pyd', '_ssl.pyd', 'select.pyd',
            'unicodedata.pyd', 'libcrypto-3.dll', 'libssl-3.dll',
            'vcruntime140.dll', 'vcruntime140_1.dll']
    gone = [k for k in kept
            if not os.path.isfile(os.path.join(DIST, 'python', k))]
    check('瘦身必需运行时齐全(含unicodedata/OpenSSL)', not gone,
          f'gone={gone}')
    # python313.zip 白名单：必需模块在、无关大包不在
    with zipfile.ZipFile(os.path.join(DIST, 'python',
                                      'python313.zip')) as z:
        stdlib = z.namelist()
    tops = {n.split('/')[0] for n in stdlib}
    need = ['encodings/__init__.pyc', 'http/server.pyc',
            'http/client.pyc', 'urllib/request.pyc', 'urllib/parse.pyc',
            'email/__init__.pyc', 'json/__init__.pyc', 're/__init__.pyc',
            'html/entities.pyc', 'argparse.pyc', 'webbrowser.pyc',
            'ssl.pyc', 'socket.pyc', 'threading.pyc', 'subprocess.pyc',
            'ctypes/__init__.pyc', 'sysconfig/__init__.pyc',  # ctypes 顶层依赖（3.13 为包）
            'hashlib.pyc', 'secrets.pyc', 'tempfile.pyc', 'stringprep.pyc']
    miss = [n for n in need if n not in stdlib]
    banned = {'sqlite3', 'asyncio', 'multiprocessing', 'xml',
              'unittest', 'pydoc.pyc', 'pydoc_data', 'tkinter', 'idlelib',
              'test', 'zoneinfo', 'dbm', 'curses', 'logging', 'importlib'}
    check('python313.zip白名单必需模块齐全', not miss, f'miss={miss}')
    check('python313.zip无关大包已删', not (tops & banned),
          f'found={sorted(tops & banned)} entries={len(stdlib)}')
    check('win包明显小于旧包11.7MB', os.path.getsize(ZIP) < 8_500_000,
          f'{os.path.getsize(ZIP)}字节')
    # Mac 包只验结构（不钉死大小/SHA：三包整合时 Mac 合法重打，
    # 钉死期望值必然过期；完整性由包内 SHA256SUMS 自洽保证，
    # Mac 包本身由 package_tests.py 验收）。
    mac_zip = os.path.join(ROOT, 'CYC-Core-1.0.15-arm64-apple-darwin.zip')
    mac_ok = os.path.isfile(mac_zip) and os.path.getsize(mac_zip) > 0
    mac_names = []
    if mac_ok:
        with zipfile.ZipFile(mac_zip) as z:
            mac_names = z.namelist()
    check('Mac包存在且结构含app/外壳/GPU文件',
          mac_ok
          and any(n.endswith('CYC-Qt.app/Contents/MacOS/mac-shell.swift')
                  for n in mac_names)
          and any(n.endswith('gpu_miner.py') for n in mac_names)
          and any(n.endswith('metal-miner.swift') for n in mac_names)
          and any(n.endswith('SHA256SUMS') for n in mac_names),
          f'{os.path.getsize(mac_zip) if mac_ok else 0}字节 '
          f'entries={len(mac_names)}')
    passed = sum(RESULTS)
    print(f'\n{passed}/{len(RESULTS)} 通过')
    return 0 if passed == len(RESULTS) else 1


if __name__ == '__main__':
    sys.exit(main())
