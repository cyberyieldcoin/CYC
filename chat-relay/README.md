# CYC Chat Relay — run a miner relay

End-to-end encrypted chat relay for CYC wallets. Messages are **not**
put on-chain. A relay only transports and temporarily stores
ciphertext; private keys never leave the phones. Anyone — especially
miners and node operators — can run the same relay program. Relays
sync with each other automatically (gossip push + periodic pull), so
if one relay goes down, messages are still available from the others.

Right now the public network has exactly **one** relay (the seed
relay below). Running a second, third, tenth relay is what makes
wallet chat actually decentralized. That is what this page is for.

Protocol details: [PROTOCOL.md](PROTOCOL.md) (v2, backward compatible
with v1 wallets).

- Transport: TCP **28334**, one JSON object per line (same style as
  the CYC P2P protocol)
- Wallet commands: `ping` / `register` / `lookup` / `send` / `fetch`
  / `relays`
- Relay-to-relay commands: `peer_register` / `peer_send` (push),
  `peer_pull` (pull sync), `peer_hello` (relay address exchange)
- Encryption happens in the wallet: secp256k1 ECDH + HKDF-SHA256 +
  AES-256-GCM; every packet is signed by the sender and verified
  before a relay stores or forwards it
- A relay stores only ciphertext plus metadata (sender/recipient
  addresses, timestamp, size). Logs never contain message content.
- **No fees and no rewards.** Running a relay earns nothing, costs
  nothing, and promises nothing: no payments, no airdrops, no
  on-chain hash anchoring. It is a voluntary contribution to the
  network, like running a node.

## Join the relay network (miners / node operators)

Requirements: Python 3.8+ (3.10+ recommended), **zero third-party
dependencies** — nothing to `pip install`. Run it next to your miner
or on any small server. It does not need a wallet file and does not
need to connect to a CYC node.

### Step 1: open the port

Allow inbound TCP **28334** in your cloud security group / firewall.
Opening ufw on the machine is not the same as opening the cloud
security group. Home broadband: see "Honest limitations" below.

### Step 2: start it, pointing at the seed relay

Foreground (replace `YOUR_PUBLIC_IP` with your machine's public
address):

```bash
python3 relay.py \
  --peers 43.136.33.228:28334 \
  --public-addr YOUR_PUBLIC_IP:28334
```

- `--peers 43.136.33.228:28334` connects you to the seed relay and
  joins the network. Registrations and messages that wallets send to
  your relay are pushed to the seed, and your relay pulls sync from
  the seed every 30 seconds. The seed also learns your relay address
  through gossip, and wallets discover you via the `relays` command.
- `--public-addr` is the address you advertise; others reach you
  through it. Wrong or missing = nobody can discover you (you can
  still sync outbound).

### Step 3 (recommended): run it as a systemd service

On a Linux server, edit `cyc-chat-relay.service`: uncomment the two
`Environment=CYC_RELAY_PEERS=...` and
`Environment=CYC_RELAY_PUBLIC=...` lines and set your own values.
Then, from the directory containing `relay.py`, `deploy.sh` and
`cyc-chat-relay.service`:

```bash
sudo bash deploy.sh
```

`deploy.sh` will:

1. Create a dedicated system user `cyc-relay` (no login shell);
2. Install the program to `/opt/cyc-chat-relay/relay.py`;
3. Put the database in `/var/lib/cyc-chat-relay/relay.db` (sqlite,
   preserved across upgrades);
4. Install and start the `cyc-chat-relay` systemd service
   (`Restart=always`, starts on boot, sandboxed with
   `ProtectSystem=strict` and friends);
5. If ufw is active, allow 28334/tcp.

Useful commands:

```bash
systemctl status cyc-chat-relay
journalctl -u cyc-chat-relay -f     # logs: commands/results only, no content
systemctl restart cyc-chat-relay
ss -tlnp | grep 28334               # confirm it is listening
```

To upgrade, replace `relay.py` and re-run `sudo bash deploy.sh`; the
database is kept (v1 databases migrate automatically).

## Safety

- A relay **never needs your wallet file or private keys**. Anyone
  asking for them is not part of this project.
- **Never send `wallet.dat` to anyone.** Whoever holds that file can
  spend the coins, and there is no mnemonic recovery.
- Read `relay.py` before running it — it is a single Python file,
  standard library only, and it only makes outbound connections to
  the peers you configure.

## Honest limitations

- **Home broadband without a public IP cannot accept inbound
  connections.** Your relay can still connect outbound to the seed
  relay and sync both ways (messages reach you, and messages you
  receive are pushed out), but wallets and other relays cannot dial
  you directly, and `--public-addr` will not help. To be directly
  reachable you need a public IP plus router port forwarding for
  28334, or a cloud server.
