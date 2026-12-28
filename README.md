# Cyber Yield Coin (CYC)

A peer-to-peer electronic cash system — a faithful replica of Satoshi Nakamoto's 2008 whitepaper and the original 2009 design.

- Maximum supply 21,000,000 CYC, initial subsidy 50, halving every 210,000 blocks
- Double SHA-256 proof-of-work, 10-minute target block time, difficulty retargeted every 2,016 blocks
- Coinbase maturity of 100 blocks, transaction fees paid to the miner, forks resolved by the heaviest-chain rule
- Satoshi's original design only: no SegWit, Taproot, Lightning Network, mnemonic phrases, wallet encryption, or other later additions

Whitepaper: [doc/whitepaper.md](doc/whitepaper.md)

## Download

All three platforms open a native desktop window (no browser, no address
bar) titled `CYC Core - <wallet name>`. Closing the window stops the node.

| Platform | Package | Size | SHA-256 |
| --- | --- | --- | --- |
| macOS (Apple Silicon) | `CYC-Core-1.0.32-arm64-apple-darwin.zip` | 827,068 bytes | `70d0f2e3541953372a1fe47a4c624e15d8ba00b01dd249b1340c36f1d0f65c24` |
| Windows (64-bit) | `CYC-Core-1.0.32-win64.zip` | 7,915,396 bytes | `694383d6b2b1c7f2cc2c2d72631384bdb06541aebcc1a6a5140ea08c5e0c5891` |
| Linux (x86_64, .deb) | `cyc-core_1.0.32_amd64.deb` | 317,584 bytes | `9c43c6703f7e8a38e0b5db232fb1ce838888bf95f2513b7a9d807654d2e39916` |
| Linux (x86_64, tar.gz) | `CYC-Core-1.0.32-x86_64-linux-gnu.tar.gz` | 259,889 bytes | `6c6e92ab29b230ea26197d9c0b4271f9571a302e698495be336c2a2d182b665c` |

All platforms are version 1.0.32. This release widens the XMW2 inscription
moderation exemption: a text inscription whose first line is exactly
`XMW2 i/N` (1 <= i <= N) and whose body is strict canonical base64 is
exempt from content moderation (mempool policy, not consensus), so
random base64 data chunks are not falsely rejected by profanity rules;
anything that does not match that strict format is moderated as usual,
and the inscription fee and blacklist still apply. Miners should
upgrade to 1.0.32, otherwise older nodes skip packing XMW2 chunks and
may locally ban their senders. Mining is GPU-only since 1.0.29, with
multi-GPU mining from 1.0.27: on Windows/Linux every detected GPU can
be checked to mine at the same time (all checked by default), each
card runs its own worker over a separate nonce range, per-card and
total hashrate are shown, and if one card fails the rest keep mining.
Consensus is unchanged. Miners can also pack cyc-20 token transfer
inscriptions with only the network fee (no 50 CYC inscription fee, same
as swap flash-redeem); deploy and mint still pay the 50 CYC inscription
fee to the swap pool address. All packages are stored in this repository
base64-encoded under `releases/`. Decode and verify the SHA-256 above before use:

```sh
# macOS (use base64 -D) / Linux (use base64 -d)
base64 -D -i releases/CYC-Core-1.0.32-arm64-apple-darwin.zip.b64 -o CYC-Core-1.0.32-arm64-apple-darwin.zip
base64 -d releases/cyc-core_1.0.32_amd64.deb.b64 > cyc-core_1.0.32_amd64.deb
base64 -d releases/CYC-Core-1.0.32-x86_64-linux-gnu.tar.gz.b64 > CYC-Core-1.0.32-x86_64-linux-gnu.tar.gz
```

The Windows package is split into parts; reassemble it in PowerShell:

```powershell
$b64 = (Get-Content releases\CYC-Core-1.0.32-win64.zip.b64.part* -Raw) -replace '\s',''
[IO.File]::WriteAllBytes('CYC-Core-1.0.32-win64.zip', [Convert]::FromBase64String($b64))
Get-FileHash CYC-Core-1.0.32-win64.zip -Algorithm SHA256
```

### macOS

1. Unzip and double-click `CYC-Qt.app`. The native wallet window opens.
2. If macOS blocks it (unsigned app): **System Settings → Privacy &
   Security → Open Anyway**, then double-click again.
3. Needs system `python3` and the Xcode Command Line Tools
   (`xcode-select --install`); the native window shell compiles itself on
   first launch and is cached afterwards.

### Windows

1. Unzip to a normal folder and double-click `CYC-Qt.exe`.
2. If SmartScreen blocks it (unsigned app): **More info → Run anyway**.
3. Uses the system WebView2 runtime (built into Windows 10/11); if it is
   missing the app says so and links the official Evergreen installer.
   No Python installation is needed (a trimmed official python.org
   embeddable Python 3.13.17 is bundled).

### Linux (1.0.32)

