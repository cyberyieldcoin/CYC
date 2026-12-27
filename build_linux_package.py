#!/usr/bin/env python3
"""组装 CYC Core 1.0.27 Linux x86_64 发布包（Bitcoin Core Linux 包模式）。

产物：CYC-Core-1.0.27-x86_64-linux-gnu.tar.gz
不捆绑 Python 运行时：要求系统 python3 >= 3.10（纯标准库）。
bin/ 下五个命令都是 POSIX sh 包装器：解符号链接定位 lib/cyc、
校验 python3 版本，再 exec 对应源码；不改 src/ 共识代码。
cyc-qt exec lib/cyc/linux-shell.py（GTK/WebKitGTK 原生窗口，
不开浏览器）；其余四命令 exec 对应节点源码。
构建可复现：条目排序、固定 mtime（可用 SOURCE_DATE_EPOCH 覆盖）、
uid/gid 归零、gzip 头无文件名/时间戳漂移。
用法：python3 build_linux_package.py
"""
import gzip
import hashlib
import io
import os
import shutil
import sys
import tarfile

ROOT = os.path.dirname(os.path.abspath(__file__))
DIST_NAME = 'CYC-Core-1.0.27-x86_64-linux-gnu'
DIST = os.path.join(ROOT, DIST_NAME)
TARBALL = os.path.join(ROOT, DIST_NAME + '.tar.gz')
ICON = os.path.expanduser('~/workspace/cyc-coin/cyc-icon.png')
WHITEPAPER = os.path.expanduser('~/workspace/cyc-coin/whitepaper.md')
# 可复现构建的固定时间戳（2026-01-01T00:00:00Z），SOURCE_DATE_EPOCH 可覆盖
FIXED_MTIME = int(os.environ.get('SOURCE_DATE_EPOCH', '1767225600'))

# 所有 bin 包装器共用的头部：解符号链接找 lib、找 python3 并校验 >=3.10。
# __PROG__ / __SCRIPT__ 由生成时替换。
WRAPPER_HEAD = r'''#!/bin/sh
# __PROG__ - Cyber Yield Coin (CYC) Core 1.0.27 (Linux)
# Local test chain, no real value. Requires python3 >= 3.10.
# Resolves symlinks so this works from any cwd and via a symlink
# (for example ~/bin/__PROG__ -> .../bin/__PROG__).

# --- locate the real bin/ directory (follow symlink chain) ---
self=$0
case $self in
  */*) ;;
  *) self=$(command -v -- "$self" 2>/dev/null || printf '%s' "$self") ;;
esac
while [ -L "$self" ]; do
  self_dir=$(CDPATH= cd -- "$(dirname -- "$self")" && pwd -P) || exit 1
  link=$(readlink -- "$self") || exit 1
  case $link in
    /*) self=$link ;;
    *)  self=$self_dir/$link ;;
  esac
done
bin_dir=$(CDPATH= cd -- "$(dirname -- "$self")" && pwd -P) || exit 1
lib_dir=$bin_dir/../lib/cyc
if [ ! -f "$lib_dir/__SCRIPT__" ]; then
  echo "error: cannot find $lib_dir/__SCRIPT__" >&2
  echo "Keep the extracted CYC-Core folder intact (bin/ next to lib/)." >&2
  exit 1
fi

# --- find python3 (CYC_PYTHON overrides) and require >= 3.10 ---
PY=${CYC_PYTHON:-}
if [ -z "$PY" ]; then
  if command -v python3 >/dev/null 2>&1; then
    PY=python3
  elif [ -x /usr/bin/python3 ]; then
    PY=/usr/bin/python3
  elif [ -x /usr/local/bin/python3 ]; then
    PY=/usr/local/bin/python3
  fi
fi
if [ -z "$PY" ] || ! command -v -- "$PY" >/dev/null 2>&1; then
  echo "error: python3 not found. CYC Core requires Python 3.10 or newer." >&2
  echo "Install it with your package manager, for example:" >&2
  echo "  sudo apt install python3      # Debian/Ubuntu" >&2
  echo "  sudo dnf install python3      # Fedora/RHEL" >&2
  echo "  sudo pacman -S python         # Arch" >&2
  exit 1
fi
py_version=$("$PY" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3]); raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null) || {
  echo "error: CYC Core requires Python 3.10 or newer (found ${py_version:-unknown} at $PY)." >&2
  echo "Install a newer python3, or point CYC_PYTHON at one, e.g. CYC_PYTHON=/usr/bin/python3.12 $0" >&2
  exit 1
}

export PYTHONDONTWRITEBYTECODE=1
export PYTHONIOENCODING=utf-8
# RPC/UI are on 127.0.0.1; never route them through a proxy from the env.
NO_PROXY="${NO_PROXY:+$NO_PROXY,}127.0.0.1,localhost"
no_proxy="${no_proxy:+$no_proxy,}127.0.0.1,localhost"
export NO_PROXY no_proxy
'''

