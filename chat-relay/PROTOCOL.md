# CYC Chat Relay Protocol v2 (2026-12-25)

Miner/node-relayed end-to-end encrypted chat for CYC wallets. Messages are
NOT put on chain. Relay nodes (miners can run the same program) only carry
and store ciphertext + metadata. Private keys never leave the phone.

v2 adds multi-relay gossip so no single relay is a point of failure:
relays push new packets to configured peers, pull-sync (anti-entropy)
with each other, and exchange known relay addresses. **v1 wallet clients
keep working unchanged** — `ping/register/lookup/send/fetch` semantics are
identical to v1; `ping` now reports `"version":2` and an extra `"relays"`
count field.

## Transport
- TCP, port 28334, newline-delimited JSON (same style as CYC P2P).
- One request JSON object per line, one response JSON object per line.
- Max request line 32768 bytes. Response: {"ok":true,...} or
  {"ok":false,"error":"<code>"}.
- Seed relay: 43.136.33.228:28334 (same machine as the CYC seed node).
  Wallets can discover more relays with the `relays` command.

## Identity
- Identity = a wallet C-address keypair (secp256k1, compressed pubkey 33B).
- Wallet registers every owned non-change address; sends from the current
  receive address; fetches mailboxes of all owned non-change addresses.
- Signature format everywhere: ECDSA r||s, 64 bytes, hex, low-s.
  Signed digest is always a single SHA-256 of a canonical UTF-8 string.

## Wallet commands
### ping
{"command":"ping"} ->
{"ok":true,"command":"pong","version":2,"time":<unix>,"relays":<count>}

### register
{"command":"register","address":A,"pubkey":<hex33>,"timestamp":T,"signature":<hex64>}
- digest = sha256("CYC-CHAT-REGISTER-v1\n"+A+"\n"+pubkey+"\n"+T)
- Relay checks: address valid, hash160(pubkey)==address hash160,
  |now-T|<=300, signature verifies with pubkey. Stores/updates directory.
- A newly-seen registration is gossiped to peer relays (see below).
- -> {"ok":true}

### lookup
{"command":"lookup","address":A}
- -> {"ok":true,"address":A,"pubkey":<hex33>} or error "not_found".
- Sender MUST locally verify hash160(pubkey) matches A before encrypting.

### send
{"command":"send","msg":{...}} where msg fields:
  id: 16 random bytes hex (32 chars)
  from, to: C-addresses
  timestamp: unix seconds
  nonce: 12 random bytes hex (24 chars)
  ciphertext: hex, AES-256-GCM ciphertext with 16B tag appended, <=8192 bytes
  sender_pubkey: hex33 (hash160 must match `from`)
  signature: hex64 over digest below
- digest = sha256("CYC-CHAT-MSG-v1\n"+id+"\n"+from+"\n"+to+"\n"+timestamp
                  +"\n"+nonce+"\n"+ciphertext+"\n"+sender_pubkey)
- Relay checks: fields/lengths, addresses valid, from!=to,
  |now-timestamp|<=86400, hash160(sender_pubkey) matches from,
  if `from` is registered the pubkey must equal the registered one,
  signature verifies, rate limits, mailbox caps. Stores by recipient.
- A newly-stored message is gossiped to peer relays (see below).
- Duplicate id -> {"ok":true,"duplicate":true} (idempotent resend).
- -> {"ok":true,"seq":<int>}

### fetch
{"command":"fetch","address":A,"cursor":N,"limit":<=100,"timestamp":T,
 "signature":<hex64>}
- digest = sha256("CYC-CHAT-FETCH-v1\n"+A+"\n"+cursor+"\n"+T)
- Relay verifies signature against registered pubkey for A
  (error "not_registered" if absent), |now-T|<=300.
- -> {"ok":true,"messages":[{"seq":int, ...msg fields...}],
      "next_cursor":<int>}
  Messages with seq>cursor for recipient A, ascending seq.
  `seq` is local to each relay; a wallet switching relays should dedupe
  by message `id` and restart its cursor at 0.

### relays (new in v2)
{"command":"relays"} -> {"ok":true,"version":2,"relays":["host:port",...]}
- Up to 50 known relay addresses: this relay's public address (if
  configured), its configured peers, and unexpired gossip-learned relays.
- Wallets may use these as fallback relays. Entries are hints, not
  trusted: all packets are signature-verified regardless of source.

## Peer commands (relay-to-relay gossip)
Peer packets carry the exact same signed payloads as wallet packets and
are verified exactly the same way (signature, address/pubkey binding,
size caps, mailbox caps). A relay never trusts a peer; a tampered packet
is rejected on every path. Two timestamp windows are relaxed on the peer
path so anti-entropy can sync old data:
- registrations: no lower bound (the signed address<->pubkey binding is
  immutable, replay is harmless), at most 3600s in the future;
- messages: timestamp within the 30-day retention (plus 1 day skew),
  at most 86400s in the future. Retention runs from the message
  timestamp, so gossip cannot extend a message's life hop by hop.
