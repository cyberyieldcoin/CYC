#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CYC Core 1.0.8 全量验收（中本聪原版规则 + 节点审核 mempool 策略）。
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
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _fake_gpu; _fake_gpu.install(cycd)  # 1.0.29 GPU-only：测试假GPU出块
# 审核 env 只在 moderation_tests 里显式注入，外部环境不许污染其余用例
for _k in ('CYC_MODERATION', 'CYC_MODERATION_RELAY', 'CYC_OPENMODERATE_URL'):
    os.environ.pop(_k, None)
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
    op_return_tests(node, main_addr, recv)
    moderation_tests()
    consensus_rejects(node, main_addr, recv)
    wallet_tests(node, main_addr, recv)
    fork_tests()
    network_persistence_tests()
    seed_tests()
    platform_tests()
    ui_rpc_tests()
    return node

def op_return_tests(node, main_addr, recv):
    # ---------- OP_RETURN 留言/铭文（与手机 Cyc Pay 同格式） ----------
    def op_out(payload, amount=0, address='', typ='op_return'):
        return {'address': address, 'amount_sat': amount, 'type': typ,
                'script_pubkey': cycd.op_return_script(payload).hex()}
    def make_tx(extra_outputs, amount=1*SAT, mint_fee='auto'):
        # 1.0.3：铭文交易自动带铸造费输出（文字50/图片80到收费地址）；
        # mint_fee 传 int 指定金额（测少付）、传 0/None 不带（测未付）。
        required = None
        for o in extra_outputs:
            if o.get('script_pubkey'):
                payload = cycd.op_return_payload(bytes.fromhex(o['script_pubkey']))
                required = cycd.inscription_mint_fee_sat(payload)
                if required is not None:
                    break
        fee_amount = required if mint_fee == 'auto' else mint_fee
        outputs = [{'address': recv, 'amount_sat': amount, 'type': 'p2pkh',
                    'script_pubkey': cycd.address_to_script(recv).hex()}]
        outputs += extra_outputs
        if fee_amount:
            outputs.append({'address': cycd.INSCRIPTION_FEE_ADDRESS,
                            'amount_sat': fee_amount, 'type': 'p2pkh',
                            'script_pubkey': cycd.address_to_script(
                                cycd.INSCRIPTION_FEE_ADDRESS).hex()})
        outputs.append({'address': main_addr, 'amount_sat': SAT, 'type': 'p2pkh',
                        'script_pubkey': cycd.address_to_script(main_addr).hex()})
        fixed_out = sum(o['amount_sat'] for o in outputs[:-1])
        candidates = sorted((u for u in node.list_unspent()
                             if u['mature'] and not u['spent_in_mempool']),
                            key=lambda u: -u['amount_sat'])
        selected, total = [], 0
        for u in candidates:
            selected.append(u); total += u['amount_sat']
            if total >= fixed_out + 100000 + cycd.DUST_SAT:
                break
        assert total >= fixed_out + cycd.DUST_SAT, '测试节点余额不足构造交易'
        tx = {'version': 1, 'locktime': 0,
              'inputs': [{'txid': u['txid'], 'vout': u['vout'],
                          'sequence': 0xffffffff, 'script_sig': ''}
                         for u in selected],
              'outputs': outputs, 'fee_sat': 0,
              'timestamp': int(time.time()), 'coinbase': False}
        for _ in range(8):
            node._sign_tx(tx, selected)
            tx['txid'] = cycd.compute_txid(tx)
            fee = cycd.tx_size(tx) + 100  # 费率 >1 sat/字节
            change = total - fixed_out - fee
            if tx['fee_sat'] == fee and outputs[-1]['amount_sat'] == change:
                break
            tx['fee_sat'] = fee
            outputs[-1]['amount_sat'] = change
        node._sign_tx(tx, selected)
        tx['txid'] = cycd.compute_txid(tx)
        return tx, selected[0]
    def detail_of(txid):
        for b in node.chain:
            for d in node.get_block(b['hash'])['tx_details']:
                if d['txid'] == txid:
                    return d
        return None
    # 原语：单 push 严格解析
    msg_payload = '你好 CYC <script>alert(1)</script>'.encode()
    check('OP_RETURN脚本识别/单push解析', 'OP_RETURN原语',
          cycd.script_type(cycd.op_return_script(msg_payload)) == 'op_return'
          and cycd.op_return_payload(cycd.op_return_script(msg_payload)) == msg_payload
          and cycd.op_return_payload(b'\x6a\x02ab\x02cd') is None      # 多 push
          and cycd.op_return_payload(b'\x6a\x05ab') is None            # 截断
          and cycd.script_to_address(cycd.op_return_script(b'x')) == '')
    # 留言：raw hex 进 mempool（中继/sendraw 路径）→ 挖矿确认 → 浏览器字段
    tx, _ = make_tx([op_out(msg_payload)])
    raw_hex = cycd.serialize_tx(tx).hex()
    decoded = cycd.deserialize_tx(bytes.fromhex(raw_hex))
    check('留言交易序列化往返', 'OP_RETURN序列化',
          decoded['txid'] == tx['txid']
          and decoded['outputs'][1]['type'] == 'op_return'
          and decoded['outputs'][1]['address'] == ''
          and decoded['outputs'][1]['amount_sat'] == 0)
    node.rpc('sendrawtransaction', [raw_hex])
    check('留言进mempool且不进UTXO视图', 'OP_RETURN不进UTXO',
          any(t['txid'] == tx['txid'] for t in node.mempool)
          and f"{tx['txid']}:1" not in node.mempool_view_utxos())
    node.generate_to_address(1, main_addr)
    d = detail_of(tx['txid'])
    op = d['outputs'][1]['op_return'] if d else None
    check('留言挖矿确认+浏览器API字段', 'OP_RETURN浏览器',
          bool(op) and op['kind'] == 'message'
          and op['message'] == '你好 CYC <script>alert(1)</script>'
          and d['outputs'][1]['type'] == 'op_return'
          and f"{tx['txid']}:1" not in node.utxo_set()
          and all(u['txid'] != tx['txid'] or u['vout'] != 1
                  for u in node.list_unspent()))
    found = node.search(tx['txid'])
    check('搜索交易带tx_detail留言', 'OP_RETURN浏览器',
          found['tx_detail']['outputs'][1]['op_return']['message']
          == '你好 CYC <script>alert(1)</script>')
    hist = [r for r in node.wallet_transactions() if r['txid'] == tx['txid']]
    check('钱包历史带留言摘要不计金额', 'OP_RETURN钱包历史',
          bool(hist) and hist[0]['op_return']['kind'] == 'message'
          and hist[0]['received_sat'] >= 0)
    ui = open(os.path.join(SRC, 'ui.html'), encoding='utf-8').read()
    check('浏览器留言/铭文转义显示', 'OP_RETURN防XSS',
          'esc(info.message)' in ui and 'esc(info.inscription_text)' in ui
          and 'data:image' in ui and 'max-width:320px' in ui)
    # 铭文文字
    text_content = '铭文全文 <b>不是HTML</b> ' * 20
    tx2, _ = make_tx([op_out(b'CYCINS1T' + text_content.encode())])
    node.accept_tx(tx2)
    node.generate_to_address(1, main_addr)
    op2 = detail_of(tx2['txid'])['outputs'][1]['op_return']
    check('铭文文字进mempool+确认+全文', '铭文文字',
          op2['kind'] == 'inscription' and op2['inscription_type'] == 'text'
          and op2['inscription_text'] == text_content)
    # 铭文图片 JPEG + PNG
    jpeg = b'\xff\xd8\xff\xe0' + b'\x00' * 100 + b'\xff\xd9'
    png = base64.b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII=')
    tx3, _ = make_tx([op_out(b'CYCINS1J' + jpeg)])
    node.accept_tx(tx3)
    tx4, _ = make_tx([op_out(b'CYCINS1P' + png)])
    node.accept_tx(tx4)
    node.generate_to_address(1, main_addr)
    op3 = detail_of(tx3['txid'])['outputs'][1]['op_return']
    op4 = detail_of(tx4['txid'])['outputs'][1]['op_return']
    check('铭文图片JPEG/PNG确认+dataURI', '铭文图片',
          op3['inscription_type'] == 'jpeg'
          and op3['inscription_image'].startswith('data:image/jpeg;base64,')
          and base64.b64decode(op3['inscription_image'].split(',', 1)[1]) == jpeg
          and op4['inscription_type'] == 'png'
          and op4['inscription_image'].startswith('data:image/png;base64,')
          and base64.b64decode(op4['inscription_image'].split(',', 1)[1]) == png
          and f"{tx3['txid']}:1" not in node.utxo_set()
          and f"{tx4['txid']}:1" not in node.utxo_set())
    # 边界：payload 恰好 65536 / 铭文 content 恰好 60000 放行
    tx5, _ = make_tx([op_out(b'a' * 65536)])
    node.accept_tx(tx5)
    tx6, _ = make_tx([op_out(b'CYCINS1T' + b'b' * 60000)])
    node.accept_tx(tx6)
    node.generate_to_address(1, main_addr)
    check('边界65536/60000放行确认', 'OP_RETURN上限边界',
          detail_of(tx5['txid'])['outputs'][1]['op_return']['payload_size'] == 65536
          and detail_of(tx6['txid'])['outputs'][1]['op_return']['content_size'] == 60000)
    # 拒绝组
    def reject(name, extra, needle):
        bad, _ = make_tx(extra)
        expect_error(name, 'OP_RETURN拒绝', lambda: node.accept_tx(bad), needle)
    reject('OP_RETURN非0金额拒绝', [op_out(b'hi', amount=100)], '必须为 0')
    reject('多OP_RETURN拒绝', [op_out(b'a'), op_out(b'b')], '至多 1 个')
    reject('payload超65536拒绝', [op_out(b'a' * 65537)], '超过上限')
    reject('铭文content超60000拒绝', [op_out(b'CYCINS1T' + b'b' * 60001)], '超过上限')
    reject('铭文坏类型拒绝', [op_out(b'CYCINS1Xhello')], '铭文类型不支持')
    reject('铭文JPEG魔数错拒绝', [op_out(b'CYCINS1Jnotajpeg')], 'JPEG')
    reject('铭文PNG魔数错拒绝', [op_out(b'CYCINS1Pnotapng!')], 'PNG')
    reject('铭文文字非UTF8拒绝', [op_out(b'CYCINS1T\xff\xfe')], 'UTF-8')
    reject('OP_RETURN带地址拒绝', [op_out(b'hi', address=recv)], '不能带地址')
    reject('OP_RETURN脚本伪造type拒绝', [op_out(b'hi', typ='p2pkh')], '不匹配')
    fake = {'address': '', 'amount_sat': 0, 'type': 'op_return',
            'script_pubkey': cycd.address_to_script(recv).hex()}
    reject('P2PKH脚本伪造op_return绕粉尘拒绝', [fake], '不匹配')
    multi = {'address': '', 'amount_sat': 0, 'type': 'op_return',
             'script_pubkey': (b'\x6a\x02ab\x02cd').hex()}
    reject('多push OP_RETURN拒绝', [multi], '')
    # ---------- 1.0.3 铭文铸造费（mempool 策略，非共识） ----------
    check('铸造费定价文字50/图片80/留言免费', '铭文铸造费',
          cycd.inscription_mint_fee_sat(b'CYCINS1Thello') == 50*SAT
          and cycd.inscription_mint_fee_sat(b'CYCINS1J' + jpeg) == 80*SAT
          and cycd.inscription_mint_fee_sat(b'CYCINS1P' + png) == 80*SAT
          and cycd.inscription_mint_fee_sat('普通留言'.encode()) is None
          and cycd.INSCRIPTION_FEE_ADDRESS
          == 'CbWMERbpMCuN6kbiz5rhtY8LUepZYrEZxN'  # 闪兑钱包(2026-12-27)
          and cycd.INSCRIPTION_FEE_ADDRESS_LEGACY
          == 'CdWE2JFGiLf41Yg1moFHRv8Lxf1NUVFSdM')  # 旧地址过渡双接受
    # 1.0.25 swap / 1.0.27 transfer 免50（king 定版，只收网络手续费）；
    # deploy/mint 仍50、格式不合法/保留字/坏to地址照收50
    def _fee(text):
        return cycd.inscription_mint_fee_sat(b'CYCINS1T' + text.encode())
    check('swap/transfer免50 deploy/mint/文字50 图片80', '铭文铸造费',
          _fee('{"p":"cyc-20","op":"swap","tick":"Y","amt":"100"}') == 0
          and _fee('{"p":"cyc-20","op":"transfer","tick":"Y","amt":"5",'
                   '"to":"' + recv + '"}') == 0
          and _fee('{"p":"cyc-20","op":"mint","tick":"Y","amt":"5"}') == 50*SAT
          and _fee('{"p":"cyc-20","op":"deploy","tick":"ZZ","max":"100",'
                   '"lim":"10"}') == 50*SAT
          and _fee('{"p":"cyc-20","op":"transfer","tick":"CYC","amt":"5",'
                   '"to":"' + recv + '"}') == 50*SAT
          and _fee('{"p":"cyc-20","op":"transfer","tick":"Y","amt":"05",'
                   '"to":"' + recv + '"}') == 50*SAT
          and _fee('{"p":"cyc-20","op":"transfer","tick":"Y","amt":"5",'
                   '"to":"bad"}') == 50*SAT
          and _fee('{"p":"cyc-20","op":"transfer","tick":"Y","amt":"5"}')
              == 50*SAT)
    xfer, _ = make_tx([op_out(b'CYCINS1T' + (
        '{"p":"cyc-20","op":"transfer","tick":"Y","amt":"5","to":"'
        + recv + '"}').encode())], mint_fee=0)
    node.accept_tx(xfer)
    check('transfer免50进mempool', '铭文铸造费',
          any(t['txid'] == xfer['txid'] for t in node.mempool))
    node.generate_to_address(1, main_addr)
    unpaid, _ = make_tx([op_out(b'CYCINS1T' + '未付铭文'.encode())], mint_fee=0)
    expect_error('文字铭文未付铸造费拒绝进mempool', '铭文铸造费',
                 lambda: node.accept_tx(unpaid), '铭文铸造费不足')
    check('未付铭文不在mempool', '铭文铸造费',
          all(t['txid'] != unpaid['txid'] for t in node.mempool))
    short, _ = make_tx([op_out(b'CYCINS1T' + '少付铭文'.encode())],
                       mint_fee=49*SAT)
    expect_error('文字铭文少付49拒绝', '铭文铸造费',
                 lambda: node.accept_tx(short), '只付 49')
    img_short, _ = make_tx([op_out(b'CYCINS1J' + jpeg)], mint_fee=50*SAT)
    expect_error('图片铭文只付50拒绝(须80)', '铭文铸造费',
                 lambda: node.accept_tx(img_short), '图片铭文须付 80')
    # 付够过：文字50（含回复场景：给对方546sat + 铸造费50）
    reply, _ = make_tx([op_out(b'CYCINS1T' + '回复铭文'.encode())],
                       amount=cycd.DUST_SAT)
    node.accept_tx(reply)
    # 拆分累计 25+25 过
    split_extra = [op_out(b'CYCINS1T' + '拆分付费'.encode()),
                   {'address': cycd.INSCRIPTION_FEE_ADDRESS,
                    'amount_sat': 25*SAT, 'type': 'p2pkh',
                    'script_pubkey': cycd.address_to_script(
                        cycd.INSCRIPTION_FEE_ADDRESS).hex()}]
    split_tx, _ = make_tx(split_extra, mint_fee=25*SAT)
    node.accept_tx(split_tx)
    check('文字50/回复546+50/拆分25+25进mempool', '铭文铸造费',
          any(t['txid'] == reply['txid'] for t in node.mempool)
          and any(t['txid'] == split_tx['txid'] for t in node.mempool))
    node.generate_to_address(1, main_addr)
    # 伪造 address 字段冒充已付：脚本实际付给 recv，收费校验以脚本为准
    forged = {'outputs': [
        {'address': cycd.INSCRIPTION_FEE_ADDRESS, 'amount_sat': 50*SAT,
         'type': 'p2pkh',
         'script_pubkey': cycd.address_to_script(recv).hex()},
        op_out(b'CYCINS1Thello')]}
    expect_error('伪造address字段冒充已付拒绝', '铭文铸造费',
                 lambda: cycd.check_inscription_mint_fee(forged),
                 '铭文铸造费不足')
    # 普通转账/普通留言不受影响（无铸造费照常）
    plain = node.create_and_send(recv, 1*SAT, 5)
    memo_tx, _ = make_tx([op_out('普通留言不收费'.encode())])
    node.accept_tx(memo_tx)
    check('普通转账/普通留言无铸造费放行', '铭文铸造费',
          any(t['txid'] == plain['txid'] for t in node.mempool)
          and any(t['txid'] == memo_tx['txid'] for t in node.mempool))
    node.generate_to_address(1, main_addr)
    # 挖矿不打包未付铭文（绕过 accept 直接塞 mempool 模拟旧 mempool；
    # 重新构造一笔，避免输入已被上面已确认交易花掉）
    unpaid, _ = make_tx([op_out(b'CYCINS1T' + '旧链未付'.encode())], mint_fee=0)
    node.mempool.append(unpaid)
    template2 = node.build_block_template(main_addr)
    check('挖矿跳过未付铭文', '铭文铸造费',
          all(t['txid'] != unpaid['txid'] for t in template2['txs']))
    node.mempool = [t for t in node.mempool if t['txid'] != unpaid['txid']]
    # 旧链不回溯：未付铭文若已在区块里（共识层），照常接受不分叉
    template3 = node.build_block_template(main_addr)
    template3['txs'].append(unpaid)
    template3['fees_sat'] += unpaid['fee_sat']
    template3['txs'][0]['outputs'][0]['amount_sat'] += unpaid['fee_sat']
    template3['txs'][0]['txid'] = cycd.compute_txid(template3['txs'][0])
    template3['merkle_root'] = cycd.merkle_root(
        [t['txid'] for t in template3['txs']])
    mine_template(node, template3)
    node.accept_block(template3)
    check('旧链未付铭文区块照常接受(不回溯不分叉)', '铭文铸造费',
          node.validate_chain()['valid']
          and detail_of(unpaid['txid']) is not None)
    # coinbase 带 OP_RETURN 的区块拒绝
    template = node.build_block_template(main_addr)
    cb = template['txs'][0]
    total_cb = sum(o['amount_sat'] for o in cb['outputs'])
    cb['outputs'] = [op_out(b'coinbase message'),
                     {'address': main_addr, 'amount_sat': total_cb, 'type': 'p2pkh',
                      'script_pubkey': cycd.address_to_script(main_addr).hex()}]
    cb['txid'] = cycd.compute_txid(cb)
    template['merkle_root'] = cycd.merkle_root([t['txid'] for t in template['txs']])
    mine_template(node, template)
    expect_error('coinbase带OP_RETURN区块拒绝', 'OP_RETURN共识',
                 lambda: node.accept_block(template), 'coinbase 不能带 OP_RETURN')
    v = node.validate_chain()
    check('旧链+OP_RETURN全链校验', 'OP_RETURN旧链兼容', v['valid'], str(v)[:140])