SIMPLE_WRAPPER = WRAPPER_HEAD + r'''
exec "$PY" "$lib_dir/__SCRIPT__" "$@"
'''

QT_WRAPPER = WRAPPER_HEAD + r'''
# cyc-qt: native GTK/WebKitGTK window (lib/cyc/linux-shell.py).
# The shell starts the node if needed, shows the wallet in its own
# window (no browser, no address bar), and stops the node (mining
# included) when the window closes. Node options pass through, e.g.
#   bin/cyc-qt -datadir=/tmp/cyc -rpcport=38432 -port=38433
exec "$PY" "$lib_dir/__SCRIPT__" "$@"
'''

README_LINUX = '''# Cyber Yield Coin (CYC) Core 1.0.27 for Linux (x86_64)

CYC is an independent **local test chain**, not connected to the Bitcoin
network. Its coins have **no real value** and must **not be publicly sold
or used to raise funds**. The rules replicate Satoshi's original design
(2008 whitepaper + 2009 original implementation); later additions
(SegWit, Taproot, Lightning, mnemonic phrases, RBF, wallet encryption)
are intentionally not included.

Whitepaper: `doc/whitepaper.md`.

## Requirements

- **Python 3.10 or newer** (`python3` on your `PATH`). No Python runtime
  is bundled in this package; CYC uses only the Python standard library,
  so there is nothing to `pip install`.
  - Debian/Ubuntu: `sudo apt install python3`
  - Fedora/RHEL: `sudo dnf install python3`
  - Arch: `sudo pacman -S python`
  - To use a specific interpreter: `CYC_PYTHON=/usr/bin/python3.12 bin/cyc-qt`
- **GTK 3 + WebKitGTK** for the `cyc-qt` native window (no browser is
  used, and no address is shown). Install the system bindings:
  - Debian/Ubuntu: `sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1`
  - Fedora/RHEL: `sudo dnf install python3-gobject gtk3 webkit2gtk4.1`
  - Arch: `sudo pacman -S python-gobject gtk3 webkit2gtk-4.1`
  If they are missing, `cyc-qt` prints these install commands and exits;
  it never falls back to opening a web browser. The headless node
  (`bin/cycd`) needs none of this.
- The package is named `x86_64-linux-gnu` following Bitcoin Core's
  convention, but since it is pure Python it also runs on other Linux
  architectures (for example arm64) as long as python3 >= 3.10 exists.

## Quick start

```sh
tar -xzf CYC-Core-1.0.27-x86_64-linux-gnu.tar.gz
cd CYC-Core-1.0.27-x86_64-linux-gnu
./bin/cyc-qt
```

`cyc-qt` starts the node if it is not already running and opens the
wallet in its own native window (GTK/WebKitGTK — not a browser, no
address bar, no visible IP address). The node connects to the built-in
seed node and syncs the chain by itself; there is no address to type in
and nothing to configure. Running `./bin/cyc-qt` again while the node
is up only reopens the window — it never starts a second node.
**Closing the window stops the node** (mining included) and saves all
data.

To mine: **Settings -> Mining...**, pick the device (CPU, GPU or
CPU+GPU) and the thread count, start. GPU mining on Linux uses the
system OpenCL runtime (`libOpenCL.so.1`): install your GPU vendor
driver plus the OpenCL ICD loader (for example
`sudo apt install ocl-icd-libopencl1 intel-opencl-icd` on
Debian/Ubuntu for Intel GPUs, plus the vendor driver package for
other GPUs), then restart CYC Core. The .deb package pulls these
OpenCL packages in automatically. No driver is bundled;
on a machine without a usable GPU the mining dialog says so and the
GPU options stay disabled — CPU mining always works.
Difficulty starts at the original launch difficulty 1 (about
4.3 billion hashes per block on average) and retargets every 2016
blocks toward 10 minutes per block. A mined coinbase needs
**100 confirmations** before it can be spent. That is the original
Bitcoin rhythm, not a fault.

Optional: put the commands on your `PATH`, for example
`ln -s "$PWD/bin/cyc-qt" ~/bin/cyc-qt` (the launchers resolve symlinks
and find their `lib/` folder from any working directory).

## Stopping the node

Any of these stops the node cleanly:

```sh
./bin/cyc-cli stop
```

or close the `cyc-qt` window, or run `stop` in the wallet console
(**Tools -> Console**), or, if you started plain `./bin/cycd`, press
Ctrl-C in that terminal.

## Data directory

Default: `~/.cyc` (override with `-datadir=<dir>`).

```
~/.cyc/
|-- blocks/blocks.json           block tree (including fork blocks)
|-- chainstate/utxo.json         UTXO set
|-- wallets/default/wallet.dat   wallet (private keys + keypool, mode 600)
|-- cyc.conf                     configuration (sample: doc/cyc.conf)
|-- debug.log                    log (contains no private keys)
|-- .cookie                      RPC authentication cookie
|-- mempool.dat / peers.dat / banlist.json
```

The wallet is **unencrypted**, as in the original 2009 release: whoever
obtains `wallet.dat` can spend the coins, and losing the file means
losing the coins (there is no mnemonic recovery). Back it up
(**File -> Backup Wallet**) and keep the backup somewhere safe.
Never send `wallet.dat` or a private key to anyone.

To uninstall: stop the node, delete the extracted folder, and (only
after backing up `wallet.dat`) delete `~/.cyc`.

## Package layout (like Bitcoin Core for Linux)

| Bitcoin | CYC |
| --- | --- |
| bitcoin-qt | `bin/cyc-qt` |
| bitcoind | `bin/cycd` |
| bitcoin-cli | `bin/cyc-cli` |
| bitcoin-tx | `bin/cyc-tx` |
| bitcoin-wallet | `bin/cyc-wallet` |
| bitcoin.conf | `cyc.conf` (sample in `doc/cyc.conf`) |
| `~/.bitcoin` | `~/.cyc` |
| P2P 8333 / RPC 8332 | P2P 28333 / RPC 28332 |

All five commands support `--help` / `--version`.
`cycd` options: `-datadir -conf -rpcport -port -daemon -server -txindex
-addnode -dnsseed -seednode -wallet -lan -help -version`.
`cyc-qt` accepts the same node options, for example
`./bin/cyc-qt -datadir=/tmp/cyc -rpcport=38432 -port=38433`.
`cyc-cli` supports `-datadir -rpcport`, for example
`./bin/cyc-cli getblockchaininfo`.

The node source lives in `lib/cyc/` (`cycd.py`, the native-window
shell `linux-shell.py`, and friends); the `bin/`
commands are small shell launchers that check for python3 >= 3.10 and
run that source. Keep `bin/` and `lib/` together.

## Verify the package

`SHA256SUMS` lists the SHA-256 of every file in this package. After
extracting, check the whole tree with:

```sh
cd CYC-Core-1.0.27-x86_64-linux-gnu
sha256sum -c SHA256SUMS
```

Every line should report `OK`. To check the tarball itself before
extracting, compare `sha256sum CYC-Core-1.0.27-x86_64-linux-gnu.tar.gz`
with the hash published next to the download.
'''


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def copy(src, dst, mode=0o644):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copyfile(src, dst)
    os.chmod(dst, mode)