Recommended on Debian/Ubuntu: decode the `.deb` as above, then
**double-click `cyc-core_1.0.32_amd64.deb`** and click Install. It
installs to `/opt/cyc-core`, adds a **CYC Core** desktop icon, and
declares its dependencies (Python 3.10+, GTK/WebKitGTK, and the
OpenCL runtime `ocl-icd-libopencl1` + `intel-opencl-icd` for Intel
GPU mining). Then click the desktop icon to open the wallet — no
terminal needed. Upgrading over an older CYC Core keeps your wallet
(data directory `~/.cyc` is never removed by uninstall).

If the Software app does not pull in the OpenCL dependencies and
**Settings → Mining** shows "No GPU available / OpenCL runtime not
found", install them once with:

```sh
sudo apt install ocl-icd-libopencl1 intel-opencl-icd
```

then close and reopen the wallet; the GPU should become selectable.

Tarball alternative (any distro): `tar xzf
CYC-Core-1.0.32-x86_64-linux-gnu.tar.gz`, then run `bin/cyc-qt`.
Needs Python 3.10+ and GTK/WebKitGTK:
`sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1`
(Fedora: `python3-gobject gtk3 webkit2gtk4.1`;
Arch: `python-gobject gtk3 webkit2gtk-4.1`).
If they are missing the app prints these package names and exits.
Data directory is `~/.cyc`.

### Android — Cyc Pay 1.6.0 (no-chat edition)

Light wallet for Android: balance, send, receive, transaction history and
private-key backup/import. No chat. Six languages (中文 / English / 日本語 /
한국어 / Español / Русский). Private keys stay on the phone; the app syncs
from the seed node.

The APK is stored base64-encoded in split parts under
`releases/cyc-pay-android/`. Reassemble and verify before installing:

```sh
cat releases/cyc-pay-android/Cyc-Pay-NoChat-1.6.0.apk.b64.part* | base64 -d > Cyc-Pay-NoChat-1.6.0.apk
sha256sum Cyc-Pay-NoChat-1.6.0.apk
# 107e77c0a985fdd005485fc2fd32154db4bc1df8060e68af9acce094b62c0c00
```

Then copy the APK to the phone and install it (allow installs from your
file manager when Android asks). Upgrading over an older Cyc Pay keeps the
wallet.

## Mine

Open **Settings → Mining…** and start mining. Mining is GPU-only
(CPU mining was removed in 1.0.29). GPU mining uses Metal on macOS and
OpenCL (your GPU vendor driver) on Windows/Linux; if no usable GPU is
detected the dialog says why instead of pretending. **Generate** mines
an exact number of blocks and stops; continuous mining and Generate
are mutually exclusive.

Difficulty starts at 1, exactly as Bitcoin did at launch, and retargets
every 2,016 blocks toward one block every 10 minutes. At difficulty 1 a
block takes about 4.29 billion hashes on average. Coinbase rewards mature
after 100 blocks before they can be spent.

## Connect to another node

A seed node is built in: on startup the node automatically connects to the
seed, syncs the chain, learns other peers through address exchange
(`getaddr`/`addr`), and reconnects with backoff if the connection drops.
If the seed and the saved peer list are both unreachable for a while, the
node falls back to the public backup list in
[seeds.txt](seeds.txt) in this repository — when a seed server expires,
updating that one file is enough; new users do not need new software.
The list only supplies addresses; blocks are still fully validated by
consensus rules. Use `-dnsseed=0` to disable seed auto-connect and the
backup list, `-seednode=<host>:28333` to add extra seeds, or manual
`addnode` from **Settings → Peers…**. The P2P port is **28333** (RPC is
28332, local only). Everyone runs the same built-in genesis block.

## Build from source

```sh
python3 build_package.py            # macOS release package and zip
python3 build_windows_package.py    # Windows release package and zip
python3 build_linux_package.py      # Linux release package and tar.gz
python3 tests/run_tests.py          # consensus / wallet / mining tests
python3 tests/package_tests.py      # macOS package checks
python3 tests/windows_package_tests.py
python3 tests/linux_package_tests.py
python3 tests/gpu_miner_tests.py
```

Source is in `src/` (`cycd.py`, `cyc_crypto.py`, `ui.html`, native window
shells, GPU miner, and the `cyc-cli` / `cyc-tx` / `cyc-wallet` / `cycd`
command wrappers). Pure Python 3 standard library, no third-party
dependencies. The Windows build needs `WebView2Loader.dll` from the
official Microsoft.Web.WebView2 NuGet package placed in
`src/third_party/webview2/` (see the README there; the build verifies
its SHA-256).

## Chat relay (miners wanted)

CYC wallets can chat end-to-end encrypted through miner-run relays —
messages stay off-chain and relays only store ciphertext. The public
relay network currently has one relay; miners and node operators can
join it with a single Python file and no dependencies. See
[chat-relay/](chat-relay/README.md) for how to run one. Running a
relay earns nothing; it is a voluntary contribution, like running a
node.

## Wallet safety

The wallet is unencrypted, as in Satoshi's original design. Back up
`wallet.dat` (File → Backup Wallet): whoever holds that file can spend the
coins, and there is no mnemonic recovery. Private keys never leave your
machine.

---

CYC is an independent local test chain, not connected to the Bitcoin network.
Its coins have no real value and must not be publicly sold or used to raise
funds.
