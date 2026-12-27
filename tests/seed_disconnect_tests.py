#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""1.0.7 种子断连根修回归：拒连日志+节流、_send 失败关 peer 清名额、
_close_peer 幂等、accept 瞬时异常不退出循环。本地回环实测，不连真种子。"""
import os, shutil, socket, sys, threading, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
import cycd

fails = []
def check(name, cond, detail=''):
    print(('PASS ' if cond else 'FAIL ') + name + (' ' + str(detail) if detail else ''))
    if not cond:
        fails.append(name)

ddir = '/tmp/cyc-test-seed-disc'
shutil.rmtree(ddir, ignore_errors=True)
node = cycd.Node(ddir, rpcport=41132, p2pport=41133, seed_nodes=[],
                 _test_pow_limit_target=1 << 244)
logpath = os.path.join(ddir, 'debug.log')
def log_text():
    with open(logpath, encoding='utf-8') as f:
        return f.read()

# 1) _send 失败立即关 peer 并移出 peers（半开不占名额）
a, b = socket.socketpair()
peer = node._register_peer(a, '203.0.113.7:5000', 'inbound')
b.close()
# 对端已关：第一次 sendall 可能仍成功（RST 未到），关本端写方向制造确定失败
a.shutdown(socket.SHUT_RDWR)
ok = node._send(peer, {'command': 'ping', 'height': 0})
check('send失败返回False', ok is False)
check('send失败peer移出peers', peer not in node.peers and peer.get('_closed'))
check('send失败记日志', 'send_failed' in log_text())
check('已关peer再send直接False不重复日志',
      node._send(peer, {'command': 'ping'}) is False
      and log_text().count('send_failed') == 1)
check('_close_peer幂等', node._close_peer(peer, 'again') is False)

# 2) 编码错误不断连接
a2, b2 = socket.socketpair()
peer2 = node._register_peer(a2, '203.0.113.8:5000', 'inbound')
check('编码错误返回False不断peer',
      node._send(peer2, {'command': 'x', 'bad': object()}) is False
      and peer2 in node.peers and not peer2.get('_closed'))
node._close_peer(peer2); b2.close()

# 3) 拒连日志节流：同 IP 同因 60 秒一条，不同因/IP 各记
before = log_text().count('P2P 入站拒连')
for _ in range(5):
    node._log_reject('banned', '203.0.113.9')
node._log_reject('inbound_full', '203.0.113.9', 'inbound=32/32')
node._log_reject('banned', '203.0.113.10')
after = log_text().count('P2P 入站拒连')
check('拒连日志节流(5次同因同IP只记1+异因1+异IP1)', after - before == 3,
      f'delta={after-before}')
check('拒连日志带reason/ip/计数',
      'reason=inbound_full ip=203.0.113.9 inbound=32/32' in log_text())

# 4) 真 accept：ban IP 被拒且记日志；正常连接收到 version；同 IP 满拒连
node.start_p2p()
time.sleep(0.3)
node.banlist.append({'address': '127.0.0.1'})
s = socket.create_connection(('127.0.0.1', 41133), timeout=5)
s.settimeout(3)
try:
    data = s.recv(4096)
except Exception:
    data = b'ERR'
check('ban IP入站被直接关闭', data == b'', repr(data[:40]))
s.close()
check('ban拒连已记日志', 'reason=banned ip=127.0.0.1' in log_text())
node.banlist.clear()
node._reject_log_at.clear()
s = socket.create_connection(('127.0.0.1', 41133), timeout=5)
s.settimeout(3)
data = s.recv(65536)
check('正常入站收到version', b'"version"' in data, data[:80])
# 填满同 IP 名额（已有 1 条真连接 + 假 peer 补到上限）再连应被拒
fakes = []
while sum(1 for p in node.peers if p['direction'] == 'inbound') < cycd.MAX_PEERS_PER_IP:
    x, y = socket.socketpair()
    fakes.append(y)
    node._register_peer(x, '127.0.0.1:6000', 'inbound')
s2 = socket.create_connection(('127.0.0.1', 41133), timeout=5)
s2.settimeout(3)
try:
    data2 = s2.recv(4096)
except Exception:
    data2 = b'ERR'
check('同IP满入站被拒关闭', data2 == b'', repr(data2[:40]))
check('同IP满拒连记日志带计数',
      f'reason=per_ip_full ip=127.0.0.1 same_ip={cycd.MAX_PEERS_PER_IP}/'
      f'{cycd.MAX_PEERS_PER_IP}' in log_text())
s.close(); s2.close()
for p in list(node.peers):
    node._close_peer(p)
for y in fakes:
    y.close()
check('清理后peers为空(名额全释放)', node.peers == [])

# 5) accept 瞬时异常不退出：假监听 socket 先抛错后正常 accept
class FlakySock:
    def __init__(self):
        self.calls = 0
        self.real = socket.socket()
        self.real.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.real.bind(('127.0.0.1', 41134)); self.real.listen(4)
    def accept(self):
        self.calls += 1
        if self.calls == 1:
            raise OSError('EMFILE simulated')
        return self.real.accept()
node2_dir = '/tmp/cyc-test-seed-disc2'
shutil.rmtree(node2_dir, ignore_errors=True)
node2 = cycd.Node(node2_dir, rpcport=41142, p2pport=41143, seed_nodes=[],
                  _test_pow_limit_target=1 << 244)
node2.p2p_sock = FlakySock()
t = threading.Thread(target=node2._p2p_accept_loop, daemon=True)
t.start()
time.sleep(1.5)  # 异常后 sleep 1 再 accept
s3 = socket.create_connection(('127.0.0.1', 41134), timeout=5)
s3.settimeout(3)
data3 = s3.recv(65536)
check('accept瞬时异常后仍能接新连接', b'"version"' in data3, data3[:80])
with open(os.path.join(node2_dir, 'debug.log'), encoding='utf-8') as f:
    check('accept异常记日志', 'accept 异常' in f.read())
s3.close()
for p in list(node2.peers):
    node2._close_peer(p)

print(f"\n{'全部通过' if not fails else '失败: ' + ','.join(fails)}")
sys.exit(1 if fails else 0)