def write_file(dst, text, mode=0o644):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(dst, 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)
    os.chmod(dst, mode)


def wrapper(prog, script, template=SIMPLE_WRAPPER):
    return template.replace('__PROG__', prog).replace('__SCRIPT__', script)


def main():
    for required in (ICON, WHITEPAPER):
        if not os.path.isfile(required):
            raise SystemExit(f'缺输入文件，拒绝打包: {required}')
    src = os.path.join(ROOT, 'src')
    for name in ('cycd.py', 'cyc_crypto.py', 'ui.html',
                 'cyc-miner-worker.py', 'gpu_miner.py', 'metal-miner.swift',
                 'linux-shell.py',
                 'cyc-cli', 'cyc-tx', 'cyc-wallet'):
        if not os.path.isfile(os.path.join(src, name)):
            raise SystemExit(f'缺源码文件，拒绝打包: src/{name}')

    if os.path.exists(DIST):
        shutil.rmtree(DIST)
    lib = os.path.join(DIST, 'lib', 'cyc')
    bin_dir = os.path.join(DIST, 'bin')
    doc = os.path.join(DIST, 'doc')
    for d in (lib, bin_dir, doc):
        os.makedirs(d, exist_ok=True)

    # 节点源码（与 Mac/Win 包同一份，不改共识代码）
    for name in ('cycd.py', 'cyc_crypto.py', 'ui.html',
                 'cyc-miner-worker.py', 'gpu_miner.py', 'metal-miner.swift',
                 'linux-shell.py'):
        copy(os.path.join(src, name), os.path.join(lib, name))
    for name, pyname in (('cyc-cli', 'cyc-cli.py'),
                         ('cyc-tx', 'cyc-tx.py'),
                         ('cyc-wallet', 'cyc-wallet.py')):
        copy(os.path.join(src, name), os.path.join(lib, pyname))
    copy(ICON, os.path.join(lib, 'cyc-coin.png'))

    # bin 五命令（sh 包装器，解符号链接 + python3 版本校验）
    write_file(os.path.join(bin_dir, 'cyc-qt'),
               wrapper('cyc-qt', 'linux-shell.py', QT_WRAPPER), 0o755)
    write_file(os.path.join(bin_dir, 'cycd'),
               wrapper('cycd', 'cycd.py'), 0o755)
    write_file(os.path.join(bin_dir, 'cyc-cli'),
               wrapper('cyc-cli', 'cyc-cli.py'), 0o755)
    write_file(os.path.join(bin_dir, 'cyc-tx'),
               wrapper('cyc-tx', 'cyc-tx.py'), 0o755)
    write_file(os.path.join(bin_dir, 'cyc-wallet'),
               wrapper('cyc-wallet', 'cyc-wallet.py'), 0o755)

    # 文档
    write_file(os.path.join(DIST, 'README.md'), README_LINUX)
    copy(WHITEPAPER, os.path.join(doc, 'whitepaper.md'))
    sys.path.insert(0, src)
    import cycd
    write_file(os.path.join(doc, 'cyc.conf'), cycd.DEFAULT_CONF)
    write_file(os.path.join(doc, 'README.md'),
               '# CYC Core 1.0.27 documentation\n\n'
               '- `whitepaper.md`: the CYC whitepaper\n'
               '- `cyc.conf`: sample configuration (like bitcoin.conf)\n'
               '- `../README.md`: install, usage and wallet care (Linux)\n')

    # SHA256SUMS 覆盖除自身外全部文件（相对路径正斜杠，可 sha256sum -c）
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
    write_file(os.path.join(DIST, 'SHA256SUMS'),
               '\n'.join(sorted(entries)) + '\n')

    # 可复现 tar.gz：条目排序、固定 mtime、uid/gid 归零、保留可执行位
    if os.path.exists(TARBALL):
        os.remove(TARBALL)
    members = []  # (arcname, path or None for dir, mode)
    for base, dirs, files in os.walk(DIST):
        dirs.sort()
        rel_base = os.path.relpath(base, ROOT).replace(os.sep, '/')
        members.append((rel_base + '/', None, 0o755))
        for name in sorted(files):
            path = os.path.join(base, name)
            mode = 0o755 if os.access(path, os.X_OK) else 0o644
            members.append((rel_base + '/' + name, path, mode))
    members.sort(key=lambda m: m[0])
    with open(TARBALL, 'wb') as raw:
        with gzip.GzipFile(filename='', mode='wb', compresslevel=9,
                           fileobj=raw, mtime=FIXED_MTIME) as gz:
            with tarfile.open(fileobj=gz, mode='w',
                              format=tarfile.USTAR_FORMAT) as tar:
                for arcname, path, mode in members:
                    info = tarfile.TarInfo(arcname)
                    info.mtime = FIXED_MTIME
                    info.uid = info.gid = 0
                    info.uname = info.gname = ''
                    info.mode = mode
                    if path is None:
                        info.type = tarfile.DIRTYPE
                        info.size = 0
                        tar.addfile(info)
                    else:
                        data = open(path, 'rb').read()
                        info.size = len(data)
                        tar.addfile(info, io.BytesIO(data))
    print(f'包目录 {DIST}')
    print(f'发布包 {TARBALL} {os.path.getsize(TARBALL)} 字节，'
          f'SHA256SUMS {len(entries)} 条，包 SHA-256 {sha256_file(TARBALL)}')


if __name__ == '__main__':
    main()