- Sync is eventually consistent: pushes to configured peers usually
  arrive in well under a second; relays that rely on pull sync can
  lag up to one sync interval (30 seconds by default).
- A relay can see metadata (sender/recipient addresses, timestamps,
  ciphertext sizes). It cannot read plaintext and cannot forge
  messages — every packet is signature-verified, and the recipient
  verifies again before decrypting.
- There is no forward secrecy in protocol v2 (static ECDH): if a
  wallet's private key leaks later, previously captured ciphertext
  for that wallet could be decrypted. Protect the key.
- No background push notifications: wallets fetch when the chat tab
  is opened and poll while it is visible. Mailboxes keep messages
  for 30 days.

## Configuration

| Option | Environment | Meaning |
|---|---|---|
| `--host` / `--port` | — | Listen address/port, default `0.0.0.0:28334` |
| `--db` | — | sqlite path, default `relay.db` next to the script |
| `--peers a:28334,b:28334` | `CYC_RELAY_PEERS` | Configured peers (push targets + pull sources) |
| `--public-addr a:28334` | `CYC_RELAY_PUBLIC` | This relay's advertised address (gossip) |
| `--sync-interval 30` | — | Pull/hello sync interval in seconds, default 30 |
| `--allow-private-peers` | — | Accept gossip-learned private addresses (local testing only; never on a public relay) |

## Relay rules (protocol v2)

| Item | Value |
|---|---|
| Mailbox retention | 30 days, expired messages cleaned up automatically |
| Mailbox cap | 1000 messages / 8 MB ciphertext per address; beyond that `mailbox_full` (sync path is capped too) |
| Max ciphertext per message | 8192 bytes (plaintext cap 8000 bytes) |
| Max request line | 32768 bytes |
| Rate limits | Wallets: 60 req/min/IP, 30 sends/min/sender address, 10 registrations/min/IP. Peers: `peer_pull`/`peer_hello` 180/min/IP each, `peer_register`+`peer_send` 1200/min/IP |
| Duplicate message id / registration | Idempotent, returns `duplicate:true`, never stored or forwarded twice |
| Known-relay table | Max 200 entries, expires after 7 days unseen, dropped after 5 consecutive failures (configured peers are only deprioritized) |
| Gossip poisoning defenses | Strict address validation; private/loopback/reserved addresses rejected by default; every packet signature-verified, tampered packets rejected |

## Files

| File | What it is |
|---|---|
| `relay.py` | Relay server (Python standard library only) |
| `PROTOCOL.md` | Protocol v2 (compatible with v1 wallets) |
| `deploy.sh` | One-shot systemd deployment (run as root) |
| `cyc-chat-relay.service` | systemd unit (with peers/public env examples) |

---

CYC is an independent local test chain, not connected to the Bitcoin
network. Its coins have no real value and must not be publicly sold
or used to raise funds. Running a chat relay earns nothing.

---

# CYC 矿工中继聊天（Chat Relay v2）

钱包之间的端到端加密聊天中继。消息**不上链**；中继只搬运和暂存密文，
私钥永远不离开手机。矿工/节点运营者可以自己跑一份同样的中继程序，
多台中继之间自动同步（gossip），一台挂了消息还在别的台上。
协议见 [PROTOCOL.md](PROTOCOL.md)（v2，向后兼容 v1 钱包）。

- 传输：TCP **28334**，一行一个 JSON（与 CYC P2P 同风格）
- 钱包命令：`ping` / `register` / `lookup` / `send` / `fetch` / `relays`
- 中继间命令：`peer_register` / `peer_send`（推送）、`peer_pull`（拉取同步）、
  `peer_hello`（交换中继地址）
- 加密在钱包端完成：secp256k1 ECDH + HKDF-SHA256 + AES-256-GCM
- 中继只存密文 + 元数据（收发地址、时间、大小），日志不记消息内容
- **不收费、不做链上哈希锚定**（协议明确的非目标）

## 矿工一键加入中继网络

要求：Python 3.8+（推荐 3.10+），**无第三方依赖**，不需要 pip 装任何包。
在挖矿机/服务器旁边跑一个中继即可，不需要钱包文件、不需要连 CYC 节点。

### 第 1 步：开端口

在云服务器**安全组/防火墙**放行入站 TCP **28334**（本机 ufw 放行不等于
云安全组放行）。家庭宽带见下方「限制」。

### 第 2 步：启动并指向种子中继

前台直接跑（把 `你的公网IP` 换成自己机器的公网地址）：

```bash
python3 relay.py \
  --peers 43.136.33.228:28334 \
  --public-addr 你的公网IP:28334
```

