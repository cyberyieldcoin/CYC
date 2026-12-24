#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CYC Core 1.0.0 本地节点（本地测试，无真实价值，不能公开售卖）。

严格比特币参数与模式：总量2100万、补贴50、21万块减半、双重SHA-256、
初始难度1（nBits 0x1d00ffff）、600秒/块、2016块重定难度（钳制4倍）、
coinbase成熟100块、手续费=输入-输出、按费率sat/字节优先打包、
coinbase=补贴+手续费、区块1MB上限、MTP时间戳。
中本聪原版：P2PKH/P2PK、随机私钥+keypool、wallet.dat备份；
不做SegWit/Taproot/闪电/助记词/RBF/钱包加密/P2SH等后来功能。
纯 Python3 标准库。私钥只存本机 wallet.dat（权限600），绝不打印日志。
"""
import argparse, base64, copy, hashlib, hmac, json, math, os, re, secrets, socket
import subprocess
import sys, threading, time, traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cyc_crypto import (double_sha256, generate_privkey, privkey_to_pubkey_bytes,
                        pubkey_to_address, validate_address, address_hash160,
                        hash160, privkey_to_wif, wif_to_privkey, ecdsa_sign, ecdsa_verify,
)
try:
    import gpu_miner
except Exception:  # 旧包缺 gpu_miner.py 时节点照常跑 CPU，GPU 明确报不可用
    gpu_miner = None

VERSION = '1.0.0'
USER_AGENT = '/CYC Core:1.0.0/'
SAT = 100_000_000
MAX_SUPPLY_SAT = 21_000_000 * SAT
INITIAL_SUBSIDY_SAT = 50 * SAT
HALVING_INTERVAL = 210_000
DUST_SAT = 546
GENESIS_TIME = 1798070400  # 2026-12-24 00:00:00 UTC
GENESIS_MESSAGE = "Cyber Yield Coin (CYC) Genesis 2026-12-24"
COINBASE_MATURITY = 100
TARGET_SPACING = 600
RETARGET_INTERVAL = 2016
TARGET_TIMESPAN = RETARGET_INTERVAL * TARGET_SPACING
INITIAL_NBITS = 0x1d00ffff
MAX_BLOCK_SIZE = 1_000_000  # 中本聪2010年加入的1MB区块上限
MAX_BLOCK_SIGOPS = 20_000
MAX_TX_SIZE = 1_000_000
FEE_RATE_TIERS = {"slow": 1, "standard": 5, "fast": 20}   # sat/字节
MIN_RELAY_FEE_RATE = 1
KEYPOOL_SIZE = 100
# 种子节点（相当于比特币 DNS seed）：启动自动连接、断开退避重连；
# 种子只同步区块，不持有任何钱包私钥。-dnsseed=0 可关闭。
SEED_NODES = ['43.136.33.228:28333']
# 备用节点列表：种子+peers.dat 都连不上（0 连接持续 SEED_LIST_DELAY 秒）时，
# 才 HTTPS 拉取仓库里的 seeds.txt 学新地址；种子换 IP/到期时改那个文件即可，
# 老软件不用换。列表只提供地址、不提供链数据，区块仍走全部共识校验；
# -dnsseed=0 时一并关闭，绝不拉取。
SEED_LIST_URL = 'https://raw.githubusercontent.com/cyberyieldcoin/CYC/main/seeds.txt'
SEED_LIST_DELAY = 60        # 0 连接持续这么久才拉列表（先给种子/地址簿机会）
SEED_LIST_TIMEOUT = 5       # 拉取超时（秒），失败静默
SEED_LIST_RETRY = 600       # 拉取后至少隔这么久才再拉，且仍须 0 连接
SEED_LIST_MAX_ENTRIES = 50  # 最多采纳条数，防投毒灌满地址簿
SEED_LIST_MAX_BYTES = 64 * 1024   # 列表文件大小上限，超限整表拒绝
SEED_LIST_MAX_LINE = 260    # 单行长度上限（最长域名 253 + :端口）
MAX_OUTBOUND_PEERS = 8      # 出站连接上限，防连接爆炸
MAX_KNOWN_PEERS = 200       # peers.dat 地址簿上限
MAX_ADDR_PER_MSG = 100      # 单条 addr 消息最多携带地址数

_SEED_HOST_LABEL = r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?'
_SEED_HOST_RE = re.compile(
    r'^(?:' + _SEED_HOST_LABEL + r'\.)*' + _SEED_HOST_LABEL + r'$')
_SEED_IPV4_LIKE_RE = re.compile(r'^[0-9.]+$')

def valid_seed_hostport(hostport):
    """备用列表条目严格校验：host 为 IPv4 或域名，port 1-65535。

    比 addr 消息的宽松校验严：拒绝空白/路径/用户信息/IPv6 字面量等
    任何能把拨号目标带偏的写法；纯数字点分串必须真是合法 IPv4
    （999.1.1.1 不能靠域名规则混过去）。
    """
    if not isinstance(hostport, str) or len(hostport) > SEED_LIST_MAX_LINE:
        return False
    host, sep, port = hostport.rpartition(':')
    if not sep or not host or len(host) > 253:
        return False
    if not port.isdigit() or len(port) > 5 or not 1 <= int(port) <= 65535:
        return False
    if _SEED_IPV4_LIKE_RE.match(host):
        parts = host.split('.')
        return len(parts) == 4 and all(
            p.isdigit() and len(p) <= 3 and int(p) <= 255 for p in parts)
    return bool(_SEED_HOST_RE.match(host))

def parse_seed_list(text):
    """解析 seeds.txt：每行 host:port，# 注释/空行跳过，非法行跳过，
    去重、封顶 SEED_LIST_MAX_ENTRIES 条。只返回地址，不信任任何链数据。"""
    entries = []
    for line in str(text).splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if len(line) > SEED_LIST_MAX_LINE or not valid_seed_hostport(line):
            continue
        if line not in entries:
            entries.append(line)
        if len(entries) >= SEED_LIST_MAX_ENTRIES:
            break
    return entries

def cpu_count():
    """本机逻辑核数（界面 Threads 选项 1..cpu_count 的依据），取不到兜底 1。"""
    try:
        return max(1, int(os.cpu_count() or 1))
    except Exception:
        return 1

def clamp_mining_threads(threads):
    """挖矿进程数钳制：下限 1，上限 max(64, cpu_count)。

    24 核机器可真选 24；超过 64 核的机器按核数放开；
    误填超大值（如 9999）最多到上限，不会真拉起上千进程。
    """
    try:
        value = int(threads)
    except Exception:
        value = 1
    return max(1, min(max(64, cpu_count()), value))

def normalize_mining_device(device):
    """挖矿设备归一化：cpu / gpu / cpu+gpu。非法值抛 ValueError，
    调用方转成明确报错，绝不悄悄当 CPU 跑。"""
    value = str(device or 'cpu').strip().lower().replace('_', '+') \
        .replace(' ', '')
    if value in ('cpu', 'gpu'):
        return value
    if value in ('cpu+gpu', 'gpu+cpu', 'both'):
        return 'cpu+gpu'
    raise ValueError(f'unknown mining device: {device!r} '
                     f'(use cpu, gpu or cpu+gpu)')

# ---------- 挖矿内循环（只优化算力，不改任何共识规则） ----------
# 区块头仍是 _block_hash 的 JSON 序列化，字段与顺序一字不改；
# 只是预先拼好 nonce 前后的固定字节，每轮只拼 nonce 十进制串做双 SHA-256，
# 目标比较用 32 字节大端直接比，不再每轮 json.dumps/hex/int 转换。
# 多进程真并行（绕开 GIL），每进程独立 nonce 步长区间。
# 多核挖矿用 subprocess.Popen 启动矿工子进程，
# 不用 multiprocessing spawn：macOS .app 启动环境下 spawn 子进程
# re-import __main__/unpickle 在真机上静默 exit 1（2026-12-24 实测）。
# worker 代码内嵌在本文件，运行时写到数据目录再启动：
# macOS App Translocation 隔离路径下 .app 内独立 worker 文件
# 不可见（真机红字 script not found，2026-12-24 实测），
# 不能依赖 .app/bin/lib 布局里的任何外部文件。
# worker 只依赖标准库，sys.executable + 数据目录脚本路径启动，
# cwd/sys.path 无关；子进程 stderr 全捕获，真实死因显示到界面红字。
_MINER_WORKER_SRC = '''\
import base64, hashlib, json, sys
def main():
    job = json.loads(sys.stdin.readline())
    prefix = base64.b64decode(job["prefix"])
    suffix = base64.b64decode(job["suffix"])
    target = bytes.fromhex(job["target"])
    nonce = int(job["start"]); step = int(job["step"])
    batch = int(job.get("batch") or 50000)
    nonce_max = int(job.get("nonce_max") or 0xFFFFFFFF)
    sha256 = hashlib.sha256; out = sys.stdout; local = 0
    while nonce <= nonce_max:
        batch_end = nonce + step * batch
        while nonce < batch_end and nonce <= nonce_max:
            digest = sha256(sha256(prefix + str(nonce).encode() + suffix).digest()).digest()
            local += 1
            if digest <= target:
                out.write("F %d %d\\n" % (nonce, local)); out.flush()
                return 0
            nonce += step
        out.write("C %d\\n" % local); out.flush()
    # nonce 分区扫完是正常耗尽（难度1平均43亿次≈整个2^32空间，
    # 经常发生），发 D 让父进程换 extranonce 重启多核，别误判死亡。
    out.write("D %d\\n" % local); out.flush()
    return 0
if __name__ == "__main__":
    sys.exit(main())
'''

def _materialize_miner_worker(datadir):
    """把内嵌 worker 写到数据目录（内容一致则不重写），返回脚本路径。
    数据目录不可写时退到系统临时目录。"""
    override = os.environ.get('CYC_MINER_WORKER')
    if override:
        return override
    for base in (datadir, None):
        try:
            if base:
                os.makedirs(base, exist_ok=True)
                path = os.path.join(base, '.miner-worker.py')
            else:
                import tempfile
                fd, path = tempfile.mkstemp(prefix='cyc-miner-', suffix='.py')
                os.close(fd)
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    if f.read() == _MINER_WORKER_SRC:
                        return path
            except OSError:
                pass
            tmp = path + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                f.write(_MINER_WORKER_SRC)
            os.replace(tmp, path)
            return path
        except OSError:
            continue
    return None

_MINE_BATCH = 50000

def _header_prefix_suffix(block):
    """返回 (prefix, suffix)，使 prefix+str(nonce)+suffix 与
    _block_hash 的 JSON 头逐字节一致（sort_keys 顺序）。"""
    prefix = ('{"height":%d,"merkle_root":%s,"miner_address":%s,"nbits":%d,"nonce":'
              % (block['height'], json.dumps(block['merkle_root']),
                 json.dumps(block['miner_address']), block['nbits'])).encode()
    suffix = (',"prev_hash":%s,"timestamp":%d}'
              % (json.dumps(block['prev_hash']), block['timestamp'])).encode()
    return prefix, suffix


def subsidy_sat(height):
    halvings = height // HALVING_INTERVAL
    return 0 if halvings >= 64 else INITIAL_SUBSIDY_SAT >> halvings

def target_from_nbits(nbits):
    exponent, mantissa = nbits >> 24, nbits & 0x007fffff
    if nbits & 0x00800000:
        raise ValueError('nBits 符号位非法')
    return mantissa >> (8*(3-exponent)) if exponent <= 3 else mantissa << (8*(exponent-3))

POW_LIMIT_TARGET = target_from_nbits(INITIAL_NBITS)

def nbits_from_target(target):
    if target <= 0:
        raise ValueError('target 必须为正')
    size = (target.bit_length() + 7) // 8
    compact = target << (8*(3-size)) if size <= 3 else target >> (8*(size-3))
    if compact & 0x00800000:
        compact >>= 8; size += 1
    return (size << 24) | compact

def calculate_next_target(prev_target, first_time, last_time, pow_limit=POW_LIMIT_TARGET):
    actual = last_time - first_time
    clamped = max(TARGET_TIMESPAN//4, min(TARGET_TIMESPAN*4, actual))
    return min(prev_target * clamped // TARGET_TIMESPAN, pow_limit)

def merkle_root(hashes_hex):
    if not hashes_hex:
        return '00'*32
    level = [bytes.fromhex(h)[::-1] for h in hashes_hex]
    while len(level) > 1:
        if len(level) % 2:
            level.append(level[-1])
        level = [double_sha256(level[i]+level[i+1]) for i in range(0, len(level), 2)]
    return level[0][::-1].hex()

def estimate_tx_size(n_inputs, n_outputs):
    # 原版 P2PKH：输入约148字节（签名~72+公钥33+36+4+1），输出34字节，固定开销10
    return 10 + 148 * n_inputs + 34 * n_outputs

class CycError(Exception):
    pass

# ---------------- 原版钱包（随机私钥 + keypool） ----------------
def _new_key_entry(label='', change=False, keypool=False):
    priv = generate_privkey()
    pub = privkey_to_pubkey_bytes(priv)
    return {'address': pubkey_to_address(pub), 'type': 'p2pkh', 'label': label,
            'pubkey': pub.hex(), 'privkey_hex': f'{priv:064x}',
            'change': bool(change), 'keypool': bool(keypool),
            'created_at': int(time.time())}

def make_fresh_wallet(name='default'):
    wallet = {'format': 'cyc-wallet-json-v3-satoshi', 'name': name,
              'created_at': int(time.time()), 'addresses': [], 'keypool': [],
              'tx_meta': {}}
    for _ in range(KEYPOOL_SIZE):
        wallet['keypool'].append(_new_key_entry(keypool=True))
    return wallet

# ---------------- 原版交易原语（P2PKH/P2PK，无 witness） ----------------
def der_encode_sig(r, s_):
    def enc(x):
        b = x.to_bytes((x.bit_length()+7)//8 or 1, 'big')
        return b'\x00'+b if b[0] & 0x80 else b
    rb, sb = enc(r), enc(s_)
    return b'\x30' + bytes([len(rb)+len(sb)+4]) + b'\x02' + bytes([len(rb)]) + rb + b'\x02' + bytes([len(sb)]) + sb

def der_decode_sig(data):
    if len(data) < 8 or data[0] != 0x30 or data[1] != len(data)-2 or data[2] != 0x02:
        raise ValueError('DER 签名格式错误')
    rlen = data[3]; r = int.from_bytes(data[4:4+rlen], 'big')
    pos = 4+rlen
    if pos+2 > len(data) or data[pos] != 0x02:
        raise ValueError('DER 签名格式错误')
    slen = data[pos+1]; s_ = int.from_bytes(data[pos+2:pos+2+slen], 'big')
    if pos+2+slen != len(data):
        raise ValueError('DER 签名长度错误')
    return r, s_

def push_data(data):
    n = len(data)
    if n < 76:
        return bytes([n]) + data
    if n <= 0xff:
        return b'\x4c' + bytes([n]) + data
    if n <= 0xffff:
        return b'\x4d' + n.to_bytes(2, 'little') + data
    return b'\x4e' + n.to_bytes(4, 'little') + data

def parse_pushes(script):
    pushes, i = [], 0
    while i < len(script):
        op = script[i]; i += 1
        if op == 0:
            pushes.append(b'')
        elif op < 76:
            pushes.append(script[i:i+op]); i += op
        elif op == 0x4c:
            n = script[i]; i += 1; pushes.append(script[i:i+n]); i += n
        elif op == 0x4d:
            n = int.from_bytes(script[i:i+2], 'little'); i += 2
            pushes.append(script[i:i+n]); i += n
        elif op == 0x4e:
            n = int.from_bytes(script[i:i+4], 'little'); i += 4
            pushes.append(script[i:i+n]); i += n
        else:
            raise ValueError('脚本含非 push 操作码')
    return pushes

def p2pkh_script(pub):
    return b'\x76\xa9' + push_data(hash160(pub)) + b'\x88\xac'

def p2pk_script(pub):
    return push_data(pub) + b'\xac'

def address_to_script(address):
    if not validate_address(address):
        raise CycError('地址无效（只支持 C 开头 P2PKH 原版地址）')
    return b'\x76\xa9' + push_data(address_hash160(address)) + b'\x88\xac'

def script_type(script):
    if len(script) == 25 and script[:3] == b'\x76\xa9\x14' and script[23:] == b'\x88\xac':
        return 'p2pkh'
    if script and script[-1] == 0xac and len(script) in (35, 67):
        try:
            pushes = parse_pushes(script[:-1])
            if len(pushes) == 1 and len(pushes[0]) in (33, 65):
                return 'p2pk'
        except Exception:
            pass
    return 'unknown'

def script_to_address(script):
    t = script_type(script)
    if t == 'p2pkh':
        from cyc_crypto import b58check_encode, ADDRESS_VERSION
        return b58check_encode(bytes([ADDRESS_VERSION]) + script[3:23])
    if t == 'p2pk':
        return pubkey_to_address(parse_pushes(script[:-1])[0])
    return ''

def _varint(n):
    if n < 0xfd: return bytes([n])
    if n <= 0xffff: return b'\xfd' + n.to_bytes(2, 'little')
    if n <= 0xffffffff: return b'\xfe' + n.to_bytes(4, 'little')
    return b'\xff' + n.to_bytes(8, 'little')

def serialize_tx(tx):
    out = int(tx.get('version', 1)).to_bytes(4, 'little', signed=True)
    out += _varint(len(tx['inputs']))
    for inp in tx['inputs']:
        if inp.get('coinbase') is not None:
            out += b'\x00'*32 + (0xffffffff).to_bytes(4, 'little')
            script = bytes.fromhex(inp.get('script_sig') or '')
        else:
            out += bytes.fromhex(inp['txid'])[::-1] + int(inp['vout']).to_bytes(4, 'little')
            script = bytes.fromhex(inp.get('script_sig') or '')
        out += _varint(len(script)) + script
        out += int(inp.get('sequence', 0xffffffff)).to_bytes(4, 'little')
    out += _varint(len(tx['outputs']))
    for o in tx['outputs']:
        out += int(o['amount_sat']).to_bytes(8, 'little', signed=True)
        if 'script_pubkey' in o and o['script_pubkey'] is not None:
            script = bytes.fromhex(o['script_pubkey'])
        else:
            script = address_to_script(o['address'])
        out += _varint(len(script)) + script
    out += int(tx.get('locktime', 0)).to_bytes(4, 'little')
    return out

def deserialize_tx(raw):
    pos = 0
    def take(n):
        nonlocal pos
        if pos+n > len(raw): raise ValueError('交易数据截断')
        b = raw[pos:pos+n]; pos += n; return b
    def varint():
        first = take(1)[0]
        if first < 0xfd: return first
        return int.from_bytes(take({0xfd:2, 0xfe:4, 0xff:8}[first]), 'little')
    version = int.from_bytes(take(4), 'little', signed=True)
    inputs = []
    for _ in range(varint()):
        prev = take(32); vout = int.from_bytes(take(4), 'little')
        script = take(varint())
        sequence = int.from_bytes(take(4), 'little')
        if prev == b'\x00'*32 and vout == 0xffffffff:
            inputs.append({'coinbase': script.hex(), 'script_sig': script.hex(),
                           'sequence': sequence})
        else:
            inputs.append({'txid': prev[::-1].hex(), 'vout': vout,
                           'script_sig': script.hex(), 'sequence': sequence})
    outputs = []
    for _ in range(varint()):
        amount = int.from_bytes(take(8), 'little', signed=True)
        script = take(varint())
        outputs.append({'address': script_to_address(script), 'amount_sat': amount,
                        'type': script_type(script), 'script_pubkey': script.hex()})
    locktime = int.from_bytes(take(4), 'little')
    if pos != len(raw):
        raise ValueError('交易数据有多余字节')
    tx = {'version': version, 'locktime': locktime, 'inputs': inputs, 'outputs': outputs,
          'coinbase': bool(inputs and inputs[0].get('coinbase') is not None)}
    tx['txid'] = compute_txid(tx)
    tx['size'] = len(raw)
    return tx

def compute_txid(tx):
    return double_sha256(serialize_tx(tx))[::-1].hex()

def tx_size(tx):
    return len(serialize_tx(tx))

def sighash_legacy(tx, idx, script_code):
    t = copy.deepcopy(tx)
    for i, inp in enumerate(t['inputs']):
        inp['script_sig'] = script_code.hex() if i == idx else ''
    raw = serialize_tx(t) + (1).to_bytes(4, 'little')  # SIGHASH_ALL
    return double_sha256(raw)

def validate_any_address(address):
    return validate_address(address)


# ---------------- 节点 ----------------
class Node:
    def __init__(self, datadir, rpcport=28332, p2pport=28333, lan=False, wallet_name='default',
                 txindex=False, seed_nodes=None, dnsseed=None,
                 _test_pow_limit_target=None, _test_max_block_size=None,
                 _test_seed_list_url=None, _test_seed_list_delay=None,
                 _test_seed_list_retry=None):
        # seed_nodes=None 用内置种子；传 [] 关闭自动连接（测试/隔离节点）
        self.seed_nodes = list(SEED_NODES) if seed_nodes is None else list(seed_nodes)
        # dnsseed=None 时跟随 seed_nodes：有种子才启用备用列表，传 [] 的
        # 隔离节点不拉列表；main() 显式传 dnsseed，-dnsseed=0 一并关列表。
        self.dnsseed = bool(self.seed_nodes) if dnsseed is None else bool(dnsseed)
        # 备用列表地址写死 SEED_LIST_URL；_test_* 仅构造参数注入（同
        # _test_pow_limit_target），无命令行/配置/环境变量/UI/RPC 入口，
        # 外部无法借此改向，测试用它指向本地 HTTP 服务。
        self._seed_list_url = _test_seed_list_url or SEED_LIST_URL
        self._seed_list_delay = SEED_LIST_DELAY if _test_seed_list_delay is None \
            else _test_seed_list_delay
        self._seed_list_retry = SEED_LIST_RETRY if _test_seed_list_retry is None \
            else _test_seed_list_retry
        self._seed_list_fetches = 0     # 累计拉取次数（测试/日志核对用）
        self._seed_list_next_at = 0.0   # 下次允许拉取时间（退避）
        self._seed_list_fetching = False
        self._zero_conn_since = None    # 0 连接起始时间
        self._connect_stop = threading.Event()
        self._connect_thread = None
        self._dialing = set()          # 正在拨号的地址，防重复连接
        self._peer_backoff = {}        # hostport -> (下次可拨时间, 连续失败次数)
        self.datadir = os.path.expanduser(datadir)
        self.rpcport, self.p2pport, self.lan = rpcport, p2pport, lan
        self.wallet_name = wallet_name or 'default'
        self.txindex_enabled = bool(txindex)
        self.pow_limit_target = _test_pow_limit_target or POW_LIMIT_TARGET
        self.max_block_size = _test_max_block_size or MAX_BLOCK_SIZE
        self.maturity = COINBASE_MATURITY
        self.lock = threading.RLock()
        self.peers = []
        self.mining = False
        # 挖矿模式互斥状态机：stopped / continuous / generate 三者只能居其一。
        # mining=True 表示任一模式正在挖（continuous 或 generate）；
        # Generate 定量挖满或 Stop 后回到 stopped，绝不自动恢复 continuous。
        self.mining_mode = 'stopped'
        self.generate_done = 0
        self.generate_target = 0
        self.generate_start_height = None
        self._mine_session = 0      # 每次占用挖矿递增，旧线程收尾不误清新会话
        self._stop_epoch = 0        # Stop 递增，校验期被 Stop 的启动/Generate 作废
        self._mine_thread = None    # continuous 挖矿线程
        self._generate_thread = None  # 正在跑 Generate 的调用线程
        # 当前会话挖矿真正结束（worker 已清理）时置位。Stop 等这个事件，
        # 不 join Generate 调用线程：那可能是 HTTP keep-alive 处理线程，
        # Generate 返回后线程还活着等下一请求，join 会假超时。
        self._mine_done_event = threading.Event()
        self._mine_done_event.set()
        self._mine_stopping = False
        self.mining_threads = 1
        self.mining_miner = None
        self.mining_device = 'cpu'
        self.mining_gpu_index = 0
        self.mining_gpu_name = ''
        self.mine_stop = threading.Event()
        self.mine_stats = {'attempts': 0, 'started_at': None, 'last_block_seconds': None,
                           'last_hashrate': 0, 'blocks_mined_session': 0, 'last_attempts': 0,
                           'error': '', 'device': 'cpu', 'gpu_name': '',
                           'gpu_attempts': 0, 'cpu_attempts': 0,
                           'mode': 'stopped', 'generate_done': 0,
                           'generate_target': 0}
        self._mine_counts = []
        self._mine_gpu_slot = None   # _mine_counts 里 GPU 计数下标（无 GPU 时 None）
        self._mine_base_attempts = 0
        self._mine_gpu_base_attempts = 0
        self._gpu_info_cache = None
        self._gpu_info_at = 0.0
        self._gpu_detect_lock = threading.Lock()
        self._gpu_detecting = False
        self._mine_started = None
        self._mine_nonce_max = 0xFFFFFFFF  # 测试可调小模拟 nonce 空间耗尽
        self.template_version = 0
        self.started_at = int(time.time())
        self._setup_datadir()
        self.blocks, self.main_hashes = self._load_chain()
        self.orphans = {}
        self._load_wallet()
        self.mempool = []
        self.mempool = self._load_json_file(self._mempool_path(), [])
        self.mempool = [tx for tx in self.mempool if self._mempool_tx_still_valid(tx)]
        self._save_mempool()
        self.known_peers = self._load_json_file(self._path('peers.dat'), [])
        if not isinstance(self.known_peers, list):
            self.known_peers = []
        self.known_peers = [p for p in self.known_peers
                            if isinstance(p, str) and self._valid_hostport(p)]
        self.known_peers = self.known_peers[:MAX_KNOWN_PEERS]
        self.banlist = self._load_json_file(self._path('banlist.json'), [])
        self.cookie_token = secrets.token_hex(24)
        with open(self._path('.cookie'), 'w') as f:
            f.write('__cookie__:' + self.cookie_token)
        try:
            os.chmod(self._path('.cookie'), 0o600)
        except Exception:
            pass
        self.httpd = None
        self.p2p_sock = None
        self._save_chainstate()
        self.log(f'CYC Core {VERSION} 启动 高度={self.height} rpc={rpcport} p2p={p2pport} '
                 f'钱包={self.wallet_name} keypool={len(self.wallet.get("keypool", []))}')

    # ---------- 数据目录（比特币模式） ----------
    def _path(self, *parts):
        return os.path.join(self.datadir, *parts)
    def _blocks_path(self):
        return self._path('blocks', 'blocks.json')
    def _mempool_path(self):
        return self._path('mempool.dat')
    def _wallet_path(self):
        return self._path('wallets', self.wallet_name, 'wallet.dat')
    def _setup_datadir(self):
        for sub in ('blocks', 'chainstate', os.path.join('wallets', self.wallet_name)):
            os.makedirs(self._path(sub), exist_ok=True)
        conf = self._path('cyc.conf')
        if not os.path.exists(conf):
            with open(conf, 'w', encoding='utf-8') as f:
                f.write(DEFAULT_CONF)
        # 旧版文件迁移（不丢数据）：chain.json/mempool.json/wallet.json/config.json
        moves = [('chain.json', self._blocks_path()),
                 ('mempool.json', self._mempool_path()),
                 ('wallet.json', self._wallet_path())]
        for old, new in moves:
            oldp = self._path(old)
            if os.path.exists(oldp) and not os.path.exists(new):
                os.replace(oldp, new)
        if not os.path.exists(self._path('peers.dat')):
            self._save_json_file(self._path('peers.dat'), [])
        if not os.path.exists(self._path('banlist.json')):
            self._save_json_file(self._path('banlist.json'), [])
        if not os.path.exists(self._path('debug.log')):
            open(self._path('debug.log'), 'a').close()

    def log(self, msg):
        try:
            stamp = time.strftime('%Y-%m-%d %H:%M:%S')
            with open(self._path('debug.log'), 'a', encoding='utf-8') as f:
                f.write(f'{stamp} {msg}\n')
        except Exception:
            pass

    def _load_json_file(self, path, default, strict=False):
        if os.path.exists(path):
            try:
                with open(path, encoding='utf-8') as f:
                    return json.load(f)
            except Exception as e:
                if strict:
                    raise CycError(f'数据文件损坏，拒绝静默清零：{path}（{e}）'
                                   '请从备份恢复或移走该文件后重启')
                return default
        return default

    def _save_json_file(self, path, obj):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(obj, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        try:
            dfd = os.open(os.path.dirname(path), os.O_RDONLY)
            try: os.fsync(dfd)
            finally: os.close(dfd)
        except Exception:
            pass

    def _load_chain(self):
        raw = self._load_json_file(self._blocks_path(), None, strict=True)
        blocks, main = {}, []
        if isinstance(raw, dict) and 'blocks' in raw:
            blocks, main = raw['blocks'], raw['main']
        elif isinstance(raw, list) and raw:
            blocks = {b['hash']: b for b in raw}
            main = [b['hash'] for b in raw]
        if main and (main[0] != self._make_genesis()['hash']
                     or blocks[main[0]].get('nbits') != nbits_from_target(self.pow_limit_target)):
            # 旧创世（留言/参数变更前的数据）：链数据归档改名保留可恢复，
            # 自动从新创世重置；wallets/ 钱包与私钥一律不动。
            stamp = int(time.time())
            for p in (self._blocks_path(), self._mempool_path(),
                      self._path('chainstate', 'utxo.json'),
                      self._path('chainstate', 'txindex.json')):
                if os.path.exists(p):
                    os.replace(p, p + f'.legacy-{stamp}')
            self.log('检测到旧创世区块，链数据已归档为 .legacy-%d 并从新创世重置，钱包保留' % stamp)
            blocks, main = {}, []
        if not main:
            genesis = self._make_genesis()
            genesis['chainwork'] = self.block_work(genesis['nbits'])
            blocks, main = {genesis['hash']: genesis}, [genesis['hash']]
            self.blocks, self.main_hashes = blocks, main
            self._save_blocks()
        else:
            # 补齐 chainwork（旧格式迁移）
            for h in main:
                b = blocks[h]
                if 'chainwork' not in b:
                    parent_work = blocks[b['prev_hash']].get('chainwork', 0) \
                        if b['prev_hash'] in blocks else 0
                    b['chainwork'] = parent_work + self.block_work(b['nbits'])
        return blocks, main

    def _save_blocks(self):
        self._save_json_file(self._blocks_path(),
                             {'main': self.main_hashes, 'blocks': self.blocks})

    @property
    def chain(self):
        return [self.blocks[h] for h in self.main_hashes]

    def _save_chain(self):
        self._save_blocks()
        self._save_chainstate()

    def _save_chainstate(self):
        try:
            utxos = self.utxo_set()
            self._save_json_file(self._path('chainstate', 'utxo.json'),
                                 {'height': self.height, 'utxos': list(utxos.values())})
            if self.txindex_enabled:
                index = {}
                for b in self.chain:
                    for tx in b['txs']:
                        index[tx['txid']] = {'height': b['height'], 'block_hash': b['hash']}
                self._save_json_file(self._path('chainstate', 'txindex.json'), index)
        except Exception:
            pass

    def _save_mempool(self):
        self._save_json_file(self._mempool_path(), self.mempool)

    def _save_all(self):
        self._save_chain(); self._save_mempool(); self._save_wallet()
        self._save_json_file(self._path('peers.dat'), self.known_peers)
        self._save_json_file(self._path('banlist.json'), self.banlist)

    # ---------- 钱包加载/保存（原版：随机私钥+keypool，wallet.dat即备份） ----------
    def _load_wallet(self):
        raw = self._load_json_file(self._wallet_path(), None, strict=True)
        if raw and raw.get('format') == 'cyc-wallet-json-v3-satoshi':
            self.wallet = raw
        elif raw and 'addresses' in raw:
            # 旧版迁移：保留 C 开头地址与私钥；其它格式地址不迁移（原版只认 P2PKH）
            self.wallet = make_fresh_wallet(self.wallet_name)
            old_privs = {}
            if isinstance(raw.get('secrets'), dict):
                old_privs = raw['secrets'].get('privkeys') or {}
            for e in raw['addresses']:
                addr = e.get('address', '')
                if not validate_address(addr):
                    continue
                priv_hex = e.get('privkey_hex') or old_privs.get(addr, '')
                self.wallet['addresses'].append({
                    'address': addr, 'type': 'p2pkh', 'label': e.get('label', ''),
                    'pubkey': e.get('pubkey', ''), 'privkey_hex': priv_hex,
                    'change': bool(e.get('change')), 'keypool': False,
                    'created_at': e.get('created_at', int(time.time()))})
            self._save_wallet()
        else:
            self.wallet = make_fresh_wallet(self.wallet_name)
            self._save_wallet()
        if not self.wallet['addresses']:
            self.new_address('主钱包')
        self._topup_keypool()
        self._save_wallet()

    def _topup_keypool(self):
        while len(self.wallet.get('keypool', [])) < KEYPOOL_SIZE:
            self.wallet.setdefault('keypool', []).append(_new_key_entry(keypool=True))

    def _save_wallet(self):
        self._save_json_file(self._wallet_path(), self.wallet)
        try:
            os.chmod(self._wallet_path(), 0o600)
        except Exception:
            pass

    # ---------- 创世 / 难度 ----------
    def _make_genesis(self):
        coinbase = self._make_coinbase(0, '', INITIAL_SUBSIDY_SAT, 0,
                                       message=GENESIS_MESSAGE, timestamp=GENESIS_TIME,
                                       genesis=True)
        block = {'height': 0, 'prev_hash': '00'*32, 'timestamp': GENESIS_TIME,
                 'nbits': nbits_from_target(self.pow_limit_target), 'nonce': 0,
                 'miner_address': '', 'txs': [coinbase],
                 'subsidy_sat': INITIAL_SUBSIDY_SAT, 'fees_sat': 0}
        block['merkle_root'] = merkle_root([coinbase['txid']])
        block['hash'] = self._block_hash(block)
        return block

    def _make_coinbase(self, height, miner_address, amount_sat, fees_sat,
                       message='', timestamp=None, extranonce=0, genesis=False,
                       coinbase_style='p2pkh'):
        # 原版 coinbase：scriptSig 含高度/留言/extranonce；输出 P2PKH 或 P2PK
        script = push_data(str(height).encode())
        if message:
            script += push_data(message.encode()[:100])
        if extranonce:
            script += push_data(str(extranonce).encode())
        if genesis:
            outputs = [{'address': '', 'amount_sat': amount_sat, 'type': 'unknown',
                        'script_pubkey': ''}]
        elif coinbase_style == 'p2pk':
            entry = self.wallet_entry(miner_address)
            if not entry or not entry.get('pubkey'):
                raise CycError('P2PK coinbase 需要本钱包矿工地址的公钥')
            pub = bytes.fromhex(entry['pubkey'])
            outputs = [{'address': miner_address, 'amount_sat': amount_sat,
                        'type': 'p2pk', 'script_pubkey': p2pk_script(pub).hex()}]
        else:
            outputs = [{'address': miner_address, 'amount_sat': amount_sat,
                        'type': 'p2pkh',
                        'script_pubkey': address_to_script(miner_address).hex()}]
        tx = {'version': 1, 'locktime': 0, 'coinbase': True,
              'inputs': [{'coinbase': script.hex(), 'script_sig': script.hex(),
                          'sequence': 0xffffffff}],
              'outputs': outputs, 'fee_sat': 0,
              'timestamp': int(timestamp or time.time()), 'height': height}
        tx['txid'] = compute_txid(tx)
        tx['size'] = tx_size(tx)
        return tx

    @staticmethod
    def _block_hash(block):
        header = json.dumps({k: block[k] for k in
                             ('height','prev_hash','timestamp','nbits','nonce',
                              'merkle_root','miner_address')},
                            sort_keys=True, separators=(',', ':')).encode()
        return double_sha256(header).hex()

    @property
    def height(self):
        return self.chain[-1]['height']

    @property
    def tip(self):
        return self.chain[-1]

    def expected_nbits(self, height):
        return self.expected_nbits_for_chain(self.chain, height)

    def current_target(self):
        return target_from_nbits(self.expected_nbits(self.height+1))

    def current_difficulty(self):
        return self.pow_limit_target / self.current_target()

    def median_time_past(self, height=None):
        height = self.height+1 if height is None else height
        times = sorted(b['timestamp'] for b in self.chain[max(0, height-11):height])
        return times[len(times)//2] if times else 0

    def issued_sat(self):
        return sum(b['subsidy_sat'] for b in self.chain)

    # ---------- UTXO ----------
    def utxo_set(self):
        return self.utxo_set_for(self.tip['hash'])

    def mempool_spent(self, exclude_txids=None):
        spent = set()
        for tx in self.mempool:
            if exclude_txids and tx['txid'] in exclude_txids:
                continue
            for inp in tx['inputs']:
                if inp.get('coinbase') is None:
                    spent.add(f"{inp['txid']}:{inp['vout']}")
        return spent

    def mempool_view_utxos(self):
        view = self.utxo_set()
        for tx in self.mempool:
            for vout, out in enumerate(tx['outputs']):
                if not out.get('address'):
                    continue
                script = out.get('script_pubkey') or address_to_script(out['address']).hex()
                view[f"{tx['txid']}:{vout}"] = {
                    'txid': tx['txid'], 'vout': vout, 'address': out['address'],
                    'amount_sat': out['amount_sat'], 'height': None, 'coinbase': False,
                    'script_pubkey': script, 'type': out.get('type') or script_type(bytes.fromhex(script))}
        return view

    def is_mature(self, utxo):
        if not utxo['coinbase']:
            return True
        return self.height - utxo['height'] + 1 >= COINBASE_MATURITY

    # ---------- 钱包地址 ----------
    def wallet_entry(self, address):
        for e in self.wallet['addresses']:
            if e['address'] == address:
                return e
        return None

    def new_address(self, label='', change=False):
        """原版 keypool：从预生成池取一个地址并补池。"""
        with self.lock:
            self._topup_keypool()
            entry = self.wallet['keypool'].pop(0)
            entry['label'] = label or ''
            entry['change'] = bool(change)
            entry['keypool'] = False
            self.wallet['addresses'].append(entry)
            self._topup_keypool()
            self._save_wallet()
            return entry['address']

    def _privkey_for_entry(self, entry):
        if entry.get('privkey_hex'):
            return int(entry['privkey_hex'], 16)
        raise CycError('找不到该地址的私钥')

    def import_wif(self, wif, label='导入'):
        priv = wif_to_privkey(wif)
        pub = privkey_to_pubkey_bytes(priv)
        address = pubkey_to_address(pub)
        with self.lock:
            if not self.wallet_entry(address):
                self.wallet['addresses'].append({
                    'address': address, 'type': 'p2pkh', 'label': label or '导入',
                    'change': False, 'pubkey': pub.hex(),
                    'privkey_hex': f'{priv:064x}', 'keypool': False,
                    'created_at': int(time.time())})
                self._save_wallet()
        return address

    def dump_wif(self, address):
        entry = self.wallet_entry(address)
        if not entry:
            raise CycError('钱包里没有这个地址')
        return privkey_to_wif(self._privkey_for_entry(entry))

    def balances(self, address=None):
        with self.lock:
            utxos = self.utxo_set(); spent = self.mempool_spent()
            owned = {e['address'] for e in self.wallet['addresses']}
            targets = {address} if address else owned
            available = immature = pending_in = 0
            for key, u in utxos.items():
                if u['address'] not in targets:
                    continue
                if not self.is_mature(u):
                    immature += u['amount_sat']
                elif key not in spent:
                    available += u['amount_sat']
            for tx in self.mempool:
                for vout, out in enumerate(tx['outputs']):
                    if out.get('address') in targets and f"{tx['txid']}:{vout}" not in spent:
                        pending_in += out['amount_sat']
            return {'available_sat': available, 'immature_sat': immature,
                    'pending_sat': pending_in, 'total_sat': available+immature+pending_in}

    def list_unspent(self):
        with self.lock:
            utxos = self.utxo_set(); spent = self.mempool_spent()
            owned = {e['address'] for e in self.wallet['addresses']}
            out = []
            for key, u in sorted(utxos.items(), key=lambda kv: -kv[1]['amount_sat']):
                if u['address'] in owned:
                    out.append({**u, 'confirmations': self.height-u['height']+1,
                                'mature': self.is_mature(u), 'spent_in_mempool': key in spent})
            return out

    def wallet_transactions(self):
        with self.lock:
            owned = {e['address'] for e in self.wallet['addresses']}
            prev_outputs = {}
            for block in self.chain:
                for tx in block['txs']:
                    for vout, o in enumerate(tx['outputs']):
                        prev_outputs[f"{tx['txid']}:{vout}"] = o
            for tx in self.mempool:
                for vout, o in enumerate(tx['outputs']):
                    prev_outputs[f"{tx['txid']}:{vout}"] = o
            rows = []
            def add(tx, conf, height):
                recv = sum(o['amount_sat'] for o in tx['outputs'] if o.get('address') in owned)
                sent = 0
                if not tx.get('coinbase'):
                    for inp in tx['inputs']:
                        prev = prev_outputs.get(f"{inp['txid']}:{inp['vout']}")
                        if prev and prev.get('address') in owned:
                            sent += prev['amount_sat']
                if recv == 0 and sent == 0:
                    return
                rows.append({'txid': tx['txid'],
                             'timestamp': tx.get('timestamp', 0), 'confirmations': conf,
                             'height': height, 'coinbase': bool(tx.get('coinbase')),
                             'fee_sat': tx.get('fee_sat', 0),
                             'fee_rate_sat_byte': round(tx.get('fee_sat', 0)/tx_size(tx), 3)
                             if tx_size(tx) else 0,
                             'size': tx_size(tx),
                             'received_sat': recv, 'sent_sat': sent, 'net_sat': recv-sent,
                             'outputs': tx['outputs']})
            for block in self.chain:
                for tx in block['txs']:
                    add(tx, self.height-block['height']+1, block['height'])
            for tx in self.mempool:
                add(tx, 0, None)
            rows.sort(key=lambda r: (r['timestamp'], r['txid']), reverse=True)
            return rows

    # ---------- 交易校验 ----------
    def _parse_input_signature(self, inp, prev_type):
        """原版 scriptSig：P2PKH 为 <sig> <pubkey>，P2PK 为 <sig>。"""
        if not inp.get('script_sig'):
            return '', ''
        try:
            items = parse_pushes(bytes.fromhex(inp['script_sig']))
        except Exception:
            return '', ''
        if prev_type == 'p2pk':
            if len(items) != 1:
                return '', ''
            sig = items[0].hex()
            return (sig[:-2] if sig.endswith('01') else sig), None
        if len(items) != 2:
            return '', ''
        sig = items[0].hex()
        return (sig[:-2] if sig.endswith('01') else sig), items[1].hex()

    def validate_tx(self, tx, utxos, spent, spend_height=None):
        """校验非 coinbase 交易，返回手续费 sat（输入总额-输出总额）。"""
        if tx.get('coinbase'):
            raise CycError('coinbase 交易不能单独提交')
        if not tx.get('inputs') or not tx.get('outputs'):
            raise CycError('交易输入/输出为空')
        if tx_size(tx) > MAX_TX_SIZE:
            raise CycError(f'单笔交易大小超过上限 {MAX_TX_SIZE} 字节')
        if spend_height is None:
            spend_height = self.height + 1
        keys = [f"{i.get('txid')}:{i.get('vout')}" for i in tx['inputs']
                if i.get('coinbase') is None]
        if len(set(keys)) != len(keys):
            raise CycError('重复输入（双花）')
        for out in tx['outputs']:
            amount = out['amount_sat']
            if not isinstance(amount, int) or amount < 0 or amount > MAX_SUPPLY_SAT:
                raise CycError('输出金额越界')
            if amount < DUST_SAT:
                raise CycError('输出金额低于粉尘下限 546 sat')
        total_in = 0
        for idx, inp in enumerate(tx['inputs']):
            if inp.get('coinbase') is not None:
                raise CycError('普通交易不能含 coinbase 输入')
            key = f"{inp['txid']}:{inp['vout']}"
            u = utxos.get(key)
            if not u:
                raise CycError('输入 UTXO 不存在或已花费')
            if u.get('coinbase') and u.get('height') is not None \
                    and spend_height - u['height'] < COINBASE_MATURITY:
                raise CycError(f'coinbase 尚未成熟（需100块，当前深度 '
                               f'{max(0, self.height-u["height"]+1)}），不能花费')
            if key in spent:
                raise CycError('输入已被另一笔交易花费（双花）')
            prev_script = bytes.fromhex(u['script_pubkey'])
            prev_type = u.get('type') or script_type(prev_script)
            sig_hex, pub_hex = self._parse_input_signature(inp, prev_type)
            if prev_type == 'p2pk':
                pub = parse_pushes(prev_script[:-1])[0]
            elif prev_type == 'p2pkh':
                try:
                    pub = bytes.fromhex(pub_hex or '')
                except Exception:
                    raise CycError('签名格式错误')
                if hash160(pub) != address_hash160(u['address']):
                    raise CycError('公钥与 UTXO 地址不匹配')
            else:
                raise CycError('不支持的 UTXO 脚本类型（原版只认 P2PK/P2PKH）')
            try:
                r, s_ = der_decode_sig(bytes.fromhex(sig_hex))
            except Exception:
                raise CycError('签名格式错误')
            sighash = sighash_legacy(tx, idx, prev_script)
            if not ecdsa_verify(pub, sighash, r, s_):
                raise CycError('签名校验失败')
            total_in += u['amount_sat']
        total_out = 0
        for out in tx['outputs']:
            amount = out['amount_sat']
            script = bytes.fromhex(out['script_pubkey']) if out.get('script_pubkey') else None
            typ = out.get('type') or (script_type(script) if script else 'p2pkh')
            if typ not in ('p2pkh', 'p2pk'):
                raise CycError('输出脚本类型不支持（原版只认 P2PK/P2PKH）')
            if not validate_address(out.get('address', '')):
                raise CycError('输出地址无效：' + str(out.get('address')))
            if script is not None and typ == 'p2pkh' \
                    and script != address_to_script(out['address']):
                raise CycError('输出脚本与地址不匹配')
            if script is not None and typ == 'p2pk' \
                    and script_to_address(script) != out['address']:
                raise CycError('输出脚本与地址不匹配')
            total_out += amount
        if total_out > MAX_SUPPLY_SAT:
            raise CycError('输出总额超过总量上限')
        fee = total_in - total_out
        if fee < 0:
            raise CycError('输出超过输入（余额不足，含手续费）')
        if fee != tx.get('fee_sat', 0):
            raise CycError('手续费字段与输入-输出不一致（fee 必须等于输入-输出）')
        return fee

    def tx_fee_rate(self, tx):
        size = tx_size(tx)
        return tx.get('fee_sat', 0) / size if size else 0  # sat/字节

    def _mempool_tx_still_valid(self, tx):
        try:
            if any(tx['txid'] == t['txid'] for b in self.chain for t in b['txs']):
                return False
            others = {t['txid'] for t in self.mempool if t['txid'] != tx['txid']}
            spent = self.mempool_spent(exclude_txids={tx['txid']})
            self.validate_tx(tx, self.mempool_view_utxos(), spent)
            return True
        except Exception:
            return False

    def accept_tx(self, tx, broadcast=True):
        """接受交易进 mempool。原版无 RBF：冲突交易一律拒绝（先到为准）。"""
        with self.lock:
            tx = copy.deepcopy(tx)
            for out in tx['outputs']:
                if not out.get('script_pubkey') and out.get('address'):
                    out['script_pubkey'] = address_to_script(out['address']).hex()
                if not out.get('type') and out.get('script_pubkey'):
                    out['type'] = script_type(bytes.fromhex(out['script_pubkey']))
            if tx.get('txid') != compute_txid(tx):
                raise CycError('txid 与交易内容不匹配')
            tx['size'] = tx_size(tx)
            if any(tx['txid'] == t['txid'] for t in self.mempool):
                return tx['txid'], []
            if any(tx['txid'] == t['txid'] for b in self.chain for t in b['txs']):
                raise CycError('交易已确认')
            new_inputs = {f"{i['txid']}:{i['vout']}" for i in tx['inputs']}
            for old in self.mempool:
                if new_inputs & {f"{i['txid']}:{i['vout']}" for i in old['inputs']}:
                    raise CycError('与 mempool 交易冲突（双花），原版无 RBF 替换，拒绝')
            fee = self.validate_tx(tx, self.mempool_view_utxos(), self.mempool_spent())
            if self.tx_fee_rate(tx) < MIN_RELAY_FEE_RATE:
                raise CycError(f'费率低于最低中继费率 {MIN_RELAY_FEE_RATE} sat/字节')
            self.mempool.append(tx)
            self.template_version += 1
            self._save_mempool()
        if broadcast:
            self.broadcast({'command': 'inv', 'type': 'tx', 'hash': tx['txid']})
        return tx['txid'], []

    # ---------- 发送（费率算法：sat/字节 × 交易大小） ----------
    def _select_coins(self, amount_sat, fee_rate, from_address=None):
        utxos = self.utxo_set(); spent = self.mempool_spent()
        owned = {e['address']: e for e in self.wallet['addresses']}
        candidates = [u for k, u in utxos.items()
                      if u['address'] in owned and k not in spent and self.is_mature(u)
                      and (from_address is None or u['address'] == from_address)]
        candidates.sort(key=lambda u: -u['amount_sat'])
        selected, total = [], 0
        for u in candidates:
            selected.append(u); total += u['amount_sat']
            plan = self._fee_plan(selected, total, amount_sat, fee_rate)
            if plan:
                return selected, total, plan
        avail = sum(u['amount_sat'] for u in candidates)
        raise CycError(f'余额不足（含手续费）：可用 {avail/SAT:.8f} CYC，'
                       f'金额 {amount_sat/SAT:.8f} CYC + 费率 {fee_rate} sat/字节 手续费')

    @staticmethod
    def _fee_plan(selected, total, amount_sat, fee_rate):
        size2 = estimate_tx_size(len(selected), 2)
        fee2 = math.ceil(fee_rate * size2)
        change = total - amount_sat - fee2
        if change >= DUST_SAT:
            return {'size': size2, 'fee_sat': fee2, 'change_sat': change,
                    'outputs': 2, 'dust_merged_sat': 0}
        size1 = estimate_tx_size(len(selected), 1)
        fee1 = math.ceil(fee_rate * size1)
        excess = total - amount_sat - fee1
        if excess >= 0:
            return {'size': size1, 'fee_sat': fee1 + excess, 'change_sat': 0,
                    'outputs': 1, 'dust_merged_sat': excess}
        return None

    def estimate_send(self, to_address, amount_sat, fee_rate, from_address=None):
        if not validate_address(to_address):
            raise CycError('收款地址无效（只支持 C 开头 P2PKH 原版地址）')
        if amount_sat < DUST_SAT:
            raise CycError('金额低于粉尘下限 546 sat')
        if fee_rate < MIN_RELAY_FEE_RATE:
            raise CycError(f'费率至少 {MIN_RELAY_FEE_RATE} sat/字节')
        with self.lock:
            selected, total, plan = self._select_coins(amount_sat, fee_rate, from_address)
            return {'inputs': len(selected), 'outputs': plan['outputs'],
                    'input_types': [u['type'] for u in selected],
                    'size': plan['size'], 'fee_rate_sat_byte': fee_rate,
                    'fee_sat': plan['fee_sat'], 'fee_cyc': plan['fee_sat']/SAT,
                    'change_sat': plan['change_sat'],
                    'dust_merged_sat': plan['dust_merged_sat'],
                    'selected_total_sat': total,
                    'total_debit_sat': amount_sat + plan['fee_sat']}

    def create_and_send(self, to_address, amount_sat, fee_rate, from_address=None):
        if not validate_address(to_address):
            raise CycError('收款地址无效（只支持 C 开头 P2PKH 原版地址）')
        if amount_sat < DUST_SAT:
            raise CycError('金额低于粉尘下限 546 sat')
        if fee_rate < MIN_RELAY_FEE_RATE:
            raise CycError(f'费率至少 {MIN_RELAY_FEE_RATE} sat/字节')
        with self.lock:
            selected, total, plan = self._select_coins(amount_sat, fee_rate, from_address)
            outputs = [{'address': to_address, 'amount_sat': amount_sat,
                        'script_pubkey': address_to_script(to_address).hex(),
                        'type': 'p2pkh'}]
            change_address = None
            if plan['change_sat'] >= DUST_SAT:
                change_address = self.new_address('找零', change=True)
                outputs.append({'address': change_address,
                                'amount_sat': plan['change_sat'],
                                'script_pubkey': address_to_script(change_address).hex(),
                                'type': 'p2pkh'})
            tx = {'version': 1, 'locktime': 0,
                  'inputs': [{'txid': u['txid'], 'vout': u['vout'],
                              'sequence': 0xffffffff, 'script_sig': ''}
                             for u in selected],
                  'outputs': outputs, 'fee_sat': plan['fee_sat'],
                  'timestamp': int(time.time()), 'coinbase': False}
            self._sign_tx(tx, selected)
            tx['txid'] = compute_txid(tx)
            tx['size'] = tx_size(tx)
            txid, _ = self.accept_tx(tx)
            self.wallet.setdefault('tx_meta', {})[txid] = {
                'change_address': change_address, 'fee_rate_sat_byte': fee_rate,
                'to_address': to_address, 'amount_sat': amount_sat}
            self._save_wallet()
            return {**tx, 'txid': txid,
                    'estimate': {'size': plan['size'], 'inputs': len(selected),
                                 'outputs': plan['outputs'],
                                 'dust_merged_sat': plan['dust_merged_sat'],
                                 'change_sat': plan['change_sat']}}

    def _sign_tx(self, tx, selected_utxos):
        owned = {e['address']: e for e in self.wallet['addresses']}
        for idx, (inp, u) in enumerate(zip(tx['inputs'], selected_utxos)):
            entry = owned[u['address']]
            priv = self._privkey_for_entry(entry)
            pub = bytes.fromhex(entry['pubkey'])
            prev_script = bytes.fromhex(u['script_pubkey'])
            sighash = sighash_legacy(tx, idx, prev_script)
            r, s_ = ecdsa_sign(priv, sighash)
            sig_der = der_encode_sig(r, s_)
            if u['type'] == 'p2pk':
                inp['script_sig'] = push_data(sig_der + b'\x01').hex()
            else:
                inp['script_sig'] = (push_data(sig_der + b'\x01') + push_data(pub)).hex()

    # ---------- 区块树 / 分叉 / 重组 ----------
    @staticmethod
    def block_work(nbits):
        """比特币 GetBlockProof：work = 2^256/(target+1) 的整数形式。"""
        target = target_from_nbits(nbits)
        return (((1 << 256) - 1 - target) // (target + 1)) + 1

    def ancestor_chain(self, block_hash):
        chain, seen = [], set()
        h = block_hash
        while h and h in self.blocks and h not in seen:
            seen.add(h)
            block = self.blocks[h]
            chain.append(block)
            h = block['prev_hash']
        chain.reverse()
        return chain

    def utxo_set_for(self, tip_hash):
        utxos = {}
        for block in self.ancestor_chain(tip_hash):
            for tx in block['txs']:
                if not tx.get('coinbase'):
                    for inp in tx['inputs']:
                        utxos.pop(f"{inp['txid']}:{inp['vout']}", None)
                if block['height'] == 0:
                    continue
                for vout, out in enumerate(tx['outputs']):
                    if not out.get('address'):
                        continue
                    script = out.get('script_pubkey') or address_to_script(out['address']).hex()
                    utxos[f"{tx['txid']}:{vout}"] = {
                        'txid': tx['txid'], 'vout': vout, 'address': out['address'],
                        'amount_sat': out['amount_sat'], 'height': block['height'],
                        'coinbase': bool(tx.get('coinbase')), 'script_pubkey': script,
                        'type': out.get('type') or script_type(bytes.fromhex(script))}
        return utxos

    def expected_nbits_for_chain(self, ancestors, height):
        if height <= 0:
            return nbits_from_target(self.pow_limit_target)
        prev = ancestors[height-1]
        if height % RETARGET_INTERVAL != 0:
            return prev['nbits']
        first = ancestors[height-RETARGET_INTERVAL]
        return nbits_from_target(calculate_next_target(
            target_from_nbits(prev['nbits']), first['timestamp'], prev['timestamp'],
            self.pow_limit_target))

    def block_size_of(self, block):
        txs = block['txs']
        return 80 + (1 if len(txs) < 253 else 3) + sum(tx_size(t) for t in txs)

    def build_block_template(self, miner_address, extranonce=0, coinbase_style='p2pkh'):
        with self.lock:
            height = self.height + 1
            view = self.mempool_view_utxos()
            ordered = sorted(self.mempool, key=lambda t: -self.tx_fee_rate(t))
            selected, selected_ids, spent, fees = [], set(), set(), 0
            total_size = 80 + 1 + 120  # 区块头+coinbase预留
            total_sigops = 0
            progress = True
            while progress:
                progress = False
                for tx in ordered:
                    if tx['txid'] in selected_ids:
                        continue
                    parents_ok = all(
                        f"{i['txid']}:{i['vout']}" in self.utxo_set()
                        or i['txid'] in selected_ids for i in tx['inputs'])
                    if not parents_ok:
                        continue
                    size = tx_size(tx)
                    sigops = len(tx['inputs'])
                    if total_size + size > self.max_block_size: continue
                    if total_sigops + sigops > MAX_BLOCK_SIGOPS: continue
                    try:
                        fee = self.validate_tx(tx, view, spent, spend_height=height)
                    except Exception:
                        continue
                    for inp in tx['inputs']:
                        spent.add(f"{inp['txid']}:{inp['vout']}")
                    selected.append(tx); selected_ids.add(tx['txid']); fees += fee
                    total_size += size; total_sigops += sigops
                    progress = True
            subsidy = subsidy_sat(height)
            timestamp = max(int(time.time()), self.median_time_past(height) + 1)
            coinbase = self._make_coinbase(height, miner_address, subsidy + fees, fees,
                                           timestamp=timestamp, extranonce=extranonce,
                                           coinbase_style=coinbase_style)
            txs = [coinbase] + selected
            block = {'height': height, 'prev_hash': self.tip['hash'],
                     'timestamp': timestamp,
                     'nbits': self.expected_nbits(height), 'nonce': 0,
                     'miner_address': miner_address, 'subsidy_sat': subsidy,
                     'fees_sat': fees, 'txs': txs}
            block['merkle_root'] = merkle_root([t['txid'] for t in txs])
            return block

    def validate_block(self, block, ancestors=None):
        """按比特币共识校验候选块（ancestors 为其父链，默认当前主链）。"""
        height = block['height']
        if ancestors is None:
            ancestors = self.chain
        if height != len(ancestors):
            raise CycError(f'区块高度不连续：期望 {len(ancestors)}，收到 {height}')
        parent = ancestors[-1]
        if block['prev_hash'] != parent['hash']:
            raise CycError('前一区块哈希不匹配')
        if block['hash'] != self._block_hash(block):
            raise CycError('区块哈希与内容不匹配')
        expected = self.expected_nbits_for_chain(ancestors, height)
        if block['nbits'] != expected:
            raise CycError(f'nBits 不符：期望 {expected:#010x}，收到 {block["nbits"]:#010x}')
        if int(block['hash'], 16) > target_from_nbits(block['nbits']):
            raise CycError('工作量证明不足（hash > target）')
        # 时间戳：> MTP 且不超本机时间 +2 小时
        times = sorted(b['timestamp'] for b in ancestors[-11:])
        mtp = times[len(times)//2]
        if block['timestamp'] <= mtp:
            raise CycError(f'区块时间戳须大于前11块中位时间 MTP={mtp}')
        if block['timestamp'] > int(time.time()) + 2*3600:
            raise CycError('区块时间戳超过网络时间 +2 小时')
        if not block['txs'] or not block['txs'][0].get('coinbase'):
            raise CycError('第一笔必须是 coinbase')
        if sum(1 for t in block['txs'] if t.get('coinbase')) != 1:
            raise CycError('一个区块只能有一笔 coinbase')
        txids = [t['txid'] for t in block['txs']]
        if len(set(txids)) != len(txids):
            raise CycError('区块内 txid 重复')
        for tx in block['txs']:
            if tx['txid'] != compute_txid(tx):
                raise CycError('txid 与交易内容不匹配')
            if int(tx.get('locktime', 0)) != 0 and int(tx.get('locktime', 0)) > height \
                    and int(tx.get('locktime', 0)) < 500_000_000:
                raise CycError('nLockTime 未到期')
            if int(tx.get('locktime', 0)) >= 500_000_000 \
                    and int(tx.get('locktime', 0)) > block['timestamp']:
                raise CycError('nLockTime（时间）未到期')
        if self.block_size_of(block) > self.max_block_size:
            raise CycError(f'区块大小超过 1MB 上限 {self.max_block_size} 字节')
        sigops = sum(len(t['inputs']) for t in block['txs'][1:])
        if sigops > MAX_BLOCK_SIGOPS:
            raise CycError('区块 sigop 超过上限')
        if block['merkle_root'] != merkle_root(txids):
            raise CycError('Merkle 根不匹配')
        cb_outputs = block['txs'][0]['outputs']
        view = self.utxo_set_for(parent['hash']) if parent['hash'] in self.blocks \
            else self.utxo_set()
        spent, fees = set(), 0
        for tx in block['txs'][1:]:
            fees += self.validate_tx(tx, view, spent, spend_height=height)
            for inp in tx['inputs']:
                key = f"{inp['txid']}:{inp['vout']}"
                spent.add(key); view.pop(key, None)
            for vout, out in enumerate(tx['outputs']):
                if not out.get('address'):
                    continue
                script = out.get('script_pubkey') or address_to_script(out['address']).hex()
                view[f"{tx['txid']}:{vout}"] = {
                    'txid': tx['txid'], 'vout': vout, 'address': out['address'],
                    'amount_sat': out['amount_sat'], 'height': height, 'coinbase': False,
                    'script_pubkey': script,
                    'type': out.get('type') or script_type(bytes.fromhex(script))}
        for o in cb_outputs:
            if o.get('type') not in ('p2pkh', 'p2pk'):
                raise CycError('coinbase 输出脚本类型不支持（原版 P2PK/P2PKH）')
            if not validate_address(o.get('address', '')):
                raise CycError('coinbase 输出地址无效')
        subsidy = subsidy_sat(height)
        coinbase_out = sum(o['amount_sat'] for o in cb_outputs)
        if coinbase_out > subsidy + fees:
            raise CycError(f'coinbase 多拿：上限补贴{subsidy}+手续费{fees}={subsidy+fees}，'
                           f'实际 {coinbase_out}')
        if coinbase_out != subsidy + fees:
            raise CycError(f'coinbase 金额错误：应为 {subsidy+fees}，实际 {coinbase_out}')
        if block.get('subsidy_sat') != subsidy or block.get('fees_sat') != fees:
            raise CycError('区块补贴/手续费字段与实际不一致')
        issued = sum(b['subsidy_sat'] for b in ancestors) + subsidy
        if issued > MAX_SUPPLY_SAT:
            raise CycError('超过总量上限 2100万')
        return True

    def accept_block(self, block, broadcast=True):
        """接受区块进区块树；必要时重组。返回 'main'/'fork'/'orphan'/'duplicate'。"""
        with self.lock:
            block = copy.deepcopy(block)
            if block['hash'] in self.blocks:
                return 'duplicate'
            if block['prev_hash'] not in self.blocks:
                self.orphans[block['hash']] = block
                self.log(f"孤块暂存 height={block['height']} hash={block['hash'][:16]} "
                         f"缺父块 {block['prev_hash'][:16]}")
                self._request_block(block['prev_hash'])
                return 'orphan'
            ancestors = self.ancestor_chain(block['prev_hash'])
            if block['height'] != len(ancestors):
                raise CycError('区块高度与父块不连续')
            self.validate_block(block, ancestors)
            parent = ancestors[-1]
            block['chainwork'] = parent.get('chainwork', 0) + self.block_work(block['nbits'])
            self.blocks[block['hash']] = block
            result = 'fork'
            if block['prev_hash'] == self.tip['hash']:
                self.main_hashes.append(block['hash'])
                result = 'main'
                self._after_main_change(rolled_back=[])
            elif block['chainwork'] > self.tip.get('chainwork', 0):
                self._reorg_to(block)
                result = 'main'
            self._save_blocks()
            self._save_chainstate()
            self.template_version += 1
            # 连接等待此块的孤块
            waiting = [b for b in list(self.orphans.values())
                       if b['prev_hash'] == block['hash']]
            for orphan in waiting:
                self.orphans.pop(orphan['hash'], None)
                try:
                    self.accept_block(orphan, broadcast=broadcast)
                except Exception as e:
                    self.log(f'孤块连接失败 {orphan["hash"][:16]}: {e}')
        if broadcast and result == 'main':
            self.broadcast({'command': 'inv', 'type': 'block', 'hash': block['hash'],
                            'height': block['height'],
                            'chainwork': format(block['chainwork'], 'x')})
        return result

    def _reorg_to(self, new_tip):
        new_chain = self.ancestor_chain(new_tip['hash'])
        old_chain = self.chain
        fork_height = 0
        for i, (a, b) in enumerate(zip(old_chain, new_chain)):
            if a['hash'] == b['hash']:
                fork_height = i
            else:
                break
        rolled_back = old_chain[fork_height+1:]
        applied = new_chain[fork_height+1:]
        self.main_hashes = [b['hash'] for b in new_chain]
        self.log(f'REORG 深度回滚 {len(rolled_back)} 块（共同祖先 #{fork_height}），'
                 f'应用新链 {len(applied)} 块，新链尖 #{new_tip["height"]} '
                 f'{new_tip["hash"][:16]}')
        self._after_main_change(rolled_back=rolled_back)

    def _after_main_change(self, rolled_back):
        confirmed = {t['txid'] for b in self.chain for t in b['txs']}
        # 被回滚普通交易尝试回 mempool；与新链冲突/已确认的丢弃
        candidates = []
        for block in rolled_back:
            for tx in block['txs'][1:]:
                if tx['txid'] not in confirmed:
                    candidates.append(tx)
        self.mempool = [t for t in self.mempool if t['txid'] not in confirmed]
        self.mempool = [t for t in self.mempool if self._mempool_tx_still_valid(t)]
        for tx in candidates:
            if any(tx['txid'] == t['txid'] for t in self.mempool):
                continue
            try:
                self.accept_tx(tx, broadcast=False)
                self.log(f'重组回滚交易回 mempool {tx["txid"][:16]}')
            except Exception as e:
                self.log(f'重组回滚交易丢弃 {tx["txid"][:16]}: {e}')
        self._save_mempool()

    def _request_block(self, block_hash):
        for peer in list(self.peers):
            self._send(peer, {'command': 'getdata', 'type': 'block', 'hash': block_hash})

    def chain_tips(self):
        parents = {b['prev_hash'] for b in self.blocks.values()}
        main_set = set(self.main_hashes)
        tips = []
        for block in self.blocks.values():
            if block['hash'] in parents:
                continue
            # 与主链的共同祖先高度
            ancestors = self.ancestor_chain(block['hash'])
            fork_height = 0
            for i, anc in enumerate(ancestors):
                if anc['hash'] in main_set:
                    fork_height = i
            tips.append({'height': block['height'], 'hash': block['hash'],
                         'branchlen': block['height'] - fork_height
                         if block['hash'] != self.tip['hash'] else 0,
                         'status': 'active' if block['hash'] == self.tip['hash']
                         else 'valid-fork',
                         'chainwork': format(block.get('chainwork', 0), '064x')})
        tips.sort(key=lambda t: -t['height'])
        return tips

    # ---------- 挖矿 ----------
    def _mine_inline(self, prefix, suffix, target_bytes, stop_event,
                     base_height, base_version, counts):
        """本进程内联挖矿（threads=1 或多进程失败时降级），返回 (found_nonce, attempts)。"""
        sha256 = hashlib.sha256
        nonce, local = 0, 0
        nonce_max = self._mine_nonce_max
        while nonce <= nonce_max and not stop_event.is_set():
            batch_end = min(nonce + _MINE_BATCH, nonce_max + 1)
            while nonce < batch_end:
                digest = sha256(sha256(prefix + str(nonce).encode() + suffix).digest()).digest()
                local += 1
                if digest <= target_bytes:
                    counts[0] = local
                    return nonce, local
                nonce += 1
            counts[0] = local
            # 内联挖矿在节点进程里跑，每 batch 让出 GIL，
            # 保证 HTTP 界面刷新不被饿死、hashes 实时涨。
            time.sleep(0)
            if self.height >= base_height or self.template_version != base_version:
                break
        return None, local

    def _mine_subprocess(self, prefix, suffix, target_bytes, nproc, counts,
                         stop_event, base_height, base_version):
        """subprocess.Popen 多矿工并行。返回 (found_nonce, error_detail, exhausted)；
        exhausted=True 表示全部 worker 正常扫完 nonce 分区（exit 0 + D 行），
        调用方换 extranonce 重启多核，不是故障、不报错。
        error_detail 非空表示 worker 异常退出/启动失败/无进度（带真实死因），
        调用方先自动重启多核，多次失败才降级单进程。
        正常停止/换模板时 error_detail='' 且 exhausted=False。"""
        worker = _materialize_miner_worker(self.datadir)
        if not worker or not os.path.exists(worker):
            return None, f'miner worker script not found: {worker}', False
        env = {k: os.environ[k] for k in
               ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR', 'SystemRoot',
                'APPDATA', 'LOCALAPPDATA', 'TEMP', 'TMP', 'windir')
               if k in os.environ}
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        procs, readers = [], []
        stderr_lines = [[] for _ in range(nproc)]
        done = [False] * nproc  # worker 发了 D：分区正常扫完
        found = {}
        found_lock = threading.Lock()
        def read_stdout(i, proc):
            try:
                for line in proc.stdout:
                    parts = line.split()
                    if len(parts) == 2 and parts[0] in ('C', 'D'):
                        counts[i] = int(parts[1])
                        if parts[0] == 'D':
                            done[i] = True
                    elif len(parts) == 3 and parts[0] == 'F':
                        counts[i] = int(parts[2])
                        with found_lock:
                            found.setdefault('nonce', int(parts[1]))
            except (ValueError, OSError):
                pass
        def read_stderr(i, proc):
            try:
                for line in proc.stderr:
                    if len(stderr_lines[i]) < 50:
                        stderr_lines[i].append(line.rstrip())
            except OSError:
                pass
        try:
            for i in range(nproc):
                popen_kw = {}
                if sys.platform == 'win32':
                    # 矿工子进程不要弹黑色控制台窗口
                    popen_kw['creationflags'] = \
                        getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
                proc = subprocess.Popen(
                    [sys.executable, worker],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True, bufsize=1,
                    cwd=os.path.dirname(worker), env=env, **popen_kw)
                job = json.dumps({
                    'prefix': base64.b64encode(prefix).decode(),
                    'suffix': base64.b64encode(suffix).decode(),
                    'target': target_bytes.hex(),
                    'start': i, 'step': nproc, 'batch': _MINE_BATCH,
                    'nonce_max': self._mine_nonce_max})
                proc.stdin.write(job + '\n')
                proc.stdin.close()
                procs.append(proc)
                for fn in (read_stdout, read_stderr):
                    t = threading.Thread(target=fn, args=(i, proc), daemon=True)
                    t.start()
                    readers.append(t)
        except Exception:
            detail = traceback.format_exc().strip().splitlines()[-1]
            self._stop_workers(procs, readers)
            return None, f'failed to start miner workers: {detail}', False
        last_progress = time.time()
        last_total = 0
        abnormal = False
        no_progress = False
        stall = 20
        dead_since = [None] * nproc
        while True:
            if 'nonce' in found or stop_event.is_set():
                break
            if self.height >= base_height or self.template_version != base_version:
                break
            total = sum(counts)
            if total != last_total:
                last_total = total
                last_progress = time.time()
            now = time.time()
            # 任一 worker 异常退出（没发 D、没找到）就立刻整组重启，
            # 不等其余 worker 把分区扫完才发现。给 reader 0.5s
            # 解析最后一行 F/D，避免竞态误判。
            for i, proc in enumerate(procs):
                if proc.poll() is not None and not done[i] and 'nonce' not in found:
                    if dead_since[i] is None:
                        dead_since[i] = now
                    elif now - dead_since[i] > 0.5:
                        abnormal = True
            if abnormal:
                break
            if not any(p.poll() is None for p in procs):
                break
            stall = 20 if total == 0 else 60
            if now - last_progress > stall:
                abnormal = True
                no_progress = True
                break
            time.sleep(0.05)
        self._stop_workers(procs, readers)
        if 'nonce' in found:
            return found['nonce'], '', False
        if stop_event.is_set() or self.height >= base_height \
                or self.template_version != base_version:
            return None, '', False
        if all(done) and all(p.returncode == 0 for p in procs):
            return None, '', True
        err = [ln for lines in stderr_lines for ln in lines if ln.strip()]
        if err:
            detail = err[-1][:300]
        elif no_progress:
            detail = f'no progress from mining workers for {stall}s'
        else:
            detail = (f'worker exit codes {[p.returncode for p in procs]} '
                      f'exhausted {done}')
        return None, detail, False

    @staticmethod
    def _stop_workers(procs, readers):
        for p in procs:
            if p.poll() is None:
                try:
                    p.terminate()
                except OSError:
                    pass
        deadline = time.time() + 3
        for p in procs:
            try:
                p.wait(timeout=max(0.0, deadline - time.time()))
            except subprocess.TimeoutExpired:
                try:
                    p.kill()
                except OSError:
                    pass
        for p in procs:
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
        for t in readers:
            t.join(timeout=1)

    # ---------- GPU 检测（子进程隔离驱动崩溃/挂死，缓存 60 秒） ----------
    def gpu_info(self, force=False):
        """返回 {available, backend, devices:[{index,name,...}], reason}。
        force=False 不阻塞：缓存过期时后台刷新，先返回旧缓存或 detecting
        占位（界面 2.5 秒刷新一次，下一次就拿到真结果）。
        force=True 同步检测（用户点 Start Mining 时，含 Mac 首次编译
        Metal helper 的等待）。"""
        now = time.time()
        cache, at = self._gpu_info_cache, self._gpu_info_at
        if cache is not None and now - at < 60 and not force:
            return cache
        if not force:
            if not self._gpu_detecting:
                self._gpu_detecting = True
                threading.Thread(target=self._refresh_gpu_info,
                                 daemon=True).start()
            if cache is not None:
                return cache
            backend = 'metal' if sys.platform == 'darwin' else 'opencl'
            return {'available': False, 'backend': backend, 'devices': [],
                    'reason': 'Detecting GPU…', 'detecting': True}
        return self._refresh_gpu_info()

    def _refresh_gpu_info(self):
        with self._gpu_detect_lock:
            self._gpu_detecting = True
            try:
                info = self._detect_gpu_subprocess()
            finally:
                self._gpu_detecting = False
            self._gpu_info_cache = info
            self._gpu_info_at = time.time()
            return info

    def _detect_gpu_subprocess(self):
        if gpu_miner is None:
            return {'available': False,
                    'backend': 'metal' if sys.platform == 'darwin' else 'opencl',
                    'devices': [],
                    'reason': 'GPU mining unavailable: gpu_miner.py is '
                              'missing from the CYC Core package. Reinstall '
                              'CYC Core from the official package.'}
        env = {k: os.environ[k] for k in
               ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR', 'SystemRoot',
                'APPDATA', 'LOCALAPPDATA', 'TEMP', 'TMP', 'windir')
               if k in os.environ}
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        popen_kw = {}
        if sys.platform == 'win32':
            popen_kw['creationflags'] = \
                getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
        try:
            script = gpu_miner.materialize_self(self.datadir)
            proc = subprocess.run(
                [sys.executable, script, '--detect',
                 '--datadir', self.datadir],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                timeout=360 if sys.platform == 'darwin' else 30,
                env=env, **popen_kw)
        except subprocess.TimeoutExpired:
            return {'available': False,
                    'backend': 'metal' if sys.platform == 'darwin' else 'opencl',
                    'devices': [],
                    'reason': 'GPU mining unavailable: GPU detection timed '
                              'out (driver not responding). Update your GPU '
                              'driver, then restart CYC Core.'}
        except Exception as e:
            return {'available': False,
                    'backend': 'metal' if sys.platform == 'darwin' else 'opencl',
                    'devices': [],
                    'reason': f'GPU mining unavailable: GPU detection failed: '
                              f'{type(e).__name__}: {e}'}
        for line in reversed((proc.stdout or '').strip().splitlines()):
            try:
                info = json.loads(line)
                break
            except ValueError:
                continue
        else:
            detail = (proc.stderr or proc.stdout or '').strip()[:300]
            return {'available': False,
                    'backend': 'metal' if sys.platform == 'darwin' else 'opencl',
                    'devices': [],
                    'reason': 'GPU mining unavailable: GPU detection '
                              f'returned no result ({detail})'}
        info.setdefault('devices', [])
        info.setdefault('reason', '')
        info['available'] = bool(info.get('available') and info['devices'])
        return info

    def _require_gpu(self, gpu_index, force=False):
        """选 GPU 前的硬门：不可用/下标越界明确抛 CycError（带原因与
        安装指引），绝不偷偷只跑 CPU 冒充 GPU。返回设备名。"""
        info = self.gpu_info(force=force)
        if info.get('detecting') or not info.get('available'):
            info = self.gpu_info(force=True)
        if not info.get('available'):
            raise CycError(info.get('reason') or
                           'GPU mining unavailable on this computer.')
        devices = info['devices']
        try:
            index = int(gpu_index)
        except Exception:
            index = -1
        if index < 0 or index >= len(devices):
            raise CycError(f'GPU mining unavailable: GPU index {gpu_index} '
                           f'out of range ({len(devices)} device(s) found: '
                           + ', '.join(d.get('name', '?') for d in devices)
                           + ')')
        return devices[index].get('name', 'GPU')

    def _mine_combined(self, prefix, suffix, target_bytes, cpu_workers,
                       gpu_index, counts, stop_event, base_height,
                       base_version):
        """GPU（+可选 CPU）并行挖矿：CPU worker 与 GPU worker 同协议
        子进程，nonce 区间不重叠——CPU 占低区 [0, split)，GPU 占
        [split, nonce_max]（GPU-only 时 split=0 全区间归 GPU）。
        counts 末位为 GPU 真实尝试数，其余为各 CPU worker。
        返回 (found_nonce, found_kind, error_detail, exhausted)。"""
        nonce_max = self._mine_nonce_max
        if cpu_workers > 0:
            split = (1 << 28) if nonce_max >= (1 << 29) \
                else (nonce_max + 1) // 2
        else:
            split = 0
        env = {k: os.environ[k] for k in
               ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR', 'SystemRoot',
                'APPDATA', 'LOCALAPPDATA', 'TEMP', 'TMP', 'windir')
               if k in os.environ}
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        popen_kw = {}
        if sys.platform == 'win32':
            popen_kw['creationflags'] = \
                getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
        entries = []   # {kind, idx, proc, done, stderr}
        readers = []
        found = {}
        found_lock = threading.Lock()
        gpu_slot = len(counts) - 1

        def read_stdout(entry):
            try:
                for line in entry['proc'].stdout:
                    parts = line.split(None, 2)
                    if not parts:
                        continue
                    if parts[0] == 'G' and entry['kind'] == 'gpu':
                        name = line[2:].strip()
                        if name:
                            self.mining_gpu_name = name
                            self.mine_stats['gpu_name'] = name
                    elif len(parts) >= 2 and parts[0] in ('C', 'D'):
                        counts[entry['idx']] = int(parts[1])
                        if parts[0] == 'D':
                            entry['done'] = True
                    elif len(parts) >= 3 and parts[0] == 'F':
                        counts[entry['idx']] = int(parts[2])
                        with found_lock:
                            found.setdefault('nonce', int(parts[1]))
                            found.setdefault('kind', entry['kind'])
            except (ValueError, OSError):
                pass

        def read_stderr(entry):
            try:
                for line in entry['proc'].stderr:
                    if len(entry['stderr']) < 50:
                        entry['stderr'].append(line.rstrip())
            except OSError:
                pass

        def launch(kind, idx, argv, job):
            proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, bufsize=1, env=env,
                **popen_kw)
            proc.stdin.write(json.dumps(job) + '\n')
            proc.stdin.close()
            entry = {'kind': kind, 'idx': idx, 'proc': proc,
                     'done': False, 'stderr': []}
            entries.append(entry)
            for fn in (read_stdout, read_stderr):
                t = threading.Thread(target=fn, args=(entry,), daemon=True)
                t.start()
                readers.append(t)
            return entry

        base_job = {'prefix': base64.b64encode(prefix).decode(),
                    'suffix': base64.b64encode(suffix).decode(),
                    'target': target_bytes.hex()}
        try:
            if cpu_workers > 0:
                worker = _materialize_miner_worker(self.datadir)
                if not worker or not os.path.exists(worker):
                    return None, '', \
                        f'miner worker script not found: {worker}', False
                for i in range(cpu_workers):
                    launch('cpu', i, [sys.executable, worker],
                           {**base_job, 'start': i, 'step': cpu_workers,
                            'batch': _MINE_BATCH, 'nonce_max': split - 1})
            if gpu_miner is None:
                raise CycError('GPU mining unavailable: gpu_miner.py is '
                               'missing from the CYC Core package.')
            try:
                gpu_argv = gpu_miner.gpu_worker_command(self.datadir)
            except Exception as e:
                raise CycError(str(e))
            launch('gpu', gpu_slot, gpu_argv,
                   {**base_job, 'start': split, 'step': 1,
                    'nonce_max': nonce_max, 'gpu_index': int(gpu_index)})
        except CycError as e:
            self._stop_workers([en['proc'] for en in entries], readers)
            return None, '', str(e), False
        except Exception:
            detail = traceback.format_exc().strip().splitlines()[-1]
            self._stop_workers([en['proc'] for en in entries], readers)
            return None, '', f'failed to start mining workers: {detail}', False

        last_progress = time.time()
        last_total = 0
        gpu_last_progress = time.time()
        gpu_last_count = 0
        abnormal = ''
        dead_since = {}
        while True:
            if 'nonce' in found or stop_event.is_set():
                break
            if self.height >= base_height or \
                    self.template_version != base_version:
                break
            total = sum(counts)
            now = time.time()
            if total != last_total:
                last_total = total
                last_progress = now
            if counts[gpu_slot] != gpu_last_count:
                gpu_last_count = counts[gpu_slot]
                gpu_last_progress = now
            for entry in entries:
                proc = entry['proc']
                if proc.poll() is not None and not entry['done'] \
                        and 'nonce' not in found:
                    key = id(entry)
                    if key not in dead_since:
                        dead_since[key] = now
                    elif now - dead_since[key] > 0.5:
                        err = [ln for ln in entry['stderr'] if ln.strip()]
                        abnormal = err[-1][:300] if err else (
                            f"{entry['kind']} mining worker exited with "
                            f"code {proc.returncode}")
            if abnormal:
                break
            if not any(en['proc'].poll() is None for en in entries):
                break
            gpu_entry = entries[-1]
            if gpu_entry['proc'].poll() is None and not gpu_entry['done'] \
                    and now - gpu_last_progress > 120:
                abnormal = ('no progress from GPU mining worker for 120s '
                            '(GPU driver may have hung)')
                break
            if now - last_progress > 90 and total == 0:
                abnormal = 'no progress from mining workers for 90s'
                break
            time.sleep(0.05)
        self._stop_workers([en['proc'] for en in entries], readers)
        if 'nonce' in found:
            return found['nonce'], found.get('kind', ''), '', False
        if stop_event.is_set() or self.height >= base_height \
                or self.template_version != base_version:
            return None, '', '', False
        if entries and all(en['done'] and en['proc'].returncode == 0
                           for en in entries):
            return None, '', '', True
        if not abnormal:
            err = [ln for en in entries for ln in en['stderr'] if ln.strip()]
            abnormal = err[-1][:300] if err else (
                'mining worker exit codes '
                f"{[en['proc'].returncode for en in entries]} "
                f"exhausted {[en['done'] for en in entries]}")
        return None, '', abnormal, False

    def mine_one_block(self, miner_address, threads=1, stop_event=None, coinbase_style='p2pkh', device='cpu', gpu_index=0):
        # threads 即 CPU 进程数（界面 Threads 1..cpu_count）：>1 时多进程
        # 真并行，=1 时本进程内联跑同一优化内循环，免进程启动开销。
        # device: cpu / gpu / cpu+gpu。选 GPU 先过 _require_gpu 硬门，
        # 不可用明确抛错，绝不偷偷只跑 CPU 冒充 GPU；GPU 找到的 nonce
        # 一律用现有 _block_hash 在 CPU 复验（hash <= target）才出块，
        # 共识/区块格式一字不变。GPU worker 中途死亡重试 3 次后停挖
        # 报错，不降级成 CPU-only 继续冒充。
        # nonce 空间耗尽（worker 正常 exit 0）：换 extranonce 重启，不报错。
        # CPU worker 异常退出/无进度：自动重启多核，连续 3 次仍失败才
        # 降级本进程挖矿并报错，绝不静默停摆。
        try:
            device = normalize_mining_device(device)
        except ValueError as e:
            raise CycError(str(e))
        gpu_name = ''
        if device != 'cpu':
            gpu_name = self._require_gpu(gpu_index)
            self.mining_gpu_name = gpu_name
            self.mine_stats['gpu_name'] = gpu_name
        self.mine_stats['device'] = device
        stop_event = stop_event or threading.Event()
        started = time.time()
        total_attempts = 0
        gpu_attempts = 0
        extranonce = 0
        nproc = clamp_mining_threads(threads)
        mp_failed = False
        mp_failures = 0  # 连续异常次数；耗尽/成功清零，>3 才降级/停挖
        invalid_found = 0  # worker 报的 nonce 过不了 CPU 复验的次数
        while not stop_event.is_set():
            template = self.build_block_template(miner_address, extranonce=extranonce, coinbase_style=coinbase_style)
            base_height, base_version = template['height'], self.template_version
            target = target_from_nbits(template['nbits'])
            target_bytes = target.to_bytes(32, 'big')
            prefix, suffix = _header_prefix_suffix(template)
            probe = dict(template, nonce=0)
            assert double_sha256(prefix + b'0' + suffix).hex() == self._block_hash(probe)
            self._mine_started = started
            self._mine_base_attempts = total_attempts
            self._mine_gpu_base_attempts = gpu_attempts
            found_nonce = None
            if device != 'cpu':
                cpu_workers = nproc if device == 'cpu+gpu' else 0
                counts = [0] * (cpu_workers + 1)
                self._mine_counts = counts
                self._mine_gpu_slot = cpu_workers
                found_nonce, found_kind, worker_detail, exhausted = \
                    self._mine_combined(
                        prefix, suffix, target_bytes, cpu_workers,
                        gpu_index, counts, stop_event,
                        base_height, base_version)
                total_attempts += sum(counts)
                gpu_attempts += counts[-1]
                if exhausted and found_nonce is None and not stop_event.is_set():
                    mp_failures = 0
                    self.mine_stats['error'] = ''
                    self.log(f'nonce 空间耗尽（累计 {total_attempts} 次），'
                             f'extranonce={extranonce + 1} 重启{device}挖矿')
                    extranonce += 1
                    continue
                if worker_detail and found_nonce is None and not stop_event.is_set():
                    mp_failures += 1
                    if mp_failures <= 3:
                        self.mine_stats['error'] = (
                            f'mining worker error (retry {mp_failures}/3): '
                            f'{worker_detail}')
                        self.log(f'挖矿子进程异常（第{mp_failures}次），'
                                 f'自动重启{device}: {worker_detail}')
                        extranonce += 1
                        stop_event.wait(min(0.5 * mp_failures, 2.0))
                        continue
                    raise CycError(
                        f'{worker_detail} — mining stopped after 3 retries '
                        f'(device={device}; not falling back to CPU-only)')
                if found_nonce is not None:
                    mp_failures = 0
                    self.mine_stats['error'] = ''
            elif nproc == 1 or mp_failed:
                counts = [0]
                self._mine_counts = counts
                self._mine_gpu_slot = None
                found_nonce, local = self._mine_inline(
                    prefix, suffix, target_bytes, stop_event,
                    base_height, base_version, counts)
                total_attempts += local
            else:
                counts = [0] * nproc
                self._mine_counts = counts
                self._mine_gpu_slot = None
                found_nonce, worker_detail, exhausted = self._mine_subprocess(
                    prefix, suffix, target_bytes, nproc, counts,
                    stop_event, base_height, base_version)
                total_attempts += sum(counts)
                if exhausted and found_nonce is None and not stop_event.is_set():
                    # nonce 空间正常扫完（难度1约每块都会碰到）：
                    # 换 extranonce 改 coinbase/merkle，重启多核继续，
                    # 不是故障，不报错、不降级。
                    mp_failures = 0
                    self.mine_stats['error'] = ''
                    self.log(f'nonce 空间耗尽（累计 {total_attempts} 次），'
                             f'extranonce={extranonce + 1} 重启多核挖矿')
                    extranonce += 1
                    continue
                if worker_detail and found_nonce is None and not stop_event.is_set():
                    mp_failures += 1
                    if mp_failures <= 3:
                        self.log(f'挖矿子进程异常（第{mp_failures}次），'
                                 f'自动重启多核: {worker_detail}')
                        extranonce += 1
                        stop_event.wait(min(0.5 * mp_failures, 2.0))
                        continue
                    mp_failed = True
                    self.mine_stats['error'] = (f'mining workers died: {worker_detail}'
                                                ' — fell back to single-process mining')
                    self.log('挖矿子进程连续异常，降级本进程挖矿: ' + worker_detail)
                    continue
                if found_nonce is not None:
                    mp_failures = 0
                    self.mine_stats['error'] = ''
            if stop_event.is_set():
                return None
            if found_nonce is not None:
                block = copy.deepcopy(template)
                block['nonce'] = found_nonce
                block['hash'] = self._block_hash(block)
                if int(block['hash'], 16) > target:
                    # CPU 复验不过（GPU 内核/驱动异常）：换模板继续，
                    # 连续 3 次明确停挖报错，不出假块、不无限打转。
                    invalid_found += 1
                    self.log(f'worker 返回 nonce={found_nonce} 未通过 CPU '
                             f'复验（hash > target，第{invalid_found}次）')
                    if invalid_found >= 3:
                        raise CycError(
                            'mining worker repeatedly returned nonces that '
                            'fail CPU verification (hash > target) — mining '
                            'stopped; check the GPU driver')
                    extranonce += 1
                    continue
                try:
                    result = self.accept_block(block)
                except CycError:
                    extranonce += 1
                    continue
                if result != 'main':
                    extranonce += 1
                    continue
                elapsed = max(time.time() - started, 0.001)
                with self.lock:
                    self.mine_stats['attempts'] += total_attempts
                    self.mine_stats['gpu_attempts'] += gpu_attempts
                    self.mine_stats['cpu_attempts'] += \
                        total_attempts - gpu_attempts
                    self.mine_stats['last_block_seconds'] = round(elapsed, 3)
                    self.mine_stats['last_hashrate'] = int(total_attempts / elapsed)
                    self.mine_stats['blocks_mined_session'] += 1
                    self.mine_stats['last_attempts'] = total_attempts
                self.log(f'挖出区块 #{block["height"]} {block["hash"][:16]} '
                         f'尝试 {total_attempts} 次（GPU {gpu_attempts}）'
                         f' 用时 {elapsed:.2f}s')
                return block
            extranonce += 1
        return None

    # ---------- 挖矿模式互斥（continuous / generate / stopped） ----------
    # 根因（king 真机：Generate 填 5 却挖到 6 还不停）：旧 generate_to_address
    # 不停持续挖矿、不设 mining 状态、也不传 stop_event，两条循环并发挖，
    # Generate 定量结束后持续挖矿继续出块，Stop 对 Generate 也无效。
    # 现统一状态机：任一时刻只有一种模式占用矿工；Generate 占用期间 Start
    # 被后端硬拒绝；持续挖矿中点 Generate 先停持续并等其线程/worker 退出，
    # 再定量挖，挖满回 stopped 且不恢复持续；Stop 对两种模式都发停止信号
    # 并等挖矿线程退出（worker 随之清理）才返回。
    _MINE_JOIN_TIMEOUT = 15.0

    def _sync_mine_stats_locked(self):
        self.mine_stats['mode'] = self.mining_mode
        self.mine_stats['generate_done'] = self.generate_done
        self.mine_stats['generate_target'] = self.generate_target

    def _mining_snapshot_locked(self):
        return {'mining': self.mining, 'mode': self.mining_mode,
                'mining_mode': self.mining_mode,
                'generate_done': self.generate_done,
                'generate_target': self.generate_target,
                'generate_remaining': max(0, self.generate_target
                                          - self.generate_done),
                'generate_start_height': self.generate_start_height,
                'miner': self.mining_miner,
                'threads': self.mining_threads,
                'device': self.mining_device,
                'gpu_name': self.mining_gpu_name}

    def _finish_mining_locked(self, session):
        """挖矿线程收尾：仅当仍是当前会话才回 stopped，旧线程不误清新会话。
        generate_done/target 保留，供界面显示 Stopped (Generate x/y)。"""
        if self._mine_session == session:
            self.mining = False
            self.mining_mode = 'stopped'
            self._mine_thread = None
            self._generate_thread = None
            self._mine_stopping = False
            self._sync_mine_stats_locked()
            self._mine_done_event.set()

    def generate_to_address(self, n, miner_address, threads=1, coinbase_style='p2pkh', device='cpu', gpu_index=0):
        n = int(n)
        if n <= 0:
            return []
        threads = clamp_mining_threads(threads)
        try:
            device = normalize_mining_device(device)
        except ValueError as e:
            raise CycError(str(e))
        with self.lock:
            epoch = self._stop_epoch
            if self.mining_mode == 'generate':
                raise CycError(
                    f'Generate is already running '
                    f'({self.generate_done}/{self.generate_target}); '
                    f'Stop Mining first or wait for it to finish.')
            if not miner_address:
                visible = [e for e in self.wallet['addresses']
                           if not e.get('change')]
                miner_address = visible[0]['address']
            if not validate_address(miner_address):
                raise CycError('矿工收款地址无效')
        # 先校验 GPU 再切换：参数/GPU 不可用时不误停正在跑的持续挖矿。
        gpu_name = ''
        if device != 'cpu':
            gpu_name = self._require_gpu(gpu_index)
        with self.lock:
            if epoch != self._stop_epoch:
                raise CycError('Generate cancelled by Stop Mining.')
            if self.mining_mode == 'generate':
                raise CycError(
                    f'Generate is already running '
                    f'({self.generate_done}/{self.generate_target}); '
                    f'Stop Mining first or wait for it to finish.')
            # 原子占用 Generate：占用后 Start 立即被拒；持续挖矿先发停止
            # 信号，随后在锁外等其线程退出，期间状态已显示 Generate 0/n。
            prev_thread = self._mine_thread
            prev_stop = self.mine_stop
            was_continuous = self.mining_mode == 'continuous'
            self._mine_session += 1
            session = self._mine_session
            stop_event = threading.Event()
            self.mine_stop = stop_event
            self.mining = True
            self.mining_mode = 'generate'
            self.generate_done = 0
            self.generate_target = n
            self.generate_start_height = None
            self._generate_thread = threading.current_thread()
            self._mine_thread = None
            self._mine_done_event = threading.Event()
            self._mine_stopping = False
            self.mining_miner = miner_address
            self.mining_threads = threads
            self.mining_device = device
            self.mining_gpu_index = int(gpu_index) if device != 'cpu' else 0
            self.mining_gpu_name = gpu_name
            self.mine_stats['started_at'] = int(time.time())
            self.mine_stats['error'] = ''
            self.mine_stats['device'] = device
            self.mine_stats['gpu_name'] = gpu_name
            self._sync_mine_stats_locked()
            if was_continuous or (prev_thread is not None
                                  and prev_thread.is_alive()):
                prev_stop.set()
        hashes = []
        try:
            if prev_thread is not None \
                    and prev_thread is not threading.current_thread() \
                    and prev_thread.is_alive():
                prev_thread.join(timeout=self._MINE_JOIN_TIMEOUT)
                if prev_thread.is_alive():
                    raise CycError(
                        'Continuous mining did not stop in time; '
                        'Generate was not started.')
            with self.lock:
                if self._mine_session == session:
                    # 持续线程已退出后才记起点：此后高度增量恰为定量块数。
                    self.generate_start_height = self.height
            if was_continuous:
                self.log(f'已切换到 Generate：持续挖矿已停止，'
                         f'定量挖 {n} 块后自动停止')
            for _ in range(n):
                if stop_event.is_set():
                    break
                block = self.mine_one_block(
                    miner_address, threads=threads, stop_event=stop_event,
                    coinbase_style=coinbase_style, device=device,
                    gpu_index=gpu_index)
                if block is None:   # Stop 中途停下：不再出块
                    break
                hashes.append(block['hash'])
                with self.lock:
                    if self._mine_session == session:
                        self.generate_done = len(hashes)
                        self._sync_mine_stats_locked()
            return hashes
        except Exception as e:
            with self.lock:
                if self._mine_session == session:
                    self.mine_stats['error'] = str(e)
            raise
        finally:
            with self.lock:
                self._finish_mining_locked(session)

    def start_mining(self, miner_address=None, threads=1, coinbase_style='p2pkh', device='cpu', gpu_index=0):
        try:
            device = normalize_mining_device(device)
        except ValueError as e:
            raise CycError(str(e))
        with self.lock:
            epoch = self._stop_epoch
            if self.mining_mode == 'generate':
                raise CycError(
                    f'Cannot start continuous mining while Generate is '
                    f'running ({self.generate_done}/'
                    f'{self.generate_target}); Stop Mining first or wait '
                    f'for Generate to finish.')
            if self.mining_mode == 'continuous':
                if self._mine_stopping or self.mine_stop.is_set():
                    raise CycError('Mining is still stopping; '
                                   'wait a moment and try again.')
                return self._mining_snapshot_locked()
            if self._mine_thread is not None and self._mine_thread.is_alive():
                raise CycError('Mining is still stopping; '
                               'wait a moment and try again.')
            if not miner_address:
                visible = [e for e in self.wallet['addresses'] if not e.get('change')]
                miner_address = visible[0]['address']
            if not validate_address(miner_address):
                raise CycError('矿工收款地址无效')
        # GPU 硬门在锁外跑（检测/首次编译 Metal helper 可能数秒到数十秒，
        # 不能堵住界面刷新）；不可用直接抛错，mining 保持 False，
        # 绝不偷偷只跑 CPU 冒充 GPU。
        gpu_name = ''
        if device != 'cpu':
            gpu_name = self._require_gpu(gpu_index, force=True)
        with self.lock:
            if epoch != self._stop_epoch:
                raise CycError('Start Mining cancelled by Stop Mining.')
            if self.mining_mode == 'generate':
                raise CycError(
                    f'Cannot start continuous mining while Generate is '
                    f'running ({self.generate_done}/'
                    f'{self.generate_target}); Stop Mining first or wait '
                    f'for Generate to finish.')
            if self.mining_mode == 'continuous':
                if self._mine_stopping or self.mine_stop.is_set():
                    raise CycError('Mining is still stopping; '
                                   'wait a moment and try again.')
                return self._mining_snapshot_locked()
            if self._mine_thread is not None and self._mine_thread.is_alive():
                raise CycError('Mining is still stopping; '
                               'wait a moment and try again.')
            self._mine_session += 1
            session = self._mine_session
            self.mining = True
            self.mining_mode = 'continuous'
            self.generate_done = 0
            self.generate_target = 0
            self.generate_start_height = None
            self._generate_thread = None
            self._mine_done_event = threading.Event()
            self._mine_stopping = False
            self.mining_miner = miner_address
            self.mining_threads = clamp_mining_threads(threads)
            self.mining_device = device
            self.mining_gpu_index = int(gpu_index) if device != 'cpu' else 0
            self.mining_gpu_name = gpu_name
            self.mine_stop = threading.Event()
            self.mine_stats['started_at'] = int(time.time())
            self.mine_stats['error'] = ''
            self.mine_stats['device'] = device
            self.mine_stats['gpu_name'] = gpu_name
            self._sync_mine_stats_locked()
            stop_event = self.mine_stop
            mining_threads = self.mining_threads
            def loop():
                try:
                    while not stop_event.is_set():
                        try:
                            self.mine_one_block(miner_address, threads=mining_threads,
                                                stop_event=stop_event,
                                                coinbase_style=coinbase_style,
                                                device=device,
                                                gpu_index=gpu_index)
                        except CycError as e:
                            # GPU 不可用/worker 连续死亡等硬错误：停挖并把
                            # 原因显示到界面，不无限重试、不降级冒充。
                            self.mine_stats['error'] = str(e)
                            self.log('挖矿停止: ' + str(e))
                            break
                        except Exception:
                            traceback.print_exc()
                            self.mine_stats['error'] = 'mining error: ' + traceback.format_exc().strip().splitlines()[-1]
                            self.log('挖矿异常: ' + traceback.format_exc())
                            time.sleep(1)
                finally:
                    with self.lock:
                        self._finish_mining_locked(session)
            thread = threading.Thread(target=loop, daemon=True)
            self._mine_thread = thread
            thread.start()
            return self._mining_snapshot_locked()

    def stop_mining(self):
        """两种模式都能停：发停止信号并等当前会话挖矿真正结束（worker 在
        mine_one_block 内随 stop_event 清理、收尾置位 done 事件）才返回
        stopped，无孤儿 worker、返回后不再出块。等待在锁外进行，避免与
        挖矿线程互锁；不 join Generate 调用线程（可能是 HTTP keep-alive
        处理线程，Generate 返回后仍活着，join 会假超时）。"""
        with self.lock:
            self._stop_epoch += 1
            session = self._mine_session
            self.mine_stop.set()
            done_event = self._mine_done_event
            current = threading.current_thread()
            is_miner_thread = current in (self._mine_thread,
                                          self._generate_thread)
            if self.mining_mode == 'stopped':
                self.mining = False
                self._sync_mine_stats_locked()
                return {**self._mining_snapshot_locked(), 'stopped': True}
            self._mine_stopping = True
        if not is_miner_thread and \
                not done_event.wait(timeout=self._MINE_JOIN_TIMEOUT):
            with self.lock:
                snap = self._mining_snapshot_locked()
            raise CycError(
                f"Mining did not stop within "
                f"{int(self._MINE_JOIN_TIMEOUT)}s "
                f"(mode={snap['mode']}); workers may still be exiting.")
        with self.lock:
            # 等待期间若已切换到新会话（如 Stop 后立刻 Generate），
            # 不误清新会话，只汇报当前真实状态。
            if self._mine_session == session and not is_miner_thread:
                self._finish_mining_locked(session)
            snap = self._mining_snapshot_locked()
            snap['stopped'] = snap['mode'] == 'stopped'
            return snap

    def live_hashrate(self):
        if self.mining and self._mine_started:
            elapsed = max(time.time() - self._mine_started, 0.001)
            attempts = self._mine_base_attempts + sum(self._mine_counts)
            if attempts:
                return int(attempts / elapsed)
        return self.mine_stats.get('last_hashrate', 0)

    def validate_chain(self):
        with self.lock:
            try:
                genesis = self.chain[0]
                if genesis['height'] != 0 or genesis['hash'] != self._block_hash(genesis):
                    return {'valid': False, 'height': self.height, 'error': '创世区块哈希错误'}
                if genesis['nbits'] != nbits_from_target(self.pow_limit_target):
                    return {'valid': False, 'height': self.height, 'error': '创世 nBits 错误'}
                for i in range(1, len(self.chain)):
                    self.validate_block(self.chain[i], self.chain[:i])
                return {'valid': True, 'height': self.height,
                        'blocks_checked': len(self.chain), 'issued_sat': self.issued_sat(),
                        'chainwork': format(self.tip.get('chainwork', 0), '064x')}
            except Exception as e:
                return {'valid': False, 'height': self.height, 'error': str(e)}

    # ---------- P2P ----------
    def start_p2p(self):
        self.p2p_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.p2p_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.p2p_sock.bind(('0.0.0.0', self.p2pport))
        self.p2p_sock.listen(16)
        threading.Thread(target=self._p2p_accept_loop, daemon=True).start()
        # 种子/已知节点自动连接管理器（后台退避重试，不阻塞启动）
        if self._connect_thread is None:
            self._connect_stop.clear()
            self._connect_thread = threading.Thread(
                target=self._connect_loop, daemon=True)
            self._connect_thread.start()

    # ---------- 地址簿 / 自动连接 ----------
    @staticmethod
    def _valid_hostport(hostport):
        if not isinstance(hostport, str) or ':' not in hostport:
            return False
        host, _, port = hostport.rpartition(':')
        if not host or len(host) > 255 or any(c.isspace() for c in host):
            return False
        try:
            return 1 <= int(port) <= 65535
        except ValueError:
            return False

    def _remember_peer(self, hostport):
        """把可达/学到的节点地址存入 peers.dat（去重、封顶）。"""
        if not self._valid_hostport(hostport):
            return False
        host = hostport.rpartition(':')[0]
        if self._is_banned(host):
            return False
        with self.lock:
            if hostport in self.known_peers:
                return False
            self.known_peers.append(hostport)
            del self.known_peers[:-MAX_KNOWN_PEERS]
            self._save_json_file(self._path('peers.dat'), self.known_peers)
        return True

    def _outbound_addrs(self):
        return {p['addr'] for p in list(self.peers)
                if p.get('direction') == 'outbound'}

    def _connect_loop(self):
        """保持与种子/已知节点的连接：断开或连不上都退避重试。

        退避 5s 起步、每次翻倍、上限 300s，种子不可达时节点照常运行。
        出站连接总数封顶 MAX_OUTBOUND_PEERS。
        """
        while not self._connect_stop.is_set():
            try:
                outbound = self._outbound_addrs()
                candidates = []
                for hp in list(self.seed_nodes) + list(self.known_peers):
                    if hp not in candidates:
                        candidates.append(hp)
                now = time.time()
                for hp in candidates:
                    if self._connect_stop.is_set():
                        break
                    if len(self._outbound_addrs()) >= MAX_OUTBOUND_PEERS:
                        break
                    if hp in outbound or hp in self._dialing:
                        continue
                    if hp == f'127.0.0.1:{self.p2pport}':
                        continue  # 不连自己
                    retry_at, _fails = self._peer_backoff.get(hp, (0, 0))
                    if now < retry_at:
                        continue
                    self._dialing.add(hp)
                    threading.Thread(target=self._dial, args=(hp,),
                                     daemon=True).start()
            except Exception as e:
                self.log(f'自动连接管理器异常（已忽略）: {type(e).__name__}')
            self._maybe_fetch_seed_list()
            self._connect_stop.wait(2)

    def _maybe_fetch_seed_list(self):
        """0 连接持续够久才拉备用列表；有连接/未到退避时间都不拉。

        在连接管理器线程里只做判断，真正拉取放独立线程，不阻塞拨号。
        """
        if not self.dnsseed or self._connect_stop.is_set():
            return
        now = time.time()
        if len(list(self.peers)) > 0:
            self._zero_conn_since = None
            return
        if self._zero_conn_since is None:
            self._zero_conn_since = now
            return
        if now - self._zero_conn_since < self._seed_list_delay:
            return
        if self._seed_list_fetching or now < self._seed_list_next_at:
            return
        # 先占退避窗口再拉：成功失败都至少隔 _seed_list_retry 才重试，
        # 且重试时仍须满足 0 连接持续条件，绝不刷屏/狂打。
        self._seed_list_fetching = True
        self._seed_list_next_at = now + self._seed_list_retry
        threading.Thread(target=self._fetch_seed_list, daemon=True).start()

    def _fetch_seed_list(self):
        """HTTPS 拉 seeds.txt 学地址进 peers.dat，连接管理器随后逐个拨号。

        安全：证书校验不关闭（默认 context）；ProxyHandler({}) 直连，
        代理环境变量不影响；重定向只许同协议（https 不许降级 http）；
        响应封顶 SEED_LIST_MAX_BYTES，条目经 parse_seed_list 严格校验
        封顶 50 条；学到的只是地址，区块仍走全部共识校验。
        失败只记一行日志静默退避，不崩、不重试风暴。
        """
        try:
            import ssl
            import urllib.error
            import urllib.request
            self._seed_list_fetches += 1
            scheme = urlparse(self._seed_list_url).scheme

            class _SameSchemeRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    if urlparse(newurl).scheme != scheme:
                        raise urllib.error.URLError(
                            '备用列表重定向协议降级，已拒绝')
                    return super().redirect_request(
                        req, fp, code, msg, headers, newurl)

            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),   # 直连，忽略代理环境变量
                urllib.request.HTTPSHandler(
                    context=ssl.create_default_context()),  # 证书校验开
                _SameSchemeRedirect())
            req = urllib.request.Request(
                self._seed_list_url,
                headers={'User-Agent': USER_AGENT, 'Accept': 'text/plain'})
            with opener.open(req, timeout=SEED_LIST_TIMEOUT) as resp:
                raw = resp.read(SEED_LIST_MAX_BYTES + 1)
            if len(raw) > SEED_LIST_MAX_BYTES:
                self.log('备用节点列表超大小上限，整表拒绝')
                return
            entries = parse_seed_list(raw.decode('utf-8', errors='replace'))
            learned = 0
            for hp in entries:
                if hp == f'127.0.0.1:{self.p2pport}':
                    continue  # 不学自己
                if self._remember_peer(hp):
                    learned += 1
            self.log(f'备用节点列表已拉取：有效 {len(entries)} 条，'
                     f'新学 {learned} 条进地址簿')
        except Exception as e:
            self.log(f'备用节点列表拉取失败（静默退避）: {type(e).__name__}')
        finally:
            self._seed_list_fetching = False

    def _dial(self, hostport):
        try:
            self.add_node(hostport)
            self._peer_backoff.pop(hostport, None)
        except Exception:
            _at, fails = self._peer_backoff.get(hostport, (0, 0))
            fails += 1
            delay = min(300, 5 * (2 ** min(fails - 1, 6)))
            self._peer_backoff[hostport] = (time.time() + delay, fails)
        finally:
            self._dialing.discard(hostport)

    def _is_banned(self, host):
        return any(b.get('address') == host for b in self.banlist)

    def _p2p_accept_loop(self):
        while True:
            try:
                conn, addr = self.p2p_sock.accept()
            except Exception:
                return
            if self._is_banned(addr[0]):
                conn.close(); continue
            peer = self._register_peer(conn, f'{addr[0]}:{addr[1]}', 'inbound')
            self._send_version(peer)
            threading.Thread(target=self._peer_reader, args=(peer,), daemon=True).start()

    def _send_version(self, peer):
        self._send(peer, {'command': 'version', 'height': self.height,
                          'besthash': self.tip['hash'],
                          'chainwork': format(self.tip.get('chainwork', 0), 'x'),
                          'port': self.p2pport, 'agent': USER_AGENT})

    def _register_peer(self, conn, addr, direction):
        peer = {'sock': conn, 'addr': addr, 'direction': direction, 'height': None,
                'chainwork': None, 'since': int(time.time()),
                'send_lock': threading.Lock()}
        with self.lock:
            self.peers.append(peer)
        return peer

    def _send(self, peer, msg):
        try:
            with peer['send_lock']:
                peer['sock'].sendall((json.dumps(msg, ensure_ascii=False) + '\n').encode())
            return True
        except Exception:
            return False

    def broadcast(self, msg, exclude=None):
        for peer in list(self.peers):
            if peer is not exclude:
                self._send(peer, msg)

    def add_node(self, hostport):
        if ':' not in hostport:
            raise CycError('节点地址格式应为 IP:端口，如 192.168.1.10:28333')
        host, port = hostport.rsplit(':', 1)
        if self._is_banned(host):
            raise CycError('该地址已被封禁（banlist）')
        conn = socket.create_connection((host, int(port)), timeout=8)
        peer = self._register_peer(conn, hostport, 'outbound')
        self._remember_peer(hostport)
        self._send_version(peer)
        threading.Thread(target=self._peer_reader, args=(peer,), daemon=True).start()
        return {'connected': hostport}

    def _peer_reader(self, peer):
        buf = b''
        try:
            while True:
                data = peer['sock'].recv(262144)
                if not data:
                    break
                buf += data
                if len(buf) > 64 * 1024 * 1024:
                    break  # 畸形超大消息，断开不崩
                while b'\n' in buf:
                    line, buf = buf.split(b'\n', 1)
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line.decode())
                        if isinstance(msg, dict):
                            self._handle_peer_msg(peer, msg)
                    except Exception as e:
                        self.log(f'P2P 畸形消息已忽略: {type(e).__name__}')
        except Exception:
            pass
        finally:
            with self.lock:
                if peer in self.peers:
                    self.peers.remove(peer)
            try:
                peer['sock'].close()
            except Exception:
                pass
            if peer.get('direction') == 'outbound':
                # 断开后等 5 秒再由连接管理器重连，避免狂打
                self._peer_backoff[peer['addr']] = (time.time() + 5, 1)

    def _locator(self):
        hashes, step, height = [], 1, self.height
        while height >= 0:
            hashes.append(self.chain[height]['hash'])
            if height == 0:
                break
            height = max(0, height - step)
            step *= 2
        return hashes

    def _handle_peer_msg(self, peer, msg):
        cmd = msg.get('command')
        if cmd == 'version':
            peer['height'] = msg.get('height')
            peer['chainwork'] = msg.get('chainwork')
            # 握手带监听端口：记下对方可回连地址，存入地址簿
            try:
                listen_port = int(msg.get('port') or 0)
            except (TypeError, ValueError):
                listen_port = 0
            if 1 <= listen_port <= 65535:
                peer_host = peer['addr'].rpartition(':')[0]
                peer['listen_addr'] = f'{peer_host}:{listen_port}'
                self._remember_peer(peer['listen_addr'])
            self._send(peer, {'command': 'verack', 'height': self.height,
                              'besthash': self.tip['hash'],
                              'chainwork': format(self.tip.get('chainwork', 0), 'x')})
            self._send(peer, {'command': 'getaddr'})
            if msg.get('besthash') != self.tip['hash']:
                # 链尖不同（对方更高或分叉）：用 locator 请求分叉段
                self._send(peer, {'command': 'getblocks', 'locator': self._locator(),
                                  'from_height': self.height + 1})
        elif cmd == 'verack':
            peer['height'] = msg.get('height')
            peer['chainwork'] = msg.get('chainwork')
            if msg.get('besthash') and msg['besthash'] != self.tip['hash']:
                self._send(peer, {'command': 'getblocks', 'locator': self._locator(),
                                  'from_height': self.height + 1})
        elif cmd == 'getblocks':
            locator = msg.get('locator') or []
            start_height = None
            for h in locator:
                if h in self.main_hashes:
                    start_height = self.blocks[h]['height'] + 1
                    break
            if start_height is None:
                start_height = max(1, int(msg.get('from_height', 1)))
            for block in self.chain:
                if block['height'] >= start_height:
                    self._send(peer, {'command': 'block', 'block': block})
            self._send(peer, {'command': 'synced', 'height': self.height,
                              'besthash': self.tip['hash']})
        elif cmd == 'block':
            block = msg.get('block') or {}
            if not isinstance(block, dict) or 'hash' not in block:
                return
            peer['height'] = max(peer.get('height') or 0, block.get('height', 0))
            try:
                result = self.accept_block(block, broadcast=False)
                if result == 'main':
                    self.broadcast({'command': 'inv', 'type': 'block',
                                    'hash': block['hash'], 'height': block['height']},
                                   exclude=peer)
            except Exception as e:
                self.log(f'P2P 区块拒绝 {str(block.get("hash"))[:16]}: {e}')
        elif cmd == 'inv':
            if msg.get('type') == 'block' and msg.get('hash') not in self.blocks \
                    and msg.get('hash') not in self.orphans:
                self._send(peer, {'command': 'getdata', 'type': 'block',
                                  'hash': msg['hash']})
            elif msg.get('type') == 'tx' \
                    and not any(t['txid'] == msg.get('hash') for t in self.mempool):
                self._send(peer, {'command': 'getdata', 'type': 'tx', 'hash': msg['hash']})
        elif cmd == 'getdata':
            if msg.get('type') == 'block' and msg.get('hash') in self.blocks:
                self._send(peer, {'command': 'block', 'block': self.blocks[msg['hash']]})
            elif msg.get('type') == 'tx':
                for t in self.mempool:
                    if t['txid'] == msg.get('hash'):
                        self._send(peer, {'command': 'tx', 'tx': t})
        elif cmd == 'tx':
            try:
                self.accept_tx(msg['tx'], broadcast=False)
                self.broadcast({'command': 'inv', 'type': 'tx',
                                'hash': msg['tx']['txid']}, exclude=peer)
            except Exception:
                pass
        elif cmd == 'getaddr':
            # 回种子 + 地址簿 + 当前已连节点的监听地址（封顶，防刷爆）
            addrs = []
            sources = list(self.seed_nodes) + list(self.known_peers) + \
                [p.get('listen_addr') for p in list(self.peers)]
            for hp in sources:
                if hp and hp not in addrs and self._valid_hostport(hp):
                    addrs.append(hp)
                if len(addrs) >= MAX_ADDR_PER_MSG:
                    break
            self._send(peer, {'command': 'addr', 'addrs': addrs})
        elif cmd == 'addr':
            # 学到地址存入 peers.dat，连接管理器按上限自动拨号
            learned = msg.get('addrs')
            if isinstance(learned, list):
                for hp in learned[:MAX_ADDR_PER_MSG]:
                    if isinstance(hp, str) \
                            and hp != f'127.0.0.1:{self.p2pport}':
                        self._remember_peer(hp)
        elif cmd == 'ping':
            self._send(peer, {'command': 'pong', 'height': self.height})
        elif cmd == 'synced':
            peer['height'] = msg.get('height')

    def peer_info(self):
        return [{'addr': p['addr'], 'direction': p['direction'], 'height': p['height'],
                 'connected_since': p['since']} for p in list(self.peers)]

    # ---------- 状态 / 查询 ----------
    def state(self):
        with self.lock:
            bal = self.balances()
            target = self.current_target()
            difficulty = self.current_difficulty()
            hashrate = self.live_hashrate()
            expected_hashes = int(difficulty * (1 << 32))
            est_seconds = expected_hashes / hashrate if hashrate else None
            next_retarget = ((self.height // RETARGET_INTERVAL) + 1) * RETARGET_INTERVAL
            main_set = set(self.main_hashes)
            fork_blocks = [self.block_summary(b) for b in
                           sorted(self.blocks.values(), key=lambda x: -x['height'])
                           if b['hash'] not in main_set][:20]
            self._sync_mine_stats_locked()
            return {
                'version': VERSION,
                # mode = 当前挖矿模式 stopped/continuous/generate；
                # 原链说明挪到 chain_mode，避免与挖矿模式同名混淆。
                'mode': self.mining_mode,
                'mining_mode': self.mining_mode,
                'chain_mode': '本地测试（中本聪原版规则，无真实价值，不能公开售卖）',
                'generate_done': self.generate_done,
                'generate_target': self.generate_target,
                'generate_remaining': max(0, self.generate_target
                                          - self.generate_done),
                'generate_start_height': self.generate_start_height,
                'height': self.height, 'best_hash': self.tip['hash'],
                'chainwork': format(self.tip.get('chainwork', 0), '064x'),
                'issued_sat': self.issued_sat(), 'max_supply_sat': MAX_SUPPLY_SAT,
                'subsidy_sat': subsidy_sat(self.height + 1),
                'next_halving_height': ((self.height // HALVING_INTERVAL) + 1) * HALVING_INTERVAL,
                'difficulty': difficulty,
                'nbits': format(self.expected_nbits(self.height+1), '#010x'),
                'target': format(target, '064x'),
                'expected_hashes': expected_hashes,
                'estimated_block_seconds': est_seconds,
                'target_spacing_seconds': TARGET_SPACING,
                'next_retarget_height': next_retarget,
                'blocks_to_retarget': next_retarget - self.height,
                'maturity': COINBASE_MATURITY,
                'mempool_count': len(self.mempool),
                'mempool_fees_sat': sum(t.get('fee_sat', 0) for t in self.mempool),
                'mining': self.mining, 'miner': self.mining_miner,
                'mining_threads': self.mining_threads,
                'mining_device': self.mining_device,
                'mining_gpu_name': self.mining_gpu_name,
                'cpu_count': cpu_count(),
                'gpu': self.gpu_info(),
                'mine_stats': {**self.mine_stats, 'live_hashrate': hashrate,
                               'live_attempts': self.mine_stats['attempts'] + (
                                   self._mine_base_attempts + sum(self._mine_counts)
                                   if self.mining else 0),
                               'live_gpu_attempts': self.mine_stats['gpu_attempts'] + (
                                   self._mine_gpu_base_attempts
                                   + (self._mine_counts[self._mine_gpu_slot]
                                      if self._mine_gpu_slot is not None
                                      and self._mine_gpu_slot < len(self._mine_counts)
                                      else 0)
                                   if self.mining else 0)},
                'balance': bal, 'peers': self.peer_info(),
                'rpc_port': self.rpcport, 'p2p_port': self.p2pport, 'lan': self.lan,
                'fee_rate_tiers_sat_byte': FEE_RATE_TIERS,
                'wallet': {'name': self.wallet_name, 'encrypted': False,
                           'keypool_size': len(self.wallet.get('keypool', [])),
                           'wallet_path': self._wallet_path()},
                'addresses': [{'address': e['address'], 'label': e.get('label', ''),
                               'type': e.get('type'),
                               'change': bool(e.get('change')),
                               'balance': self.balances(e['address'])}
                              for e in self.wallet['addresses']],
                'recent_blocks': [self.block_summary(b) for b in reversed(self.chain[-20:])],
                'fork_blocks': fork_blocks,
                'chain_tips': self.chain_tips(),
                'orphan_count': len(self.orphans),
                'mempool': [{'txid': t['txid'], 'fee_sat': t.get('fee_sat', 0),
                             'size': tx_size(t),
                             'fee_rate_sat_byte': round(self.tx_fee_rate(t), 3),
                             'inputs': len(t['inputs']), 'outputs': t['outputs']}
                            for t in sorted(self.mempool,
                                            key=lambda x: -self.tx_fee_rate(x))],
                'transactions': self.wallet_transactions()[:50],
                'utxos': self.list_unspent(),
                'datadir': self.datadir,
                'uptime_seconds': int(time.time()) - self.started_at,
            }

    def block_summary(self, b):
        return {'height': b['height'], 'hash': b['hash'], 'prev_hash': b['prev_hash'],
                'timestamp': b['timestamp'], 'nbits': format(b['nbits'], '#010x'),
                'difficulty': self.pow_limit_target / target_from_nbits(b['nbits']),
                'nonce': b['nonce'], 'miner_address': b['miner_address'],
                'subsidy_sat': b['subsidy_sat'], 'fees_sat': b['fees_sat'],
                'reward_sat': b['subsidy_sat'] + b['fees_sat'],
                'tx_count': len(b['txs']), 'merkle_root': b['merkle_root'],
                'size': self.block_size_of(b),
                'chainwork': format(b.get('chainwork', 0), '064x'),
                'in_main_chain': b['hash'] in set(self.main_hashes),
                'confirmations': self.height - b['height'] + 1
                if b['hash'] in set(self.main_hashes) else 0}

    def list_blocks(self, page=0, per_page=20):
        """Block Explorer 分页：page 0 = 最新一页，向旧翻直到创世块 #0。"""
        with self.lock:
            try:
                page = int(page)
            except (TypeError, ValueError):
                raise CycError('page 必须是整数')
            try:
                per_page = int(per_page)
            except (TypeError, ValueError):
                raise CycError('per_page 必须是整数')
            per_page = max(1, min(per_page, 100))
            total = len(self.chain)  # 含创世块，高度 0..height
            total_pages = max(1, (total + per_page - 1) // per_page)
            page = max(0, min(page, total_pages - 1))
            end = total - page * per_page          # 切片右端（不含）
            start = max(0, end - per_page)         # 切片左端（含）
            blocks = [self.block_summary(b)
                      for b in reversed(self.chain[start:end])]
            return {'blocks': blocks, 'page': page, 'per_page': per_page,
                    'total_blocks': total, 'height': self.height,
                    'total_pages': total_pages,
                    'from_height': blocks[0]['height'] if blocks else None,
                    'to_height': blocks[-1]['height'] if blocks else None,
                    'has_newer': page > 0,
                    'has_older': page < total_pages - 1}

    def _tx_detail(self, tx, block=None, earlier_txs=None):
        """一笔交易的明细：发送方（输入来源地址/金额）、接收方、手续费。"""
        coinbase = bool(tx.get('coinbase'))
        inputs_detail = []
        total_in = 0
        for inp in tx.get('inputs', []):
            if inp.get('coinbase') is not None:
                inputs_detail.append({'coinbase': True, 'address': None,
                                      'amount_sat': None})
                continue
            prev = None
            if earlier_txs and inp.get('txid') in earlier_txs:
                prev = earlier_txs[inp['txid']]
            else:
                for b in self.chain:
                    for t in b['txs']:
                        if t['txid'] == inp.get('txid'):
                            prev = t
                            break
                    if prev is not None:
                        break
            addr = amount = None
            if prev is not None and 0 <= int(inp.get('vout', -1)) < len(prev['outputs']):
                out = prev['outputs'][int(inp['vout'])]
                addr, amount = out.get('address'), out.get('amount_sat')
                total_in += amount or 0
            inputs_detail.append({'coinbase': False, 'txid': inp.get('txid'),
                                  'vout': inp.get('vout'), 'address': addr,
                                  'amount_sat': amount})
        outputs_detail = [{'address': o.get('address'),
                           'amount_sat': o.get('amount_sat'),
                           'type': o.get('type')}
                          for o in tx.get('outputs', [])]
        total_out = sum(o['amount_sat'] or 0 for o in outputs_detail)
        fee = tx.get('fee_sat')
        if fee is None and not coinbase and total_in:
            fee = total_in - total_out
        return {'txid': tx.get('txid'), 'coinbase': coinbase,
                'fee_sat': fee or 0, 'size': tx.get('size') or tx_size(tx),
                'inputs': inputs_detail, 'outputs': outputs_detail,
                'total_in_sat': None if coinbase else total_in,
                'total_out_sat': total_out,
                'height': block['height'] if block else tx.get('height')}

    def get_block(self, key):
        with self.lock:
            block = None
            if str(key).isdigit() and int(key) <= self.height:
                block = self.chain[int(key)]
            elif key in self.blocks:
                block = self.blocks[key]
            if not block:
                raise CycError('找不到这个区块')
            earlier = {}
            details = []
            for tx in block['txs']:
                details.append(self._tx_detail(tx, block, earlier))
                earlier[tx['txid']] = tx
            return {**self.block_summary(block), 'txs': block['txs'],
                    'tx_details': details}

    def search(self, q):
        q = (q or '').strip()
        with self.lock:
            if q.isdigit() and int(q) <= self.height:
                return {'type': 'block', 'block': self.get_block(q)}
            if q in self.blocks:
                return {'type': 'block', 'block': self.get_block(q)}
            for b in self.blocks.values():
                for tx in b['txs']:
                    if tx['txid'] == q:
                        in_main = b['hash'] in set(self.main_hashes)
                        return {'type': 'tx', 'tx': tx, 'height': b['height'],
                                'in_main_chain': in_main,
                                'confirmations': self.height-b['height']+1 if in_main else 0}
            for tx in self.mempool:
                if tx['txid'] == q:
                    return {'type': 'tx', 'tx': tx, 'height': None, 'confirmations': 0}
            if validate_address(q):
                txs = []
                for b in self.chain:
                    for tx in b['txs']:
                        if any(o.get('address') == q for o in tx['outputs']):
                            txs.append({'txid': tx['txid'], 'height': b['height'],
                                        'confirmations': self.height-b['height']+1,
                                        'received_sat': sum(o['amount_sat'] for o in tx['outputs']
                                                            if o.get('address') == q)})
                return {'type': 'address', 'address': q, 'address_type': 'p2pkh',
                        'balance': self.balances(q) if self.wallet_entry(q) else None,
                        'received': txs}
            raise CycError('没找到：可搜区块高度、区块哈希、交易ID、CYC地址')

    # ---------- RPC ----------
    def rpc(self, method, params):
        params = params or []
        def arg(i, default=None):
            return params[i] if i < len(params) else default
        if method == 'getblockcount':
            return self.height
        if method == 'getbestblockhash':
            return self.tip['hash']
        if method == 'getblockhash':
            h = int(arg(0))
            if h < 0 or h > self.height:
                raise CycError('区块高度越界')
            return self.chain[h]['hash']
        if method == 'getblock':
            return self.get_block(arg(0))
        if method == 'listblocks':
            return self.list_blocks(arg(0, 0), arg(1, 20))
        if method == 'getchaintips':
            return self.chain_tips()
        if method == 'getdifficulty':
            return self.current_difficulty()
        if method == 'getbalance':
            return self.balances()['total_sat'] / SAT
        if method == 'getwalletinfo':
            return {'walletname': self.wallet_name, 'balance': self.balances(),
                    'addresses': len(self.wallet['addresses']),
                    'keypoolsize': len(self.wallet.get('keypool', [])),
                    'encrypted': False, 'datadir': self.datadir}
        if method == 'getnewaddress':
            return self.new_address(str(arg(0, '') or ''))
        if method == 'listaddresses':
            return [{'address': e['address'], 'label': e.get('label', ''),
                     'type': e.get('type'),
                     'change': bool(e.get('change'))} for e in self.wallet['addresses']]
        if method == 'setlabel':
            e = self.wallet_entry(arg(0))
            if not e:
                raise CycError('钱包里没有这个地址')
            e['label'] = str(arg(1, ''))
            self._save_wallet()
            return {'ok': True}
        if method == 'sendtoaddress':
            # 第三参数为费率 sat/字节
            amount_sat = int(round(float(arg(1)) * SAT))
            fee_rate = float(arg(2, FEE_RATE_TIERS['standard']))
            tx = self.create_and_send(arg(0), amount_sat, fee_rate)
            return tx['txid']
        if method == 'estimatesmartfee':
            return {'feerate_sat_byte': FEE_RATE_TIERS, 'blocks': int(arg(0, 6))}
            return self.bump_fee(str(arg(0)), float(arg(1, FEE_RATE_TIERS['fast'])))
        if method == 'sendrawtransaction':
            tx = arg(0)
            if isinstance(tx, str):
                # 支持原始交易 hex（同比特币）
                try:
                    tx = deserialize_tx(bytes.fromhex(tx))
                    # fee 需由输入输出算出
                    view = self.mempool_view_utxos()
                    total_in = sum(view[f"{i['txid']}:{i['vout']}"]['amount_sat']
                                   for i in tx['inputs'])
                    tx['fee_sat'] = total_in - sum(o['amount_sat'] for o in tx['outputs'])
                    tx['timestamp'] = int(time.time())
                    tx['coinbase'] = False
                except CycError:
                    raise
                except Exception:
                    tx = json.loads(tx)
            txid, replaced = self.accept_tx(tx)
            return txid
        if method == 'decoderawtransaction':
            tx = deserialize_tx(bytes.fromhex(str(arg(0))))
            return {**tx, 'size': tx_size(tx)}
        if method == 'generatetoaddress':
            n = int(arg(0)); addr = arg(1)
            if not addr:
                visible = [e for e in self.wallet['addresses'] if not e.get('change')]
                addr = visible[0]['address']
            return self.generate_to_address(n, addr, threads=int(arg(2, 1)), coinbase_style=str(arg(3, 'p2pkh') or 'p2pkh'), device=str(arg(4, 'cpu') or 'cpu'), gpu_index=int(arg(5, 0) or 0))
        if method == 'startmining':
            return self.start_mining(arg(0), threads=int(arg(1, 1)), coinbase_style=str(arg(2, 'p2pkh') or 'p2pkh'), device=str(arg(3, 'cpu') or 'cpu'), gpu_index=int(arg(4, 0) or 0))
        if method == 'stopmining':
            return self.stop_mining()
        if method == 'getmininginfo':
            s = self.state()
            return {'blocks': self.height, 'difficulty': s['difficulty'],
                    'nbits': s['nbits'], 'target': s['target'],
                    'networkhashps': s['mine_stats']['live_hashrate'],
                    'expected_hashes': s['expected_hashes'],
                    'estimated_block_seconds': s['estimated_block_seconds'],
                    'next_retarget_height': s['next_retarget_height'],
                    'mining': self.mining, 'miner': self.mining_miner,
                    'mode': s['mode'], 'mining_mode': s['mining_mode'],
                    'generate_done': s['generate_done'],
                    'generate_target': s['generate_target'],
                    'generate_remaining': s['generate_remaining'],
                    'threads': self.mining_threads,
                    'device': self.mining_device,
                    'gpu_name': self.mining_gpu_name,
                    'gpu': s['gpu'],
                    'gpu_attempts': s['mine_stats']['live_gpu_attempts'],
                    'chainwork': s['chainwork']}
        if method == 'setdifficulty':
            raise CycError('严格比特币参数：难度由 2016 块重定规则决定，不能手动设置')
        if method == 'dumpprivkey':
            return self.dump_wif(arg(0))
        if method == 'importprivkey':
            return self.import_wif(arg(0), str(arg(1, '导入') or '导入'))
            return self.lock_wallet()
        if method == 'validateaddress':
            return {'isvalid': validate_address(str(arg(0, ''))),
                    'type': 'p2pkh' if validate_address(str(arg(0, ''))) else None,
                    'ismine': bool(self.wallet_entry(str(arg(0, ''))))}
        if method == 'listunspent':
            return self.list_unspent()
        if method == 'listtransactions':
            return self.wallet_transactions()[:int(arg(0, 50))]
        if method == 'getmempoolinfo':
            return {'size': len(self.mempool),
                    'fees_sat': sum(t.get('fee_sat', 0) for t in self.mempool),
                    'txids': [t['txid'] for t in self.mempool]}
        if method == 'getrawmempool':
            if arg(0):
                return {t['txid']: {'fee_sat': t.get('fee_sat', 0),
                                    'size': tx_size(t),
                                    'fee_rate_sat_byte': round(self.tx_fee_rate(t), 3)}
                        for t in self.mempool}
            return [t['txid'] for t in self.mempool]
        if method == 'addnode':
            return self.add_node(str(arg(0)))
        if method == 'getpeerinfo':
            return self.peer_info()
        if method == 'getconnectioncount':
            return len(self.peers)
        if method == 'setban':
            addr = str(arg(0))
            if not self._is_banned(addr):
                self.banlist.append({'address': addr, 'created_at': int(time.time())})
                self._save_json_file(self._path('banlist.json'), self.banlist)
            return {'banned': addr}
        if method == 'listbanned':
            return self.banlist
        if method == 'clearbanned':
            self.banlist = []
            self._save_json_file(self._path('banlist.json'), self.banlist)
            return {'ok': True}
        if method == 'getinfo':
            s = self.state()
            return {'version': VERSION, 'blocks': s['height'], 'best_hash': s['best_hash'],
                    'difficulty': s['difficulty'], 'chainwork': s['chainwork'],
                    'mempool_count': s['mempool_count'], 'mining': s['mining'],
                    'connections': len(self.peers), 'rpc_port': self.rpcport,
                    'p2p_port': self.p2pport, 'uptime_seconds': s['uptime_seconds']}
        if method == 'getnetworkinfo':
            return {'version': VERSION, 'subversion': USER_AGENT,
                    'connections': len(self.peers), 'localaddresses': []}
        if method == 'getblockchaininfo':
            s = self.state()
            return {'chain': 'cyc-local', 'blocks': s['height'], 'headers': s['height'],
                    'bestblockhash': s['best_hash'], 'difficulty': s['difficulty'],
                    'chainwork': s['chainwork'], 'mediantime': self.median_time_past(),
                    'initialblockdownload': False}
        if method == 'validatechain':
            return self.validate_chain()
        if method == 'backupwallet':
            return {'warning': 'wallet.dat 备份含全部私钥，只能存本机，切勿发送给任何人；丢了备份币就没了（无助记词恢复）',
                    'wallet_file': 'wallet.dat', 'wallet': self.wallet}
        if method == 'keypoolrefill':
            with self.lock:
                self._topup_keypool(); self._save_wallet()
            return {'keypoolsize': len(self.wallet.get('keypool', []))}
        if method == 'help':
            return ['getblockcount','getbestblockhash','getblockhash','getblock',
                    'getchaintips','getdifficulty','getbalance','getwalletinfo',
                    'getnewaddress','listaddresses','setlabel','sendtoaddress',
                    'estimatesmartfee','sendrawtransaction','decoderawtransaction',
                    'generatetoaddress','startmining','stopmining','getmininginfo',
                    'dumpprivkey','importprivkey','validateaddress','listunspent',
                    'listtransactions','keypoolrefill',
                    'getmempoolinfo','getrawmempool','addnode','getpeerinfo',
                    'getconnectioncount','setban','listbanned','clearbanned','getinfo',
                    'getnetworkinfo','getblockchaininfo','validatechain','backupwallet',
                    'stop']
        if method == 'stop':
            threading.Thread(target=self.shutdown, daemon=True).start()
            return 'CYC 节点正在停止'
        raise CycError('未知 RPC 命令：' + str(method) + '（输入 help 看命令列表）')

    def shutdown(self):
        time.sleep(0.3)
        # stop_mining 会等挖矿线程退出，等待期间不能持有 lock，
        # 否则挖矿线程收尾拿不到锁而互等到超时。
        try:
            self.stop_mining()
        except Exception as e:
            self.log('停止挖矿超时，继续关机: ' + str(e))
        with self.lock:
            self._save_all()
            self.log('CYC Core 已停止，数据已保存')
        if self.httpd:
            self.httpd.shutdown()
        os._exit(0)

# ---------- HTTP / Web UI ----------
HERE = os.path.dirname(os.path.realpath(os.path.abspath(__file__)))

def _file_candidates(name):
    # 覆盖全部启动布局：.app/Contents/MacOS、lib/cyc、bin、源码目录、
    # 旧文件夹合并解压（MacOS 里缺文件时回退到包根 lib/cyc）
    roots = [HERE,
             os.path.join(HERE, '..', 'Resources'),
             os.path.join(HERE, '..', '..', '..', 'lib', 'cyc'),
             os.path.join(HERE, '..', '..', 'lib', 'cyc'),
             os.path.join(HERE, '..', 'lib', 'cyc'),
             os.path.join(HERE, '..', '..', '..'),
             os.path.join(HERE, '..', '..'),
             os.path.join(HERE, '..')]
    argv0 = os.path.dirname(os.path.realpath(os.path.abspath(sys.argv[0]))) \
        if sys.argv and sys.argv[0] else ''
    if argv0:
        roots += [argv0, os.path.join(argv0, '..', 'lib', 'cyc'),
                  os.path.join(argv0, '..', '..', '..', 'lib', 'cyc')]
    seen, out = set(), []
    for r in roots:
        p = os.path.normpath(os.path.join(r, name))
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out

def _find_file(name):
    for cand in _file_candidates(name):
        if os.path.isfile(cand):
            return cand
    return None

def make_handler(node):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        def log_message(self, *args):
            pass
        def _is_loopback(self):
            return self.client_address[0] in ('127.0.0.1', '::1')
        def _require_local(self, what):
            if not self._is_loopback():
                raise CycError(f'{what}只能在本机操作，局域网访问已拒绝')
        def _send(self, code, body, ctype='application/json; charset=utf-8'):
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False).encode()
            elif isinstance(body, str):
                body = body.encode()
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)
        def _read_json(self):
            length = int(self.headers.get('Content-Length') or 0)
            raw = self.rfile.read(length) if length else b'{}'
            return json.loads(raw.decode() or '{}')
        def do_GET(self):
            parsed = urlparse(self.path)
            try:
                if parsed.path in ('/', '/index.html'):
                    ui = _find_file('ui.html')
                    if ui:
                        with open(ui, 'rb') as f:
                            self._send(200, f.read(), 'text/html; charset=utf-8')
                    else:
                        searched = '<br>'.join(_file_candidates('ui.html'))
                        self._send(500,
                            '<h1>CYC Core 界面文件缺失</h1>'
                            '<p>节点在运行，但找不到界面文件 <b>ui.html</b>，'
                            '所以打不开钱包界面。这通常是解压时和旧文件夹合并、'
                            '或旧节点进程还占着端口导致的。</p>'
                            '<p><b>怎么恢复：</b></p><ol>'
                            '<li>打开「活动监视器」，搜索 Python，选中后点 ✕ 退出'
                            '（把旧节点停掉）</li>'
                            '<li>把桌面上解压出来的 CYC 文件夹整个删掉，'
                            '不要和旧文件夹合并</li>'
                            '<li>重新双击 zip 解压，再打开里面的 CYC-Qt</li></ol>'
                            '<p>钱包和链数据不在这个文件夹里，删掉不会丢币。</p>'
                            f'<p style="color:#888;font-size:12px">已查找路径：<br>{searched}</p>',
                            'text/html; charset=utf-8')
                elif parsed.path == '/icon.png':
                    icon = _find_file('cyc-coin.png') or _find_file('cyc-icon.png')
                    if icon:
                        with open(icon, 'rb') as f:
                            self._send(200, f.read(), 'image/png')
                    else:
                        self._send(404, {'error': 'icon not found'})
                elif parsed.path == '/api/state':
                    self._send(200, node.state())
                elif parsed.path == '/api/blocks':
                    q = parse_qs(parsed.query)
                    self._send(200, node.list_blocks(
                        (q.get('page') or ['0'])[0],
                        (q.get('per_page') or ['20'])[0]))
                elif parsed.path == '/api/block':
                    q = parse_qs(parsed.query)
                    self._send(200, node.get_block((q.get('key') or [''])[0]))
                elif parsed.path == '/api/search':
                    q = parse_qs(parsed.query)
                    self._send(200, node.search((q.get('q') or [''])[0]))
                elif parsed.path == '/api/backup':
                    self._require_local('钱包备份')
                    body = json.dumps(node.wallet, ensure_ascii=False, indent=2)
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Disposition',
                                     'attachment; filename="wallet.dat"')
                    self.send_header('Content-Length', str(len(body.encode())))
                    self.end_headers()
                    self.wfile.write(body.encode())
                else:
                    self._send(404, {'error': 'not found'})
            except Exception as e:
                self._send(400, {'error': str(e)})
        def do_POST(self):
            parsed = urlparse(self.path)
            try:
                data = self._read_json()
                if parsed.path in ('/rpc', '/'):
                    auth = self.headers.get('Authorization', '')
                    ok = False
                    if auth.startswith('Basic '):
                        decoded = base64.b64decode(auth[6:]).decode(errors='ignore')
                        ok = decoded == '__cookie__:' + node.cookie_token
                    if not ok:
                        self._send(401, {'result': None,
                                         'error': {'message': 'RPC 鉴权失败（cookie 不对）'},
                                         'id': data.get('id')})
                        return
                    try:
                        result = node.rpc(data.get('method'), data.get('params') or [])
                        self._send(200, {'result': result, 'error': None, 'id': data.get('id')})
                    except Exception as e:
                        self._send(500, {'result': None, 'error': {'message': str(e)},
                                         'id': data.get('id')})
                    return
                if parsed.path.startswith('/api/'):
                    self._send(200, self._api(parsed.path[5:], data))
                    return
                self._send(404, {'error': 'not found'})
            except Exception as e:
                self._send(400, {'error': str(e)})
        def _api(self, action, data):
            if action == 'newaddress':
                return {'address': node.new_address(data.get('label', ''))}
            if action == 'setlabel':
                return node.rpc('setlabel', [data.get('address'), data.get('label', '')])
            if action == 'estimate':
                return node.estimate_send(data['to'],
                                          int(round(float(data['amount']) * SAT)),
                                          float(data.get('fee_rate', 5)),
                                          from_address=data.get('from') or None)
            if action == 'send':
                tx = node.create_and_send(
                    data['to'], int(round(float(data['amount']) * SAT)),
                    float(data.get('fee_rate', FEE_RATE_TIERS['standard'])),
                    from_address=data.get('from') or None)
                return {'txid': tx['txid'], 'fee_sat': tx['fee_sat'],
                        'estimate': tx['estimate']}
            if action == 'importwif':
                self._require_local('导入私钥')
                return {'address': node.import_wif(data['wif'], data.get('label', '导入'))}
            if action == 'dumpwif':
                self._require_local('查看私钥')
                if not data.get('confirm'):
                    raise CycError('查看私钥需先勾选确认')
                return {'wif': node.dump_wif(data['address']),
                        'warning': '私钥等于全部资产，切勿截图/发送给任何人'}
            if action == 'startmining':
                return node.start_mining(data.get('miner') or None,
                                         threads=int(data.get('threads', 1)),
                                         coinbase_style=data.get('coinbase_style', 'p2pkh'),
                                         device=data.get('device', 'cpu'),
                                         gpu_index=int(data.get('gpu_index', 0) or 0))
            if action == 'stopmining':
                return node.stop_mining()
            if action == 'generate':
                miner = data.get('miner') or node.state()['addresses'][0]['address']
                hashes = node.generate_to_address(int(data.get('n', 1)), miner,
                                                  threads=int(data.get('threads', 1)),
                                                  coinbase_style=data.get('coinbase_style', 'p2pkh'),
                                                  device=data.get('device', 'cpu'),
                                                  gpu_index=int(data.get('gpu_index', 0) or 0))
                with node.lock:
                    snap = node._mining_snapshot_locked()
                return {'hashes': hashes, 'height': node.height, **snap}
            if action == 'addnode':
                return node.add_node(data['node'])
            if action == 'validatechain':
                return node.validate_chain()
            if action == 'console':
                return {'result': node.rpc(data['method'], data.get('params') or [])}
            raise CycError('未知操作：' + action)
    return Handler

