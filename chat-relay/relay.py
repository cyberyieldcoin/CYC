#!/usr/bin/env python3
"""CYC Chat Relay v2 — miner/node-relayed E2E-encrypted chat relay.

Implements PROTOCOL.md v2 (backward compatible with v1 clients):
  TCP 28334, newline-delimited JSON.
  Wallet commands: ping/register/lookup/send/fetch/relays.
  Peer commands (relay-to-relay gossip): peer_register/peer_send (push),
  peer_pull (pull anti-entropy), peer_hello (relay address gossip).
  Relay stores only ciphertext + metadata; private keys never leave wallets.
  Python standard library only (no third-party dependencies).

Usage:
  python3 relay.py [--host 0.0.0.0] [--port 28334] [--db ./relay.db]
                   [--peers host:port,host:port] [--public-addr host:port]
                   [--sync-interval 30] [--allow-private-peers]
  Environment: CYC_RELAY_PEERS, CYC_RELAY_PUBLIC (CLI flags win).
"""
import argparse
import concurrent.futures
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import socketserver
import sqlite3
import sys
import threading
import time
from collections import defaultdict, deque

VERSION = 2
MAX_LINE = 32768               # bytes, excluding the newline
MAX_CIPHERTEXT = 8192          # bytes (ct || 16B GCM tag)
MIN_CIPHERTEXT = 16            # at least the GCM tag
RETENTION_SECONDS = 30 * 24 * 3600
MAILBOX_MAX_MESSAGES = 1000
MAILBOX_MAX_BYTES = 8 * 1024 * 1024
RATE_WINDOW = 60               # seconds
RATE_REQUESTS_PER_IP = 60
RATE_SENDS_PER_FROM = 30
RATE_REGISTERS_PER_IP = 10
REGISTER_TIME_WINDOW = 300
FETCH_TIME_WINDOW = 300
SEND_TIME_WINDOW = 86400
ADDRESS_VERSION = 0x1C         # C-address version byte (cyc_crypto.py)

# --- v2 peer gossip limits (see PROTOCOL.md) ---
RATE_PEER_PULL_PER_IP = 180        # peer_pull / minute / IP
RATE_PEER_HELLO_PER_IP = 180       # peer_hello / minute / IP
RATE_PEER_WRITE_PER_IP = 1200      # peer_register + peer_send / minute / IP
PEER_PULL_MAX_LIMIT = 100          # packets per peer_pull response
PEER_PULL_MAX_BYTES = 512 * 1024   # approx JSON bytes per peer_pull response
MAX_PEER_RESPONSE = 2 * 1024 * 1024  # client-side read cap for peer replies
KNOWN_RELAYS_MAX = 200             # stored known relays (config excluded from eviction)
RELAYS_RESPONSE_MAX = 50           # relays list cap (relays / peer_hello)
HELLO_INPUT_MAX = 100              # relay addrs processed per peer_hello
RELAY_EXPIRY_SECONDS = 7 * 24 * 3600
PEER_FAIL_REMOVE = 5               # consecutive failures -> drop gossip-learned relay
LEARNED_SYNC_TARGETS = 10          # gossip-learned relays synced per cycle
PEER_RPC_TIMEOUT = 3               # seconds, push and sync RPCs
PULL_ITERATIONS_MAX = 20           # peer_pull batches per peer per sync cycle
PEER_REGISTER_FUTURE_WINDOW = 3600  # peer path: no lower bound (binding is
                                    # immutable, replay is harmless), future cap

log = logging.getLogger("cyc-chat-relay")


# --------------------------------------------------------------------------
# Relay address validation (host:port gossip)
# --------------------------------------------------------------------------
_HOSTNAME_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_BLOCKED_HOST_SUFFIXES = (".local", ".internal", ".lan", ".home", ".corp",
                          ".invalid", ".localhost")


def parse_host_port(value):
    """Parse 'host:port' / '[ipv6]:port' -> (host, port, normalized) or None.

    Format only: port 1-65535, host a valid IP or hostname. Does not check
    whether the host is public; see validate_relay_addr for that.
    """
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > 300 or any(c.isspace() for c in value):
        return None
    if value.startswith("["):
        end = value.find("]")
        if end < 0 or value[end + 1:end + 2] != ":":
            return None
        host, port_s = value[1:end], value[end + 2:]
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return None
        if ip.version != 6:
            return None
        host = ip.compressed
    else:
        if value.count(":") != 1:
            return None
        host, port_s = value.rsplit(":", 1)
        host = host.lower()
        try:
            ip = ipaddress.ip_address(host)
            host = ip.compressed
        except ValueError:
            if not _valid_hostname(host):
                return None
    if not port_s.isdigit() or len(port_s) > 5:
        return None
    port = int(port_s)
    if not (1 <= port <= 65535):
        return None
    normalized = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    return host, port, normalized


def _valid_hostname(host):
    if not host or len(host) > 253 or host.endswith("."):
        return False
    labels = host.split(".")
    if any(not _HOSTNAME_LABEL.match(label) for label in labels):
        return False
    if all(label.isdigit() for label in labels):
        return False  # dotted-quad lookalike that is not a valid IP
    return True


def _is_public_host(host):
    """True for globally routable IPs and plausible public hostnames.

    Hostnames are not resolved (no DNS in the validation path); obvious
    local names are rejected. Literal IPs must be global unicast.
    """
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if host == "localhost" or host.endswith(_BLOCKED_HOST_SUFFIXES):
            return False
        return True
    return (ip.is_global and not ip.is_private and not ip.is_loopback
            and not ip.is_link_local and not ip.is_multicast
            and not ip.is_reserved and not ip.is_unspecified)


def validate_relay_addr(value, allow_private):
    """Normalized relay addr if acceptable, else None.

    Gossip-learned addresses must be public unless allow_private (local
    tests). Operator-configured peers/public addr are format-checked only
    (callers pass allow_private=True for those).
    """
    parsed = parse_host_port(value)
    if parsed is None:
        return None
    host, _port, normalized = parsed
    if not allow_private and not _is_public_host(host):
        return None
    return normalized


# --------------------------------------------------------------------------
# RIPEMD-160: hashlib when available, pure-Python fallback otherwise
# (some OpenSSL 3 builds hide ripemd160 behind the legacy provider).
# --------------------------------------------------------------------------
_RL = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15,
       7, 4, 13, 1, 10, 6, 15, 3, 12, 0, 9, 5, 2, 14, 11, 8,
       3, 10, 14, 4, 9, 15, 8, 1, 2, 7, 0, 6, 13, 11, 5, 12,
       1, 9, 11, 10, 0, 8, 12, 4, 13, 3, 7, 15, 14, 5, 6, 2,
       4, 0, 5, 9, 7, 12, 2, 10, 14, 1, 3, 8, 11, 6, 15, 13]
