#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Linux 发布包验收（结构/包装器，不启动节点、不连网）。

运行：cd ~/workspace/cyc-node && python3 build_linux_package.py \\
      && python3 tests/linux_package_tests.py
节点真跑（启动/UI/CLI/挖矿/停机）单独在干净目录手工验证，见交付报告。
"""
import hashlib
import os
import subprocess
import sys
import tarfile
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIST_NAME = 'CYC-Core-1.0.24-x86_64-linux-gnu'
DIST = os.path.join(ROOT, DIST_NAME)
TARBALL = os.path.join(ROOT, DIST_NAME + '.tar.gz')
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


def run(argv, cwd=None, env=None):
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    return subprocess.run(argv, cwd=cwd, env=full_env,
                          capture_output=True, text=True, timeout=30)


def main():
    check('linux包tar.gz存在', os.path.isfile(TARBALL),
          f'{os.path.getsize(TARBALL) if os.path.isfile(TARBALL) else 0}字节')

    required = [
        'README.md', 'SHA256SUMS',
        'bin/cyc-qt', 'bin/cycd', 'bin/cyc-cli', 'bin/cyc-tx',
        'bin/cyc-wallet',
        'lib/cyc/cycd.py', 'lib/cyc/cyc_crypto.py', 'lib/cyc/ui.html',
        'lib/cyc/cyc-miner-worker.py', 'lib/cyc/gpu_miner.py',
        'lib/cyc/metal-miner.swift', 'lib/cyc/linux-shell.py',
        'lib/cyc/cyc-cli.py',
        'lib/cyc/cyc-tx.py', 'lib/cyc/cyc-wallet.py',
        'lib/cyc/cyc-coin.png',
        'doc/whitepaper.md', 'doc/cyc.conf', 'doc/README.md',
    ]
    missing = [r for r in required
               if not os.path.isfile(os.path.join(DIST, *r.split('/')))]
    check('包结构完整', not missing, f'missing={missing}')
    check('不捆绑Python运行时',
          not os.path.exists(os.path.join(DIST, 'python')))

    # bin 五命令可执行且是 sh 包装器
    for prog in ('cyc-qt', 'cycd', 'cyc-cli', 'cyc-tx', 'cyc-wallet'):
        path = os.path.join(DIST, 'bin', prog)
        head = open(path, encoding='utf-8').read(200)
        check(f'bin/{prog}可执行sh包装器',
              os.access(path, os.X_OK) and head.startswith('#!/bin/sh'))

    # SHA256SUMS 覆盖全部文件且逐条对得上
    listed = {}
    for line in open(os.path.join(DIST, 'SHA256SUMS'), encoding='utf-8'):
        digest, rel = line.split(None, 1)
        listed[rel.strip()] = digest
    actual = {}
    for base, _dirs, files in os.walk(DIST):
        for name in files:
            rel = os.path.relpath(os.path.join(base, name), DIST) \
                .replace(os.sep, '/')
            if rel != 'SHA256SUMS':
                actual[rel] = sha256_file(os.path.join(base, name))
    check('SHA256SUMS覆盖全部文件且哈希一致',
          listed == actual,
          f'listed={len(listed)} actual={len(actual)}')

    # tar 元数据：排序、固定mtime、uid/gid归零、bin可执行位
    with tarfile.open(TARBALL, 'r:gz') as tar:
        members = tar.getmembers()
    names = [m.name for m in members]
    check('tar条目排序且顶层目录正确',
          names == sorted(names)
          and all(n.startswith(DIST_NAME + '/') or n == DIST_NAME
                  for n in names))
    check('tar固定mtime/uid/gid(可复现)',
          all(m.mtime == members[0].mtime and m.uid == 0 and m.gid == 0
              for m in members),
          f'mtime={members[0].mtime}')
    bin_modes = {m.name.rsplit('/', 1)[-1]: m.mode for m in members
                 if '/bin/' in m.name and m.isfile()}
    check('tar内bin五命令带可执行位',
          len(bin_modes) == 5
          and all(mode & 0o111 for mode in bin_modes.values()),
          str(bin_modes))

    # README 关键内容（英文免责/依赖/用法/数据目录/停机/校验）
    readme = open(os.path.join(DIST, 'README.md'), encoding='utf-8').read()
    for needle in ('local test chain', 'no real value',
                   'not be publicly sold', 'Python 3.10 or newer',
                   './bin/cyc-qt', './bin/cyc-cli stop', '~/.cyc',
                   'sha256sum -c SHA256SUMS',
                   # 原生窗口依赖（apt/dnf/pacman）+ 关窗停节点 + GPU/OpenCL
                   'python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1',
                   'python3-gobject gtk3 webkit2gtk4.1',
                   'python-gobject gtk3 webkit2gtk-4.1',
                   'Closing the window stops the node',
                   'OpenCL', 'ocl-icd-libopencl1'):
        check(f'README含"{needle}"', needle in readme)

    # 源码未被平台适配改动的关键标记：种子、Linux数据目录、界面无test字样
    cycd_src = open(os.path.join(DIST, 'lib/cyc/cycd.py'),
                    encoding='utf-8').read()
    check('种子节点内置', '43.136.33.228:28333' in cycd_src)
    check('Linux默认数据目录~/.cyc', "expanduser('~/.cyc')" in cycd_src)
    ui = open(os.path.join(DIST, 'lib/cyc/ui.html'),
              encoding='utf-8').read().lower()
    check('界面无test字样', 'test' not in ui)
    # cyc-qt 原生窗口：包装器 exec linux-shell.py，绝不开浏览器
    qt = open(os.path.join(DIST, 'bin', 'cyc-qt'), encoding='utf-8').read()
    check('cyc-qt exec linux-shell.py原生窗口',
          'exec "$PY" "$lib_dir/linux-shell.py" "$@"' in qt)
    check('cyc-qt不再xdg-open/开浏览器',
          'xdg-open' not in qt and 'CYC_NO_BROWSER' not in qt
          and 'open_browser' not in qt)
    check('README无浏览器版口径/预留段',
          'xdg-open' not in readme and 'NATIVE-WINDOW' not in readme
          and 'reserved' not in readme.lower()
          and '127.0.0.1' not in readme)
    shell = open(os.path.join(DIST, 'lib/cyc/linux-shell.py'),
                 encoding='utf-8').read()
    check('linux-shell含GTK窗口与关窗停节点',
          'Gtk' in shell and 'WebKit' in shell
          and 'CYC Core - ' in shell)

    # 五命令 --help/--version（任意cwd）
    with tempfile.TemporaryDirectory() as tmp:
        for prog in ('cyc-qt', 'cycd', 'cyc-cli', 'cyc-tx', 'cyc-wallet'):
            exe = os.path.join(DIST, 'bin', prog)
            ver = run([exe, '--version'], cwd=tmp)
            help_ = run([exe, '--help'], cwd=tmp)
            check(f'{prog} --version/--help可用(任意cwd)',
                  ver.returncode == 0 and '1.0.24' in ver.stdout
                  and help_.returncode == 0 and len(help_.stdout) > 20,
                  ver.stdout.strip())

        # 符号链接调用能找到lib
        link = os.path.join(tmp, 'cyc-cli-link')
        os.symlink(os.path.join(DIST, 'bin', 'cyc-cli'), link)
        r = run([link, '--version'], cwd='/')
        check('符号链接调用找到lib', r.returncode == 0
              and '1.0.24' in r.stdout, r.stdout.strip())
        # 相对符号链接 + PATH调用
        os.symlink(os.path.relpath(os.path.join(DIST, 'bin', 'cycd'), tmp),
                   os.path.join(tmp, 'cycd'))
        r = run(['cycd', '--version'], cwd='/',
                env={'PATH': tmp + ':' + os.environ['PATH']})
        check('相对符号链接+PATH调用', r.returncode == 0
              and '1.0.24' in r.stdout, r.stdout.strip())

        # 无python3明确报错
        r = run([os.path.join(DIST, 'bin', 'cycd'), '--version'],
                env={'CYC_PYTHON': '/nonexistent/python3'})
        check('无python3明确报错', r.returncode == 1
              and 'python3 not found' in r.stderr
              and '3.10' in r.stderr, r.stderr.splitlines()[0]
              if r.stderr else '')

        # python版本过低明确报错（桩解释器报3.9.0并失败）
        stub = os.path.join(tmp, 'python3.9-stub')
        with open(stub, 'w') as f:
            f.write('#!/bin/sh\necho 3.9.0\nexit 1\n')
        os.chmod(stub, 0o755)
        r = run([os.path.join(DIST, 'bin', 'cyc-qt'), '--version'],
                env={'CYC_PYTHON': stub})
        check('python版本过低明确报错', r.returncode == 1
              and '3.10 or newer' in r.stderr and '3.9.0' in r.stderr,
              r.stderr.splitlines()[0] if r.stderr else '')

    passed = sum(RESULTS)
    print(f'\n{passed}/{len(RESULTS)} 通过')
    return 0 if passed == len(RESULTS) else 1


if __name__ == '__main__':
    sys.exit(main())
