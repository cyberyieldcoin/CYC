#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CYCPRIV1 隐私协议数据节点审核豁免回归（1.0.28，mock 远程审）。

口径：格式严格合法的隐私 payload（字段白名单/规范 JSON/规范
base64/bundle 精确结构/flags/value_balance 与 op 一致）跳过
内容审核，密文 base64 命中本地规则也不误杀、不欠远程审；
以魔数开头但格式损坏最终拒绝不封禁（violation=False）；
夹带自由文本先走原审核路径，违规照常 violation 拒绝；
普通文字/图片铭文审核不变。
运行：cd ~/workspace/cyc-node && python3 tests/privacy_moderation_tests.py
"""
import base64, hashlib, json, os, random, sys, threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
import cycd

fails = []
def check(name, cond, detail=''):
    print(('PASS ' if cond else 'FAIL ') + name
          + (' ' + str(detail)[:200] if detail else ''))
    if not cond:
        fails.append(name)

def make_node(relay=None):
    node = object.__new__(cycd.Node)
    node.moderation_off = False
    node.moderation_relay = relay
    node.openmoderate_url = None
    node._mod_cache = {}
    node._mod_lock = threading.Lock()
    node._mod_semaphore = threading.Semaphore(6)
    node._mod_call_times = []
    node._mod_rate_limit = 120
    node.log = lambda *a, **k: None
    node._cache_verdict = lambda h, v: node._mod_cache.__setitem__(h, v)
    node.ds_calls = []
    node.ds_verdict = {'allow': True, 'category': 'ok', 'reason': ''}

    def fake_deepseek(kind, text, image, mime):
        node.ds_calls.append((kind, text))
        return dict(node.ds_verdict)
    node._deepseek_check = fake_deepseek
    return node

def expect_reject(node, payload):
    try:
        node._moderate_payload(payload, 'ab' * 32)
    except cycd.ModerationReject as e:
        return e
    return None

def bundle_bytes(op, vb, seed=1, n=2):
    """结构合法的合成 bundle（点编码/证明不验，节点只判结构）。"""
    rng = random.Random(seed)
    proof_len = 2720 + 2272 * n
    total = 42 + n * 884 + 4 + proof_len + 64
    raw = bytearray(rng.randrange(256) for _ in range(total))
    raw[0] = 0b10 if op == 'shield' else 0b11
    raw[1:9] = int(vb).to_bytes(8, 'little', signed=True)
    raw[41] = n
    off = 42 + n * 884
    raw[off:off + 4] = proof_len.to_bytes(4, 'little')
    return bytes(raw)

def privacy_payload(op='shield', seed=1, **over):
    if op == 'shield':
        obj = {'p': 'cyc-20', 'op': op, 'tick': 'PRIV',
               'amt': '5000', 'exp': '9999'}
        vb = -5000
    elif op == 'ptransfer':
        obj = {'p': 'cyc-20', 'op': op, 'tick': 'PRIV',
               'fee': '1', 'exp': '9999'}
        vb = 1
    else:
        obj = {'p': 'cyc-20', 'op': op, 'tick': 'PRIV',
               'amt': '3000', 'to': 'CPjPgYLHqxbozmGAntKmmwDaaPMXx3FFxt',
               'fee': '1', 'exp': '9999'}
        vb = 3001
    obj['b'] = base64.b64encode(bundle_bytes(op, vb, seed)).decode()
    obj.update(over)
    return b'CYCPRIV1' + json.dumps(
        obj, separators=(',', ':')).encode()

# ---- 合法隐私数据：放行、不走远程、不欠远程审 ----
for op in ('shield', 'ptransfer', 'unshield'):
    node = make_node(relay='http://relay/')
    payload = privacy_payload(op)
    verdict = node._moderate_payload(payload, 'cd' * 32)
    check(f'合法{op}放行不送审', verdict['allow'] is True
          and verdict['source'] == 'protocol'
          and node.ds_calls == []
          and node._moderation_needs_remote(payload) is False
          and cycd.parse_privacy_payload(payload)['op'] == op)

# 密文 base64 恰含本地诱导词 'porn' 的合法样本（旧路径误杀前提）
raw = bytearray(bundle_bytes('shield', -5000, seed=7))
pos = 42 + 160 + 2  # enc_ciphertext 区内，3 字节对齐
assert pos % 3 == 0
raw[pos:pos + 3] = base64.b64decode('porn')
spammy = privacy_payload('shield', b=base64.b64encode(bytes(raw)).decode())
check('样本base64含porn且旧本地规则会误杀(前提)',
      'porn' in spammy.decode()
      and cycd.moderation_local_check(spammy.decode()) is not None)
node = make_node(relay='http://relay/')
check('含误触发词的合法隐私数据放行',
      node._moderate_payload(spammy)['allow'] is True
      and node.ds_calls == [])

# 大批随机合法样本全部放行（旧路径约 2% 本地误杀）
node = make_node(relay='http://relay/')
local_hits = 0
all_allow = True
for seed in range(200):
    payload = privacy_payload('ptransfer', seed=seed)
    if cycd.moderation_local_check(payload.decode()):
        local_hits += 1
    if not node._moderate_payload(payload)['allow']:
        all_allow = False
check('200个随机合法样本全部放行', all_allow and node.ds_calls == [],
      f'旧本地规则误触发 {local_hits}/200')

# ---- 格式损坏：最终拒绝不封禁、不走远程 ----
valid = privacy_payload('shield')
obj = json.loads(valid[len(b'CYCPRIV1'):])
def payload_of(o):
    return b'CYCPRIV1' + json.dumps(o, separators=(',', ':')).encode()

bad_vb = dict(obj, amt='6000')                       # vb 与 amt 不一致
bad_flags_raw = bytearray(bundle_bytes('shield', -5000))
bad_flags_raw[0] = 0b11                              # shield flags 错
bad_proof_raw = bytearray(bundle_bytes('shield', -5000))
bad_proof_raw[1810:1814] = (1).to_bytes(4, 'little')  # proof_len 错
dup_nf_raw = bytearray(bundle_bytes('shield', -5000))
dup_nf_raw[42 + 884 + 32:42 + 884 + 64] = dup_nf_raw[74:106]  # nullifier 重复
broken_cases = {
    '截断': valid[:200],
    'vb不一致': payload_of(bad_vb),
    'flags错': privacy_payload(
        'shield', b=base64.b64encode(bytes(bad_flags_raw)).decode()),
    'proof_len错': privacy_payload(
        'shield', b=base64.b64encode(bytes(bad_proof_raw)).decode()),
    'nullifier重复': privacy_payload(
        'shield', b=base64.b64encode(bytes(dup_nf_raw)).decode()),
    '多字段': payload_of(dict(obj, note=123)),
    '少字段': payload_of({k: v for k, v in obj.items() if k != 'exp'}),
    '保留字tick': payload_of(dict(obj, tick='CYC')),
    'amt前导零': payload_of(dict(obj, amt='05000')),
    'b非规范base64': payload_of(dict(obj, b=obj['b'].rstrip('='))),
    'JSON带空格': b'CYCPRIV1' + json.dumps(obj).encode(),
    '重复键': b'CYCPRIV1{"p":"cyc-20","p":"cyc-20"}',
    '空body': b'CYCPRIV1',
    'exp超u64': payload_of(dict(obj, exp=str(2 ** 64))),
}
for name, payload in broken_cases.items():
    node = make_node(relay='http://relay/')
    e = expect_reject(node, payload)
    check(f'格式损坏拒绝不封禁: {name}',
          e is not None and e.violation is False
          and e.category == 'invalid_privacy'
          and e.code != 'moderation_retry'
          and not e.confirmed_severe
          and node._moderation_needs_remote(payload) is False,
          e.category if e else '未拒绝')

# ---- 夹带自由文本：走原审核，违规照常 violation ----
smuggled_cases = {
    '额外字段塞链接': payload_of(dict(
        obj, note='加微信看 https://evil-example.com/x')),
    '额外字段塞脏话': payload_of(dict(obj, note='你这个傻逼')),
    '魔数后直接违规文字': b'CYCPRIV1' + '博彩下注加微信'.encode(),
    'JSON尾随违规文字': valid + ' 博彩下注'.encode(),
    'b字段塞文字': payload_of(dict(obj, b='博彩 下注 加微信')),
}
for name, payload in smuggled_cases.items():
    node = make_node(relay='http://relay/')
    e = expect_reject(node, payload)
    check(f'夹带违规走原审核拒绝: {name}',
          e is not None and e.violation is True,
          e.category if e else '未拒绝')

# 夹带无害文本：远程审过后仍因格式拒绝、不封禁
node = make_node(relay='http://relay/')
e = expect_reject(node, payload_of(dict(obj, note='hello world')))
check('夹带无害文本审过仍格式拒绝不封禁',
      e is not None and e.violation is False
      and e.category == 'invalid_privacy' and len(node.ds_calls) == 1)

# 远程审判夹带文本违规：violation 且 confirmed_severe 口径不变
node = make_node(relay='http://relay/')
node.ds_verdict = {'allow': False, 'category': 'scam', 'reason': '诈骗'}
e = expect_reject(node, payload_of(dict(obj, note='项目介绍文字内容')))
check('夹带文本远程判违规', e is not None and e.violation is True
      and e.category == 'scam')

# ---- 普通内容审核不变 ----
node = make_node(relay='http://relay/')
e = expect_reject(node, b'CYCINS1T' + '博彩下注'.encode())
check('普通文字铭文违规照常拒绝', e is not None and e.violation is True)
e = expect_reject(node, '看 https://evil-example.com/x'.encode())
check('普通留言链接照常拒绝', e is not None and e.violation is True)
node.ds_verdict = {'allow': False, 'category': 'gore', 'reason': '血腥'}
e = expect_reject(node, b'CYCINS1J' + b'\xff\xd8' + b'\x00' * 50
                  + b'\xff\xd9')
check('普通图片铭文远程违规照常拒绝',
      e is not None and e.violation is True and e.category == 'gore')
node = make_node(relay='http://relay/')
check('普通正常留言放行',
      node._moderate_payload('今天天气不错'.encode())['allow'] is True)

# ---- moderation_off：合法放行、损坏格式仍拒绝不封 ----
node = make_node()
node.moderation_off = True
check('审核关时合法隐私放行',
      node._moderate_payload(valid)['allow'] is True)
e = expect_reject(node, valid[:200])
check('审核关时损坏格式仍拒绝不封',
      e is not None and e.violation is False
      and e.category == 'invalid_privacy')

print(f'\n{len(fails)} FAIL' if fails else '\nALL PASS')
sys.exit(1 if fails else 0)
