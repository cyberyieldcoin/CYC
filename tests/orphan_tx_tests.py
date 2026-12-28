#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""1.0.14 孤儿交易池回归（图片铭文多图链批量拒绝根修）。

根因复现：父交易审核在锁外（几秒），子交易（花父找零）经另一连接
先到，mempool_view_utxos 里没有父找零 -> validate_tx 报输入不存在
-> generic rejected -> App 当最终拒绝级联整链。
修复后：输入缺失（父未知）暂存孤儿池不拒绝、不记 rejected、
tx_status=orphan/code=missing_input；父入池/确认后按依赖顺序
自动重试，审核/铸造费/验签逐笔全过；双花 mempool_conflict、
审核违规 moderation_rejected 仍最终拒绝（违规封地址）。
运行：cd ~/workspace/cyc-node && python3 tests/orphan_tx_tests.py
"""
import copy, json, os, shutil, socket, sys, threading, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
import cycd
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _fake_gpu; _fake_gpu.install(cycd)  # 1.0.29 GPU-only：测试假GPU出块

fails = []
def check(name, cond, detail=''):
    print(('PASS ' if cond else 'FAIL ') + name
          + (' ' + str(detail)[:200] if detail else ''))
    if not cond:
        fails.append(name)

check('版本1.0.31', cycd.VERSION == '1.0.31'
      and cycd.USER_AGENT == '/CYC Core:1.0.31/')

ddir = '/tmp/cyc-test-orphan-tx'
shutil.rmtree(ddir, ignore_errors=True)
node = cycd.Node(ddir, rpcport=41532, p2pport=41533, seed_nodes=[],
                 _test_pow_limit_target=1 << 244)
main_addr = node.state()['addresses'][0]['address']
change_addr = node.new_address('找零')
node.generate_to_address(250, main_addr)

def utxo_of(tx, vout=0):
    out = tx['outputs'][vout]
    return {'txid': tx['txid'], 'vout': vout, 'address': out['address'],
            'amount_sat': out['amount_sat'], 'type': 'p2pkh',
            'script_pubkey': cycd.address_to_script(out['address']).hex(),
            'coinbase': False, 'height': None}

def make_chain_tx(prev_utxo, payload, mint_fee_sat=0, fee_sat=20000):
    """花 prev_utxo：输出[找零(change_addr), 铸造费?(收费地址), OP_RETURN]。"""
    outputs = []
    change = prev_utxo['amount_sat'] - fee_sat - mint_fee_sat
    outputs.append({'address': change_addr, 'amount_sat': change,
                    'type': 'p2pkh',
                    'script_pubkey': cycd.address_to_script(change_addr).hex()})
    if mint_fee_sat:
        outputs.append({'address': cycd.INSCRIPTION_FEE_ADDRESS,
                        'amount_sat': mint_fee_sat, 'type': 'p2pkh',
                        'script_pubkey': cycd.address_to_script(
                            cycd.INSCRIPTION_FEE_ADDRESS).hex()})
    if payload is not None:
        outputs.append({'address': '', 'amount_sat': 0, 'type': 'op_return',
                        'script_pubkey': cycd.op_return_script(payload).hex()})
    tx = {'version': 1, 'locktime': 0,
          'inputs': [{'txid': prev_utxo['txid'], 'vout': prev_utxo['vout'],
                      'sequence': 0xffffffff, 'script_sig': ''}],
          'outputs': outputs, 'fee_sat': fee_sat,
          'timestamp': int(time.time()), 'coinbase': False}
    node._sign_tx(tx, [prev_utxo])
    tx['txid'] = cycd.compute_txid(tx)
    tx['size'] = cycd.tx_size(tx)
    return tx

def confirmed_utxo():
    spent = node.mempool_spent()
    for key, u in sorted(node.utxo_set().items()):
        if u['address'] == main_addr and key not in spent \
                and node.is_mature(u):
            return dict(u)
    raise AssertionError('无可用已确认 UTXO')

def wait_mempool(txids, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        have = [t['txid'] for t in node.mempool]
        if all(t in have for t in txids):
            return True
        time.sleep(0.05)
    return False

# ---------- 1) 父审核延迟（锁外）时子/孙先到：暂存不拒绝 ----------
# 模拟种子审核 3-4 秒：父 payload 审核阻塞在事件上，子孙经多连接先到。
base = confirmed_utxo()
# 父输入是 main_addr 的 coinbase，找零到 change_addr；后续链花找零。
p1 = make_chain_tx(base, '第一张图留言'.encode())
p2 = make_chain_tx(utxo_of(p1), '第二张图留言'.encode())
p3 = make_chain_tx(utxo_of(p2), '第三张图留言'.encode())

release = threading.Event()
moderated = []
orig_moderate = node._moderate_payload
def slow_moderate(payload, txid=''):
    moderated.append(txid)
    if txid == p1['txid']:
        release.wait(10)  # 父审核中（锁外），子孙先到
    return {'allow': True, 'category': 'ok', 'source': 'test'}
node._moderate_payload = slow_moderate

parent_thread = threading.Thread(
    target=lambda: node.accept_tx(copy.deepcopy(p1)), daemon=True)
parent_thread.start()
time.sleep(0.3)  # 父已过锁内校验、正在锁外审核，未入池
check('父审核中未入池', p1['txid'] not in [t['txid'] for t in node.mempool])

orphan_err = None
try:
    node.accept_tx(copy.deepcopy(p3))  # 孙先到
    node.accept_tx(copy.deepcopy(p2))  # 子后到
except Exception as e:
    orphan_err = e
check('子孙先到不拒绝（旧版此处 generic rejected）', orphan_err is None,
      orphan_err)
st2 = node.tx_status(p2['txid'])
check('子状态orphan/missing_input不扣费',
      st2['status'] == 'orphan' and st2['code'] == 'missing_input'
      and st2['fee_charged'] is False and st2['violation'] is False, st2)
check('子孙未记rejected', p2['txid'] not in node._rejected_txs
      and p3['txid'] not in node._rejected_txs)
check('子孙未入mempool未广播前状态', p2['txid'] not in
      [t['txid'] for t in node.mempool])

release.set()
parent_thread.join(10)
check('父入池后子孙按依赖自动入池',
      wait_mempool([p1['txid'], p2['txid'], p3['txid']]),
      [t['txid'][:8] for t in node.mempool])
order = [t['txid'] for t in node.mempool]
check('入池顺序父<子<孙',
      order.index(p1['txid']) < order.index(p2['txid'])
      < order.index(p3['txid']))
check('逐笔都过审核', set(moderated) >= {p1['txid'], p2['txid'], p3['txid']},
      moderated)
node._moderate_payload = orig_moderate

# ---------- 2) 整链逆序到达（重播并发） ----------
base2 = confirmed_utxo()
chain = []
prev = base2
for i in range(5):
    tx = make_chain_tx(prev, f'逆序第{i}张'.encode())
    chain.append(tx)
    prev = utxo_of(tx)
for tx in reversed(chain[1:]):
    node.accept_tx(copy.deepcopy(tx))
check('逆序子链全暂存', all(
    node.tx_status(t['txid'])['status'] == 'orphan' for t in chain[1:]))
node.accept_tx(copy.deepcopy(chain[0]))
check('链头到后整链自动入池',
      wait_mempool([t['txid'] for t in chain]))

# ---------- 3) 双花仍最终拒绝 code=mempool_conflict ----------
conflict = make_chain_tx(base2, '双花冲突'.encode(), fee_sat=30000)
try:
    node.accept_tx(copy.deepcopy(conflict))
    check('双花拒绝', False, '未报错')
except cycd.CycError as e:
    info = node._tx_reject_info(e, conflict['txid'])
    check('双花拒绝code=mempool_conflict',
          info['code'] == 'mempool_conflict' and 'reason' in info, info)

# ---------- 4) 未付铸造费的孤儿：不暂存、直接拒（收费不变） ----------
fake_parent = {'txid': 'ab' * 32, 'vout': 0, 'address': change_addr,
               'amount_sat': 200 * cycd.SAT, 'type': 'p2pkh',
               'script_pubkey': cycd.address_to_script(change_addr).hex(),
               'coinbase': False, 'height': None}
unpaid = make_chain_tx(fake_parent, b'CYCINS1T' + '未付孤儿铭文'.encode(),
                       mint_fee_sat=0)
try:
    node.accept_tx(copy.deepcopy(unpaid))
    check('未付铸造费孤儿直接拒', False, '未报错')
except cycd.CycError as e:
    check('未付铸造费孤儿直接拒', '铸造费' in str(e)
          and node.tx_status(unpaid['txid'])['status'] == 'rejected', e)

# ---------- 5) 审核违规孤儿：父到后重试审核拒+封地址 ----------
base3 = confirmed_utxo()
vp = make_chain_tx(base3, '正常父'.encode())
bad_child = make_chain_tx(utxo_of(vp),
                          '加我 http://example.com 引流'.encode())
node.accept_tx(copy.deepcopy(bad_child))  # 先孤儿暂存（未入池未广播）
check('违规子先暂存未入池',
      node.tx_status(bad_child['txid'])['status'] == 'orphan')
node.accept_tx(copy.deepcopy(vp))
deadline = time.time() + 10
while time.time() < deadline and \
        node.tx_status(bad_child['txid'])['status'] != 'rejected':
    time.sleep(0.05)
stb = node.tx_status(bad_child['txid'])
check('违规子重试审核最终拒绝',
      stb['status'] == 'rejected'
      and stb['code'] == 'moderation_rejected'
      and stb['fee_charged'] is False, stb)
check('违规子未入mempool', bad_child['txid'] not in
      [t['txid'] for t in node.mempool])
check('违规输入地址已拉黑', change_addr in node._banned_addresses())
node.unban_moderation(change_addr)

# ---------- 6) 孤儿上限/过期：不记最终拒绝 ----------
node._orphan_max = 3
fakes = []
for i in range(5):
    fp = dict(fake_parent)
    fp['txid'] = f'{i:064x}'
    fakes.append(make_chain_tx(fp, f'假父孤儿{i}'.encode()))
for tx in fakes:
    node.accept_tx(copy.deepcopy(tx))
check('孤儿池上限封顶', len(node._orphan_txs) <= 3,
      len(node._orphan_txs))
node._orphan_ttl = 0.2
time.sleep(0.3)
node._prune_orphans()
check('孤儿过期清除且不记rejected',
      len(node._orphan_txs) == 0
      and all(t['txid'] not in node._rejected_txs for t in fakes))
node._orphan_ttl = cycd.ORPHAN_TX_TTL
node._orphan_max = cycd.ORPHAN_TX_MAX

# ---------- 7) P2P：子先到不回reject，父到后inv子 ----------
base4 = confirmed_utxo()
q1 = make_chain_tx(base4, 'P2P父'.encode())
q2 = make_chain_tx(utxo_of(q1), 'P2P子'.encode())
a, b = socket.socketpair()
peer = node._register_peer(a, '203.0.113.30:5000', 'inbound')
peer['agent'] = '/Cyc Pay iOS:1.12.3/'
node._handle_peer_msg(peer, {'command': 'tx', 'tx': copy.deepcopy(q2)})
b.settimeout(0.5)
try:
    got = b.recv(65536)
    check('P2P子先到不回reject', b'reject' not in got, got[:120])
except socket.timeout:
    check('P2P子先到不回reject', True, '无回包')
node._handle_peer_msg(peer, {'command': 'tx', 'tx': copy.deepcopy(q1)})
check('P2P父到后子自动入池', wait_mempool([q1['txid'], q2['txid']]))
b.settimeout(3)
buf = b''
try:
    while q2['txid'].encode() not in buf:
        chunk = b.recv(65536)
        if not chunk:
            break
        buf += chunk
except socket.timeout:
    pass
check('P2P子入池后广播inv', q2['txid'].encode() in buf
      and b'"inv"' in buf, buf[:200])
node._close_peer(peer)
b.close()

# ---------- 8) 拒绝日志带 reason ----------
log_text = open(os.path.join(ddir, 'debug.log'), encoding='utf-8').read()
reject_lines = [ln for ln in log_text.splitlines() if '交易拒绝' in ln]
check('拒绝日志带reason', bool(reject_lines)
      and all('reason=' in ln for ln in reject_lines),
      reject_lines[-1] if reject_lines else '无拒绝日志')
check('孤儿暂存有日志', '孤儿交易暂存' in log_text)

print(f"\n{len(fails)} FAIL" if fails else "\nALL PASS")
sys.exit(1 if fails else 0)