- `--peers 43.136.33.228:28334`：连上种子中继加入网络。你的中继会把
  钱包发到你这里的注册/消息推送给种子，并每 30 秒从种子拉取同步；
  种子也会通过地址 gossip 学到你的中继，钱包用 `relays` 命令能发现你。
- `--public-addr`：你对外公布的地址，别人靠它连你。填错/不填 = 别人
  发现不了你（但你仍能出站同步）。

systemd 常驻（推荐，Linux 服务器）：先编辑 `cyc-chat-relay.service`，
把里面注释掉的两行 `Environment=CYC_RELAY_PEERS=...` 和
`Environment=CYC_RELAY_PUBLIC=...` 改成自己的值并去掉注释，然后：

```bash
# 把 relay.py、deploy.sh、cyc-chat-relay.service 传到服务器后：
sudo bash deploy.sh
```

`deploy.sh` 会：

1. 创建专用系统用户 `cyc-relay`（无登录 shell）；
2. 安装程序到 `/opt/cyc-chat-relay/relay.py`；
3. 数据库放在 `/var/lib/cyc-chat-relay/relay.db`（sqlite，升级不丢）；
4. 安装并启动 systemd 服务 `cyc-chat-relay`（`Restart=always`，开机自启，
   带 `ProtectSystem=strict` 等沙箱加固）；
5. 若本机 ufw 处于启用状态，自动放行 28334/tcp。

常用命令：

```bash
systemctl status cyc-chat-relay
journalctl -u cyc-chat-relay -f     # 日志（只有命令/成败，不含消息内容）
systemctl restart cyc-chat-relay
ss -tlnp | grep 28334               # 确认在监听
```

升级：覆盖新版 `relay.py` 后重跑 `sudo bash deploy.sh` 即可，数据库保留
（v1 数据库会自动迁移，旧消息会进入同步日志）。

### 限制（实话）

- **家庭宽带没有公网 IP 时，别人连不进来。** 你的中继只能主动出站连接
  种子中继拉取/推送同步（消息照样能同步到你这里、你这里收到的也能推
  出去），但钱包和别的中继无法直连你，`--public-addr` 填了也没用。
  想要被直连，需要公网 IP + 路由器端口转发 28334，或用云服务器。
- 同步是最终一致的：推送通常亚秒级到达配置的 peer；靠拉取同步的
  中继最多延迟一个同步周期（默认 30 秒）。
- 中继能看到元数据（收发地址、时间、密文大小），看不到明文，
  也伪造不了消息（每条都验签，收件人解密前再验一次）。

## 配置项

| 参数 | 环境变量 | 说明 |
|---|---|---|
| `--host` / `--port` | — | 监听地址/端口，默认 `0.0.0.0:28334` |
| `--db` | — | sqlite 路径，默认同目录 `relay.db` |
| `--peers a:28334,b:28334` | `CYC_RELAY_PEERS` | 配置的 peer（推送目标+拉取来源） |
| `--public-addr a:28334` | `CYC_RELAY_PUBLIC` | 本机对外地址（gossip 公布） |
| `--sync-interval 30` | — | 拉取/hello 同步周期秒数，默认 30 |
| `--allow-private-peers` | — | 接受 gossip 学到的私网地址（仅本地测试，公网中继不要开） |

## 中继规则（协议 v2）

| 项目 | 值 |
|---|---|
| 邮箱保留 | 30 天，过期自动清理 |
| 邮箱上限 | 每地址 1000 条 / 8MB 密文，超限拒收 `mailbox_full`（同步路径同样受限） |
| 单条密文上限 | 8192 字节（明文上限 8000 字节） |
| 单行请求上限 | 32768 字节 |
| 限流 | 钱包：60 请求/分/IP、30 发送/分/发送地址、10 注册/分/IP；peer：`peer_pull`/`peer_hello` 各 180/分/IP，`peer_register`+`peer_send` 1200/分/IP |
| 重复消息 id / 注册 | 幂等，返回 `duplicate:true`，不重复存、不重复推送 |
| 已知中继表 | 上限 200 条，7 天未见过期，连续失败 5 次剔除（配置 peer 只降权不剔除） |
| gossip 投毒防护 | 地址格式严格校验；私网/回环/保留地址默认拒绝；每包验签，篡改必拒 |

## 文件清单

| 文件 | 说明 |
|---|---|
| `PROTOCOL.md` | 协议 v2（兼容 v1 钱包） |
| `relay.py` | 中继服务端（标准库 only） |
| `deploy.sh` | systemd 一键部署（root 运行） |
| `cyc-chat-relay.service` | systemd unit（含 peers/public 环境变量示例） |
