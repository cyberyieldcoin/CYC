#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CYC Core 1.0.0 全量验收（中本聪原版规则）。
运行：cd ~/workspace/cyc-node && python3 tests/run_tests.py
注入低难度仅在本测试进程内（Node 构造参数），不暴露 UI/RPC/启动参数；
默认参数冒烟单独验证难度1/成熟100/费率档。私钥/助记词不打印（本版无助记词）。
"""
import base64, copy, hashlib, json, os, shutil, socket, subprocess, sys, threading, time
import urllib.request, urllib.error
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, 'src')
sys.path.insert(0, SRC)
import cycd
SAT = cycd.SAT
EASY = 1 << 244   # 测试注入目标（约12位难度），仅测试进程
RESULTS = []

def check(name, rule, cond, detail=''):
    RESULTS.append({'name': name, 'rule': rule, 'pass': bool(cond), 'detail': str(detail)})
    print(('PASS ' if cond else 'FAIL ') + name + (' ' + str(detail) if detail else ''))

def expect_error(name, rule, fn, needle=''):
    try:
        fn()
        check(name, rule, False, '未报错')
    except Exception as e:
        check(name, rule, needle in str(e), str(e)[:120])

def make_node(name, rpcport, p2pport, **kw):
    datadir = f'/tmp/cyc-test-{name}'
    shutil.rmtree(datadir, ignore_errors=True)
    kw.setdefault('_test_pow_limit_target', EASY)
    kw.setdefault('seed_nodes', [])  # 测试不连真实种子，种子测试显式注入
    return cycd.Node(datadir, rpcport=rpcport, p2pport=p2pport, **kw), datadir

def mine_template(node, template):
    target = cycd.target_from_nbits(template['nbits'])
    nonce = 0
    while True:
        template['nonce'] = nonce
        h = node._block_hash(template)
        if int(h, 16) <= target:
            template['hash'] = h
            return template
        nonce += 1

def main():
    # ---------- 原语与共识公式 ----------
    r, s_ = 0x1234567890abcdef, 0xfedcba0987654321
    check('DER签名编解码往返', 'ECDSA DER', cycd.der_decode_sig(cycd.der_encode_sig(r, s_)) == (r, s_))
    check('补贴减半边界209999/210000', '21万减半',
          cycd.subsidy_sat(209999) == 50*SAT and cycd.subsidy_sat(210000) == 25*SAT)
    total = sum(cycd.subsidy_sat(h) for h in range(0, 210000*64, 210000)) * 210000
    check('总量上限2100万', '2100万上限', total <= 21_000_000*SAT,
          f'cap={total/SAT:.4f} CYC')
    fast = cycd.calculate_next_target(cycd.POW_LIMIT_TARGET//1000, 0, 1000)
    slow = cycd.calculate_next_target(cycd.POW_LIMIT_TARGET//1000, 0, 10**9)
    exact = cycd.calculate_next_target(cycd.POW_LIMIT_TARGET//1000, 0, cycd.TARGET_TIMESPAN)
    check('难度重定4倍钳制', '2016重定/4倍钳制',
          fast == (cycd.POW_LIMIT_TARGET//1000)//4
          and slow == (cycd.POW_LIMIT_TARGET//1000)*4
          and exact == cycd.POW_LIMIT_TARGET//1000)
    check('初始nBits与区块工作量', '难度1/GetBlockProof',
          cycd.nbits_from_target(cycd.POW_LIMIT_TARGET) == 0x1d00ffff
          and cycd.Node.block_work(0x1d00ffff) == 0x100010001)
    # 默认参数冒烟（真默认，不注入）
    ddir = '/tmp/cyc-test-default'; shutil.rmtree(ddir, ignore_errors=True)
    dn = cycd.Node(ddir, rpcport=38032, p2pport=38033)
    st = dn.state()
    check('默认冒烟:难度1', '难度1起步', st['difficulty'] == 1.0 and st['nbits'] == '0x1d00ffff',
          f"difficulty={st['difficulty']} nbits={st['nbits']}")
    check('默认冒烟:成熟100/费率档sat每字节/keypool100', '原版参数',
          st['maturity'] == 100 and st['fee_rate_tiers_sat_byte'] == {'slow':1,'standard':5,'fast':20}
          and st['wallet']['keypool_size'] == 100)
    check('默认地址C开头P2PKH', '原版地址', st['addresses'][0]['address'].startswith('C')
          and len(st['addresses']) == 1, st['addresses'][0]['address'][:12])
    expect_error('bech32地址拒绝(无SegWit)', '砍SegWit',
                 lambda: dn.estimate_send('cyc1qcr8te4kr609gcawutmrza0j4xv80jy8zydmv2t', SAT, 5),
                 'P2PKH')
    ddir2 = '/tmp/cyc-test-default2'; shutil.rmtree(ddir2, ignore_errors=True)
    dn2 = cycd.Node(ddir2, rpcport=38132, p2pport=38133)
    check('创世确定性两节点同哈希', '创世', dn.tip['hash'] == dn2.tip['hash'],
          dn.tip['hash'][:16])
    # ---------- 主节点：成熟/费率/发送 ----------
    node, datadir = make_node('main', 38232, 38233)
    main_addr = node.state()['addresses'][0]['address']
    node.generate_to_address(99, main_addr)
    bal99 = node.balances()
    check('成熟期99块不能花', 'coinbase成熟100',
          bal99['available_sat'] == 0 and bal99['immature_sat'] == 99*50*SAT,
          f"avail={bal99['available_sat']/SAT} immature={bal99['immature_sat']/SAT}")
    recv = node.new_address('收款')
    expect_error('99块发送拒绝', 'coinbase成熟100',
                 lambda: node.create_and_send(recv, SAT, 5), '余额不足')
    node.generate_to_address(1, main_addr)
    check('成熟期100块能花', 'coinbase成熟100',
          node.balances()['available_sat'] == 50*SAT,
          f"avail={node.balances()['available_sat']/SAT}")
    est = node.estimate_send(recv, 12*SAT, 5)
    check('费率预估=费率×大小', 'fee=sat/字节×大小',
          est['fee_sat'] == 5*est['size'] and est['inputs'] == 1 and est['outputs'] == 2,
          f"size={est['size']} fee={est['fee_sat']}sat")
    tx = node.create_and_send(recv, 12*SAT, 5)
    check('发送进mempool/序列号原版', '无RBF',
          len(node.mempool) == 1 and tx['inputs'][0]['sequence'] == 0xffffffff,
          f"fee={tx['fee_sat']} size={cycd.tx_size(tx)}")
    raw = cycd.serialize_tx(tx)
    decoded = cycd.deserialize_tx(raw)
    check('原版序列化往返txid一致', '交易序列化', decoded['txid'] == tx['txid']
          and decoded['size'] == len(raw))
    # mempool 冲突拒绝（无 RBF）
    utxo = [u for u in node.list_unspent() if u['txid'] == tx['inputs'][0]['txid']][0]
    conflict = {'version': 1, 'locktime': 0,
                'inputs': [{'txid': utxo['txid'], 'vout': utxo['vout'],
                            'sequence': 0xffffffff, 'script_sig': ''}],
                'outputs': [{'address': recv, 'amount_sat': 40*SAT,
                             'script_pubkey': cycd.address_to_script(recv).hex(),
                             'type': 'p2pkh'}],
                'fee_sat': utxo['amount_sat'] - 40*SAT,
                'timestamp': int(time.time()), 'coinbase': False}
    node._sign_tx(conflict, [utxo]); conflict['txid'] = cycd.compute_txid(conflict)
    expect_error('mempool冲突拒绝(无RBF替换)', '砍RBF',
                 lambda: node.accept_tx(conflict), '无 RBF')
    node.generate_to_address(1, main_addr)
    block = node.chain[-1]
    check('coinbase=补贴+手续费', '手续费归矿工',
          block['fees_sat'] == tx['fee_sat']
          and block['txs'][0]['outputs'][0]['amount_sat'] == 50*SAT + tx['fee_sat'],
          f"fees={block['fees_sat']} reward={(50*SAT+tx['fee_sat'])/SAT}")
    check('收款到账', 'P2PKH', node.balances(recv)['available_sat'] == 12*SAT)
    # 找零粉尘并入（独立节点，单输入）
    dust_node, _ = make_node('dust', 38332, 38333)
    d_addr = dust_node.state()['addresses'][0]['address']
    dust_node.generate_to_address(100, d_addr)
    d_recv = dust_node.new_address('收款')
    size2 = cycd.estimate_tx_size(1, 2)
    amount = 50*SAT - size2*1 - 100
    est2 = dust_node.estimate_send(d_recv, amount, 1, from_address=d_addr)
    check('找零粉尘并入手续费(预估)', '粉尘找零',
          est2['dust_merged_sat'] > 0 and est2['outputs'] == 1,
          f"dust_merged={est2['dust_merged_sat']} fee={est2['fee_sat']}")
    txd = dust_node.create_and_send(d_recv, amount, 1, from_address=d_addr)
    check('找零粉尘并入手续费(实发)', '粉尘找零', len(txd['outputs']) == 1)
    node.generate_to_address(1, main_addr)
    # P2PK coinbase + 花费
    node.generate_to_address(101, main_addr, coinbase_style='p2pk')
    cb_out = node.chain[-1]['txs'][0]['outputs'][0]
    check('P2PK coinbase', '原版coinbase', cb_out['type'] == 'p2pk'
          and cb_out['address'] == main_addr)
    before = node.balances(recv)['available_sat']
    node.create_and_send(recv, 1*SAT, 5, from_address=main_addr)
    node.generate_to_address(1, main_addr)
    check('P2PK输出可花费确认', 'P2PK验签',
          node.balances(recv)['available_sat'] == before + SAT)
    # mempool 按费率排序打包
    low = node.create_and_send(recv, 1*SAT, 1)
    high = node.create_and_send(recv, 1*SAT, 20)
    template = node.build_block_template(main_addr)
    order = [t['txid'] for t in template['txs'][1:]]
    check('mempool按费率优先打包', '费率优先',
          order.index(high['txid']) < order.index(low['txid']),
          f"high_rate={node.tx_fee_rate(high):.2f} low_rate={node.tx_fee_rate(low):.2f}")
    node.generate_to_address(1, main_addr)
    v = node.validate_chain()
    check('全链校验(主节点)', '全链校验', v['valid'], str(v)[:140])
    consensus_rejects(node, main_addr, recv)
    wallet_tests(node, main_addr, recv)
    fork_tests()
    network_persistence_tests()
    seed_tests()
    platform_tests()
    ui_rpc_tests()
    return node

def consensus_rejects(node, main_addr, recv):
    tx = node.create_and_send(recv, 1*SAT, 5)
    node.mempool = [t for t in node.mempool if t['txid'] != tx['txid']]
    def variant(mut):
        bad = copy.deepcopy(tx); mut(bad); bad['txid'] = cycd.compute_txid(bad); return bad
    def tamper_sig(bad):
        items = cycd.parse_pushes(bytes.fromhex(bad['inputs'][0]['script_sig']))
        sig = bytearray(items[0]); sig[10] ^= 1
        bad['inputs'][0]['script_sig'] = (cycd.push_data(bytes(sig))
                                          + cycd.push_data(items[1])).hex()
    expect_error('签名篡改拒绝', 'ECDSA验签',
                 lambda: node.accept_tx(variant(tamper_sig)), '签名')
    expect_error('未知输入拒绝', 'UTXO',
                 lambda: node.accept_tx(variant(
                     lambda b: b['inputs'][0].update(txid='11'*32))), '')
    expect_error('重复输入拒绝', '双花',
                 lambda: node.accept_tx(variant(
                     lambda b: b['inputs'].append(copy.deepcopy(b['inputs'][0])))), '重复')
    expect_error('输出超输入拒绝', 'fee=输入-输出',
                 lambda: node.accept_tx(variant(
                     lambda b: (b['outputs'][0].update(amount_sat=10**15),
                                b.update(fee_sat=-1)))), '')
    expect_error('负数输出拒绝', '金额校验',
                 lambda: node.accept_tx(variant(
                     lambda b: b['outputs'][0].update(amount_sat=-5))), '')
    expect_error('粉尘输出拒绝', '粉尘546',
                 lambda: node.accept_tx(variant(
                     lambda b: b['outputs'][0].update(amount_sat=100))), '粉尘')
    expect_error('金额溢出拒绝', '总量上限',
                 lambda: node.accept_tx(variant(
                     lambda b: b['outputs'][0].update(amount_sat=22_000_000*SAT))), '')
    # nLockTime
    template = node.build_block_template(main_addr)
    lock_tx = copy.deepcopy(tx); lock_tx['locktime'] = node.height + 100
    node._sign_tx(lock_tx, [u for u in node.list_unspent()
                            if u['txid'] == tx['inputs'][0]['txid']])
    lock_tx['txid'] = cycd.compute_txid(lock_tx)
    template['txs'] = [template['txs'][0], lock_tx]
    template['fees_sat'] = lock_tx['fee_sat']
    template['txs'][0] = node._make_coinbase(template['height'], main_addr,
        cycd.subsidy_sat(template['height']) + lock_tx['fee_sat'], lock_tx['fee_sat'],
        timestamp=template['timestamp'])
    template['merkle_root'] = cycd.merkle_root([t['txid'] for t in template['txs']])
    expect_error('nLockTime未到期区块拒绝', 'nLockTime',
                 lambda: node.accept_block(mine_template(node, copy.deepcopy(template))),
                 'nLockTime')
    # coinbase 多拿 1 sat
    template = node.build_block_template(main_addr)
    template['txs'][0]['outputs'][0]['amount_sat'] += 1
    template['txs'][0]['txid'] = cycd.compute_txid(template['txs'][0])
    template['merkle_root'] = cycd.merkle_root([t['txid'] for t in template['txs']])
    expect_error('coinbase多拿1sat拒绝', '补贴+手续费上限',
                 lambda: node.accept_block(mine_template(node, template)), '多拿')
    # MTP / 未来时间戳
    for name, ts, needle in [('MTP时间戳拒绝', node.median_time_past(), 'MTP'),
                             ('未来2小时时间戳拒绝', int(time.time())+3*3600, '+2')]:
        template = node.build_block_template(main_addr)
        template['timestamp'] = ts
        expect_error(name, '时间戳规则',
                     lambda t=template: node.accept_block(mine_template(node, t)), needle)
    # 同块双花
    template = node.build_block_template(main_addr)
    template['txs'] = [template['txs'][0], tx, conflict_of(node, tx, recv)]
    fees = sum(t['fee_sat'] for t in template['txs'][1:])
    template['fees_sat'] = fees
    template['txs'][0] = node._make_coinbase(template['height'], main_addr,
        cycd.subsidy_sat(template['height']) + fees, fees,
        timestamp=template['timestamp'])
    template['merkle_root'] = cycd.merkle_root([t['txid'] for t in template['txs']])
    expect_error('同块双花拒绝', '双花',
                 lambda: node.accept_block(mine_template(node, template)), '')
    # 跨块双花：tx 确认后再提交冲突
    node.accept_tx(tx); node.generate_to_address(1, main_addr)
    expect_error('跨块双花拒绝', '双花',
                 lambda: node.accept_tx(conflict_of(node, tx, recv)), '')
    # 区块 1MB 上限（注入小上限验证打包与拒绝）
    small, _ = make_node('blocksize', 38732, 38733, _test_max_block_size=500)
    saddr = small.state()['addresses'][0]['address']
    small.generate_to_address(101, saddr)
    srecv = small.new_address('收款')
    for _ in range(2):
        small.create_and_send(srecv, 1*SAT, 5)
    template = small.build_block_template(saddr)
    check('区块大小上限打包不超限', '1MB上限',
          small.block_size_of(template) <= 500,
          f"size={small.block_size_of(template)} txs={len(template['txs'])}")
    big = small.build_block_template(saddr)
    for _ in range(10):
        big['txs'][0]['outputs'].append(
            {'address': saddr, 'amount_sat': 0, 'type': 'p2pkh',
             'script_pubkey': cycd.address_to_script(saddr).hex()})
    big['txs'][0]['txid'] = cycd.compute_txid(big['txs'][0])
    big['merkle_root'] = cycd.merkle_root([t['txid'] for t in big['txs']])
    expect_error('区块超1MB拒绝', '1MB上限',
                 lambda: small.accept_block(mine_template(small, big)), '1MB')

def conflict_of(node, tx, recv):
    utxo = {'txid': tx['inputs'][0]['txid'], 'vout': tx['inputs'][0]['vout'],
            'address': None, 'amount_sat': None, 'type': 'p2pkh',
            'script_pubkey': None}
    # 从链上找原 UTXO
    for b in node.chain:
        for t in b['txs']:
            if t['txid'] == utxo['txid']:
                out = t['outputs'][utxo['vout']]
                utxo.update(address=out['address'], amount_sat=out['amount_sat'],
                            script_pubkey=out['script_pubkey'], type=out['type'])
    bad = {'version': 1, 'locktime': 0,
           'inputs': [{'txid': utxo['txid'], 'vout': utxo['vout'],
                       'sequence': 0xffffffff, 'script_sig': ''}],
           'outputs': [{'address': recv, 'amount_sat': utxo['amount_sat'] - 1000,
                        'script_pubkey': cycd.address_to_script(recv).hex(),
                        'type': 'p2pkh'}],
           'fee_sat': 1000, 'timestamp': int(time.time()), 'coinbase': False}
    node._sign_tx(bad, [utxo]); bad['txid'] = cycd.compute_txid(bad)
    return bad

def wallet_tests(node, main_addr, recv):
    wif = node.dump_wif(main_addr)
    other, _ = make_node('wif', 38832, 38833)
    check('WIF往返同地址', 'WIF导入导出', other.import_wif(wif) == main_addr)
    # keypool
    pool_before = len(node.wallet['keypool'])
    addr = node.new_address('keypool测试')
    check('keypool取地址并补池', 'keypool',
          pool_before == 100 and len(node.wallet['keypool']) == 100
          and addr.startswith('C'))
    mode = oct(os.stat(node._wallet_path()).st_mode & 0o777)
    check('wallet.dat权限600', '未加密保管', mode == '0o600', mode)
    # 旧 wallet.json 迁移
    mig_dir = '/tmp/cyc-test-migrate'; shutil.rmtree(mig_dir, ignore_errors=True)
    os.makedirs(mig_dir)
    entry = node.wallet_entry(main_addr)
    with open(os.path.join(mig_dir, 'wallet.json'), 'w') as f:
        json.dump({'addresses': [{'address': main_addr, 'label': '旧',
                                  'privkey_hex': entry['privkey_hex'],
                                  'pubkey': entry['pubkey']}]}, f)
    mig = cycd.Node(mig_dir, rpcport=38932, p2pport=38933,
                    _test_pow_limit_target=EASY)
    check('旧wallet.json迁移不丢', '迁移',
          mig.wallet_entry(main_addr) is not None
          and mig.dump_wif(main_addr) == wif)
    # 损坏链文件明确报错
    bad_dir = '/tmp/cyc-test-corrupt'; shutil.rmtree(bad_dir, ignore_errors=True)
    os.makedirs(os.path.join(bad_dir, 'blocks'))
    with open(os.path.join(bad_dir, 'blocks', 'blocks.json'), 'w') as f:
        f.write('{not json')
    expect_error('损坏链文件明确报错', '持久化',
                 lambda: cycd.Node(bad_dir, rpcport=39032, p2pport=39033,
                                   _test_pow_limit_target=EASY), '损坏')

def fork_tests():
    a, _ = make_node('fork-a', 39132, 39133)
    b, _ = make_node('fork-b', 39232, 39233)
    a_addr = a.state()['addresses'][0]['address']
    b_addr = b.state()['addresses'][0]['address']
    check('分叉同祖先创世', '分叉', a.tip['hash'] == b.tip['hash'])
    a.generate_to_address(5, a_addr)
    b.generate_to_address(3, b_addr)
    b_immature_before = b.balances()['immature_sat']
    for block in a.chain[1:]:
        b.accept_block(copy.deepcopy(block), broadcast=False)
    check('深分叉重组主链一致', '最重链/reorg',
          b.height == 5 and b.tip['hash'] == a.tip['hash'],
          f"A#{a.height} {a.tip['hash'][:12]} B#{b.height} {b.tip['hash'][:12]}")
    check('孤块coinbase余额消失', 'reorg',
          b_immature_before == 150*SAT and b.balances(b_addr)['total_sat'] == 0,
          f"before={b_immature_before/SAT} after={b.balances(b_addr)['total_sat']/SAT}")
    tips = b.chain_tips()
    check('getchaintips分叉输出', 'getchaintips',
          any(t['status'] == 'active' and t['height'] == 5 for t in tips)
          and any(t['status'] == 'valid-fork' and t['branchlen'] == 3 for t in tips),
          str([(t['height'], t['status'], t['branchlen']) for t in tips]))
    for block in b.chain[1:]:
        pass
    # A 接收 B 的分叉块不重组（工作量较小）
    fork_blocks = [blk for blk in b.blocks.values() if blk['hash'] not in set(b.main_hashes)]
    for block in sorted(fork_blocks, key=lambda x: x['height']):
        a.accept_block(copy.deepcopy(block), broadcast=False)
    check('短分叉不触发重组', '最重链', a.height == 5 and a.tip['hash'] == b.tip['hash'])
    # 1 块分叉
    a.generate_to_address(1, a_addr)
    b.generate_to_address(1, b_addr)
    check('1块分叉形成', '分叉', a.height == b.height == 6 and a.tip['hash'] != b.tip['hash'])
    b.generate_to_address(1, b_addr)
    for block in b.chain[6:]:
        a.accept_block(copy.deepcopy(block), broadcast=False)
    check('1块分叉重组收敛', 'reorg', a.height == 7 and a.tip['hash'] == b.tip['hash'],
          f"A#{a.height} {a.tip['hash'][:12]} B#{b.height} {b.tip['hash'][:12]}")
    # 孤块暂存与连接
    c, _ = make_node('orphan', 39332, 39333)
    result = c.accept_block(copy.deepcopy(a.chain[2]), broadcast=False)
    check('孤块暂存', '孤块', result == 'orphan' and c.height == 0)
    c.accept_block(copy.deepcopy(a.chain[1]), broadcast=False)
    check('父块到齐孤块连接', '孤块', c.height == 2)
    # 回滚普通交易回 mempool
    fund, _ = make_node('rollback', 39432, 39433)
    f_addr = fund.state()['addresses'][0]['address']
    fund.generate_to_address(101, f_addr)
    f_recv = fund.new_address('收款')
    tx = fund.create_and_send(f_recv, 2*SAT, 5)
    fund.generate_to_address(1, f_addr)   # 102 确认
    other, _ = make_node('rollback2', 39532, 39533)
    o_addr = other.state()['addresses'][0]['address']
    for block in fund.chain[1:102]:
        other.accept_block(copy.deepcopy(block), broadcast=False)
    other.generate_to_address(2, o_addr)  # 103 更重
    for block in other.chain[102:]:
        fund.accept_block(copy.deepcopy(block), broadcast=False)
    check('重组后普通交易回mempool', 'reorg回mempool',
          fund.height == 103 and any(t['txid'] == tx['txid'] for t in fund.mempool),
          f"height={fund.height} mempool={len(fund.mempool)}")
    fund.generate_to_address(1, f_addr)
    check('回mempool交易重新确认', 'reorg',
          fund.balances(f_recv)['available_sat'] == 2*SAT
          and fund.validate_chain()['valid'])

def http_json(port, path, data=None, headers=None, host='127.0.0.1'):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(f'http://{host}:{port}{path}', data=body,
        headers={'Content-Type': 'application/json', **(headers or {})},
        method='POST' if data is not None else 'GET')
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()

def network_persistence_tests():
    a, _ = make_node('p2p-a', 39832, 39833)
    b, _ = make_node('p2p-b', 39932, 39933)
    a_addr = a.state()['addresses'][0]['address']
    b_addr = b.state()['addresses'][0]['address']
    a.generate_to_address(3, a_addr); b.generate_to_address(2, b_addr)
    a.start_p2p(); b.start_p2p()
    b.add_node('127.0.0.1:39833')
    for _ in range(40):
        if b.height == 3 and b.tip['hash'] == a.tip['hash']:
            break
        time.sleep(0.25)
    check('P2P分叉同步收敛', 'P2P+reorg', b.height == 3 and b.tip['hash'] == a.tip['hash'],
          f"A#{a.height} {a.tip['hash'][:12]} B#{b.height} {b.tip['hash'][:12]}")
    for node in (a, b):
        for peer in list(node.peers):
            try: peer['sock'].close()
            except Exception: pass
        node.peers = []
    time.sleep(0.5)
    b.generate_to_address(2, b_addr); a.generate_to_address(1, a_addr)
    a.add_node('127.0.0.1:39933')
    for _ in range(40):
        if a.height == 5 and a.tip['hash'] == b.tip['hash']:
            break
        time.sleep(0.25)
    check('P2P断线重连收敛', 'P2P+reorg', a.height == 5 and a.tip['hash'] == b.tip['hash'],
          f"A#{a.height} {a.tip['hash'][:12]} B#{b.height} {b.tip['hash'][:12]}")
    sock = socket.create_connection(('127.0.0.1', 39833), timeout=5)
    sock.sendall(b'not json at all\n{"command":"block","block":{"hash":"zz"}}\n\x00\xff\n')
    time.sleep(0.5); sock.close()
    check('畸形P2P消息不崩', '网络安全', a.state()['height'] == 5)
    # 子进程持久化
    datadir = '/tmp/cyc-test-subprocess'; shutil.rmtree(datadir, ignore_errors=True)
    def start_proc():
        return subprocess.Popen([sys.executable, os.path.join(SRC, 'cycd-bin'),
            '-datadir', datadir, '-rpcport', '40032', '-port', '40033',
            '-dnsseed=0'],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    def cli(*cmd):
        return subprocess.run([sys.executable, os.path.join(SRC, 'cyc-cli'),
            '-datadir', datadir, '-rpcport', '40032', *cmd],
            capture_output=True, text=True, timeout=60)
    proc = start_proc()
    try:
        r = None
        for _ in range(50):
            if os.path.exists(os.path.join(datadir, '.cookie')):
                r = cli('getblockcount')
                if r.returncode == 0:
                    break
            time.sleep(0.2)
        check('cycd -datadir启动+cli getblockcount', 'Core包模式',
              r is not None and r.returncode == 0 and r.stdout.strip() == '0',
              r.stdout.strip() if r else '')
        structure = ['blocks/blocks.json', 'chainstate/utxo.json',
                     'wallets/default/wallet.dat', 'cyc.conf', 'debug.log',
                     '.cookie', 'mempool.dat', 'peers.dat', 'banlist.json']
        missing = [p for p in structure if not os.path.exists(os.path.join(datadir, p))]
        check('数据目录结构', 'Core包模式', not missing, f'missing={missing}')
        status, _ = http_json(40032, '/rpc', {'method': 'getblockcount', 'params': []})
        check('RPC无cookie拒绝', 'RPC鉴权', status == 401, f'status={status}')
        local_ip = socket.gethostbyname(socket.gethostname())
        if not local_ip.startswith('127.'):
            try:
                s = socket.create_connection((local_ip, 40032), timeout=2)
                s.close(); bound_local = False
            except Exception:
                bound_local = True
            check('RPC只绑127.0.0.1', '网络安全', bound_local, local_ip)
        addr_before = cli('listaddresses').stdout
        r = cli('stop'); proc.wait(timeout=15)
        check('cli stop正常停止', '持久化', r.returncode == 0)
        proc = start_proc()
        for _ in range(50):
            r = cli('listaddresses')
            if r.returncode == 0:
                break
            time.sleep(0.2)
        check('重启钱包不丢', '持久化', r.stdout == addr_before)
        proc.kill(); proc.wait(timeout=10)
        proc = start_proc()
        for _ in range(50):
            r = cli('getblockcount')
            if r.returncode == 0:
                break
            time.sleep(0.2)
        check('kill-9后重启链钱包不坏', '崩溃恢复',
              r.returncode == 0 and cli('listaddresses').stdout == addr_before,
              r.stdout.strip())
        cli('stop'); proc.wait(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()

def platform_tests():
    # 各平台默认数据目录（Windows=%APPDATA%\CYC，Bitcoin Core 风格）
    real_platform = sys.platform
    real_appdata = os.environ.get('APPDATA')
    try:
        sys.platform = 'win32'
        os.environ['APPDATA'] = r'C:\Users\test\AppData\Roaming'
        check('Windows默认datadir为%APPDATA%\\CYC', '平台适配',
              cycd.default_datadir() ==
              os.path.join(r'C:\Users\test\AppData\Roaming', 'CYC'),
              cycd.default_datadir())
        del os.environ['APPDATA']
        check('Windows无APPDATA时回退Roaming', '平台适配',
              cycd.default_datadir().endswith(
                  os.path.join('AppData', 'Roaming', 'CYC')),
              cycd.default_datadir())
        sys.platform = 'darwin'
        check('Mac默认datadir不变', '平台适配',
              cycd.default_datadir().endswith('Library/Application Support/CYC'),
              cycd.default_datadir())
        sys.platform = 'linux'
        check('Linux默认datadir不变', '平台适配',
              cycd.default_datadir().endswith('/.cyc'),
              cycd.default_datadir())
    finally:
        sys.platform = real_platform
        if real_appdata is None:
            os.environ.pop('APPDATA', None)
        else:
            os.environ['APPDATA'] = real_appdata

def seed_tests():
    # 内置种子常量正确
    check('内置种子地址', '种子节点',
          cycd.SEED_NODES == ['43.136.33.228:28333'], str(cycd.SEED_NODES))
    # 模拟种子：已有 3 块；空数据节点只靠种子自动连接同步
    seed, _ = make_node('seed', 40332, 40333)
    seed_addr = seed.state()['addresses'][0]['address']
    seed.generate_to_address(3, seed_addr)
    seed.start_p2p()
    fresh, fresh_dir = make_node('seed-fresh', 40432, 40433,
                                 seed_nodes=['127.0.0.1:40333'])
    check('空节点起步高度0', '种子节点', fresh.height == 0)
    fresh.start_p2p()  # 不手动 addnode，全靠种子自动连接
    for _ in range(60):
        if fresh.height == 3 and fresh.tip['hash'] == seed.tip['hash']:
            break
        time.sleep(0.25)
    check('种子自动连接并同步区块', '种子节点',
          fresh.height == 3 and fresh.tip['hash'] == seed.tip['hash'],
          f"fresh#{fresh.height} peers={fresh.peer_info()}")
    check('种子地址持久化peers.dat', '种子节点',
          '127.0.0.1:40333' in fresh.known_peers
          and '127.0.0.1:40333' in json.load(
              open(os.path.join(fresh_dir, 'peers.dat'))))
    # 地址交换：第三方节点连种子后，新节点经 getaddr/addr 学到它并自动连接
    third, _ = make_node('seed-third', 40532, 40533,
                         seed_nodes=['127.0.0.1:40333'])
    third.start_p2p()
    for _ in range(60):
        if '127.0.0.1:40533' in fresh.known_peers:
            break
        time.sleep(0.25)
    # fresh 已连种子时学不到后来者，断开重连后经 addr 学到 third
    if '127.0.0.1:40533' not in fresh.known_peers:
        for peer in list(fresh.peers):
            try: peer['sock'].close()
            except Exception: pass
        for _ in range(80):
            if '127.0.0.1:40533' in fresh.known_peers:
                break
            time.sleep(0.25)
    check('addr交换学到第三方地址', '地址交换',
          '127.0.0.1:40533' in fresh.known_peers,
          f"known={fresh.known_peers}")
    for _ in range(60):
        if '127.0.0.1:40533' in fresh._outbound_addrs():
            break
        time.sleep(0.25)
    check('学到地址后自动连接', '地址交换',
          '127.0.0.1:40533' in fresh._outbound_addrs(),
          f"outbound={fresh._outbound_addrs()}")
    check('出站连接不超上限', '地址交换',
          len(fresh._outbound_addrs()) <= cycd.MAX_OUTBOUND_PEERS)
    for node in (seed, fresh, third):
        node._connect_stop.set()
        for peer in list(node.peers):
            try: peer['sock'].close()
            except Exception: pass
    # 种子不可达：节点正常运行、后台退避重试、不崩
    lone, _ = make_node('seed-lone', 40632, 40633,
                        seed_nodes=['127.0.0.1:40999'])
    lone.start_p2p()
    time.sleep(3)
    backoff = lone._peer_backoff.get('127.0.0.1:40999')
    check('种子不可达节点不崩', '种子节点',
          lone.state()['height'] == 0 and lone.height == 0)
    check('种子不可达后台退避重试', '种子节点',
          backoff is not None and backoff[1] >= 1
          and backoff[0] > time.time() - 1,
          f'backoff={backoff}')
    lone._connect_stop.set()

def ui_rpc_tests():
    from http.server import ThreadingHTTPServer
    node, _ = make_node('ui', 40132, 40133)
    addr = node.state()['addresses'][0]['address']
    recv = node.new_address('收款')
    node.generate_to_address(101, addr)
    httpd = ThreadingHTTPServer(('127.0.0.1', 40132), cycd.make_handler(node))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    peer, _ = make_node('ui-peer', 40232, 40233)
    peer.start_p2p()
    def api(name, path, data=None):
        status, raw = http_json(40132, path, data)
        check('UI按钮:'+name, 'UI真实路径', status == 200, f'status={status}')
        return json.loads(raw) if status == 200 and raw[:1] == b'{' else raw
    status, raw = http_json(40132, '/')
    check('UI按钮:首页', 'UI真实路径', status == 200 and b'CYC' in raw
          and b'Balances' in raw and b'Recent transactions' in raw
          and b'Pay to:' in raw and b'Create new receiving address' in raw)
    status, raw = http_json(40132, '/icon.png')
    check('UI按钮:图标', 'UI真实路径', status == 200 and len(raw) > 1000,
          f'bytes={len(raw)}')
    api('总览state', '/api/state')
    api('区块详情', '/api/block?key=1')
    api('搜索', '/api/search?q=1')
    # 区块列表翻页：101 块后翻到创世块
    p0 = api('区块翻页第0页', '/api/blocks?page=0&per_page=20')
    check('翻页:最新页20条高度范围', 'Block Explorer翻页',
          len(p0['blocks']) == 20 and p0['from_height'] == 101
          and p0['to_height'] == 82 and p0['has_older'] and not p0['has_newer'],
          f"from={p0['from_height']} to={p0['to_height']} pages={p0['total_pages']}")
    plast = api('区块翻页末页', f"/api/blocks?page={p0['total_pages']-1}&per_page=20")
    check('翻页:末页到创世块#0', 'Block Explorer翻页',
          plast['to_height'] == 0 and plast['blocks'][-1]['height'] == 0
          and not plast['has_older'] and plast['has_newer'],
          f"to={plast['to_height']} n={len(plast['blocks'])}")
    pgen = api('区块翻页Genesis钳制', '/api/blocks?page=999999&per_page=20')
    check('翻页:超界页钳制到末页', 'Block Explorer翻页',
          pgen['page'] == p0['total_pages'] - 1 and pgen['to_height'] == 0)
    # 区块内转账明细：coinbase 标注 + 普通转账 from/to/fee
    blk1 = api('区块明细coinbase', '/api/block?key=1')
    d0 = blk1['tx_details'][0]
    check('明细:coinbase标注/接收地址/金额/手续费0', '区块转账明细',
          d0['coinbase'] and d0['inputs'][0]['coinbase']
          and d0['outputs'][0]['address'] == addr
          and d0['total_out_sat'] == 50 * SAT and d0['fee_sat'] == 0
          and len(d0['txid']) == 64)
    new_addr = api('新建地址(keypool)', '/api/newaddress', {'label': 'UI测试'})['address']
    api('改标签', '/api/setlabel', {'address': new_addr, 'label': 'UI标签'})
    api('发送预估', '/api/estimate', {'to': recv, 'amount': 1, 'fee_rate': 5})
    api('发送', '/api/send', {'to': recv, 'amount': 1, 'fee_rate': 5})
    api('手动挖块generate', '/api/generate', {'n': 1, 'miner': addr, 'threads': 1})
    api('手动挖块P2PK', '/api/generate',
        {'n': 1, 'miner': addr, 'threads': 1, 'coinbase_style': 'p2pk'})
    blk_tx = api('区块明细转账块', '/api/block?key=102')
    plain = [d for d in blk_tx['tx_details'] if not d['coinbase']]
    check('明细:普通转账from/to/金额/手续费', '区块转账明细',
          len(plain) == 1 and plain[0]['inputs'][0]['address'] == addr
          and any(o['address'] == recv and o['amount_sat'] == SAT
                  for o in plain[0]['outputs'])
          and plain[0]['fee_sat'] > 0
          and plain[0]['total_in_sat'] - plain[0]['total_out_sat']
          == plain[0]['fee_sat'],
          f"plain={len(plain)}")
    api('开始挖矿', '/api/startmining', {'miner': addr, 'threads': 1})
    time.sleep(0.3)
    api('停止挖矿', '/api/stopmining', {})
    api('连接节点addnode', '/api/addnode', {'node': '127.0.0.1:40233'})
    api('校验全链', '/api/validatechain', {})
    api('控制台console', '/api/console', {'method': 'getblockcount', 'params': []})
    wif = node.dump_wif(addr)
    api('导入私钥', '/api/importwif', {'wif': wif, 'label': 'UI导入'})
    api('查看私钥', '/api/dumpwif', {'address': addr, 'confirm': True})
    status, raw = http_json(40132, '/api/backup')
    check('UI按钮:备份wallet.dat', 'UI真实路径',
          status == 200 and b'keypool' in raw, f'status={status}')
    # LAN 模式私钥/备份拒绝
    lan_node, _ = make_node('lan', 40432, 40433)
    lan_node.lan = True
    httpd3 = ThreadingHTTPServer(('0.0.0.0', 40432), cycd.make_handler(lan_node))
    threading.Thread(target=httpd3.serve_forever, daemon=True).start()
    local_ip = socket.gethostbyname(socket.gethostname())
    if not local_ip.startswith('127.'):
        lan_addr = lan_node.state()['addresses'][0]['address']
        status, _ = http_json(40432, '/api/dumpwif',
                              {'address': lan_addr, 'confirm': True}, host=local_ip)
        check('LAN模式私钥接口拒绝', '网络安全', status == 400, f'status={status}')
        status, _ = http_json(40432, '/api/backup', host=local_ip)
        check('LAN模式备份接口拒绝', '网络安全', status == 400, f'status={status}')
    httpd3.shutdown()
    # RPC 全命令冒烟
    raw_tx = node.create_and_send(recv, 1*SAT, 5)
    node.mempool = [t for t in node.mempool if t['txid'] != raw_tx['txid']]
    raw_hex = cycd.serialize_tx(raw_tx).hex()
    rpc_cases = [
        ('getblockcount', []), ('getbestblockhash', []), ('getblockhash', [1]),
        ('getblock', [1]), ('getchaintips', []), ('getdifficulty', []),
        ('getbalance', []), ('getwalletinfo', []), ('getnewaddress', ['rpc']),
        ('listaddresses', []), ('setlabel', [addr, '主钱包']),
        ('estimatesmartfee', [6]), ('decoderawtransaction', [raw_hex]),
        ('sendrawtransaction', [raw_hex]), ('getmininginfo', []),
        ('dumpprivkey', [addr]), ('importprivkey', [wif, 'rpc导入']),
        ('validateaddress', [addr]), ('listunspent', []),
        ('listtransactions', [5]), ('getmempoolinfo', []),
        ('getrawmempool', []), ('getrawmempool', [True]),
        ('getpeerinfo', []), ('getconnectioncount', []),
        ('setban', ['203.0.113.9']), ('listbanned', []), ('clearbanned', []),
        ('getinfo', []), ('getnetworkinfo', []), ('getblockchaininfo', []),
        ('validatechain', []), ('backupwallet', []), ('keypoolrefill', []),
        ('help', []), ('sendtoaddress', [recv, 0.5, 5]),
        ('generatetoaddress', [1, addr]), ('startmining', [addr, 1]),
        ('stopmining', []),
    ]
    for method, params in rpc_cases:
        try:
            node.rpc(method, params)
            check('RPC:'+method, 'RPC全命令', True)
        except Exception as e:
            check('RPC:'+method, 'RPC全命令', False, str(e)[:100])
    httpd.shutdown()

if __name__ == '__main__':
    started = time.time()
    main()
    passed = sum(1 for r in RESULTS if r['pass'])
    print(f"\n{passed}/{len(RESULTS)} 通过，用时 {time.time()-started:.1f}s")
    with open('/tmp/cyc-test-results.json', 'w') as f:
        json.dump({'results': RESULTS, 'passed': passed, 'total': len(RESULTS),
                   'seconds': round(time.time()-started, 1)}, f, ensure_ascii=False)
    sys.exit(0 if passed == len(RESULTS) else 1)