Peer-path packets are exempt from the per-sender/per-IP wallet rate
limits (bulk sync would trip them) and instead share the peer rate
limits below.

### peer_register / peer_send (push)
{"command":"peer_register","address":A,"pubkey":...,"timestamp":T,"signature":...}
{"command":"peer_send","msg":{...same as send...}}
- When a relay accepts a *new* registration/message from a wallet, it
  forwards it to all its configured peers with these commands
  (background, 3s timeout; failure never blocks the wallet reply).
- Packets received via any peer path are NOT re-pushed; they propagate
  further by pull. This prevents loops and amplification.
- Dedupe: registrations by address+pubkey, messages by id (identical
  packet -> {"ok":true,"duplicate":true}; same id, different content ->
  error "duplicate_id").

### peer_pull (pull anti-entropy)
{"command":"peer_pull","after_seq":N,"limit":<=100} ->
{"ok":true,"version":2,"registrations":[<register packets>],
 "messages":[<msg packets>],"next_seq":M,"head_seq":H,"more":bool}
- Returns signed packets from this relay's local sync log with
  seq>after_seq, oldest first. `limit` is capped at 100 packets and the
  response at ~512KB of packet JSON; `next_seq` is the last returned
  seq (or after_seq if none), `more` says whether more remain.
- Every relay periodically (default 30s, `--sync-interval`) pulls from
  each configured peer and up to 10 gossip-learned relays, keeping a
  persistent per-peer cursor in its database (survives restart). Pulled
  packets are verified and deduped one by one; rejected packets
  (bad signature, mailbox full, ...) are dropped and the cursor still
  advances so one poison packet cannot wedge sync.
- If `head_seq` < the puller's cursor, the peer's database was reset;
  the puller restarts its cursor at 0 (dedupe makes this safe).

### peer_hello (address gossip)
{"command":"peer_hello","addr":"host:port"|null,"relays":["host:port",...]}
-> {"ok":true,"version":2,"addr":"host:port"|null,
    "relays":[...up to 50...],"accepted":<int>}
- Relays exchange known relay addresses during each sync cycle.
- Validation: strict host:port format (port 1-65535, host a valid IP or
  hostname, IPv6 in brackets). Gossip-learned private / loopback /
  link-local / reserved / multicast / CGNAT addresses and local names
  (localhost, *.local, ...) are rejected unless the relay runs with
  `--allow-private-peers` (local testing only). Operator-configured
  peers are exempt from the public-address rule.
- At most 100 offered addresses are processed per hello; at most 200
  known relays are stored (worst gossip entries evicted first);
  gossip entries unseen for 7 days expire; a gossip relay that fails
  5 consecutive sync attempts is dropped (configured peers are only
  deprioritized with backoff, never dropped).

## Relay configuration
- `--peers host:port,host:port` / env `CYC_RELAY_PEERS`: configured peers
  (push targets and pull sources).
- `--public-addr host:port` / env `CYC_RELAY_PUBLIC`: this relay's own
  public address, advertised via peer_hello and `relays`.
- `--sync-interval <seconds>`: pull/hello cycle period, default 30.
- `--allow-private-peers`: accept gossip-learned private addresses
  (local testing only; never on a public relay).

## Encryption (client-side only)
- ECDH: shared point = priv * peer_pub; ikm = x-coordinate, 32B big-endian.
- HKDF-SHA256: salt = sha256("CYC-CHAT-HKDF-SALT-v1"),
  info = utf8("CYC-CHAT-AES256GCM-v1\n"+from+"\n"+to), L=32.
- AES-256-GCM, nonce 12B random, AAD =
  utf8("CYC-CHAT-AAD-v1\n"+id+"\n"+from+"\n"+to+"\n"+timestamp).
- Plaintext = UTF-8 text, max 8000 bytes. Ciphertext field = ct||tag.
- Recipient: verify msg signature with sender_pubkey (hash160 matches from)
  BEFORE decrypting; any failure = drop message, never display.

## Relay rules
- Mailbox retention 30 days, then purge. Cap 1000 messages and 8MB
  ciphertext per recipient address — enforced on wallet, push and pull
  paths alike, so sync cannot flood a mailbox.
- Rate limits (per minute per IP): wallet commands 60 requests,
  30 sends/from-address, 10 registers; peer commands have separate
  buckets: peer_pull 180, peer_hello 180, peer_register+peer_send 1200.
  Over limit -> error "rate_limited".
- Relay stores only ciphertext+metadata, logs no message content.
- Non-goals (unchanged): no relay fee, no on-chain hash anchoring,
  no forward secrecy upgrade, no push notifications.

## Test vectors (deterministic, for cross-platform check)
- privA=1, privB=2 (as 32B big-endian integers).
- msg id=000102030405060708090a0b0c0d0e0f, timestamp=1798070400,
  nonce=101112131415161718191a1b, plaintext="hello CYC 你好".
- Implementations must expose these in their test harness output:
  addressA, addressB, shared_x hex, aes key hex, ciphertext hex,
  signature hex. All platforms must produce identical values
  (RFC6979 deterministic ECDSA, as existing wallet code).
