#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cyc-20 deploy icon 节点审核回归（mock 远程审，不真调 DeepSeek）。

口径：文字铭文 cyc-20 deploy 带 icon 时，本地规则与文字远程审
只审去掉 icon 后的文本；icon 图片走 DeepSeek 视觉审（图片路径）
+ openmoderate（若配置）；icon 格式不合格最终拒绝不扣费不封禁
（violation=False、code 不是 moderation_retry）；图片违规
violation=True 按现有图片违规处理；无 icon 行为不变；缓存判定
（_verdict_usable/_moderation_needs_remote）与新路径一致。
运行：cd ~/workspace/cyc-node && python3 tests/cyc20_icon_moderation_tests.py
"""
import base64, hashlib, json, os, sys, threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
import cycd

fails = []
def check(name, cond, detail=''):
    print(('PASS ' if cond else 'FAIL ') + name
          + (' ' + str(detail)[:200] if detail else ''))
    if not cond:
        fails.append(name)

def icon_of(raw):
    return 'data:image/jpeg;base64,' + base64.b64encode(raw).decode()

JPEG = b'\xff\xd8\xff\xe0' + b'\x00' * 50 + b'\xff\xd9'
ICON = icon_of(JPEG)

def deploy_text(tick='Y', icon=ICON, **kw):
    obj = {'p': 'cyc-20', 'op': 'deploy', 'tick': tick,
           'max': '21000000', 'lim': '100000', **kw}
    if icon is not ...:
        obj['icon'] = icon
    return json.dumps(obj, separators=(',', ':'))

def payload_of(text):
    return b'CYCINS1T' + text.encode()

def make_node(relay=None, om=None):
    """不构造完整 Node：只装 _moderate_payload 需要的状态，
    远程审全部 mock 记录调用。"""
    node = object.__new__(cycd.Node)
    node.moderation_off = False
    node.moderation_relay = relay
    node.openmoderate_url = om
    node._mod_cache = {}
    node._mod_lock = threading.Lock()
    node._mod_semaphore = threading.Semaphore(6)
    node._mod_call_times = []
    node._mod_rate_limit = 120
    node.log = lambda *a, **k: None
    node._cache_verdict = lambda h, v: node._mod_cache.__setitem__(h, v)
    node.ds_calls = []
    node.om_calls = []
    node.ds_text_verdict = {'allow': True, 'category': 'ok', 'reason': ''}
    node.ds_image_verdict = {'allow': True, 'category': 'ok', 'reason': ''}
    node.om_verdict = {'allow': True, 'category': 'ok', 'reason': ''}

    def fake_deepseek(kind, text, image, mime):
        node.ds_calls.append((kind, text, image, mime))
        if kind in ('jpeg', 'png'):
            return dict(node.ds_image_verdict)
        return dict(node.ds_text_verdict)
    node._deepseek_check = fake_deepseek
    node._openmoderate_check = lambda image, mime: (
        node.om_calls.append((image, mime)), dict(node.om_verdict))[1]
    return node

def expect_reject(node, payload):
    try:
        node._moderate_payload(payload, 'ab' * 32)
    except cycd.ModerationReject as e:
        return e
    return None

# ---- moderation_content / 剥离逻辑 ----
kind, text, image, mime = cycd.moderation_content(
    payload_of(deploy_text()))
check('moderation_content剥离icon', kind == 'text'
      and 'icon' not in text and 'base64' not in text
      and json.loads(text)['tick'] == 'Y'
      and image == JPEG and mime == 'image/jpeg', (kind, text))
check('cyc20_deploy_icon合法/非法/无icon',
      cycd.cyc20_deploy_icon(deploy_text())[1] == JPEG
      and cycd.cyc20_deploy_icon(deploy_text(icon='bad'))[1] is None
      and cycd.cyc20_deploy_icon(deploy_text(icon=...)) is None
      and cycd.cyc20_deploy_icon('普通文字') is None)
_mint_icon = json.dumps({'p': 'cyc-20', 'op': 'mint', 'tick': 'Y',
                         'amt': '1', 'icon': ICON})
check('mint带icon不剥离(非deploy)',
      cycd.cyc20_deploy_icon(_mint_icon) is None
      and cycd.moderation_content(payload_of(_mint_icon))[1]
      == _mint_icon)
kind, text, image, mime = cycd.moderation_content(
    deploy_text().encode())  # 普通留言非文字铭文：不剥离
check('普通留言deploy JSON不剥离', kind == 'message'
      and 'icon' in text and image is None)
check('icon严格校验口径',
      cycd.cyc20_icon_bytes(ICON) == JPEG
      and cycd.cyc20_icon_bytes(icon_of(
          b'\xff\xd8' + b'\x00' * (12288 - 4) + b'\xff\xd9')) is not None
      and cycd.cyc20_icon_bytes(icon_of(
          b'\xff\xd8' + b'\x00' * (12289 - 4) + b'\xff\xd9')) is None
      and cycd.cyc20_icon_bytes('data:image/jpeg;base64,/9j/2R==')
      is None  # 非规范尾位
      and cycd.cyc20_icon_bytes(123) is None)

# ---- 本地规则只审剥离后文本：base64 含诱导词不误杀 ----
# 构造 base64 恰含 'porn'（本地诱导词）的合法 JPEG 图标
_spammy = icon_of(b'\xff\xd8\x00' + base64.b64decode('porn')
                  + b'\x00' * 50 + b'\xff\xd9')
assert 'porn' in _spammy
check('icon base64本身会命中本地诱导词规则(前提)',
      cycd.moderation_local_check(deploy_text(icon=_spammy)) is not None)
node = make_node()
verdict = node._moderate_payload(payload_of(deploy_text(icon=_spammy)))
check('本地规则剥离icon后放行', verdict['allow'] is True)

# ---- icon 格式不合格：最终拒绝不封禁、不缓存、不走远程 ----
bad_icons = [123, None, True, 'bad',
             'data:image/png;base64,' + base64.b64encode(JPEG).decode(),
             'data:image/jpeg;base64,!!!!',
             'data:image/jpeg;base64,',
             icon_of(b'\xff\xd8' + b'\x00' * 50),          # 缺 EOI
             icon_of(b'\x89PNG' + b'\x00' * 50),           # 非 JPEG
             icon_of(b'\xff\xd8' + b'\x00' * (12289 - 4)
                     + b'\xff\xd9'),                        # 超限
             'https://evil-example.com/x.jpg']              # 链接型坏 icon
for bad in bad_icons:
    node = make_node(relay='http://relay/', om='http://om/')
    e = expect_reject(node, payload_of(deploy_text(icon=bad)))
    check('icon格式不合格最终拒绝不封禁: %r' % (str(bad)[:36],),
          e is not None and e.violation is False
          and e.code == 'moderation_rejected'
          and e.code != 'moderation_retry'
          and e.category == 'invalid_icon'
          and e.fee_charged is False and not e.confirmed_severe
          and node.ds_calls == [] and node.om_calls == []
          and node._mod_cache == {}
          and node._moderation_needs_remote(
              payload_of(deploy_text(icon=bad))) is False)

# ---- accept_tx 最终拒绝 plumbing：不进孤儿重试池 ----
node = make_node()
node._rejected_txs = {}
node._tx_tombstones = {}
node._orphan_txs = {}
def _raise_invalid(tx, **kw):
    raise cycd.ModerationReject('图标格式不合格',
                                category='invalid_icon',
                                violation=False)
node._accept_tx_inner = _raise_invalid
try:
    node.accept_tx({'txid': 'cd' * 32})
    check('accept_tx invalid_icon最终拒绝', False, '未报错')
except cycd.ModerationReject as e:
    info = node._rejected_txs.get('cd' * 32) or {}
    check('accept_tx invalid_icon最终拒绝不进重试池',
          e.violation is False and e.code == 'moderation_rejected'
          and info.get('code') == 'moderation_rejected'
          and info.get('violation') is False
          and info.get('fee_charged') is False
          and node._orphan_txs == {}, info)

# ---- DeepSeek：文字审剥离文本 + 图标视觉审，两次调用 ----
node = make_node(relay='http://relay/')
payload = payload_of(deploy_text())
check('带icon欠远程审', node._moderation_needs_remote(payload) is True)
verdict = node._moderate_payload(payload)
check('DeepSeek文字+图标视觉审放行',
      verdict['allow'] is True
      and len(node.ds_calls) == 2
      and node.ds_calls[0][0] == 'text'
      and 'icon' not in node.ds_calls[0][1]
      and node.ds_calls[0][2] is None
      and node.ds_calls[1] == ('jpeg', None, JPEG, 'image/jpeg')
      and set(verdict['remote_done']) == {'deepseek', 'deepseek_icon'},
      node.ds_calls)
node._moderate_payload(payload)
check('判定缓存命中不重复审/不再欠远程审',
      len(node.ds_calls) == 2
      and node._moderation_needs_remote(payload) is False)

# 旧缓存只有文字 deepseek：图标视觉审不能绕过，只补图标审
node = make_node(relay='http://relay/')
node._mod_cache[hashlib.sha256(payload).hexdigest()] = {
    'allow': True, 'category': 'ok', 'source': 'remote',
    'remote_done': ['deepseek']}
check('旧缓存缺图标审仍欠远程审',
      node._moderation_needs_remote(payload) is True)
node._moderate_payload(payload)
check('旧缓存只补图标视觉审',
      node.ds_calls == [('jpeg', None, JPEG, 'image/jpeg')])

# ---- DeepSeek 图标违规：violation=True 按图片违规处理 ----
node = make_node(relay='http://relay/')
node.ds_image_verdict = {'allow': False, 'category': 'gore',
                         'reason': '血腥'}
e = expect_reject(node, payload)
check('DeepSeek图标违规拒绝', e is not None and e.violation is True
      and e.source == 'remote' and e.category == 'gore'
      and len(node.ds_calls) == 2)
e2 = expect_reject(node, payload)
check('图标违规缓存判定不重复审', e2 is not None
      and e2.violation is True and len(node.ds_calls) == 2
      and node._moderation_needs_remote(payload) is False)

# ---- DeepSeek 文字违规：只审文字即拒，不再审图标 ----
node = make_node(relay='http://relay/')
node.ds_text_verdict = {'allow': False, 'category': 'scam',
                        'reason': '诈骗'}
e = expect_reject(node, payload)
check('DeepSeek文字违规拒绝不审图标', e is not None
      and e.violation is True and e.category == 'scam'
      and len(node.ds_calls) == 1
      and node.ds_calls[0][0] == 'text')

# ---- openmoderate：图标真审；后启用 relay 须补 DeepSeek 两审 ----
node = make_node(om='http://om/')
verdict = node._moderate_payload(payload)
check('openmoderate审图标放行', verdict['allow'] is True
      and node.om_calls == [(JPEG, 'image/jpeg')]
      and node.ds_calls == []
      and verdict['remote_done'] == ['openmoderate'])
node.moderation_relay = 'http://relay/'
check('后启用relay仍欠DeepSeek文字+图标审',
      node._moderation_needs_remote(payload) is True)
node._moderate_payload(payload)
check('补DeepSeek两审不重跑openmoderate',
      len(node.ds_calls) == 2 and len(node.om_calls) == 1
      and node._moderation_needs_remote(payload) is False)

node = make_node(relay='http://relay/', om='http://om/')
node.om_verdict = {'allow': False, 'category': 'porn', 'reason': '色情'}
e = expect_reject(node, payload)
check('openmoderate图标违规先拒不调DeepSeek', e is not None
      and e.violation is True and e.category == 'porn'
      and node.ds_calls == [] and len(node.om_calls) == 1)

# ---- 无 icon cyc-20 行为不变：只文字审一次 ----
node = make_node(relay='http://relay/', om='http://om/')
plain = payload_of(deploy_text(icon=...))
verdict = node._moderate_payload(plain)
check('无icon deploy只文字审/openmoderate不调用',
      verdict['allow'] is True and len(node.ds_calls) == 1
      and node.ds_calls[0][0] == 'text' and node.om_calls == []
      and verdict['remote_done'] == ['deepseek']
      and node._moderation_needs_remote(plain) is False)

print('FAILURES:', len(fails))
sys.exit(1 if fails else 0)