_RR = [5, 14, 7, 0, 9, 2, 11, 4, 13, 6, 15, 8, 1, 10, 3, 12,
       6, 11, 3, 7, 0, 13, 5, 10, 14, 15, 8, 12, 4, 9, 1, 2,
       15, 5, 1, 3, 7, 14, 6, 9, 11, 8, 12, 2, 10, 0, 4, 13,
       8, 6, 4, 1, 3, 11, 15, 0, 5, 12, 2, 13, 9, 7, 10, 14,
       12, 15, 10, 4, 1, 5, 8, 7, 6, 2, 13, 14, 0, 3, 9, 11]
_SL = [11, 14, 15, 12, 5, 8, 7, 9, 11, 13, 14, 15, 6, 7, 9, 8,
       7, 6, 8, 13, 11, 9, 7, 15, 7, 12, 15, 9, 11, 7, 13, 12,
       11, 13, 6, 7, 14, 9, 13, 15, 14, 8, 13, 6, 5, 12, 7, 5,
       11, 12, 14, 15, 14, 15, 9, 8, 9, 14, 5, 6, 8, 6, 5, 12,
       9, 15, 5, 11, 6, 8, 13, 12, 5, 12, 13, 14, 11, 8, 5, 6]
_SR = [8, 9, 9, 11, 13, 15, 15, 5, 7, 7, 8, 11, 14, 14, 12, 6,
       9, 13, 15, 7, 12, 8, 9, 11, 7, 7, 12, 7, 6, 15, 13, 11,
       9, 7, 15, 11, 8, 6, 6, 14, 12, 13, 5, 14, 13, 13, 7, 5,
       15, 5, 8, 11, 14, 14, 6, 14, 6, 9, 12, 9, 12, 5, 15, 8,
       8, 5, 12, 9, 12, 5, 14, 6, 8, 13, 6, 5, 15, 13, 11, 11]
_KL = [0x00000000, 0x5A827999, 0x6ED9EBA1, 0x8F1BBCDC, 0xA953FD4E]
_KR = [0x50A28BE6, 0x5C4DD124, 0x6D703EF3, 0x7A6D76E9, 0x00000000]
_MASK = 0xFFFFFFFF


def _rol(x, n):
    return ((x << n) | (x >> (32 - n))) & _MASK


def _ripemd_f(j, x, y, z):
    if j < 16:
        return x ^ y ^ z
    if j < 32:
        return (x & y) | (~x & z)
    if j < 48:
        return (x | ~y) ^ z
    if j < 64:
        return (x & z) | (y & ~z)
    return x ^ (y | ~z)


