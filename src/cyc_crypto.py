#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CYC 密码学：纯标准库实现 secp256k1 ECDSA / Base58Check / WIF / RIPEMD-160。
不依赖任何第三方包。私钥只在本机钱包文件里，绝不打印日志。
"""
import hashlib, hmac, secrets

# ---------- 哈希 ----------
def sha256(b: bytes) -> bytes:
    return hashlib.sha256(b).digest()

def double_sha256(b: bytes) -> bytes:
    return sha256(sha256(b))

# RIPEMD-160 纯 Python 实现（部分 macOS/OpenSSL 不提供 ripemd160 时兜底）
_RL = [0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,7,4,13,1,10,6,15,3,12,0,9,5,2,14,11,8,
       3,10,14,4,9,15,8,1,2,7,0,6,13,11,5,12,1,9,11,10,0,8,12,4,13,3,7,15,14,5,6,2,
       4,0,5,9,7,12,2,10,14,1,3,8,11,6,15,13]
_RR = [5,14,7,0,9,2,11,4,13,6,15,8,1,10,3,12,6,11,3,7,0,13,5,10,14,15,8,12,4,9,1,2,
       15,5,1,3,7,14,6,9,11,8,12,2,10,0,4,13,8,6,4,1,3,11,15,0,5,12,2,13,9,7,10,14,
       12,15,10,4,1,5,8,7,6,2,13,14,0,3,9,11]
_SL = [11,14,15,12,5,8,7,9,11,13,14,15,6,7,9,8,7,6,8,13,11,9,7,15,7,12,15,9,11,7,13,12,
       11,13,6,7,14,9,13,15,14,8,13,6,5,12,7,5,11,12,14,15,14,15,9,8,9,14,5,6,8,6,5,12,
       9,15,5,11,6,8,13,12,5,12,13,14,11,8,5,6]
_SR = [8,9,9,11,13,15,15,5,7,7,8,11,14,14,12,6,9,13,15,7,12,8,9,11,7,7,12,7,6,15,13,11,
       9,7,15,11,8,6,6,14,12,13,5,14,13,13,7,5,15,5,8,11,14,14,6,14,6,9,12,9,12,5,15,8,
       8,5,12,9,12,5,14,6,8,13,6,5,15,13,11,11]
_KL = [0x00000000,0x5A827999,0x6ED9EBA1,0x8F1BBCDC,0xA953FD4E]
_KR = [0x50A28BE6,0x5C4DD124,0x6D703EF3,0x7A6D76E9,0x00000000]
_MASK = 0xFFFFFFFF

def _rol(x, n):
    return ((x << n) | (x >> (32 - n))) & _MASK

def _ripemd160_pure(data: bytes) -> bytes:
    def f(j, x, y, z):
        if j < 16: return x ^ y ^ z
        if j < 32: return (x & y) | (~x & z)
        if j < 48: return (x | ~y) ^ z
        if j < 64: return (x & z) | (y & ~z)
        return x ^ (y | ~z)
    msg = bytearray(data)
    bitlen = (len(data) * 8) & 0xFFFFFFFFFFFFFFFF
    msg.append(0x80)
    while len(msg) % 64 != 56:
        msg.append(0)
    msg += bitlen.to_bytes(8, 'little')
    h0,h1,h2,h3,h4 = 0x67452301,0xEFCDAB89,0x98BADCFE,0x10325476,0xC3D2E1F0
    for off in range(0, len(msg), 64):
        block = msg[off:off+64]
        X = [int.from_bytes(block[i*4:i*4+4], 'little') for i in range(16)]
        al,bl,cl,dl,el = h0,h1,h2,h3,h4
        ar,br,cr,dr,er = h0,h1,h2,h3,h4
        for j in range(80):
            t = (_rol((al + f(j,bl,cl,dl) + X[_RL[j]] + _KL[j//16]) & _MASK, _SL[j]) + el) & _MASK
            al,el,dl,cl,bl = el,dl,_rol(cl,10),bl,t
            t = (_rol((ar + f(79-j,br,cr,dr) + X[_RR[j]] + _KR[j//16]) & _MASK, _SR[j]) + er) & _MASK
            ar,er,dr,cr,br = er,dr,_rol(cr,10),br,t
        t = (h1 + cl + dr) & _MASK
        h1 = (h2 + dl + er) & _MASK
        h2 = (h3 + el + ar) & _MASK
        h3 = (h4 + al + br) & _MASK
        h4 = (h0 + bl + cr) & _MASK
        h0 = t
    return b''.join(h.to_bytes(4,'little') for h in (h0,h1,h2,h3,h4))

def ripemd160(data: bytes) -> bytes:
    try:
        return hashlib.new('ripemd160', data).digest()
    except Exception:
        return _ripemd160_pure(data)

def hash160(data: bytes) -> bytes:
    return ripemd160(sha256(data))

# ---------- secp256k1 ----------
P  = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
N  = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
Gx = 0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798
Gy = 0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8
G = (Gx, Gy)

def _inv(a, m):
    return pow(a % m, -1, m)

def point_add(p1, p2):
    if p1 is None: return p2
    if p2 is None: return p1
    x1,y1 = p1; x2,y2 = p2
    if x1 == x2 and (y1 + y2) % P == 0:
        return None
    if p1 == p2:
        lam = (3 * x1 * x1) * _inv(2 * y1, P) % P
    else:
        lam = (y2 - y1) * _inv(x2 - x1, P) % P
    x3 = (lam * lam - x1 - x2) % P
    y3 = (lam * (x1 - x3) - y1) % P
    return (x3, y3)

def point_mul(k, point=G):
    k %= N
    result = None
    addend = point
    while k:
        if k & 1:
            result = point_add(result, addend)
        addend = point_add(addend, addend)
        k >>= 1
    return result

def privkey_to_pubkey_bytes(priv: int) -> bytes:
    x, y = point_mul(priv)
    return bytes([0x02 | (y & 1)]) + x.to_bytes(32, 'big')

def pubkey_bytes_to_point(pub: bytes):
    if len(pub) != 33 or pub[0] not in (2, 3):
        raise ValueError('公钥格式错误')
    x = int.from_bytes(pub[1:], 'big')
    if x >= P:
        raise ValueError('公钥坐标越界')
    y_sq = (pow(x, 3, P) + 7) % P
    y = pow(y_sq, (P + 1) // 4, P)
    if (y & 1) != (pub[0] & 1):
        y = P - y
    if (y * y - y_sq) % P != 0:
        raise ValueError('公钥不在曲线上')
    return (x, y)

def _rfc6979_k(priv: int, msg_hash: bytes) -> int:
    # RFC6979 确定性 k（HMAC-SHA256），同比特币 libsecp256k1 的做法
    bx = priv.to_bytes(32, 'big')
    bh = (int.from_bytes(msg_hash, 'big') % N).to_bytes(32, 'big')
    v = b'\x01' * 32
    k = b'\x00' * 32
    k = hmac.new(k, v + b'\x00' + bx + bh, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    k = hmac.new(k, v + b'\x01' + bx + bh, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    while True:
        v = hmac.new(k, v, hashlib.sha256).digest()
        cand = int.from_bytes(v, 'big')
        if 1 <= cand < N:
            return cand
        k = hmac.new(k, v + b'\x00', hashlib.sha256).digest()
        v = hmac.new(k, v, hashlib.sha256).digest()

def ecdsa_sign(priv: int, msg_hash: bytes):
    z = int.from_bytes(msg_hash, 'big')
    k = _rfc6979_k(priv, msg_hash)
    x, _ = point_mul(k)
    r = x % N
    s = (_inv(k, N) * (z + r * priv)) % N
    if s > N // 2:  # low-s，同比特币规则
        s = N - s
    return r, s

def ecdsa_verify(pub: bytes, msg_hash: bytes, r: int, s: int) -> bool:
    if not (1 <= r < N and 1 <= s < N):
        return False
    try:
        point = pubkey_bytes_to_point(pub)
    except Exception:
        return False
    z = int.from_bytes(msg_hash, 'big')
    w = _inv(s, N)
    u1 = (z * w) % N
    u2 = (r * w) % N
    pt = point_add(point_mul(u1), point_mul(u2, point))
    if pt is None:
        return False
    return pt[0] % N == r

def sign_hex(priv: int, msg_hash: bytes) -> str:
    r, s = ecdsa_sign(priv, msg_hash)
    return (r.to_bytes(32,'big') + s.to_bytes(32,'big')).hex()

def verify_hex(pub_hex: str, msg_hash: bytes, sig_hex: str) -> bool:
    try:
        pub = bytes.fromhex(pub_hex); sig = bytes.fromhex(sig_hex)
        if len(sig) != 64:
            return False
        r = int.from_bytes(sig[:32], 'big'); s = int.from_bytes(sig[32:], 'big')
        return ecdsa_verify(pub, msg_hash, r, s)
    except Exception:
        return False

# ---------- Base58Check / 地址 / WIF ----------
B58_ALPHABET = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'
ADDRESS_VERSION = 0x1C   # 实测：该 version byte 下地址恒以 C 开头
WIF_VERSION = 0x80       # 同比特币 WIF

def b58encode(data: bytes) -> str:
    n = int.from_bytes(data, 'big')
    out = ''
    while n > 0:
        n, r = divmod(n, 58)
        out = B58_ALPHABET[r] + out
    pad = len(data) - len(data.lstrip(b'\x00'))
    return '1' * pad + out

def b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        idx = B58_ALPHABET.find(ch)
        if idx < 0:
            raise ValueError('Base58 字符非法')
        n = n * 58 + idx
    pad = len(s) - len(s.lstrip('1'))
    body = n.to_bytes((n.bit_length() + 7) // 8, 'big') if n > 0 else b''
    return b'\x00' * pad + body

def b58check_encode(payload: bytes) -> str:
    return b58encode(payload + double_sha256(payload)[:4])

def b58check_decode(s: str) -> bytes:
    if not isinstance(s, str) or len(s) > 128:
        raise ValueError('Base58Check 长度错误')
    raw = b58decode(s.strip())
    if len(raw) < 5:
        raise ValueError('Base58Check 长度错误')
    payload, check = raw[:-4], raw[-4:]
    if double_sha256(payload)[:4] != check:
        raise ValueError('校验和错误')
    return payload

def pubkey_to_address(pub: bytes) -> str:
    return b58check_encode(bytes([ADDRESS_VERSION]) + hash160(pub))

def privkey_to_address(priv: int) -> str:
    return pubkey_to_address(privkey_to_pubkey_bytes(priv))

def validate_address(addr: str) -> bool:
    if not isinstance(addr, str) or not 26 <= len(addr) <= 35:
        return False
    try:
        payload = b58check_decode(addr)
        return len(payload) == 21 and payload[0] == ADDRESS_VERSION
    except Exception:
        return False

def address_hash160(addr: str) -> bytes:
    payload = b58check_decode(addr)
    if len(payload) != 21 or payload[0] != ADDRESS_VERSION:
        raise ValueError('CYC 地址格式错误')
    return payload[1:]

def privkey_to_wif(priv: int) -> str:
    return b58check_encode(bytes([WIF_VERSION]) + priv.to_bytes(32, 'big') + b'\x01')

def wif_to_privkey(wif: str) -> int:
    payload = b58check_decode(wif)
    if len(payload) != 34 or payload[0] != WIF_VERSION or payload[-1] != 1:
        raise ValueError('WIF 私钥格式错误')
    priv = int.from_bytes(payload[1:33], 'big')
    if not (1 <= priv < N):
        raise ValueError('私钥数值越界')
    return priv

def generate_privkey() -> int:
    while True:
        priv = secrets.randbits(256)
        if 1 <= priv < N:
            return priv

if __name__ == '__main__':
    # 自检向量
    assert _ripemd160_pure(b'').hex() == '9c1185a5c5e9fc54612808977ee8f548b2258d31'
    assert _ripemd160_pure(b'abc').hex() == '8eb208f7e05d987a9b044a8e98c6b087f15a0bfc'
    priv = generate_privkey()
    pub = privkey_to_pubkey_bytes(priv)
    addr = pubkey_to_address(pub)
    assert addr.startswith('C') and validate_address(addr)
    wif = privkey_to_wif(priv)
    assert wif_to_privkey(wif) == priv
    h = double_sha256(b'cyc test')
    sig = sign_hex(priv, h)
    assert verify_hex(pub.hex(), h, sig)
    assert not verify_hex(pub.hex(), double_sha256(b'tamper'), sig)
    print('cyc_crypto selftest ok, sample address prefix:', addr[:6])

# ---------- 挖矿 worker（多进程子进程入口） ----------
# 放在可导入模块里而不是 __main__（cycd.py 脚本）：macOS spawn 子进程
# 只需 import 本模块即可 unpickle 入口，不必重导入整个节点脚本；
# 子进程异常经 Pipe 回传父进程，绝不静默死亡。
def mine_worker(prefix, suffix, target_bytes, start_nonce, step, conn, batch=50000):
    import traceback as _tb
    sha256 = hashlib.sha256
    nonce, local = start_nonce, 0
    try:
        while nonce <= 0xffffffff:
            if conn.poll():
                return
            batch_end = nonce + step * batch
            while nonce < batch_end and nonce <= 0xffffffff:
                digest = sha256(sha256(prefix + str(nonce).encode() + suffix).digest()).digest()
                local += 1
                if digest <= target_bytes:
                    conn.send(('found', nonce, local))
                    return
                nonce += step
            conn.send(('count', local))
    except (BrokenPipeError, EOFError, OSError):
        pass
    except Exception:
        try:
            conn.send(('error', _tb.format_exc()))
        except Exception:
            pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
