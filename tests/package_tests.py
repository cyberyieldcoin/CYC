#!/usr/bin/env python3
"""发布包验收：四命令、SHA256SUMS、zip权限、图标、白皮书、cyc-tx/cyc-wallet。
运行：cd ~/workspace/cyc-node && python3 build_package.py && python3 tests/package_tests.py
"""
import hashlib, json, os, shutil, subprocess, sys, zipfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIST_NAME = 'CYC-Core-1.0.15-arm64-apple-darwin'
DIST = os.path.join(ROOT, DIST_NAME)
ZIP = os.path.join(ROOT, DIST_NAME + '.zip')
RESULTS = []
def check(name, rule, cond, detail=''):
    RESULTS.append({'name': name, 'rule': rule, 'pass': bool(cond), 'detail': str(detail)})
    print(('PASS ' if cond else 'FAIL ') + name + (' ' + str(detail) if detail else ''))

def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120, **kw)

def main():
    for cmd in ('cycd', 'cyc-cli', 'cyc-tx', 'cyc-wallet'):
        path = os.path.join(DIST, 'bin', cmd)
        v = run([sys.executable, path, '--version'])
        h = run([sys.executable, path, '--help'])
        check(f'包命令:{cmd} --version/--help', 'Core包模式',
              v.returncode == 0 and '1.0.15' in v.stdout and h.returncode == 0,
              v.stdout.strip())
    # SHA256SUMS 校验
    bad = []
    lines = open(os.path.join(DIST, 'SHA256SUMS')).read().strip().splitlines()
    for line in lines:
        digest, rel = line.split('  ', 1)
        actual = hashlib.sha256(open(os.path.join(DIST, rel), 'rb').read()).hexdigest()
        if actual != digest:
            bad.append(rel)
    check('SHA256SUMS校验', '发布包完整性', not bad, f'{len(lines)}条 bad={bad}')
    check('白皮书在doc且被SHA覆盖', '白皮书入包',
          os.path.exists(os.path.join(DIST, 'doc', 'whitepaper.md'))
          and any('whitepaper.md' in l for l in lines))
    check('README指向白皮书', '白皮书入包',
          'doc/whitepaper.md' in open(os.path.join(DIST, 'README.md')).read())
    # 图标一致
    icon_md5 = hashlib.md5(open(os.path.expanduser(
        '~/workspace/cyc-coin/cyc-icon.png'), 'rb').read()).hexdigest()
    icon_paths = ['CYC-Qt.app/Contents/MacOS/cyc-coin.png',
                  'CYC-Qt.app/Contents/Resources/cyc-coin.png', 'lib/cyc/cyc-coin.png']
    ok = all(hashlib.md5(open(os.path.join(DIST, p), 'rb').read()).hexdigest() == icon_md5
             for p in icon_paths)
    check('图标三处定稿蓝CY', '图标', ok, f'md5={icon_md5}')
    # zip 解压权限
    extract = '/tmp/cyc-pkg-extract'; shutil.rmtree(extract, ignore_errors=True)
    with zipfile.ZipFile(ZIP) as z:
        z.extractall(extract)
        modes = {i.filename: (i.external_attr >> 16) & 0o777 for i in z.infolist()}
    exec_ok = all(modes.get(f'{DIST_NAME}/bin/{c}', 0) & 0o100
                  for c in ('cycd', 'cyc-cli', 'cyc-tx', 'cyc-wallet'))
    exec_ok = exec_ok and bool(modes.get(
        f'{DIST_NAME}/CYC-Qt.app/Contents/MacOS/CYC-Qt', 0) & 0o100)
    check('zip解压可执行权限保留', '发布包', exec_ok)
    check('发布包大小', '发布包', os.path.getsize(ZIP) > 100_000,
          f'{os.path.getsize(ZIP)}字节')
    # cyc-tx create + decode 真交易结构
    sys.path.insert(0, os.path.join(DIST, 'lib', 'cyc'))
    import cycd as pkg_cycd
    datadir = '/tmp/cyc-pkg-node'; shutil.rmtree(datadir, ignore_errors=True)
    node = pkg_cycd.Node(datadir, rpcport=43032, p2pport=43033,
                         _test_pow_limit_target=1 << 244)
    addr = node.state()['addresses'][0]['address']
    created = run([sys.executable, os.path.join(DIST, 'bin', 'cyc-tx'), '-create',
                   'in=' + 'ab'*32 + ':0', f'out={addr}:1.5'])
    decoded = run([sys.executable, os.path.join(DIST, 'bin', 'cyc-tx'), '-json',
                   created.stdout.strip()])
    info = json.loads(decoded.stdout) if decoded.returncode == 0 else {}
    check('cyc-tx -create/-json解码', 'Core包模式',
          created.returncode == 0 and info.get('vout', [{}])[0].get('address') == addr
          and 'wtxid' not in info, f"txid={info.get('txid','')[:12]} size={info.get('size')}")
    # cyc-wallet create/info 不露私钥
    wdir = '/tmp/cyc-pkg-wallet'; shutil.rmtree(wdir, ignore_errors=True)
    created_w = run([sys.executable, os.path.join(DIST, 'bin', 'cyc-wallet'),
                     '-datadir', wdir, 'create'])
    info_w = run([sys.executable, os.path.join(DIST, 'bin', 'cyc-wallet'),
                  '-datadir', wdir, 'info'])
    wallet = json.load(open(os.path.join(wdir, 'wallets', 'default', 'wallet.dat')))
    privs = [e['privkey_hex'] for e in wallet['addresses'] + wallet['keypool']]
    leaked = any(p in created_w.stdout + info_w.stdout for p in privs if p)
    winfo = json.loads(info_w.stdout) if info_w.returncode == 0 else {}
    check('cyc-wallet create/info不露私钥', 'Core包模式',
          created_w.returncode == 0 and info_w.returncode == 0 and not leaked
          and winfo.get('keypool_size') == 100 and winfo.get('encrypted') is False,
          f"keypool={winfo.get('keypool_size')}")
    # 包内 cycd -datadir + cyc-cli 真连
    proc = subprocess.Popen([sys.executable, os.path.join(DIST, 'bin', 'cycd'),
        '-datadir', datadir, '-rpcport', '43032', '-port', '43033'],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        import time
        result = None
        for _ in range(50):
            r = run([sys.executable, os.path.join(DIST, 'bin', 'cyc-cli'),
                     '-datadir', datadir, '-rpcport', '43032', 'getdifficulty'])
            if r.returncode == 0:
                result = r.stdout.strip(); break
            time.sleep(0.2)
        check('包内cycd+cyc-cli真连RPC', 'Core包模式', result == '1.0',
              f'getdifficulty={result}')
        run([sys.executable, os.path.join(DIST, 'bin', 'cyc-cli'),
             '-datadir', datadir, '-rpcport', '43032', 'stop'])
        proc.wait(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
    # Mac 原生窗口外壳：源码随包、启动器编译缓存、不开浏览器
    shell_src = os.path.join(DIST, 'CYC-Qt.app', 'Contents', 'MacOS',
                             'mac-shell.swift')
    launcher = open(os.path.join(
        DIST, 'CYC-Qt.app', 'Contents', 'MacOS', 'CYC-Qt')).read()
    swift = open(shell_src).read() if os.path.exists(shell_src) else ''
    gpu_paths = ['CYC-Qt.app/Contents/MacOS/gpu_miner.py',
                 'CYC-Qt.app/Contents/MacOS/metal-miner.swift',
                 'lib/cyc/gpu_miner.py', 'lib/cyc/metal-miner.swift']
    check('GPU挖矿源码随包且SHA覆盖', 'GPU挖矿',
          all(os.path.exists(os.path.join(DIST, p)) for p in gpu_paths)
          and all(any(p in l for l in lines) for p in gpu_paths))
    check('Mac原生外壳源码随包且SHA覆盖', '原生窗口',
          bool(swift) and any('mac-shell.swift' in l for l in lines)
          and 'WKWebView' in swift and 'WKDownloadDelegate' in swift
          and 'runJavaScriptConfirmPanelWithMessage' in swift
          and 'runJavaScriptTextInputPanelWithPrompt' in swift
          and 'NSTitlebarAccessoryViewController' in swift)
    check('启动器首次swiftc编译缓存不开浏览器', '原生窗口',
          'xcrun swiftc' in launcher
          and 'Library/Application Support/CYC-Qt' in launcher
          and 'mac-shell.sha256' in launcher
          and 'xcode-select --install' in launcher
          and 'pgrep' in launcher
          and '-open-browser' not in launcher
          and 'open "http' not in launcher)
    check('外壳关窗停节点逻辑在源码', '原生窗口',
          'windowShouldClose' in swift and '/api/console' in swift
          and '\\"stop\\"' in swift)
    # 包内无后来功能代码
    hits = []
    for base, _d, files in os.walk(DIST):
        for name in files:
            if name.endswith(('.py', '.html')) or name in (
                    'cycd', 'cyc-cli', 'cyc-tx', 'cyc-wallet'):
                text = open(os.path.join(base, name), errors='ignore').read()
                for kw in ('cyc_btc', 'bip39_english', 'def bump_fee',
                           'def encrypt_wallet', 'def reveal_mnemonic',
                           'sighash_bip143', 'pubkey_to_segwit'):
                    if kw in text:
                        hits.append((name, kw))
    check('包内无SegWit/助记词/加密/RBF代码', '砍后来功能', not hits, str(hits))
    passed = sum(1 for r in RESULTS if r['pass'])
    print(f"\n{passed}/{len(RESULTS)} 通过")
    with open('/tmp/cyc-package-results.json', 'w') as f:
        json.dump({'results': RESULTS, 'passed': passed, 'total': len(RESULTS)},
                  f, ensure_ascii=False)
    return 0 if passed == len(RESULTS) else 1

if __name__ == '__main__':
    sys.exit(main())
