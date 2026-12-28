#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""1.0.10 根修回归：mempool 重宣告 + txstatus + 转账/文字50/图片80
上链 + 审核拒绝不扣费。本地双节点实测（种子滞留->矿工重连->打包）。"""
import copy, json, os, shutil, socket, sys, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
import cycd
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _fake_gpu; _fake_gpu.install(cycd)  # 1.0.29 GPU-only：测试假GPU出块
fails=[]
def check(name,cond,detail=''):
    print(('PASS ' if cond else 'FAIL ')+name+(' '+str(detail) if detail else ''))
    if not cond: fails.append(name)
check('版本1.0.31', cycd.VERSION=='1.0.31')
for d in ('/tmp/cyc-test-seed109','/tmp/cyc-test-miner109'):
    shutil.rmtree(d,ignore_errors=True)
seed=cycd.Node('/tmp/cyc-test-seed109',rpcport=41332,p2pport=41333,seed_nodes=[],_test_pow_limit_target=1<<244)
miner=cycd.Node('/tmp/cyc-test-miner109',rpcport=41342,p2pport=41343,seed_nodes=[],_test_pow_limit_target=1<<244)
addr=seed.state()['addresses'][0]['address']; recv=seed.new_address('r')
seed.generate_to_address(210,addr)
# 同步链到矿工（直接喂块）
for b in seed.chain[1:]: miner.accept_block(copy.deepcopy(b),broadcast=False)
check('矿工同步210',miner.height==210,miner.height)
# 三类交易进种子 mempool（矿工此时未连，模拟 inv 丢失/滞留）
def inscribe_tx(kind,content,fee_cyc):
    payload=b'CYCINS1'+kind+content
    # 用节点 create 路径手工组：借 create_and_send 结构改输出不靠谱，
    # 改用钱包 UTXO 手工签名走 cycd 内部工具
    utxos=seed.mempool_view_utxos(); spent=seed.mempool_spent()
    owned={e['address'] for e in seed.wallet['addresses']}
    cand=[(k,u) for k,u in utxos.items() if u['address'] in owned and k not in spent and seed.is_mature(u)]
    cand.sort(key=lambda x:-x[1]['amount_sat'])
    script=cycd.op_return_script(payload)
    sel=[]; total=0
    for k,u in cand:
        sel.append((k,u)); total+=u['amount_sat']
        size=10+148*len(sel)+8+len(script)+3+34+34
        if total>fee_cyc*cycd.SAT+5*size+100000: break
    size=10+148*len(sel)+8+len(script)+3+34+34
    fee=5*size; change=total-fee_cyc*cycd.SAT-fee
    tx={'version':1,'locktime':0,'timestamp':int(time.time()),
        'inputs':[{'txid':k.split(':')[0],'vout':int(k.split(':')[1]),'script_sig':'','sequence':0xffffffff} for k,u in sel],
        'outputs':[{'address':'','amount_sat':0,'script_pubkey':script.hex(),'type':'op_return'},
                   {'address':cycd.INSCRIPTION_FEE_ADDRESS,'amount_sat':fee_cyc*cycd.SAT},
                   {'address':addr,'amount_sat':change}],
        'fee_sat':fee}
    seed._sign_tx(tx,[u for k,u in sel])
    tx['txid']=cycd.compute_txid(tx)
    seed.accept_tx(copy.deepcopy(tx),broadcast=False)
    return tx
plain=seed.create_and_send(recv,3*cycd.SAT,5)
text=inscribe_tx(b'T','正常文字铭文测试'.encode(),50)
image=inscribe_tx(b'J',b'\xff\xd8\xff\xe0'+b'x'*5000+b'\xff\xd9',80)
ids=[plain['txid'],text['txid'],image['txid']]
check('三类进种子mempool',all(i in [t['txid'] for t in seed.mempool] for i in ids))
check('txstatus=mempool',all(seed.tx_status(i)['status']=='mempool' for i in ids))
check('txstatus unknown',seed.tx_status('00'*32)['status']=='unknown')
# 审核拒绝不扣费：链接文字铭文
bal0=seed.balances(addr)['available_sat']
try:
    inscribe_tx(b'T','加微信 www.example.com 领钱'.encode(),50)
    check('链接铭文被拒',False)
except Exception as e:
    check('链接铭文被拒',True,type(e).__name__)
check('拒绝不扣费余额不变',seed.balances(addr)['available_sat']==bal0,
      (bal0,seed.balances(addr)['available_sat']))
# 矿工重连握手 -> 种子重宣告 -> 矿工 getdata 拉取 -> 打包
a,b=socket.socketpair()
peer=seed._register_peer(a,'203.0.113.30:5000','inbound')
seed._handle_peer_msg(peer,{'command':'version','height':miner.height,'besthash':miner.tip['hash'],'port':41343,'agent':'/CYC Core:1.0.10/'})
b.settimeout(5); f=b.makefile('rb'); invs=[]
for _ in range(10):
    line=f.readline()
    if not line: break
    m=json.loads(line)
    if m.get('command')=='inv' and m.get('type')=='tx': invs.append(m['hash'])
    if len(invs)>=3: break
check('握手重宣告三类tx',set(ids)<=set(invs),invs)
# 矿工逐个 getdata 拉取并 accept（模拟矿工节点收 tx）
for txid in ids:
    seed._handle_peer_msg(peer,{'command':'getdata','type':'tx','hash':txid})
    m=json.loads(f.readline())
    while m.get('command')!='tx':  # bansync etc interleaved
        m=json.loads(f.readline())
    miner.accept_tx(m['tx'],broadcast=False)
check('矿工mempool收到三类',all(i in [t['txid'] for t in miner.mempool] for i in ids))
miner.generate_to_address(1,addr)
packed=[t['txid'] for t in miner.chain[-1]['txs']]
check('转账+文字+图片同块上链',all(i in packed for i in ids),packed)
seed.accept_block(copy.deepcopy(miner.chain[-1]),broadcast=False)
check('txstatus=confirmed',all(seed.tx_status(i)['status']=='confirmed' for i in ids))
check('种子mempool已清',seed.mempool==[],[t['txid'][:8] for t in seed.mempool])
# bansync 根因回归：矿工本地误封地址 -> 种子解封同步 -> 清除；
# 疑似封不冻普通转账，只拦 OP_RETURN
miner._moderation_ban([addr],None,'link','x'*64)
check('矿工本地封生效',addr in miner._banned_addresses())
try:
    miner._check_moderation_ban([addr],has_op_return=True)
    check('疑似封拦铭文',False)
except Exception:
    check('疑似封拦铭文',True)
try:
    miner._check_moderation_ban([addr],has_op_return=False)
    check('疑似封不冻普通转账',True)
except Exception:
    check('疑似封不冻普通转账',False)
seed.unban_moderation(addr)
check('种子解封后bansync清除矿工本地封',
      miner.apply_bansync(seed.bansync_msg()['bans'])
      and addr not in miner._banned_addresses())
seed._close_peer(peer); b.close()
print('FAILURES',fails)
sys.exit(1 if fails else 0)