DEFAULT_CONF = """# Cyber Yield Coin (CYC) Core 配置文件（相当于 bitcoin.conf）
# 本地测试链，中本聪原版规则，无真实价值，不能公开售卖。
# 修改后重启 CYC Core 生效；命令行参数优先于本文件。

# RPC 端口（比特币 8332，CYC 28332），RPC 只绑 127.0.0.1
rpcport=28332
# P2P 端口（比特币 8333，CYC 28333）
port=28333
# 启用 RPC 服务
server=1
# 交易索引（相当于 -txindex）
txindex=0
# 钱包名（wallets/<name>/wallet.dat）
wallet=default
# 允许同 WiFi 手机访问界面（默认关；私钥/备份操作永远仅本机）
# lan=1
# 连接指定节点（可多行，相当于 -addnode）
# addnode=192.168.1.10:28333
# 种子节点自动连接（默认开；设 0 关闭，相当于 -dnsseed=0；
# 关闭后备用节点列表 seeds.txt 也一并关闭、绝不拉取）
# dnsseed=0
# 追加种子节点（可多行）
# seednode=43.136.33.228:28333
"""

def parse_conf(path):
    conf = {}
    if path and os.path.exists(path):
        with open(path, encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                key, value = line.split('=', 1)
                key, value = key.strip().lower(), value.strip()
                if key in ('addnode', 'seednode'):
                    conf.setdefault(key, []).append(value)
                else:
                    conf[key] = value
    return conf

def default_datadir():
    if sys.platform == 'darwin':
        return os.path.expanduser('~/Library/Application Support/CYC')
    if sys.platform == 'win32':
        # Bitcoin Core Windows 风格：%APPDATA%\CYC
        appdata = os.environ.get('APPDATA') or \
            os.path.expanduser('~/AppData/Roaming')
        return os.path.join(appdata, 'CYC')
    return os.path.expanduser('~/.cyc')

def _fix_std_streams():
    # Windows: pythonw 无控制台时 sys.stdout/stderr 为 None，print 会崩；
    # 控制台代码页非 UTF-8（如 cp1252）时中文打印也会 UnicodeEncodeError。
    for name in ('stdout', 'stderr'):
        stream = getattr(sys, name, None)
        if stream is None:
            try:
                setattr(sys, name, open(os.devnull, 'w', encoding='utf-8'))
            except OSError:
                pass
            continue
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass

def main(argv=None):
    _fix_std_streams()
    ap = argparse.ArgumentParser(
        prog='cycd', description=f'Cyber Yield Coin (CYC) Core {VERSION} 守护进程'
        '（本地测试，中本聪原版规则，无真实价值）')
    ap.add_argument('-version', '--version', action='version',
                    version=f'CYC Core version {VERSION}')
    ap.add_argument('-datadir', '--datadir', default=None, help='数据目录')
    ap.add_argument('-conf', '--conf', default=None, help='配置文件（默认 <datadir>/cyc.conf）')
    ap.add_argument('-rpcport', '--rpcport', type=int, default=None, help='RPC 端口（默认28332）')
    ap.add_argument('-port', '--port', type=int, default=None, help='P2P 端口（默认28333）')
    ap.add_argument('-p2pport', '--p2pport', type=int, default=None, help='同 -port')
    ap.add_argument('-daemon', '--daemon', action='store_true', help='后台运行')
    ap.add_argument('-server', '--server', action='store_true', help='启用 RPC 服务（默认开）')
    ap.add_argument('-txindex', '--txindex', action='store_true', help='维护交易索引')
    ap.add_argument('-addnode', '--addnode', action='append', default=[],
                    help='连接节点 IP:端口，可多次')
    ap.add_argument('-dnsseed', '--dnsseed', type=int, default=None,
                    help='种子节点自动连接（默认1开，0关；关时备用节点列表一并关）')
    ap.add_argument('-seednode', '--seednode', action='append', default=[],
                    help='追加种子节点 IP:端口，可多次')
    ap.add_argument('-wallet', '--wallet', default=None, help='钱包名（默认 default）')
    ap.add_argument('-lan', '--lan', action='store_true',
                    help='允许同 WiFi 访问 UI（私钥操作仍仅本机）')
    ap.add_argument('-open-browser', '--open-browser', action='store_true')
    args = ap.parse_args(argv)
    datadir = os.path.expanduser(os.path.expandvars(
        args.datadir or default_datadir()))
    os.makedirs(datadir, exist_ok=True)
    conf_path = args.conf or os.path.join(datadir, 'cyc.conf')
    conf = parse_conf(conf_path)
    rpcport = args.rpcport or int(conf.get('rpcport', 28332))
    p2pport = args.port or args.p2pport or int(conf.get('port', 28333))
    wallet = args.wallet or conf.get('wallet', 'default')
    txindex = args.txindex or conf.get('txindex') == '1'
    lan = args.lan or conf.get('lan') == '1'
    addnodes = list(conf.get('addnode', [])) + list(args.addnode or [])
    if args.daemon and hasattr(os, 'fork'):
        pid = os.fork()
        if pid > 0:
            print(f'CYC Core {VERSION} 已在后台启动，pid={pid}，'
                  f'UI=http://127.0.0.1:{rpcport}/')
            return 0
        os.setsid()
        logf = open(os.path.join(datadir, 'debug.log'), 'a')
        os.dup2(logf.fileno(), sys.stdout.fileno())
        os.dup2(logf.fileno(), sys.stderr.fileno())
    dnsseed = args.dnsseed if args.dnsseed is not None \
        else (0 if conf.get('dnsseed') == '0' else 1)
    seed_nodes = (list(SEED_NODES) + list(conf.get('seednode', []))
                  + list(args.seednode or [])) if dnsseed else []
    node = Node(datadir, rpcport=rpcport, p2pport=p2pport, lan=lan,
                wallet_name=wallet, txindex=txindex, seed_nodes=seed_nodes,
                dnsseed=bool(dnsseed))
    node.start_p2p()
    bind = '0.0.0.0' if lan else '127.0.0.1'
    httpd = ThreadingHTTPServer((bind, rpcport), make_handler(node))
    node.httpd = httpd
    print(f'CYC Core {VERSION} 已启动（本地测试，无真实价值）高度={node.height} '
          f'难度={node.current_difficulty():.6g} UI=http://127.0.0.1:{rpcport}/ '
          f'P2P端口={p2pport} 数据={node.datadir}', flush=True)
    for hostport in addnodes:
        def _connect(hp=hostport):
            for _ in range(30):
                try:
                    node.add_node(hp)
                    return
                except Exception:
                    time.sleep(2)
        threading.Thread(target=_connect, daemon=True).start()
    if args.open_browser:
        def _open():
            time.sleep(0.8)
            try:
                import webbrowser
                webbrowser.open(f'http://127.0.0.1:{rpcport}/?v={int(time.time())}')
            except Exception:
                pass
        threading.Thread(target=_open, daemon=True).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        node._save_all()
        print('CYC Core 已停止，数据已保存。')
    return 0

if __name__ == '__main__':
    sys.exit(main())
