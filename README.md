# Cyber Yield Coin (CYC)

A peer-to-peer electronic cash system — a faithful replica of Satoshi Nakamoto's 2008 whitepaper and the original 2009 design.

- Maximum supply 21,000,000 CYC, initial subsidy 50, halving every 210,000 blocks
- Double SHA-256 proof-of-work, 10-minute target block time, difficulty retargeted every 2,016 blocks
- Coinbase maturity of 100 blocks, transaction fees paid to the miner, forks resolved by the heaviest-chain rule
- Satoshi's original design only: no SegWit, Taproot, Lightning Network, mnemonic phrases, wallet encryption, or other later additions

Whitepaper: [doc/whitepaper.md](doc/whitepaper.md)

## Download (macOS, Apple Silicon)

Release package: `CYC-Core-1.0.0-arm64-apple-darwin.zip` (611,671 bytes,
SHA-256 `c697c91593794b1f6e16b1b554e6089a70a14fdfb864f06100bdaf9f3e9dd207`).

It is stored in this repository base64-encoded at
[releases/CYC-Core-1.0.0-arm64-apple-darwin.zip.b64](releases/CYC-Core-1.0.0-arm64-apple-darwin.zip.b64).
Download that file, then decode it in Terminal:

```sh
base64 -D -i CYC-Core-1.0.0-arm64-apple-darwin.zip.b64 -o CYC-Core-1.0.0-arm64-apple-darwin.zip
shasum -a 256 CYC-Core-1.0.0-arm64-apple-darwin.zip   # must match the SHA-256 above
```

Then unzip it. The package follows the Bitcoin Core layout: `CYC-Qt.app`,
`bin/cycd`, `bin/cyc-cli`, `bin/cyc-tx`, `bin/cyc-wallet`, `lib/`, `doc/`,
`README.md`, `SHA256SUMS`.

## Run

1. Double-click `CYC-Qt.app`. The wallet opens in your browser.
2. If macOS blocks it (unsigned app): open **System Settings → Privacy &
   Security**, scroll down, and click **Open Anyway** next to CYC-Qt, then
   double-click it again.
3. It needs a working system `python3`. If the launcher says it is missing,
   run `xcode-select --install` in Terminal to install Apple's Command Line
   Tools, then open CYC-Qt again.

## Mine

Open **Settings → Mining…**, choose the thread count, and start mining.
Difficulty starts at 1, exactly as Bitcoin did at launch, and retargets every
2,016 blocks toward one block every 10 minutes. At difficulty 1 a block takes
about 4.29 billion hashes on average, so the first block may take tens of
minutes. Coinbase rewards mature after 100 blocks before they can be spent.

## Connect to another node

There are no seed nodes. To join someone else's chain, connect to their node
from **Tools → Peers** with `addnode <host>:28333`, or start the daemon with
`-addnode=<host>:28333`. The P2P port is **28333** (RPC is 28332, local only).
On the same Wi-Fi, use the other machine's LAN address; over the internet the
host must forward port 28333. Everyone must run the same genesis block, which
is built in.

## Build from source

```sh
python3 build_package.py        # assembles the release package and zip
python3 tests/run_tests.py      # consensus / wallet / mining tests
python3 tests/package_tests.py  # package checks
```

Source is in `src/` (`cycd.py`, `cyc_crypto.py`, `ui.html`, and the
`cyc-cli` / `cyc-tx` / `cyc-wallet` / `cycd` command wrappers). Pure Python 3
standard library, no third-party dependencies.

## Wallet safety

The wallet is unencrypted, as in Satoshi's original design. Back up
`wallet.dat` (File → Backup Wallet): whoever holds that file can spend the
coins, and there is no mnemonic recovery. Private keys never leave your
machine.

---

CYC is an independent local test chain, not connected to the Bitcoin network.
Its coins have no real value and must not be publicly sold or used to raise
funds.