def ripemd160_pure(data: bytes) -> bytes:
    msg = bytearray(data)
    bitlen = (len(data) * 8) & 0xFFFFFFFFFFFFFFFF
    msg.append(0x80)
    while len(msg) % 64 != 56:
        msg.append(0)
    msg += bitlen.to_bytes(8, "little")
    h0, h1, h2, h3, h4 = 0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476, 0xC3D2E1F0
    for off in range(0, len(msg), 64):
        block = msg[off:off + 64]
        words = [int.from_bytes(block[i * 4:i * 4 + 4], "little") for i in range(16)]
        al, bl, cl, dl, el = h0, h1, h2, h3, h4
        ar, br, cr, dr, er = h0, h1, h2, h3, h4
        for j in range(80):
            t = (_rol((al + _ripemd_f(j, bl, cl, dl) + words[_RL[j]] + _KL[j // 16]) & _MASK,
                      _SL[j]) + el) & _MASK
            al, el, dl, cl, bl = el, dl, _rol(cl, 10), bl, t
            t = (_rol((ar + _ripemd_f(79 - j, br, cr, dr) + words[_RR[j]] + _KR[j // 16]) & _MASK,
                      _SR[j]) + er) & _MASK
            ar, er, dr, cr, br = er, dr, _rol(cr, 10), br, t
        t = (h1 + cl + dr) & _MASK
        h1 = (h2 + dl + er) & _MASK
        h2 = (h3 + el + ar) & _MASK
        h3 = (h4 + al + br) & _MASK
        h4 = (h0 + bl + cr) & _MASK
        h0 = t
    return b"".join(h.to_bytes(4, "little") for h in (h0, h1, h2, h3, h4))


def ripemd160(data: bytes) -> bytes:
    try:
        return hashlib.new("ripemd160", data).digest()
    except (ValueError, TypeError):
        return ripemd160_pure(data)


def sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def hash160(data: bytes) -> bytes:
    return ripemd160(sha256(data))


# --------------------------------------------------------------------------
# secp256k1 ECDSA verification (own implementation, compressed pubkeys)
# --------------------------------------------------------------------------
_P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_G = (0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
      0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8)


def _point_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2 and (y1 + y2) % _P == 0:
        return None
    if p1 == p2:
        lam = (3 * x1 * x1) * pow(2 * y1, -1, _P) % _P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, _P) % _P
    x3 = (lam * lam - x1 - x2) % _P
    y3 = (lam * (x1 - x3) - y1) % _P
    return (x3, y3)


def _point_mul(k, point=_G):
    k %= _N
    result = None
    addend = point
    while k:
        if k & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        k >>= 1
    return result


def decompress_pubkey(pub: bytes):
    """Compressed 33B pubkey -> (x, y), or None if not a valid curve point."""
    if len(pub) != 33 or pub[0] not in (2, 3):
        return None
    x = int.from_bytes(pub[1:], "big")
    if x >= _P:
        return None
    y_sq = (pow(x, 3, _P) + 7) % _P
    y = pow(y_sq, (_P + 1) // 4, _P)
    if (y * y - y_sq) % _P != 0:
        return None
    if (y & 1) != (pub[0] & 1):
        y = _P - y
    return (x, y)


def ecdsa_verify(pub: bytes, digest: bytes, sig: bytes) -> bool:
    """sig = r||s (64B), low-s required per protocol."""
    if len(sig) != 64:
        return False
    r = int.from_bytes(sig[:32], "big")
    s = int.from_bytes(sig[32:], "big")
    if not (1 <= r < _N and 1 <= s <= _N // 2):
        return False
    point = decompress_pubkey(pub)
    if point is None:
        return False
    z = int.from_bytes(digest, "big")
    w = pow(s, -1, _N)
    pt = _point_add(_point_mul(z * w % _N), _point_mul(r * w % _N, point))
    return pt is not None and pt[0] % _N == r


# --------------------------------------------------------------------------
# Base58Check address validation
# --------------------------------------------------------------------------
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_INDEX = {c: i for i, c in enumerate(_B58)}


def address_hash160(addr):
    """Return the 20B hash160 payload of a valid C-address, else None."""
    if not isinstance(addr, str) or not (20 <= len(addr) <= 40):
        return None
    num = 0
    for ch in addr:
        idx = _B58_INDEX.get(ch)
        if idx is None:
            return None
        num = num * 58 + idx
    pad = len(addr) - len(addr.lstrip("1"))
    raw = b"\x00" * pad + (num.to_bytes((num.bit_length() + 7) // 8, "big") if num else b"")
    if len(raw) != 25:  # 1 version + 20 hash160 + 4 checksum
        return None
    payload, checksum = raw[:21], raw[21:]
    if payload[0] != ADDRESS_VERSION:
        return None
    if sha256(sha256(payload))[:4] != checksum:
        return None
    return payload[1:]


# --------------------------------------------------------------------------
# Storage (sqlite)
# --------------------------------------------------------------------------
class Store:
    def __init__(self, db_path):
        parent = os.path.dirname(os.path.abspath(db_path))
        os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(db_path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS pubkeys ("
                " address TEXT PRIMARY KEY, pubkey TEXT NOT NULL,"
                " updated_at INTEGER NOT NULL)")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS messages ("
                " seq INTEGER PRIMARY KEY AUTOINCREMENT,"
                " id TEXT NOT NULL UNIQUE,"
                " from_addr TEXT NOT NULL, to_addr TEXT NOT NULL,"
                " timestamp INTEGER NOT NULL, nonce TEXT NOT NULL,"
                " ciphertext TEXT NOT NULL, ct_bytes INTEGER NOT NULL,"
                " sender_pubkey TEXT NOT NULL, signature TEXT NOT NULL,"
                " stored_at INTEGER NOT NULL)")
            self._db.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_to_seq"
                " ON messages(to_addr, seq)")
            # v2 tables. sync_log is the unified, locally-sequenced log of
            # accepted signed packets served by peer_pull. Registration
            # entries are kept (directory must sync to late joiners; the
            # pubkeys table already keeps them forever); message entries
            # purge with the 30-day mailbox retention.
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS sync_log ("
                " seq INTEGER PRIMARY KEY AUTOINCREMENT,"
                " kind TEXT NOT NULL, payload TEXT NOT NULL,"
                " stored_at INTEGER NOT NULL)")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS peer_cursors ("
                " peer TEXT PRIMARY KEY, cursor INTEGER NOT NULL,"
                " updated_at INTEGER NOT NULL)")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS known_relays ("
                " addr TEXT PRIMARY KEY, source TEXT NOT NULL,"
                " last_seen INTEGER NOT NULL,"
                " fail_count INTEGER NOT NULL DEFAULT 0)")
            # v1 -> v2 migration: keep the signed registration packet so it
            # can be gossiped. Rows from v1 have NULL signature until the
            # wallet re-registers.
            cols = {r["name"] for r in
                    self._db.execute("PRAGMA table_info(pubkeys)")}
            if "signature" not in cols:
                self._db.execute(
                    "ALTER TABLE pubkeys ADD COLUMN signature TEXT")
            if "reg_timestamp" not in cols:
                self._db.execute(
                    "ALTER TABLE pubkeys ADD COLUMN reg_timestamp INTEGER")
            self._db.commit()
            self._backfill_sync_log()

    def _backfill_sync_log(self):
        """One-time v1 upgrade: seed sync_log with existing messages so a
        peer pulling from this relay still receives pre-v2 mail. Caller
        holds the lock. Registration packets cannot be backfilled (v1 did
        not store signatures); they gossip after the wallet re-registers.
        """
        count = self._db.execute(
            "SELECT COUNT(*) AS n FROM sync_log").fetchone()["n"]
        if count:
            return
        rows = self._db.execute(
            "SELECT * FROM messages ORDER BY seq ASC").fetchall()
        for r in rows:
            payload = {
                "id": r["id"], "from": r["from_addr"], "to": r["to_addr"],
                "timestamp": r["timestamp"], "nonce": r["nonce"],
                "ciphertext": r["ciphertext"],
                "sender_pubkey": r["sender_pubkey"],
                "signature": r["signature"],
            }
            self._db.execute(
                "INSERT INTO sync_log(kind, payload, stored_at)"
                " VALUES('msg',?,?)",
                (json.dumps(payload, separators=(",", ":")), r["stored_at"]))
        if rows:
            self._db.commit()
            log.info("backfilled %d v1 messages into sync_log", len(rows))

    # -- pubkeys / registrations -------------------------------------------
    def get_pubkey(self, address):
        with self._lock:
            row = self._db.execute(
                "SELECT pubkey FROM pubkeys WHERE address=?",
                (address,)).fetchone()
        return row["pubkey"] if row else None

    def accept_registration(self, packet, now):
        """Store a verified registration packet. Returns 'new' if this
        address+pubkey (with a gossipable signature) was not known before,
        else 'duplicate'. New packets append to sync_log atomically."""
        address = packet["address"]
        pubkey_hex = packet["pubkey"].lower()
        with self._lock:
            row = self._db.execute(
                "SELECT pubkey, signature FROM pubkeys WHERE address=?",
                (address,)).fetchone()
            if (row is not None and row["pubkey"] == pubkey_hex
                    and row["signature"]):
                return "duplicate"
            self._db.execute(
                "INSERT INTO pubkeys(address, pubkey, updated_at, signature,"
                " reg_timestamp) VALUES(?,?,?,?,?)"
                " ON CONFLICT(address) DO UPDATE SET"
                " pubkey=excluded.pubkey, updated_at=excluded.updated_at,"
                " signature=excluded.signature,"
                " reg_timestamp=excluded.reg_timestamp",
                (address, pubkey_hex, now, packet["signature"],
                 packet["timestamp"]))
            self._db.execute(
                "INSERT INTO sync_log(kind, payload, stored_at)"
                " VALUES('reg',?,?)",
                (json.dumps(packet, separators=(",", ":")), now))
            self._db.commit()
            return "new"

    # -- messages ------------------------------------------------------------
    def get_message_by_id(self, msg_id):
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM messages WHERE id=?", (msg_id,)).fetchone()
        return dict(row) if row else None

    def accept_message(self, msg, ct_bytes, stored_at):
        """Atomically dedupe + mailbox-cap-check + store a verified message
        and append it to sync_log. Returns ('new', seq), ('duplicate', None),
        ('duplicate_id', None) or ('mailbox_full', None)."""
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM messages WHERE id=?", (msg["id"],)).fetchone()
            if row is not None:
                identical = (
                    row["from_addr"] == msg["from"]
                    and row["to_addr"] == msg["to"]
                    and row["timestamp"] == msg["timestamp"]
                    and row["nonce"] == msg["nonce"]
                    and row["ciphertext"] == msg["ciphertext"]
                    and row["sender_pubkey"] == msg["sender_pubkey"]
                    and row["signature"] == msg["signature"])
                return ("duplicate", None) if identical else ("duplicate_id", None)
            usage = self._db.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(ct_bytes),0) AS b"
                " FROM messages WHERE to_addr=?", (msg["to"],)).fetchone()
            if (usage["n"] >= MAILBOX_MAX_MESSAGES
                    or usage["b"] + ct_bytes > MAILBOX_MAX_BYTES):
                return ("mailbox_full", None)
            cur = self._db.execute(
                "INSERT INTO messages(id, from_addr, to_addr, timestamp,"
                " nonce, ciphertext, ct_bytes, sender_pubkey, signature,"
                " stored_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (msg["id"], msg["from"], msg["to"], msg["timestamp"],
                 msg["nonce"], msg["ciphertext"], ct_bytes,
                 msg["sender_pubkey"], msg["signature"], stored_at))
            self._db.execute(
                "INSERT INTO sync_log(kind, payload, stored_at)"
                " VALUES('msg',?,?)",
                (json.dumps(msg, separators=(",", ":")), stored_at))
            self._db.commit()
            return ("new", cur.lastrowid)

    def fetch_messages(self, address, cursor, limit):
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM messages WHERE to_addr=? AND seq>?"
                " ORDER BY seq ASC LIMIT ?",
                (address, cursor, limit)).fetchall()
        return [dict(r) for r in rows]

    # -- peer sync -----------------------------------------------------------
    def sync_since(self, after_seq, limit, max_bytes):
        """Packets with sync_log seq > after_seq, oldest first, bounded by
        count and approximate JSON size. Returns (registrations, messages,
        next_seq, head_seq, more)."""
        with self._lock:
            head = self._db.execute(
                "SELECT COALESCE(MAX(seq),0) AS h FROM sync_log"
            ).fetchone()["h"]
            rows = self._db.execute(
                "SELECT seq, kind, payload FROM sync_log WHERE seq>?"
                " ORDER BY seq ASC LIMIT ?",
                (after_seq, limit + 1)).fetchall()
        registrations, messages = [], []
        next_seq, total = after_seq, 0
        included = 0
        for row in rows[:limit]:
            size = len(row["payload"]) + 16
            if included and total + size > max_bytes:
                break
            total += size
            included += 1
            next_seq = row["seq"]
            packet = json.loads(row["payload"])
            if row["kind"] == "reg":
                registrations.append(packet)
            else:
                messages.append(packet)
        more = len(rows) > included
        return registrations, messages, next_seq, head, more

    def get_cursor(self, peer):
        with self._lock:
            row = self._db.execute(
                "SELECT cursor FROM peer_cursors WHERE peer=?",
                (peer,)).fetchone()
        return row["cursor"] if row else 0

    def set_cursor(self, peer, cursor, now):
        with self._lock:
            self._db.execute(
                "INSERT INTO peer_cursors(peer, cursor, updated_at)"
                " VALUES(?,?,?) ON CONFLICT(peer) DO UPDATE SET"
                " cursor=excluded.cursor, updated_at=excluded.updated_at",
                (peer, cursor, now))
            self._db.commit()

    # -- known relays ----------------------------------------------------------
    def learn_relay(self, addr, source, now):
        """Insert/refresh a known relay; evict worst gossip entries over cap.
        Config-source rows are never evicted. Returns True if stored."""
        with self._lock:
            row = self._db.execute(
                "SELECT source FROM known_relays WHERE addr=?",
                (addr,)).fetchone()
            if row is None:
                self._db.execute(
                    "INSERT INTO known_relays(addr, source, last_seen,"
                    " fail_count) VALUES(?,?,?,0)", (addr, source, now))
            else:
                # Never downgrade a config row to gossip.
                keep = "config" if row["source"] == "config" else source
                self._db.execute(
                    "UPDATE known_relays SET source=?, last_seen=?"
                    " WHERE addr=?", (keep, now, addr))
            count = self._db.execute(
                "SELECT COUNT(*) AS n FROM known_relays").fetchone()["n"]
            while count > KNOWN_RELAYS_MAX:
                cur = self._db.execute(
                    "DELETE FROM known_relays WHERE addr=("
                    " SELECT addr FROM known_relays WHERE source='gossip'"
                    " ORDER BY fail_count DESC, last_seen ASC LIMIT 1)")
                if cur.rowcount == 0:
                    break
                count -= 1
            self._db.commit()
            row = self._db.execute(
                "SELECT 1 FROM known_relays WHERE addr=?",
                (addr,)).fetchone()
            return row is not None

    def learned_relays(self, now):
        """Unexpired gossip-learned relays, best first (fewest failures,
        most recently seen)."""
        with self._lock:
            rows = self._db.execute(
                "SELECT addr FROM known_relays WHERE source='gossip'"
                " AND last_seen>=? AND fail_count<?"
                " ORDER BY fail_count ASC, last_seen DESC",
                (now - RELAY_EXPIRY_SECONDS, PEER_FAIL_REMOVE)).fetchall()
        return [r["addr"] for r in rows]

    def record_peer_result(self, addr, ok, now):
        """Track outbound peer health. Gossip relays are dropped after
        PEER_FAIL_REMOVE consecutive failures; config peers never are.
        Returns the new fail_count."""
        with self._lock:
            row = self._db.execute(
                "SELECT source, fail_count FROM known_relays WHERE addr=?",
                (addr,)).fetchone()
            if row is None:
                self._db.execute(
                    "INSERT INTO known_relays(addr, source, last_seen,"
                    " fail_count) VALUES(?,'gossip',?,?)",
                    (addr, now, 0 if ok else 1))
                self._db.commit()
                return 0 if ok else 1
            if ok:
                self._db.execute(
                    "UPDATE known_relays SET fail_count=0, last_seen=?"
                    " WHERE addr=?", (now, addr))
                self._db.commit()
                return 0
            fails = row["fail_count"] + 1
            if row["source"] == "gossip" and fails >= PEER_FAIL_REMOVE:
                self._db.execute(
                    "DELETE FROM known_relays WHERE addr=?", (addr,))
            else:
                self._db.execute(
                    "UPDATE known_relays SET fail_count=? WHERE addr=?",
                    (fails, addr))
            self._db.commit()
            return fails

    def purge_expired(self, now):
        cutoff = now - RETENTION_SECONDS
        with self._lock:
            cur = self._db.execute(
                "DELETE FROM messages WHERE stored_at<?", (cutoff,))
            removed = cur.rowcount
            self._db.execute(
                "DELETE FROM sync_log WHERE kind='msg' AND stored_at<?",
                (cutoff,))
            self._db.execute(
                "DELETE FROM known_relays WHERE source='gossip'"
                " AND last_seen<?", (now - RELAY_EXPIRY_SECONDS,))
            self._db.commit()
            return removed


# --------------------------------------------------------------------------
# Rate limiting (sliding window, per key)
# --------------------------------------------------------------------------
class RateLimiter:
    def __init__(self):
        self._lock = threading.Lock()
        self._hits = defaultdict(deque)

    def allow(self, key, limit, now=None):
        now = time.time() if now is None else now
        with self._lock:
            dq = self._hits[key]
            cutoff = now - RATE_WINDOW
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit:
                return False
            dq.append(now)
            if len(self._hits) > 100000:  # bound memory from key churn
                for k in [k for k, v in self._hits.items() if not v]:
                    del self._hits[k]
            return True


# --------------------------------------------------------------------------
# Request handling
# --------------------------------------------------------------------------
def _err(code):
    return {"ok": False, "error": code}


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _hex_bytes(v, expected_len=None):
    """bytes from a hex string, or None. Case preserved by caller for digests."""
    if not isinstance(v, str) or len(v) % 2 != 0:
        return None
    if expected_len is not None and len(v) != expected_len * 2:
        return None
    try:
        return bytes.fromhex(v)
    except ValueError:
        return None


class Relay:
    def __init__(self, store, peers=(), public_addr=None,
                 sync_interval=30, allow_private_peers=False):
        self.store = store
        self.rate = RateLimiter()
        self.peers = list(peers)            # operator-configured, normalized
        self.public_addr = public_addr      # normalized or None
        self.sync_interval = sync_interval
        self.allow_private_peers = allow_private_peers
        self._push_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=16, thread_name_prefix="peer-push")
        self._next_try = {}                 # peer addr -> earliest sync time
        self._next_try_lock = threading.Lock()
        now = int(time.time())
        for peer in self.peers:
            self.store.learn_relay(peer, "config", now)

    # -- dispatch ------------------------------------------------------------
    def handle(self, req, client_ip):
        if not isinstance(req, dict):
            return _err("bad_request")
        command = req.get("command")
        # Peer commands have their own per-IP buckets (PROTOCOL.md v2);
        # wallet commands keep the v1 general limit.
        if command == "peer_pull":
            bucket, limit = ("peer_pull", client_ip), RATE_PEER_PULL_PER_IP
        elif command == "peer_hello":
            bucket, limit = ("peer_hello", client_ip), RATE_PEER_HELLO_PER_IP
        elif command in ("peer_register", "peer_send"):
            bucket, limit = ("peer_write", client_ip), RATE_PEER_WRITE_PER_IP
        else:
            bucket, limit = ("req", client_ip), RATE_REQUESTS_PER_IP
        if not self.rate.allow(bucket, limit):
            return _err("rate_limited")
        handler = {
            "ping": self._ping,
            "register": self._register,
            "lookup": self._lookup,
            "send": self._send,
            "fetch": self._fetch,
            "relays": self._relays,
            "peer_register": self._peer_register,
            "peer_send": self._peer_send,
            "peer_pull": self._peer_pull,
            "peer_hello": self._peer_hello,
        }.get(command)
        if handler is None:
            return _err("unknown_command")
        return handler(req, client_ip)

    def _ping(self, req, client_ip):
        return {"ok": True, "command": "pong", "version": VERSION,
                "time": int(time.time()),
                "relays": len(self.relays_list())}

    # -- wallet commands (v1 semantics preserved) ----------------------------
    def _register(self, req, client_ip):
        if not self.rate.allow(("register", client_ip),
                               RATE_REGISTERS_PER_IP):
            return _err("rate_limited")
        packet, error = self._validate_registration(req, peer=False)
        if error:
            return _err(error)
        status = self.store.accept_registration(packet, int(time.time()))
        if status == "new":
            self._push("peer_register", packet)
        return {"ok": True}

    def _lookup(self, req, client_ip):
        address = req.get("address")
        if address_hash160(address) is None:
            return _err("invalid_address")
        pubkey = self.store.get_pubkey(address)
        if pubkey is None:
            return _err("not_found")
        return {"ok": True, "address": address, "pubkey": pubkey}

    def _send(self, req, client_ip):
        msg, ct_len, error = self._validate_message(req.get("msg"), peer=False)
        if error:
            return _err(error)
        existing = self.store.get_message_by_id(msg["id"])
        if existing is not None:
            return self._duplicate_response(existing, msg)
        if not self.rate.allow(("send", msg["from"]), RATE_SENDS_PER_FROM):
            return _err("rate_limited")
        status, seq = self.store.accept_message(
            msg, ct_len, int(time.time()))
        if status == "new":
            self._push("peer_send", msg)
            return {"ok": True, "seq": seq}
        if status == "duplicate":
            return {"ok": True, "duplicate": True}
        return _err(status)  # duplicate_id / mailbox_full

    def _fetch(self, req, client_ip):
        address = req.get("address")
        cursor, limit = req.get("cursor", 0), req.get("limit", 100)
        timestamp, sig_hex = req.get("timestamp"), req.get("signature")
        if address_hash160(address) is None:
            return _err("invalid_address")
        if not _is_int(cursor) or cursor < 0 or not _is_int(limit) or limit < 1:
            return _err("bad_request")
        limit = min(limit, 100)
        registered = self.store.get_pubkey(address)
        if registered is None:
            return _err("not_registered")
        if not _is_int(timestamp):
            return _err("bad_request")
        now = int(time.time())
        if abs(now - timestamp) > FETCH_TIME_WINDOW:
            return _err("timestamp_out_of_range")
        signature = _hex_bytes(sig_hex, 64)
        if signature is None:
            return _err("bad_signature")
        digest = sha256(
            f"CYC-CHAT-FETCH-v1\n{address}\n{cursor}\n{timestamp}".encode())
        if not ecdsa_verify(bytes.fromhex(registered), digest, signature):
            return _err("bad_signature")
        rows = self.store.fetch_messages(address, cursor, limit)
        messages = [{
            "seq": r["seq"], "id": r["id"], "from": r["from_addr"],
            "to": r["to_addr"], "timestamp": r["timestamp"], "nonce": r["nonce"],
            "ciphertext": r["ciphertext"], "sender_pubkey": r["sender_pubkey"],
            "signature": r["signature"],
        } for r in rows]
        next_cursor = rows[-1]["seq"] if rows else cursor
        return {"ok": True, "messages": messages, "next_cursor": next_cursor}

    def _relays(self, req, client_ip):
        return {"ok": True, "version": VERSION,
                "relays": self.relays_list()}

    # -- peer commands ---------------------------------------------------------
    def _peer_register(self, req, client_ip):
        packet, error = self._validate_registration(req, peer=True)
        if error:
            return _err(error)
        status = self.store.accept_registration(packet, int(time.time()))
        return {"ok": True, "duplicate": status == "duplicate"}

    def _peer_send(self, req, client_ip):
        msg, ct_len, error = self._validate_message(req.get("msg"), peer=True)
        if error:
            return _err(error)
        status, seq = self.store.accept_message(
            msg, ct_len, self._peer_stored_at(msg["timestamp"]))
        if status == "new":
            return {"ok": True, "seq": seq}
        if status == "duplicate":
            return {"ok": True, "duplicate": True}
        return _err(status)

    def _peer_pull(self, req, client_ip):
        after_seq, limit = req.get("after_seq", 0), req.get("limit", 100)
        if not _is_int(after_seq) or after_seq < 0 or not _is_int(limit) \
                or limit < 1:
            return _err("bad_request")
        limit = min(limit, PEER_PULL_MAX_LIMIT)
        registrations, messages, next_seq, head, more = \
            self.store.sync_since(after_seq, limit, PEER_PULL_MAX_BYTES)
        return {"ok": True, "version": VERSION,
                "registrations": registrations, "messages": messages,
                "next_seq": next_seq, "head_seq": head, "more": more}

    def _peer_hello(self, req, client_ip):
        offered = req.get("relays", [])
        if not isinstance(offered, list):
            return _err("bad_request")
        accepted = 0
        candidates = list(offered[:HELLO_INPUT_MAX])
        if req.get("addr") is not None:
            candidates.append(req.get("addr"))
        for value in candidates:
            if self._learn_gossip_addr(value):
                accepted += 1
        return {"ok": True, "version": VERSION, "addr": self.public_addr,
                "relays": self.relays_list(), "accepted": accepted}

    # -- validation (shared by wallet and peer paths) -------------------------
    def _validate_registration(self, req, peer):
        """-> (packet, None) or (None, error_code). Peer path relaxes the
        timestamp window (old directory entries must sync; the signed
        address<->pubkey binding is immutable so replay is harmless) but
        still verifies the signature."""
        if not isinstance(req, dict):
            return None, "bad_request"
        address, pubkey_hex = req.get("address"), req.get("pubkey")
        timestamp, sig_hex = req.get("timestamp"), req.get("signature")
        addr_hash = address_hash160(address)
        if addr_hash is None:
            return None, "invalid_address"
        pubkey = _hex_bytes(pubkey_hex, 33)
        if pubkey is None or decompress_pubkey(pubkey) is None:
            return None, "invalid_pubkey"
        if hash160(pubkey) != addr_hash:
            return None, "pubkey_mismatch"
        if not _is_int(timestamp):
            return None, "bad_request"
        now = int(time.time())
        if peer:
            if timestamp <= 0 or timestamp > now + PEER_REGISTER_FUTURE_WINDOW:
                return None, "timestamp_out_of_range"
        elif abs(now - timestamp) > REGISTER_TIME_WINDOW:
            return None, "timestamp_out_of_range"
        signature = _hex_bytes(sig_hex, 64)
        if signature is None:
            return None, "bad_signature"
        digest = sha256(
            f"CYC-CHAT-REGISTER-v1\n{address}\n{pubkey_hex}\n{timestamp}".encode())
        if not ecdsa_verify(pubkey, digest, signature):
            return None, "bad_signature"
        packet = {"address": address, "pubkey": pubkey_hex,
                  "timestamp": timestamp, "signature": sig_hex}
        return packet, None

    def _validate_message(self, msg, peer):
        """-> (packet, ct_len, None) or (None, 0, error_code). Peer path
        accepts messages up to the 30-day retention old (anti-entropy) but
        still verifies signature, sizes and address/pubkey binding."""
        if not isinstance(msg, dict):
            return None, 0, "bad_request"
        msg_id, sender, recipient = msg.get("id"), msg.get("from"), msg.get("to")
        timestamp, nonce = msg.get("timestamp"), msg.get("nonce")
        ciphertext, sender_pubkey_hex = msg.get("ciphertext"), msg.get("sender_pubkey")
        sig_hex = msg.get("signature")

        if _hex_bytes(msg_id, 16) is None:
            return None, 0, "bad_request"
        if _hex_bytes(nonce, 12) is None:
            return None, 0, "bad_request"
        ct = _hex_bytes(ciphertext)
        if ct is None:
            return None, 0, "bad_request"
        if len(ct) > MAX_CIPHERTEXT:
            return None, 0, "message_too_large"
        if len(ct) < MIN_CIPHERTEXT:
            return None, 0, "bad_request"
        from_hash = address_hash160(sender)
        to_hash = address_hash160(recipient)
        if from_hash is None or to_hash is None:
            return None, 0, "invalid_address"
        if sender == recipient:
            return None, 0, "bad_request"
        if not _is_int(timestamp):
            return None, 0, "bad_request"
        now = int(time.time())
        if peer:
            if timestamp < now - RETENTION_SECONDS - SEND_TIME_WINDOW \
                    or timestamp > now + SEND_TIME_WINDOW:
                return None, 0, "timestamp_out_of_range"
        elif abs(now - timestamp) > SEND_TIME_WINDOW:
            return None, 0, "timestamp_out_of_range"
        sender_pubkey = _hex_bytes(sender_pubkey_hex, 33)
        if sender_pubkey is None or decompress_pubkey(sender_pubkey) is None:
            return None, 0, "invalid_pubkey"
        if hash160(sender_pubkey) != from_hash:
            return None, 0, "pubkey_mismatch"
        registered = self.store.get_pubkey(sender)
        if registered is not None and registered != sender_pubkey_hex:
            return None, 0, "pubkey_mismatch"
        signature = _hex_bytes(sig_hex, 64)
        if signature is None:
            return None, 0, "bad_signature"
        digest = sha256(
            ("CYC-CHAT-MSG-v1\n" + msg_id + "\n" + sender + "\n" + recipient
             + "\n" + str(timestamp) + "\n" + nonce + "\n" + ciphertext
             + "\n" + sender_pubkey_hex).encode())
        if not ecdsa_verify(sender_pubkey, digest, signature):
            return None, 0, "bad_signature"
        packet = {"id": msg_id, "from": sender, "to": recipient,
                  "timestamp": timestamp, "nonce": nonce,
                  "ciphertext": ciphertext,
                  "sender_pubkey": sender_pubkey_hex, "signature": sig_hex}
        return packet, len(ct), None

    @staticmethod
    def _duplicate_response(existing, msg):
        identical = (
            existing["from_addr"] == msg["from"]
            and existing["to_addr"] == msg["to"]
            and existing["timestamp"] == msg["timestamp"]
            and existing["nonce"] == msg["nonce"]
            and existing["ciphertext"] == msg["ciphertext"]
            and existing["sender_pubkey"] == msg["sender_pubkey"]
            and existing["signature"] == msg["signature"])
        if identical:
            return {"ok": True, "duplicate": True}
        return _err("duplicate_id")

    @staticmethod
    def _peer_stored_at(timestamp):
        """Retention runs from send time, not from when a peer synced the
        message, so gossip cannot extend a message's life hop by hop."""
        now = int(time.time())
        return min(now, max(timestamp, now - RETENTION_SECONDS))

    # -- relay address book -----------------------------------------------------
    def relays_list(self, cap=RELAYS_RESPONSE_MAX):
        now = int(time.time())
        out, seen = [], set()
        candidates = ([self.public_addr] if self.public_addr else []) \
            + self.peers + self.store.learned_relays(now)
        for addr in candidates:
            if addr and addr not in seen:
                seen.add(addr)
                out.append(addr)
                if len(out) >= cap:
                    break
        return out

    def _learn_gossip_addr(self, value):
        addr = validate_relay_addr(value, self.allow_private_peers)
        if addr is None or addr == self.public_addr:
            return False
        if addr in self.peers:
            self.store.learn_relay(addr, "config", int(time.time()))
            return True
        return self.store.learn_relay(addr, "gossip", int(time.time()))

    # -- outbound gossip ---------------------------------------------------------
    def _push(self, command, packet):
        """Forward a freshly accepted wallet packet to configured peers.
        Background threads, short timeout: never blocks the client reply.
        Peer-received packets are never re-pushed (pull propagates them;
        this prevents loops/amplification)."""
        if command == "peer_register":
            req = dict(packet, command=command)
        else:
            req = {"command": command, "msg": packet}
        for peer in self.peers:
            if peer == self.public_addr:
                continue
            try:
                self._push_pool.submit(self._push_one, peer, req)
            except RuntimeError:
                pass  # shutting down

    def _push_one(self, peer, req):
        resp = self._peer_rpc(peer, req)
        # Any well-formed reply means the peer is alive (even a rejection
        # like duplicate_id/mailbox_full, or a v1 relay answering
        # unknown_command); only transport failure counts against it, so
        # push rejections never back off pull sync.
        self._record_result(peer, resp is not None)
        if resp is None or not resp.get("ok"):
            log.info("push to peer %s failed (command=%s error=%s)",
                     peer, req.get("command"),
                     None if resp is None else resp.get("error"))

    def _peer_rpc(self, peer, req):
        parsed = parse_host_port(peer)
        if parsed is None:
            return None
        host, port, _ = parsed
        try:
            with socket.create_connection((host, port),
                                          timeout=PEER_RPC_TIMEOUT) as sock:
                sock.settimeout(PEER_RPC_TIMEOUT)
                sock.sendall(json.dumps(req, separators=(",", ":")).encode()
                             + b"\n")
                with sock.makefile("rb") as rfile:
                    line = rfile.readline(MAX_PEER_RESPONSE + 2)
            if not line or len(line) > MAX_PEER_RESPONSE:
                return None
            resp = json.loads(line.decode("utf-8"))
            return resp if isinstance(resp, dict) else None
        except (OSError, ValueError, UnicodeDecodeError):
            return None

    def _record_result(self, peer, ok):
        fails = self.store.record_peer_result(peer, ok, int(time.time()))
        with self._next_try_lock:
            if ok:
                self._next_try.pop(peer, None)
            else:
                delay = min(300.0,
                            self.sync_interval * (2 ** min(fails, 4)))
                self._next_try[peer] = time.time() + delay
        return fails

    def sync_loop(self, stop_event):
        while not stop_event.is_set():
            try:
                self.sync_cycle()
            except Exception:
                log.exception("sync cycle failed")
            stop_event.wait(self.sync_interval)

    def sync_cycle(self):
        now = int(time.time())
        targets = [p for p in self.peers if p != self.public_addr]
        learned = [a for a in self.store.learned_relays(now)
                   if a not in targets and a != self.public_addr]
        targets += learned[:LEARNED_SYNC_TARGETS]
        for peer in targets:
            with self._next_try_lock:
                next_try = self._next_try.get(peer, 0)
            if time.time() < next_try:
                continue  # backing off after failures (deprioritized)
            self._sync_peer(peer)

    def _sync_peer(self, peer):
        # 1) Address gossip.
        hello = self._peer_rpc(peer, {
            "command": "peer_hello", "addr": self.public_addr,
            "relays": self.relays_list()})
        if hello is None:
            fails = self._record_result(peer, False)
            log.info("sync peer %s unreachable (fail_count=%d)", peer, fails)
            return
        if not hello.get("ok"):
            # Reachable but not a v2 relay (e.g. v1 unknown_command) or
            # rate-limited: alive, but cannot sync this cycle.
            if hello.get("error") == "rate_limited":
                self._record_result(peer, True)
            else:
                self._record_result(peer, False)
            return
        if hello.get("addr") is not None:
            self._learn_gossip_addr(hello.get("addr"))
        offered = hello.get("relays")
        if isinstance(offered, list):
            for value in offered[:HELLO_INPUT_MAX]:
                self._learn_gossip_addr(value)
        # 2) Pull anti-entropy with a persistent per-peer cursor.
        stats = {"reg_new": 0, "msg_new": 0, "dup": 0, "rejected": 0}
        reset_done = False
        for _ in range(PULL_ITERATIONS_MAX):
            cursor = self.store.get_cursor(peer)
            resp = self._peer_rpc(peer, {
                "command": "peer_pull", "after_seq": cursor,
                "limit": PEER_PULL_MAX_LIMIT})
            if resp is None:
                self._record_result(peer, False)
                return
            if not resp.get("ok"):
                if resp.get("error") == "rate_limited":
                    self._record_result(peer, True)
                else:
                    self._record_result(peer, False)
                return
            head = resp.get("head_seq")
            if _is_int(head) and head < cursor and not reset_done:
                # Peer DB was reset; restart from 0 (dedupe makes it safe).
                reset_done = True
                self.store.set_cursor(peer, 0, int(time.time()))
                continue
            for packet in resp.get("registrations") or []:
                self._ingest_registration(packet, stats)
            for packet in resp.get("messages") or []:
                self._ingest_message(packet, stats)
            next_seq = resp.get("next_seq")
            if not _is_int(next_seq) or next_seq <= cursor:
                break  # no progress; never spin on a misbehaving peer
            self.store.set_cursor(peer, next_seq, int(time.time()))
            if not resp.get("more"):
                break
        self._record_result(peer, True)
        if stats["reg_new"] or stats["msg_new"] or stats["rejected"]:
            log.info("sync peer %s: +%d registrations +%d messages "
                     "(%d duplicates, %d rejected)",
                     peer, stats["reg_new"], stats["msg_new"],
                     stats["dup"], stats["rejected"])

    def _ingest_registration(self, packet, stats):
        validated, error = self._validate_registration(packet, peer=True)
        if error:
            stats["rejected"] += 1
            return
        status = self.store.accept_registration(validated, int(time.time()))
        stats["reg_new" if status == "new" else "dup"] += 1

    def _ingest_message(self, packet, stats):
        msg, ct_len, error = self._validate_message(packet, peer=True)
        if error:
            stats["rejected"] += 1
            return
        status, _seq = self.store.accept_message(
            msg, ct_len, self._peer_stored_at(msg["timestamp"]))
        if status == "new":
            stats["msg_new"] += 1
        elif status == "duplicate":
            stats["dup"] += 1
        else:  # duplicate_id / mailbox_full: drop, cursor still advances
            stats["rejected"] += 1


# --------------------------------------------------------------------------
# TCP server
# --------------------------------------------------------------------------
class Handler(socketserver.StreamRequestHandler):
    timeout = 300  # idle connection timeout, seconds

    def handle(self):
        client_ip = self.client_address[0]
        relay = self.server.relay
        while True:
            try:
                line = self.rfile.readline(MAX_LINE + 2)
            except (ConnectionError, TimeoutError, OSError):
                return
            if not line:
                return
            if len(line) > MAX_LINE + 1 or (len(line) == MAX_LINE + 2
                                            and not line.endswith(b"\n")):
                self._send(_err("line_too_large"))
                log.info("ip=%s error=line_too_large", client_ip)
                return  # cannot resync reliably; close
            text = line.strip()
            if len(text) > MAX_LINE:
                self._send(_err("line_too_large"))
                log.info("ip=%s error=line_too_large", client_ip)
                return
            if not text:
                continue
            try:
                req = json.loads(text.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._send(_err("bad_request"))
                continue
            command = req.get("command") if isinstance(req, dict) else None
            try:
                resp = relay.handle(req, client_ip)
            except Exception:
                log.exception("ip=%s command=%s internal error", client_ip, command)
                resp = _err("internal_error")
            # Never log message content: command + outcome only.
            log.info("ip=%s command=%s ok=%s%s", client_ip, command,
                     resp.get("ok"),
                     "" if resp.get("ok") else " error=" + str(resp.get("error")))
            if not self._send(resp):
                return

    def _send(self, resp):
        try:
            self.wfile.write(json.dumps(resp, separators=(",", ":")).encode() + b"\n")
            self.wfile.flush()
            return True
        except (ConnectionError, TimeoutError, OSError):
            return False


class RelayServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def _purge_loop(store):
    while True:
        time.sleep(3600)
        try:
            removed = store.purge_expired(int(time.time()))
            if removed:
                log.info("purged %d expired messages", removed)
        except Exception:
            log.exception("purge failed")


def _parse_peer_list(value, what):
    peers = []
    for entry in (value or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        normalized = validate_relay_addr(entry, allow_private=True)
        if normalized is None:
            raise ValueError(f"invalid {what} address: {entry!r} "
                             "(want host:port)")
        if normalized not in peers:
            peers.append(normalized)
    return peers


def main(argv=None):
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description="CYC Chat Relay v2")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=28334)
    parser.add_argument("--db", default=os.path.join(here, "relay.db"))
    parser.add_argument("--peers", default=None,
                        help="comma-separated host:port list "
                             "(default: $CYC_RELAY_PEERS)")
    parser.add_argument("--public-addr", default=None,
                        help="this relay's public host:port "
                             "(default: $CYC_RELAY_PUBLIC)")
    parser.add_argument("--sync-interval", type=float, default=30,
                        help="seconds between peer sync cycles (default 30)")
    parser.add_argument("--allow-private-peers", action="store_true",
                        help="accept gossip-learned private/loopback relay "
                             "addresses (local testing only)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stderr)
    try:
        peers = _parse_peer_list(
            args.peers if args.peers is not None
            else os.environ.get("CYC_RELAY_PEERS", ""), "--peers")
        public_raw = (args.public_addr if args.public_addr is not None
                      else os.environ.get("CYC_RELAY_PUBLIC", ""))
        public_addr = None
        if public_raw.strip():
            public_addr = validate_relay_addr(public_raw, allow_private=True)
            if public_addr is None:
                raise ValueError(f"invalid --public-addr: {public_raw!r} "
                                 "(want host:port)")
    except ValueError as exc:
        parser.error(str(exc))
    sync_interval = min(max(args.sync_interval, 0.5), 3600)

    store = Store(args.db)
    removed = store.purge_expired(int(time.time()))
    if removed:
        log.info("purged %d expired messages at startup", removed)
    threading.Thread(target=_purge_loop, args=(store,), daemon=True).start()

    relay = Relay(store, peers=peers, public_addr=public_addr,
                  sync_interval=sync_interval,
                  allow_private_peers=args.allow_private_peers)
    stop_event = threading.Event()
    threading.Thread(target=relay.sync_loop, args=(stop_event,),
                     daemon=True, name="peer-sync").start()

    server = RelayServer((args.host, args.port), Handler)
    server.relay = relay
    log.info("cyc-chat-relay v%d listening on %s:%d db=%s peers=%s "
             "public=%s sync_interval=%ss allow_private_peers=%s",
             VERSION, args.host, args.port, args.db,
             ",".join(peers) or "-", public_addr or "-",
             sync_interval, args.allow_private_peers)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("shutting down")
    finally:
        stop_event.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