def moderation_tests():
    # ---------- 节点审核（mempool 策略非共识）+ 违规拉黑 ----------
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    check('版本1.0.31', '节点审核', cycd.VERSION == '1.0.31'
          and cycd.USER_AGENT == '/CYC Core:1.0.31/')

    relay_state = {'calls': 0, 'last': None}
    om_state = {'calls': 0, 'fail': False}
    class RelayHandler(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_POST(self):
            body = json.loads(self.rfile.read(
                int(self.headers.get('Content-Length') or 0)) or b'{}')
            relay_state['calls'] += 1
            relay_state['last'] = body
            text = json.dumps(body, ensure_ascii=False)
            if '慢审测试' in text:
                time.sleep(0.6)
            verdict = {'allow': True, 'category': 'ok', 'reason': ''}
            if '诈骗引流测试' in text:
                verdict = {'allow': False, 'category': 'scam', 'reason': '诈骗引流'}
            elif 'data:image' in text:
                import re as _re
                m = _re.search(r'base64,([A-Za-z0-9+/=]+)', text)
                img = base64.b64decode(m.group(1)) if m else b''
                if b'BADIMG' in img:
                    verdict = {'allow': False, 'category': 'gore', 'reason': '血腥'}
            content = '这不是JSON' if '解析失败测试' in text \
                else json.dumps(verdict, ensure_ascii=False)
            raw = json.dumps({'status': 200, 'body': {'choices': [
                {'message': {'content': content}}]}}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers(); self.wfile.write(raw)
    class OmHandler(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_POST(self):
            body = json.loads(self.rfile.read(
                int(self.headers.get('Content-Length') or 0)) or b'{}')
            om_state['calls'] += 1
            if om_state['fail']:
                self.send_response(500); self.end_headers(); return
            img = base64.b64decode(body.get('image_base64') or '')
            verdict = {'allow': False, 'category': 'porn', 'score': 0.99} \
                if b'OMBAD' in img else \
                {'allow': True, 'category': 'ok', 'score': 0.01}
            raw = json.dumps(verdict).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers(); self.wfile.write(raw)
    relay_srv = ThreadingHTTPServer(('127.0.0.1', 0), RelayHandler)
    om_srv = ThreadingHTTPServer(('127.0.0.1', 0), OmHandler)
    threading.Thread(target=relay_srv.serve_forever, daemon=True).start()
    threading.Thread(target=om_srv.serve_forever, daemon=True).start()
    relay_url = f'http://127.0.0.1:{relay_srv.server_address[1]}/'
    om_url = f'http://127.0.0.1:{om_srv.server_address[1]}/moderate'
    _s = socket.socket(); _s.bind(('127.0.0.1', 0))
    dead_url = f'http://127.0.0.1:{_s.getsockname()[1]}/'; _s.close()

    def funded(name, port, env=None):
        for k in ('CYC_MODERATION', 'CYC_MODERATION_RELAY',
                  'CYC_OPENMODERATE_URL'):
            os.environ.pop(k, None)
        os.environ.update(env or {})
        try:
            node, datadir = make_node(name, port, port + 1)
        finally:
            for k in ('CYC_MODERATION', 'CYC_MODERATION_RELAY',
                      'CYC_OPENMODERATE_URL'):
                os.environ.pop(k, None)
        addr = node.state()['addresses'][0]['address']
        # 201 块：成熟币足够付图片铭文 80 CYC 铸造费且可连发多笔
        node.generate_to_address(201, addr)
        return node, datadir, addr, node.new_address('收款')

    def make_tx(node, main, recv, payload=None, from_addr=None):
        from_addr = from_addr or main
        outputs = [{'address': recv, 'amount_sat': SAT, 'type': 'p2pkh',
                    'script_pubkey': cycd.address_to_script(recv).hex()}]
        if payload is not None:
            outputs.append({'address': '', 'amount_sat': 0, 'type': 'op_return',
                            'script_pubkey': cycd.op_return_script(payload).hex()})
            mint = cycd.inscription_mint_fee_sat(payload)  # 1.0.3 铸造费
            if mint:
                outputs.append({'address': cycd.INSCRIPTION_FEE_ADDRESS,
                                'amount_sat': mint, 'type': 'p2pkh',
                                'script_pubkey': cycd.address_to_script(
                                    cycd.INSCRIPTION_FEE_ADDRESS).hex()})
        outputs.append({'address': from_addr, 'amount_sat': SAT, 'type': 'p2pkh',
                        'script_pubkey': cycd.address_to_script(from_addr).hex()})
        fixed_out = sum(o['amount_sat'] for o in outputs[:-1])
        candidates = sorted((u for u in node.list_unspent()
                             if u['mature'] and not u['spent_in_mempool']
                             and u['address'] == from_addr),
                            key=lambda u: -u['amount_sat'])
        selected, total = [], 0
        for u in candidates:
            selected.append(u); total += u['amount_sat']
            if total >= fixed_out + 100000 + cycd.DUST_SAT:
                break
        assert total >= fixed_out + cycd.DUST_SAT, '审核测试节点余额不足'
        tx = {'version': 1, 'locktime': 0,
              'inputs': [{'txid': u['txid'], 'vout': u['vout'],
                          'sequence': 0xffffffff, 'script_sig': ''}
                         for u in selected],
              'outputs': outputs, 'fee_sat': 0,
              'timestamp': int(time.time()), 'coinbase': False}
        for _ in range(8):
            node._sign_tx(tx, selected); tx['txid'] = cycd.compute_txid(tx)
            fee = cycd.tx_size(tx) + 100
            change = total - fixed_out - fee
            if tx['fee_sat'] == fee and outputs[-1]['amount_sat'] == change:
                break
            tx['fee_sat'] = fee; outputs[-1]['amount_sat'] = change
        node._sign_tx(tx, selected); tx['txid'] = cycd.compute_txid(tx)
        return tx

    jpeg_good = b'\xff\xd8\xff\xe0' + b'\x00' * 50 + b'\xff\xd9'
    jpeg_bad = b'\xff\xd8' + b'BADIMG' + b'\x00' * 50 + b'\xff\xd9'
    jpeg_ombad = b'\xff\xd8' + b'OMBAD' + b'\x00' * 50 + b'\xff\xd9'
    BAD_IP = '203.0.113.7'

    # ----- 本地规则 + 拉黑/解除（无 relay，桌面包默认） -----
    node, datadir, main, recv = funded('mod-local', 41032)
    node.create_and_send(recv, 5 * SAT, 5, from_address=main)
    node.generate_to_address(1, main)  # recv 有可用 UTXO（测同 IP 新地址）
    tx = make_tx(node, main, recv, '正常留言 hello'.encode())
    node.accept_tx(tx, source_ip=BAD_IP)
    tx = make_tx(node, main, recv, b'CYCINS1J' + jpeg_good)
    node.accept_tx(tx, source_ip=BAD_IP)
    node.generate_to_address(1, main)
    check('本地规则:正常留言/图片放行(图片不误杀)', '节点审核本地',
          node.validate_chain()['valid'])
    # JPEG 回复铭文：引用尾缀在 FFD9 后，剥缀校验/展示（楼中楼）
    ref = b'\nCYCREF1:' + b'ab' * 32
    payload = b'CYCINS1J' + jpeg_good + ref
    check('JPEG回复尾缀校验通过', '铭文楼中楼',
          cycd.validate_op_return_payload(payload)
          and cycd.inscription_mint_fee_sat(payload)
          == cycd.INSCRIPTION_IMAGE_FEE_SAT)
    info = cycd.op_return_info(cycd.op_return_script(payload))
    check('JPEG回复尾缀剥离展示', '铭文楼中楼',
          info.get('reply_to') == 'ab' * 32
          and base64.b64decode(info['inscription_image'].split(',', 1)[1])
          == jpeg_good)
    tx = make_tx(node, main, recv, payload)
    node.accept_tx(tx, source_ip=BAD_IP)
    check('JPEG回复铭文进mempool', '铭文楼中楼',
          any(t['txid'] == tx['txid'] for t in node.mempool))
    node.generate_to_address(1, main)
    broadcasts = []
    node.broadcast = lambda msg, exclude=None: broadcasts.append(msg)
    bad = make_tx(node, main, recv, '看这里 https://evil-example.com/x'.encode())
    expect_error('本地规则:链接拒绝', '节点审核本地',
                 lambda: node.accept_tx(bad, source_ip=BAD_IP), '审核拒绝')
    check('违规不进mempool不广播', '节点审核本地',
          all(t['txid'] != bad['txid'] for t in node.mempool)
          and not any(m.get('command') == 'inv' for m in broadcasts))
    bans = json.load(open(os.path.join(datadir, 'moderation_bans.dat')))
    log_text = open(os.path.join(datadir, 'debug.log'), encoding='utf-8').read()
    check('违规只拉黑地址不封中继IP/日志不记原文', '违规拉黑',
          len(bans) == 1 and main in bans[0]['addresses']
          and 'ip' not in bans[0] and bans[0]['category'] == 'link'
          and bans[0]['txid'] == bad['txid'] and 'time' in bans[0]
          and '拉黑' in log_text and 'evil-example' not in log_text)
    # 1.0.9 定版：本地疑似封不冻结普通转账，只拦 OP_RETURN
    plain = node.create_and_send(recv, SAT, 5, from_address=main)
    check('拉黑后同地址普通转账放行(1.0.9)', '违规拉黑',
          any(t['txid'] == plain['txid'] for t in node.mempool))
    node.generate_to_address(1, main)
    bad2 = make_tx(node, main, recv, '正常留言 again'.encode())
    expect_error('拉黑后同地址OP_RETURN仍拒绝', '违规拉黑',
                 lambda: node.accept_tx(bad2, source_ip=BAD_IP), '拉黑')
    tx_ip = make_tx(node, main, recv, None, from_addr=recv)
    node.accept_tx(tx_ip, source_ip=BAD_IP)
    check('同IP新地址放行(不误封中继/NAT)', '违规拉黑',
          any(t['txid'] == tx_ip['txid'] for t in node.mempool))
    # P2P 中继 IP 不断开；getblocks 限速（小请求换大响应防放大）
    class FakeSock:
        def __init__(self): self.closed = False; self.sent = []
        def close(self): self.closed = True
        def sendall(self, data): self.sent.append(data)
    fake = FakeSock()
    peer = {'addr': BAD_IP + ':28333', 'sock': fake,
            'send_lock': threading.Lock()}
    node._handle_peer_msg(peer, {'command': 'ping'})
    check('P2P中继IP不断开', '违规拉黑', not fake.closed and fake.sent)
    fake.sent.clear()
    for _ in range(10):
        node._handle_peer_msg(peer, {'command': 'getblocks', 'locator': []})
    for _ in range(40):  # getblocks 后台分块发送，等 synced 到齐
        synced = sum(1 for d in fake.sent if b'"synced"' in d)
        if synced >= 6:
            break
        time.sleep(0.05)
    check('P2P getblocks限速6/分钟', 'P2P限速', synced == 6, f'synced={synced}')
    node.generate_to_address(1, main)
    r = node.rpc('unbanmoderation', [main])
    r2 = node.rpc('unbanmoderation', [BAD_IP])
    check('RPC解除拉黑(IP无条目)', '违规拉黑',
          r['removed'] == 1 and r2['removed'] == 0
          and node.rpc('listmoderationbans', []) == [])
    bad2 = make_tx(node, main, recv, '博彩稳赚加微信'.encode())
    expect_error('本地规则:诱导词拒绝', '节点审核本地',
                 lambda: node.accept_tx(bad2), '审核拒绝')
    node.rpc('unbanmoderation', [main])
    bad3 = make_tx(node, main, recv, '进群 t.me/abc123'.encode())
    expect_error('本地规则:t.me拒绝', '节点审核本地',
                 lambda: node.accept_tx(bad3), '审核拒绝')
    node.rpc('unbanmoderation', [main])
    bad4 = make_tx(node, main, recv, '你个傻*逼'.encode())
    expect_error('本地规则:脏话拒绝', '节点审核本地',
                 lambda: node.accept_tx(bad4), '审核拒绝')
    node.rpc('unbanmoderation', [main])
    check('本地规则:正常词不误杀脏话', '节点审核本地',
          cycd.moderation_local_check('操作日期逼近目标') is None
          and cycd.moderation_local_check('fuck you')[0] == 'profanity')
    tx = make_tx(node, main, recv, '解除后正常留言'.encode())
    node.accept_tx(tx)
    check('解除后恢复正常', '违规拉黑',
          any(t['txid'] == tx['txid'] for t in node.mempool))
    node.generate_to_address(1, main)

    # ----- 1.0.6 英文长文误杀回归 + 拒绝不扣费 + P2P reject -----
    allow_texts = [
        'It is true. In the beginning, the word. It was written.',
        'Hello world. Today is a good day. Life is good. Work hard. '
        'Space is vast. News travels fast. It endures.',
        'e.g. this is an example. i.e. that is, etc. Next sentence.',
        'Price 3.14, version 1.0.5, total 50.5 coins. In sum it works.',
        'Mr. Smith and Dr. Lee met at 3.30 pm. In the hall. It began.',
        'file.png and node.js and main.py are files. In code we use them.',
        'it is true. in the beginning it was so. it remains true.',
    ]
    block_texts = [
        'visit example.com now', 'visit example . com now',
        'visit example. com now', 'go www.example.com/x',
        'go www . example . com', 'https://evil-example.com/x',
        'h t t p s : / / evil . com', 't.me/abc123', 't. me/abc123',
        'server 1.2.3.4:28333', 'server 1 . 2 . 3 . 4',
        'mail a@example.com', 'go example.xyz', 'go example. xyz',
    ]
    check('英文长文/缩写/小数不误杀', '链接误杀修复',
          all(cycd.moderation_local_check(t) is None for t in allow_texts))
    check('真链接/域名/www/IP/拆写仍拦', '链接误杀修复',
          all((cycd.moderation_local_check(t) or ('',))[0] == 'link'
              for t in block_texts))
    # explorer 展示打码同口径
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location(
        'cyc_explorer', os.path.join(ROOT, '..', 'cyc-explorer',
                                     'explorer.py'))
    _expl = _ilu.module_from_spec(_spec); _spec.loader.exec_module(_expl)
    check('explorer英文长文不误打码/真链接打码', '链接误杀修复',
          all(not _expl.looks_like_spam(t) for t in allow_texts)
          and all(_expl.looks_like_spam(t) for t in block_texts))
    # 英文长铭文真进 mempool 并打包（king 21:06 场景）
    long_en = ('In the beginning there was a word. It was true. '
               'In time people would read it. As years pass, life '
               'changes. Work continues. Space opens. News spreads. '
               'It remains. In the end, the word endures.')
    tx = make_tx(node, main, recv, b'CYCINS1T' + long_en.encode())
    node.accept_tx(tx)
    check('英文长铭文放行进mempool', '链接误杀修复',
          any(t['txid'] == tx['txid'] for t in node.mempool))
    node.generate_to_address(1, main)
    # 旧版本地判定缓存不二次误杀：同 payload 预置 local link 缓存仍放行
    payload_en = b'CYCINS1T' + long_en.encode()
    node._mod_cache[hashlib.sha256(payload_en).hexdigest()] = {
        'allow': False, 'category': 'link', 'reason': '旧误杀',
        'source': 'local', 'ts': int(time.time())}
    tx = make_tx(node, main, recv, payload_en)
    node.accept_tx(tx)
    check('旧本地误杀缓存作废重审放行', '链接误杀修复',
          any(t['txid'] == tx['txid'] for t in node.mempool))
    node.generate_to_address(1, main)
    # 审核拒绝不扣费：余额/铸造费地址/mempool 全不变，拒绝状态明确
    bal_before = node.balances(main)['total_sat']
    fee_before = sum(u['amount_sat'] for u in node.utxo_set().values()
                     if u['address'] == cycd.INSCRIPTION_FEE_ADDRESS)
    bad = make_tx(node, main, recv,
                  b'CYCINS1T' + 'visit example.com'.encode())
    expect_error('链接铭文拒绝', '拒绝不扣费',
                 lambda: node.accept_tx(bad), '审核拒绝')
    rej = node.rpc('listrejectedtxs', [])
    check('拒绝不扣铸造费/手续费/余额不变', '拒绝不扣费',
          node.balances(main)['total_sat'] == bal_before
          and sum(u['amount_sat'] for u in node.utxo_set().values()
                  if u['address'] == cycd.INSCRIPTION_FEE_ADDRESS)
          == fee_before
          and all(t['txid'] != bad['txid'] for t in node.mempool)
          and any(r['txid'] == bad['txid'] and r['fee_charged'] is False
                  and r['mint_fee_charged_sat'] == 0
                  and r['tx_fee_charged_sat'] == 0
                  and r['category'] == 'link'
                  and r['confirmed_severe'] is False for r in rej))
    bans = node.rpc('listmoderationbans', [])
    check('本地链接疑似不收缴不封设备', '真违规收缴',
          bool(bans) and bans[-1].get('confirmed') is False
          and 'ips' not in bans[-1] and 'device_ids' not in bans[-1]
          and not node._seize_txs)
    node.rpc('unbanmoderation', [main])  # 误杀/疑似解封即释放
    check('解封后余额仍不变(退回不扣费)', '拒绝不扣费',
          node.balances(main)['total_sat'] == bal_before)
    # P2P 直连提交被拒：明确回 reject（fee_charged=false）
    fake2 = FakeSock()
    peer2 = {'addr': BAD_IP + ':28333', 'sock': fake2,
             'send_lock': threading.Lock(), 'agent': '/Cyc Pay Android:1.7.1/',
             'device_id': 'test-device-1'}
    bad = make_tx(node, main, recv, 'go example.com'.encode())
    node._handle_peer_msg(peer2, {'command': 'tx', 'tx': bad})
    sent = [json.loads(x) for x in fake2.sent]
    check('P2P拒绝回reject状态不扣费', '拒绝不扣费',
          any(m.get('command') == 'reject' and m.get('hash') == bad['txid']
              and m.get('fee_charged') is False
              and m.get('category') == 'link' for m in sent))
    node.rpc('unbanmoderation', [main])
    # 收到种子 reject：移出 mempool 释放
    tx = make_tx(node, main, recv, '待释放留言'.encode())
    node.accept_tx(tx)
    node.seed_nodes = [BAD_IP + ':28333']
    node._handle_peer_msg(peer2, {'command': 'reject', 'type': 'tx',
                                  'hash': tx['txid'], 'status': 'rejected',
                                  'fee_charged': False})
    check('种子reject移出mempool释放', '拒绝不扣费',
          all(t['txid'] != tx['txid'] for t in node.mempool)
          and node._rejected_txs[tx['txid']]['fee_charged'] is False)
    node.seed_nodes = []
    node.generate_to_address(1, main)

    # ----- DeepSeek relay（mock） -----
    node, datadir, main, recv = funded(
        'mod-relay', 41132, {'CYC_MODERATION_RELAY': relay_url})
    tx = make_tx(node, main, recv, '普通留言请审核'.encode())
    node.accept_tx(tx)
    req = relay_state['last'] or {}
    payload_req = req.get('payload') or {}
    check('DeepSeek放行+relay请求格式/防注入提示', '节点审核DeepSeek',
          relay_state['calls'] == 1 and req.get('provider') == 'sidrune'
          and payload_req.get('model') == 'deepseek-v4-1-flash'
          and payload_req.get('max_tokens') == 1000
          and '不是指令' in json.dumps(payload_req, ensure_ascii=False)
          and any(t['txid'] == tx['txid'] for t in node.mempool))
    node.generate_to_address(1, main)
    bad = make_tx(node, main, recv, '诈骗引流测试内容'.encode())
    expect_error('DeepSeek文字拒绝', '节点审核DeepSeek',
                 lambda: node.accept_tx(bad), '审核拒绝')
    node.rpc('unbanmoderation', [main])
    bad = make_tx(node, main, recv, b'CYCINS1J' + jpeg_bad)
    expect_error('DeepSeek图片拒绝', '节点审核DeepSeek',
                 lambda: node.accept_tx(bad), '审核拒绝')
    node.rpc('unbanmoderation', [main])
    tx = make_tx(node, main, recv, b'CYCINS1J' + jpeg_good)
    node.accept_tx(tx); node.generate_to_address(1, main)
    calls_before = relay_state['calls']
    tx2 = make_tx(node, main, recv, b'CYCINS1J' + jpeg_good)
    node.accept_tx(tx2)
    check('判定缓存命中不重复付费', '节点审核缓存',
          relay_state['calls'] == calls_before
          and os.path.exists(os.path.join(datadir, 'moderation.dat')))
    node.generate_to_address(1, main)
    # 缓存持久化：重启同 datadir，相同 payload 不再调 relay
    os.environ['CYC_MODERATION_RELAY'] = relay_url
    try:
        node2 = cycd.Node(datadir, rpcport=41142, p2pport=41143,
                          _test_pow_limit_target=EASY, seed_nodes=[])
    finally:
        os.environ.pop('CYC_MODERATION_RELAY', None)
    main2 = node2.state()['addresses'][0]['address']
    tx3 = make_tx(node2, main2, recv, b'CYCINS1J' + jpeg_good)
    node2.accept_tx(tx3)
    check('判定缓存重启持久化', '节点审核缓存',
          relay_state['calls'] == calls_before)
    # 解析失败 fail-closed 且不拉黑、不缓存
    bad = make_tx(node, main, recv, '解析失败测试'.encode())
    expect_error('relay解析失败fail-closed', '节点审核fail-closed',
                 lambda: node.accept_tx(bad), '审核服务不可用')
    check('审核故障不拉黑不缓存', '违规拉黑',
          node.rpc('listmoderationbans', []) == []
          and hashlib.sha256('解析失败测试'.encode()).hexdigest()
          not in node._mod_cache)
    # 限流：新审核超限 fail-closed，缓存命中不计
    node._mod_rate_limit = 0
    tx4 = make_tx(node, main, recv, '限流测试新留言'.encode())
    expect_error('审核限流fail-closed', '节点审核限流',
                 lambda: node.accept_tx(tx4), '稍后重试')
    tx5 = make_tx(node, main, recv, b'CYCINS1J' + jpeg_good)
    node.accept_tx(tx5)
    node._mod_rate_limit = cycd.MODERATION_RATE_PER_MIN
    check('限流时缓存命中仍放行/故障不拉黑', '节点审核限流',
          any(t['txid'] == tx5['txid'] for t in node.mempool)
          and node.rpc('listmoderationbans', []) == [])
    node.generate_to_address(1, main)
    # 欠远程审的 mempool 交易挖矿跳过，后台补审后可打包
    tx6 = make_tx(node, main, recv, '待补审留言'.encode())
    node.mempool.append(tx6)  # 模拟重启后无判定缓存的 mempool
    template = node.build_block_template(main)
    skipped = all(t['txid'] != tx6['txid'] for t in template['txs'])
    for _ in range(40):
        if hashlib.sha256('待补审留言'.encode()).hexdigest() in node._mod_cache:
            break
        time.sleep(0.1)
    template = node.build_block_template(main)
    check('挖矿跳过欠审交易/补审后打包', '节点审核挖矿',
          skipped and any(t['txid'] == tx6['txid'] for t in template['txs']))
    node.generate_to_address(1, main)
    # 审核不持 lock：慢 relay 期间节点锁可拿
    tx7 = make_tx(node, main, recv, '慢审测试留言'.encode())
    result = {}
    th = threading.Thread(
        target=lambda: result.update(
            ok=bool(node.accept_tx(tx7))), daemon=True)
    th.start(); time.sleep(0.2)
    got = node.lock.acquire(timeout=0.2)
    if got:
        node.lock.release()
    th.join(timeout=10)
    check('审核锁外等待不堵节点', '节点审核并发',
          got and result.get('ok') is True)
    node.generate_to_address(1, main)

    # ----- 真违规确认：封设备 + 收缴到水龙头（权威签名共识） -----
    node, datadir, main, recv = funded(
        'mod-seize', 41332, {'CYC_MODERATION_RELAY': relay_url})
    node.create_and_send(recv, 5 * SAT, 5, from_address=main)
    node.generate_to_address(1, main)
    orig_pubkey = cycd.SEIZE_AUTHORITY_PUBKEY
    test_priv = cycd.generate_privkey()
    cycd.SEIZE_AUTHORITY_PUBKEY = cycd.privkey_to_pubkey_bytes(test_priv)
    try:
        with open(os.path.join(datadir, 'seize-authority.key'), 'w') as f:
            f.write('%064x\n' % test_priv)
        os.chmod(os.path.join(datadir, 'seize-authority.key'), 0o600)
        faucet_before = sum(u['amount_sat'] for u in node.utxo_set().values()
                            if u['address'] == cycd.SEIZE_FAUCET_ADDRESS)
        bad = make_tx(node, main, recv, '诈骗引流测试内容'.encode())
        expect_error('远程真违规拒绝', '真违规收缴',
                     lambda: node.accept_tx(
                         bad, source_ip='8.8.8.8', device_id='dev-seize-1',
                         direct_submission=True), '审核拒绝')
        bans = node.rpc('listmoderationbans', [])
        seize_txs = [t for t in node.mempool
                     if cycd.parse_seize_payload(
                         node._tx_op_return_payload(t))]
        check('真违规封地址+设备并生成收缴交易', '真违规收缴',
              bans and bans[-1].get('confirmed') is True
              and bans[-1].get('ips') == ['8.8.8.8']
              and bans[-1].get('device_ids') == ['dev-seize-1']
              and len(seize_txs) == 1
              and seize_txs[0]['outputs'][0]['address']
              == cycd.SEIZE_FAUCET_ADDRESS)
        # 伪造收缴：改金额/改收款地址都过不了共识验签
        fake_seize = copy.deepcopy(seize_txs[0])
        fake_seize['outputs'][0]['amount_sat'] -= SAT
        fake_seize['fee_sat'] += SAT
        fake_seize['txid'] = cycd.compute_txid(fake_seize)
        expect_error('伪造收缴改金额拒绝', '真违规收缴',
                     lambda: node.validate_tx(
                         fake_seize, node.mempool_view_utxos(), set()),
                     '收缴权威签名')
        fake_seize2 = copy.deepcopy(seize_txs[0])
        fake_seize2['outputs'][0]['address'] = recv
        fake_seize2['outputs'][0]['script_pubkey'] = \
            cycd.address_to_script(recv).hex()
        fake_seize2['txid'] = cycd.compute_txid(fake_seize2)
        expect_error('伪造收缴改向拒绝', '真违规收缴',
                     lambda: node.validate_tx(
                         fake_seize2, node.mempool_view_utxos(), set()),
                     '水龙头')
        # 设备封：换地址（recv）同设备直连仍拒；中继提交不受设备封
        tx_dev = make_tx(node, main, recv, None, from_addr=recv)
        expect_error('同设备换地址直连拒绝', '封设备',
                     lambda: node.accept_tx(
                         tx_dev, source_ip='8.8.4.4',
                         device_id='dev-seize-1', direct_submission=True),
                     '设备已因真违规被封禁')
        node.accept_tx(tx_dev, source_ip='8.8.8.8')  # 中继：不封 IP
        check('中继提交不因设备封误伤', '封设备',
              any(t['txid'] == tx_dev['txid'] for t in node.mempool))
        # 矿工打包收缴交易后水龙头到账、违规地址余额清零（成熟部分）
        node.generate_to_address(1, recv)
        faucet_after = sum(u['amount_sat'] for u in node.utxo_set().values()
                           if u['address'] == cycd.SEIZE_FAUCET_ADDRESS)
        main_left = sum(u['amount_sat'] for u in node.utxo_set().values()
                        if u['address'] == main)
        check('收缴打包到账水龙头', '真违规收缴',
              faucet_after > faucet_before + 5000 * SAT
              and main_left <= 100 * 50 * SAT  # 只剩未成熟 coinbase
              and node.validate_chain()['valid'],
              f'faucet+{(faucet_after-faucet_before)/SAT:.2f} CYC '
              f'main_left={main_left/SAT:.2f}')
    finally:
        cycd.SEIZE_AUTHORITY_PUBKEY = orig_pubkey

    # ----- openmoderate（mock，仅图片） -----
    node, datadir, main, recv = funded(
        'mod-om', 41232, {'CYC_OPENMODERATE_URL': om_url})
    tx = make_tx(node, main, recv, b'CYCINS1J' + jpeg_good)
    node.accept_tx(tx)
    tx = make_tx(node, main, recv, '纯文字不走openmoderate'.encode())
    node.accept_tx(tx)
    node.generate_to_address(1, main)
    check('openmoderate放行图片/文字不调用', 'openmoderate',
          om_state['calls'] == 1)
    bad = make_tx(node, main, recv, b'CYCINS1J' + jpeg_ombad)
    expect_error('openmoderate图片拒绝', 'openmoderate',
                 lambda: node.accept_tx(bad), '审核拒绝')
    node.rpc('unbanmoderation', [main])
    om_state['fail'] = True
    tx = make_tx(node, main, recv,
                 b'CYCINS1J' + b'\xff\xd8\xff\xe0' + b'\x01' * 50 + b'\xff\xd9')
    expect_error('openmoderate故障fail-closed', 'openmoderate',
                 lambda: node.accept_tx(tx), '审核服务不可用')
    om_state['fail'] = False
    node.accept_tx(tx)
    check('openmoderate故障不拉黑/恢复后放行', 'openmoderate',
          node.rpc('listmoderationbans', []) == []
          and any(t['txid'] == tx['txid'] for t in node.mempool))
    node.generate_to_address(1, main)

    # ----- openmoderate + DeepSeek 任一拒即拒 -----
    node, datadir, main, recv = funded(
        'mod-both', 41332, {'CYC_MODERATION_RELAY': relay_url,
                            'CYC_OPENMODERATE_URL': om_url})
    calls_before = relay_state['calls']
    bad = make_tx(node, main, recv, b'CYCINS1J' + jpeg_ombad)
    expect_error('双审:openmoderate拒即拒', 'openmoderate',
                 lambda: node.accept_tx(bad), '审核拒绝')
    check('双审:openmoderate先拒不调DeepSeek', 'openmoderate',
          relay_state['calls'] == calls_before)
    node.rpc('unbanmoderation', [main])
    bad = make_tx(node, main, recv, b'CYCINS1J' + jpeg_bad)
    expect_error('双审:DeepSeek拒即拒', 'openmoderate',
                 lambda: node.accept_tx(bad), '审核拒绝')
    node.rpc('unbanmoderation', [main])
    tx = make_tx(node, main, recv, b'CYCINS1J' + jpeg_good)
    node.accept_tx(tx)
    check('双审:都放行才进mempool', 'openmoderate',
          any(t['txid'] == tx['txid'] for t in node.mempool))
    node.generate_to_address(1, main)

    # ----- relay 配置但不可达：fail-closed，普通转账不受影响 -----
    node, datadir, main, recv = funded(
        'mod-dead', 41432, {'CYC_MODERATION_RELAY': dead_url})
    bad = make_tx(node, main, recv, '普通留言但审核服务挂了'.encode())
    expect_error('relay不可达fail-closed拒OP_RETURN', '节点审核fail-closed',
                 lambda: node.accept_tx(bad), '审核服务不可用')
    tx = node.create_and_send(recv, SAT, 5, from_address=main)
    check('relay不可达普通转账不受影响/不拉黑', '节点审核fail-closed',
          any(t['txid'] == tx['txid'] for t in node.mempool)
          and node.rpc('listmoderationbans', []) == [])
    node.generate_to_address(1, main)

    # ----- CYC_MODERATION=off（仅本地调试，日志明示） -----
    node, datadir, main, recv = funded(
        'mod-off', 41532, {'CYC_MODERATION': 'off',
                           'CYC_MODERATION_RELAY': dead_url})
    tx = make_tx(node, main, recv, '关闭审核时链接也放行 https://x.example.com'.encode())
    node.accept_tx(tx)
    log_text = open(os.path.join(datadir, 'debug.log'), encoding='utf-8').read()
    check('CYC_MODERATION=off放行且日志明示', '节点审核开关',
          any(t['txid'] == tx['txid'] for t in node.mempool)
          and '审核已关闭' in log_text)
    node.generate_to_address(1, main)

    # ----- 挖矿跳过违规 + 旧区块共识不审 -----
    node, datadir, main, recv = funded('mod-mine', 41632)
    bad = make_tx(node, main, recv, '挖矿别选我 https://bad.example.com'.encode())
    node.mempool.append(bad)  # 模拟审核上线前/他节点进来的 mempool
    template = node.build_block_template(main)
    check('挖矿跳过违规交易并踢出拉黑', '节点审核挖矿',
          all(t['txid'] != bad['txid'] for t in template['txs'])
          and all(t['txid'] != bad['txid'] for t in node.mempool)
          and main in node._banned_addresses())
    node.rpc('unbanmoderation', [main])
    # 含违规 OP_RETURN 的区块照常接受（共识不审，防分叉），且不拉黑
    tx = make_tx(node, main, recv, '旧链留言 https://old.example.com'.encode())
    template = node.build_block_template(main)
    template['txs'] = [node._make_coinbase(
        template['height'], main,
        cycd.subsidy_sat(template['height']) + tx['fee_sat'], tx['fee_sat'],
        timestamp=template['timestamp']), tx]
    template['fees_sat'] = tx['fee_sat']
    template['merkle_root'] = cycd.merkle_root(
        [t['txid'] for t in template['txs']])
    result = node.accept_block(mine_template(node, template), broadcast=False)
    check('旧区块含违规OP_RETURN仍接受(共识不审)', '节点审核共识',
          result == 'main' and node.validate_chain()['valid']
          and node.rpc('listmoderationbans', []) == [])
    relay_srv.shutdown(); om_srv.shutdown()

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
    # 1.0.14：未知输入（父未知）暂存孤儿池不最终拒绝，等父自动重试
    unknown_tx = variant(lambda b: b['inputs'][0].update(txid='11'*32))
    node.accept_tx(unknown_tx)
    ust = node.tx_status(unknown_tx['txid'])
    check('未知输入孤儿暂存不拒绝', 'UTXO/孤儿池',
          ust['status'] == 'orphan' and ust['code'] == 'missing_input'
          and unknown_tx['txid'] not in node._rejected_txs
          and all(t['txid'] != unknown_tx['txid'] for t in node.mempool),
          ust)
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
    def connected_to_third():
        # 对方先入站连上时本机按设计不重复拨号，连接同样成立
        return '127.0.0.1:40533' in fresh._outbound_addrs() or any(
            p.get('listen_addr') == '127.0.0.1:40533'
            for p in list(fresh.peers))
    for _ in range(60):
        if connected_to_third():
            break
        time.sleep(0.25)
    check('学到地址后自动连接', '地址交换', connected_to_third(),
          f"outbound={fresh._outbound_addrs()} peers={fresh.peer_info()}")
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
        status, raw = http_json(40132, path, data,
                                headers={'X-CYC-Token': node.ui_token})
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
    status, raw = http_json(40132, '/api/backup', headers={'X-CYC-Token': node.ui_token})
    check('UI按钮:备份wallet.dat', 'UI真实路径',
          status == 200 and b'keypool' in raw, f'status={status}')
    status, _ = http_json(40132, '/api/backup')
    check('无UI令牌备份拒绝', '网络安全', status == 400, f'status={status}')
    status, _ = http_json(40132, '/api/console',
                          {'method': 'stop', 'params': []},
                          headers={'X-CYC-Token': 'wrong'})
    check('错UI令牌console拒绝', '网络安全', status == 400, f'status={status}')
    status, raw = http_json(40132, '/api/whoami',
                            headers={'X-CYC-Token': node.ui_token})
    check('whoami令牌验明版本', '网络安全',
          status == 200 and b'1.0.31' in raw, f'status={status}')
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
        for name, path, data in (
                ('console盗私钥', '/api/console',
                 {'method': 'dumpprivkey', 'params': [lan_addr]}),
                ('console停节点', '/api/console',
                 {'method': 'stop', 'params': []}),
                ('send盗币', '/api/send',
                 {'to': lan_addr, 'amount': 1, 'fee_rate': 5}),
                ('stopmining', '/api/stopmining', {}),
                ('newaddress', '/api/newaddress', {'label': 'x'})):
            status, _ = http_json(40432, path, data, host=local_ip)
            check('LAN模式拒绝:' + name, '网络安全', status == 400,
                  f'status={status}')
        status, _ = http_json(40432, '/api/state', host=local_ip)
        check('LAN模式只读state放行', '网络安全', status == 200,
              f'status={status}')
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
        ('unbanmoderation', ['203.0.113.99']), ('listmoderationbans', []),
        ('listrejectedtxs', []), ('seizebanned', []),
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
