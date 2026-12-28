#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""1.0.15 安全回归：coinbase 增发、孤块上限、未知字段、mempool 上限、
未来 locktime、超长地址、钱包权限、UI 令牌。"""
import copy, json, os, shutil, stat, sys, threading, urllib.request, urllib.error
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
import cycd
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _fake_gpu; _fake_gpu.install(cycd)  # 1.0.29 GPU-only：测试假GPU出块
from cyc_crypto import validate_address
SAT = cycd.SAT
RESULTS = []
def check(name, cond, detail=''):
    RESULTS.append(bool(cond))
    print(('PASS ' if cond else 'FAIL ') + name + (' ' + str(detail) if detail else ''))
def expect_error(name, fn, needle=''):
    try:
        fn(); check(name, False, '未报错')
    except Exception as e:
        check(name, needle in str(e), str(e)[:120])

def make_node(name, rpc, p2p):
    d = f'/tmp/cyc-sec-{name}'
    shutil.rmtree(d, ignore_errors=True)
    return cycd.Node(d, rpcport=rpc, p2pport=p2p,
                     _test_pow_limit_target=1 << 244, seed_nodes=[]), d

def mine(node, block):
    target = cycd.target_from_nbits(block['nbits'])
    nonce = 0
    while True:
        block['nonce'] = nonce
        h = node._block_hash(block)
        if int(h, 16) <= target:
            block['hash'] = h
            return block
        nonce += 1

def template(node, addr):
    # 用节点模板逻辑造下一块（空 mempool）
    return node._make_block_template(addr, []) if hasattr(node, '_make_block_template') else None

def main():
    check('版本1.0.31', cycd.VERSION == '1.0.31' and cycd.USER_AGENT == '/CYC Core:1.0.31/')
    node, datadir = make_node('a', 42132, 42133)
    addr = node.state()['addresses'][0]['address']
    other = node.new_address('other')
    node.generate_to_address(2, addr)
    # 权限
    check('数据目录0700', stat.S_IMODE(os.stat(datadir).st_mode) == 0o700,
          oct(stat.S_IMODE(os.stat(datadir).st_mode)))
    wallet_path = node._path(os.path.join('wallets', node.wallet_name, 'wallet.dat')) \
        if os.path.exists(node._path(os.path.join('wallets', node.wallet_name, 'wallet.dat'))) else None
    if wallet_path:
        check('wallet.dat 0600', stat.S_IMODE(os.stat(wallet_path).st_mode) == 0o600,
              oct(stat.S_IMODE(os.stat(wallet_path).st_mode)))
    check('.ui-token 0600', stat.S_IMODE(os.stat(node._path('.ui-token')).st_mode) == 0o600)
    # 未知字段剥离
    tx = {'version': 1, 'locktime': 0, 'junk': 'x' * 100000,
          'inputs': [{'txid': 'a' * 64, 'vout': 0, 'script_sig': '', 'evil': 1}],
          'outputs': [{'address': addr, 'amount_sat': 1000, 'evil': 2}]}
    ntx = cycd.normalize_tx(tx)
    check('未知字段剥离', 'junk' not in ntx and 'evil' not in ntx['inputs'][0]
          and 'evil' not in ntx['outputs'][0])
    # 超长地址快速拒绝
    import time
    t0 = time.time(); ok = validate_address('C' + '1' * 50000); dt = time.time() - t0
    check('超长地址拒绝且快', ok is False and dt < 0.2, f'{dt:.3f}s')
    # coinbase 负数增发：构造下一块模板后改 coinbase 输出
    # 找模板构造入口
    blk = None
    for name in ('_make_block_template', 'make_block_template', '_block_template', 'build_block_template'):
        if hasattr(node, name):
            try:
                blk = getattr(node, name)(addr, [])
            except TypeError:
                try:
                    blk = getattr(node, name)(addr)
                except Exception:
                    blk = None
            if blk:
                break
    if blk is None:
        # 手工克隆 tip 结构造块：用 generate 前的链状态复制上一块改字段
        prev = node.chain[-1]
        cb = copy.deepcopy(prev['txs'][0])
        blk = {'height': node.height + 1, 'prev_hash': node.tip['hash'],
               'timestamp': prev['timestamp'] + 600, 'nbits': node.expected_nbits(node.height + 1),
               'nonce': 0, 'miner_address': addr, 'subsidy_sat': 50 * SAT,
               'fees_sat': 0, 'txs': [cb]}
    def finalize(b):
        for t in b['txs']:
            t['txid'] = cycd.compute_txid(t)
        b['merkle_root'] = cycd.merkle_root([t['txid'] for t in b['txs']])
        return mine(node, b)
    good = finalize(copy.deepcopy(blk))
    try:
        node.validate_block(copy.deepcopy(good))
        check('正常coinbase块通过', True)
    except Exception as e:
        check('正常coinbase块通过', False, str(e)[:160])
    # 负数增发
    evil = copy.deepcopy(blk)
    out0 = evil['txs'][0]['outputs'][0]
    evil['txs'][0]['outputs'] = [
        dict(out0, amount_sat=10_000_000 * SAT),
        dict(out0, amount_sat=-(10_000_000 * SAT - 50 * SAT))]
    evil = finalize(evil)
    expect_error('coinbase负数增发拒绝', lambda: node.validate_block(evil), 'coinbase')
    # 脚本/地址不一致
    evil2 = copy.deepcopy(blk)
    evil2['txs'][0]['outputs'][0]['address'] = other
    evil2 = finalize(evil2)
    expect_error('coinbase脚本地址不一致拒绝', lambda: node.validate_block(evil2), 'coinbase')
    # 粉尘 coinbase
    evil3 = copy.deepcopy(blk)
    o = evil3['txs'][0]['outputs'][0]
    evil3['txs'][0]['outputs'] = [dict(o, amount_sat=50 * SAT - 100),
                                  dict(o, amount_sat=100)]
    evil3 = finalize(evil3)
    expect_error('coinbase粉尘输出拒绝', lambda: node.validate_block(evil3), 'coinbase')
    # 未来 locktime mempool 拒绝（validate_tx mempool 路径）
    fut = {'version': 1, 'locktime': node.height + 1000, 'coinbase': False,
           'inputs': [{'txid': 'b' * 64, 'vout': 0, 'script_sig': ''}],
           'outputs': [{'address': addr, 'amount_sat': 10000,
                        'script_pubkey': cycd.address_to_script(addr).hex(),
                        'type': 'p2pkh'}]}
    expect_error('未来locktime进mempool拒绝',
                 lambda: node.validate_tx(fut, {}, set(), mempool=True), 'nLockTime')
    # mempool 输入过多
    many = copy.deepcopy(fut); many['locktime'] = 0
    many['inputs'] = [{'txid': '%064x' % i, 'vout': 0, 'script_sig': ''}
                      for i in range(cycd.MEMPOOL_MAX_INPUTS + 1)]
    expect_error('mempool输入过多拒绝',
                 lambda: node.validate_tx(many, {}, set(), mempool=True), '过多')
    # 孤块上限：伪造 PoW 合格孤块灌入，数量封顶
    node2, _ = make_node('b', 42232, 42233)
    addr2 = node2.state()['addresses'][0]['address']
    base = copy.deepcopy(blk)
    stored = 0
    for i in range(cycd.ORPHAN_BLOCK_MAX + 20):
        ob = copy.deepcopy(base)
        ob['height'] = 999
        ob['prev_hash'] = '%064x' % (0xdead0000 + i)
        ob['timestamp'] = base['timestamp'] + i
        ob = finalize(ob)
        try:
            r = node2.accept_block(ob, broadcast=False)
            if r == 'orphan':
                stored += 1
        except Exception:
            pass
    check('孤块池封顶', len(node2.orphans) <= cycd.ORPHAN_BLOCK_MAX,
          f'orphans={len(node2.orphans)} stored={stored}')
    # UI 令牌
    from http.server import ThreadingHTTPServer
    httpd = ThreadingHTTPServer(('127.0.0.1', 42332), cycd.make_handler(node))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    def http(path, data=None, headers=None):
        body = json.dumps(data).encode() if data is not None else None
        req = urllib.request.Request(f'http://127.0.0.1:42332{path}', data=body,
            headers={'Content-Type': 'application/json', **(headers or {})},
            method='POST' if data is not None else 'GET')
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers
    st, _, _ = http('/api/backup')
    check('无令牌备份拒绝', st == 400, st)
    st, raw, hdrs = http('/api/backup', headers={'X-CYC-Token': node.ui_token})
    check('有令牌备份通过', st == 200 and b'keypool' in raw, st)
    st, _, _ = http('/api/console', {'method': 'stop', 'params': []})
    check('无令牌console拒绝', st == 400, st)
    # 1.0.31 本机广播豁免：回环 sendrawtransaction 无令牌走业务路径
    # （假交易被业务拒绝可以，但不能是令牌拒绝）；其他 console 方法
    # 无令牌照旧拒；带令牌路径不回退。
    bogus = {'version': 1, 'locktime': 0,
             'inputs': [{'txid': 'c' * 64, 'vout': 0, 'script_sig': ''}],
             'outputs': [{'address': addr, 'amount_sat': 10000,
                          'script_pubkey': cycd.address_to_script(addr).hex(),
                          'type': 'p2pkh'}]}
    st, raw, _ = http('/api/console',
                      {'method': 'sendrawtransaction', 'params': [bogus]})
    check('回环无令牌广播非令牌拒绝',
          '令牌' not in raw.decode('utf-8', 'replace'),
          raw.decode('utf-8', 'replace')[:120])
    st, raw, _ = http('/api/console',
                      {'method': 'dumpprivkey', 'params': [addr]})
    check('回环无令牌dumpprivkey仍拒',
          st == 400 and '令牌' in raw.decode('utf-8', 'replace'), st)
    st, raw, _ = http('/api/console',
                      {'method': 'sendrawtransaction', 'params': [bogus]},
                      headers={'X-CYC-Token': node.ui_token})
    check('带令牌广播不回退',
          '令牌' not in raw.decode('utf-8', 'replace'),
          raw.decode('utf-8', 'replace')[:120])
    # 非回环来源 sendrawtransaction 仍拒：伪造 handler 来源地址直测
    # _api 门控（真局域网连接在本机 TUN 环境不可靠，逻辑同路径）。
    _H = cycd.make_handler(node)
    _h = object.__new__(_H)
    _h.client_address = ('192.168.1.50', 12345)
    _h.headers = {}
    expect_error('非回环广播仍拒',
                 lambda: _h._api('console',
                                 {'method': 'sendrawtransaction',
                                  'params': [bogus]}), '本机')
    st, raw, hdrs = http('/api/whoami', headers={'X-CYC-Token': node.ui_token})
    check('whoami验明', st == 200 and b'1.0.31' in raw, st)
    st, raw, hdrs = http('/')
    check('CSP头', 'Content-Security-Policy' in hdrs, hdrs.get('Content-Security-Policy', '')[:40])
    httpd.shutdown()
    print(f'{sum(RESULTS)}/{len(RESULTS)} 通过')
    return 0 if all(RESULTS) else 1

if __name__ == '__main__':
    sys.exit(main())
