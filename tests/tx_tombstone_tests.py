#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""1.0.8 交易 tombstone 回归：驱逐 mempool、重播显式 reject、
重启持久过滤、不封输入地址、已确认不可 tombstone。本地实测。"""
import copy, json, os, shutil, socket, sys
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
import cycd
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _fake_gpu; _fake_gpu.install(cycd)  # 1.0.29 GPU-only：测试假GPU出块

fails = []
def check(name, cond, detail=''):
    print(('PASS ' if cond else 'FAIL ') + name
          + (' ' + str(detail) if detail else ''))
    if not cond:
        fails.append(name)

check('版本1.0.31', cycd.VERSION == '1.0.31'
      and cycd.USER_AGENT == '/CYC Core:1.0.31/')

ddir = '/tmp/cyc-test-tombstone'
shutil.rmtree(ddir, ignore_errors=True)
node = cycd.Node(ddir, rpcport=41232, p2pport=41233, seed_nodes=[],
                 _test_pow_limit_target=1 << 244)
main_addr = node.state()['addresses'][0]['address']
recv = node.new_address('收款')
node.generate_to_address(101, main_addr)
tx = node.create_and_send(recv, 12 * cycd.SAT, 5)
txid = tx['txid']
check('交易先进mempool', txid in [t['txid'] for t in node.mempool])
bal_before = node.balances(main_addr)['available_sat']

res = node.rpc('evicttx', [txid, '误杀退回测试'])
check('evicttx驱逐+tombstone', res['evicted'] and res['tombstoned']
      and res['code'] == 'tx_tombstoned' and res['fee_charged'] is False
      and res['violation'] is False, res)
check('mempool已清掉', txid not in [t['txid'] for t in node.mempool])
check('余额未扣(UTXO释放)', node.balances(main_addr)['available_sat']
      >= bal_before)
check('tombstone落盘', os.path.exists(
    os.path.join(ddir, 'tx_tombstones.dat'))
    and txid in json.load(open(os.path.join(ddir, 'tx_tombstones.dat'))))
check('listtxtombstones可见',
      [x['txid'] for x in node.rpc('listtxtombstones', [])] == [txid])
check('不封输入地址', node._mod_bans == []
      and main_addr not in node._banned_addresses())

# 重播同 tx：显式 reject，结构化状态不扣费
try:
    node.accept_tx(copy.deepcopy(tx))
    check('重播被拒', False, '未报错')
except cycd.ModerationReject as e:
    info = node._tx_reject_info(e, txid)
    check('重播被拒', e.code == 'tx_tombstoned'
          and info['code'] == 'tx_tombstoned'
          and info['fee_charged'] is False
          and info['violation'] is False, info)
check('重播后仍不在mempool', txid not in [t['txid'] for t in node.mempool])

# inv 宣告 tombstone：不拉取、回 reject
a, b = socket.socketpair()
peer = node._register_peer(a, '203.0.113.20:5000', 'inbound')
node._handle_peer_msg(peer, {'command': 'inv', 'type': 'tx', 'hash': txid})
b.settimeout(3)
msg = json.loads(b.makefile('rb').readline())
check('inv回reject不拉取', msg.get('command') == 'reject'
      and msg.get('code') == 'tx_tombstoned'
      and msg.get('fee_charged') is False, msg)
node._close_peer(peer); b.close()

# 同地址其他交易不受影响
tx2 = node.create_and_send(recv, 1 * cycd.SAT, 5)
check('同地址新交易照常进mempool',
      tx2['txid'] in [t['txid'] for t in node.mempool])
node.generate_to_address(1, main_addr)
check('新交易照常打包确认', any(
    t['txid'] == tx2['txid'] for t in node.chain[-1]['txs'])
    and txid not in [t['txid'] for bl in node.chain for t in bl['txs']])

# 已确认交易不可 tombstone
try:
    node.evict_tx(tx2['txid'])
    check('已确认不可tombstone', False, '未报错')
except cycd.CycError as e:
    check('已确认不可tombstone', '已确认' in str(e), e)

# 重启：mempool 里手工塞回 tombstone 交易，启动过滤 + 重播仍拒
mp_path = os.path.join(ddir, 'mempool.dat')
json.dump([tx], open(mp_path, 'w'))
node2 = cycd.Node(ddir, rpcport=41242, p2pport=41243, seed_nodes=[],
                  _test_pow_limit_target=1 << 244)
check('重启过滤tombstone mempool',
      txid not in [t['txid'] for t in node2.mempool])
check('重启tombstone仍在', txid in node2._tx_tombstones
      and node2._rejected_txs[txid]['code'] == 'tx_tombstoned')
try:
    node2.accept_tx(copy.deepcopy(tx))
    check('重启后重播仍拒', False, '未报错')
except cycd.ModerationReject as e:
    check('重启后重播仍拒', e.code == 'tx_tombstoned', e)

print(f"\n{len(fails)} FAIL" if fails else "\nALL PASS")
sys.exit(1 if fails else 0)
