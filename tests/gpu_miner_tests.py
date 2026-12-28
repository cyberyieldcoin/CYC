#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CYC GPU 挖矿验收（无 GPU 机器可跑）。

运行：cd ~/workspace/cyc-node && python3 tests/gpu_miner_tests.py
本机无 GPU 时验证：内核 SHA-256 逻辑 CPU 模拟与 hashlib/_block_hash
逐字节对照（含低难度模拟搜索命中 + CPU 复验）、OpenCL/Metal 内核源码
静态检查、GPU 检测如实报不可用、选 GPU 明确报错不冒充、组合调度
（假 GPU worker 走同协议）nonce 分区不重叠/计数/停挖无孤儿、
只留 GPU（旧 cpu/cpu+gpu 设置迁移、无 GPU 拒绝不回退）。
GPU 真机算力不在本测试范围（待真机开 GPU 挖看算力）。
"""
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, 'src')
sys.path.insert(0, SRC)
import cycd
import gpu_miner

RESULTS = []


def check(name, cond, detail=''):
    RESULTS.append(bool(cond))
    print(('PASS ' if cond else 'FAIL ') + name
          + (' ' + str(detail) if detail else ''))


def make_node(name, **kw):
    datadir = f'/tmp/cyc-gpu-test-{name}'
    shutil.rmtree(datadir, ignore_errors=True)
    kw.setdefault('_test_pow_limit_target', 1 << 244)
    kw.setdefault('seed_nodes', [])
    return cycd.Node(datadir, rpcport=39032, p2pport=39033, **kw), datadir


FAKE_GPU_WORKER = '''\
import base64, hashlib, json, os, sys, time
FAKE_JOB_FILE = '__JOB_FILE__'
FAKE_MODE_FILE = '__MODE_FILE__'
job = json.loads(sys.stdin.readline())
with open(FAKE_JOB_FILE, "w") as f:
    json.dump({"job": job, "pid": os.getpid()}, f)
prefix = base64.b64decode(job["prefix"]); suffix = base64.b64decode(job["suffix"])
target = bytes.fromhex(job["target"])
nonce = int(job["start"]); nonce_max = int(job["nonce_max"])
mode = open(FAKE_MODE_FILE).read().strip()
print("G Fake GPU (test double)", flush=True)
local = 0
if mode == "hang":
    while True:
        local += 1000
        print("C %d" % local, flush=True)
        time.sleep(0.05)
while nonce <= nonce_max:
    digest = hashlib.sha256(hashlib.sha256(
        prefix + str(nonce).encode() + suffix).digest()).digest()
    local += 1
    if digest <= target:
        print("F %d %d" % (nonce, local), flush=True)
        sys.exit(0)
    nonce += 1
    if local % 20000 == 0:
        print("C %d" % local, flush=True)
print("D %d" % local, flush=True)
'''


def main():
    # ---------- 1. 内核算法模拟向量 ----------
    random.seed(20261224)
    vectors = 0
    ok = True
    for _ in range(30):
        block = {'height': random.choice([1, 12, 999, 210000, 1234567]),
                 'merkle_root': '%064x' % random.getrandbits(256),
                 'miner_address': 'C' + 'x' * random.choice([32, 33, 34]),
                 'nbits': random.choice([0x1d00ffff, 0x1c0fffff, 486604799]),
                 'nonce': 0,
                 'prev_hash': '%064x' % random.getrandbits(256),
                 'timestamp': random.choice([1798070400, 1893456000])}
        prefix, suffix = cycd._header_prefix_suffix(block)
        for nonce in [0, 1, 9, 10, 99, 100, 9999, 999999, 10 ** 7,
                      2 ** 31 - 1, 2 ** 31, 4294967295,
                      random.randrange(2 ** 32)]:
            block['nonce'] = nonce
            sim = gpu_miner.simulate_kernel_digest(prefix, suffix, nonce).hex()
            ref = hashlib.sha256(hashlib.sha256(
                prefix + str(nonce).encode() + suffix).digest()).hexdigest()
            vectors += 1
            if sim != ref or sim != cycd.Node._block_hash(block):
                ok = False
                print('  mismatch', nonce, sim, ref)
    check('内核模拟digest==hashlib双SHA==_block_hash', ok,
          f'{vectors}组向量（含位数边界/2^32-1）')

    # 低难度模拟搜索命中 + CPU 复验 + 首命中性
    block = {'height': 5, 'merkle_root': '00' * 32,
             'miner_address': 'C' + 'y' * 33, 'nbits': 0x1d00ffff,
             'nonce': 0, 'prev_hash': '11' * 32, 'timestamp': 1798070400}
    prefix, suffix = cycd._header_prefix_suffix(block)
    target = (1 << 248).to_bytes(32, 'big')
    nonce, attempts = gpu_miner.simulate_kernel_search(
        prefix, suffix, target, 0, 10 ** 7)
    block['nonce'] = nonce
    first_ok = all(gpu_miner.simulate_kernel_digest(prefix, suffix, n) > target
                   for n in range(nonce))
    check('模拟搜索命中且CPU复验通过', nonce is not None
          and int(cycd.Node._block_hash(block), 16) <= (1 << 248)
          and attempts == nonce + 1 and first_ok,
          f'nonce={nonce} attempts={attempts} hash={block and cycd.Node._block_hash(block)[:16]}')

    # 布局包络外明确报错
    try:
        gpu_miner.prepare_layout(b'x' * 100, b'y' * 103, 5)
        check('布局包络外报错', False, '未报错')
    except ValueError as e:
        check('布局包络外报错', True, str(e)[:80])

    # ---------- 2. 内核源码静态检查 ----------
    src = gpu_miner.OPENCL_SOURCE
    k_in_kernel = [int(v, 16) for v in
                   re.findall(r'0x([0-9A-Fa-f]{8})u', src)]
    # K 表 64 + IV 8 + 0x80000000/0xFF/0x30 等立即数；K 表须为前 64 个
    check('OpenCL内核K表与SHA-256标准一致',
          k_in_kernel[:64] == list(gpu_miner.SHA256_K))
    check('OpenCL内核结构', 'cyc_mine' in src and 'sha256_compress' in src
          and 'atomic_cmpxchg' in src and 'CYC_DIGITS' in src
          and 'CYC_NONCE_POS' in src and src.count('{') == src.count('}'))
    # 本机无 ICD 无法真编译；有 ICD 的机器上尝试真编译并如实报告
    info = gpu_miner.detect_opencl()
    if info['available']:
        try:
            miner = gpu_miner._OpenCLMiner(0)
            miner._kernel_for(10, 45)
            miner.close()
            check('OpenCL内核真编译（本机有GPU）', True,
                  info['devices'][0]['name'])
        except Exception as e:
            check('OpenCL内核真编译（本机有GPU）', False, str(e)[:200])
    else:
        print('SKIP OpenCL内核真编译：本机无GPU/ICD（' + info['reason'][:80]
              + '…），仅做源码级检查')

    swift = open(os.path.join(SRC, 'metal-miner.swift'),
                 encoding='utf-8').read()
    k_swift = [int(v, 16) for v in re.findall(r'0x([0-9A-Fa-f]{8})u?', swift)]
    check('Metal着色器K表与SHA-256标准一致',
          list(gpu_miner.SHA256_K) == k_swift[:64]
          or list(gpu_miner.SHA256_K) in
          [k_swift[i:i + 64] for i in range(len(k_swift) - 63)])
    check('Metal helper结构', 'MTLCreateSystemDefaultDevice' in swift
          and 'MTLCopyAllDevices' in swift and 'makeLibrary' in swift
          and 'cyc_mine' in swift and 'atomic_fetch_add_explicit' in swift
          and 'dispatchThreads' in swift and '--detect' in swift
          and swift.count('{') == swift.count('}'))
    if shutil.which('swiftc'):
        print('NOTE 本机有 swiftc（非 Mac 仍编不了 Metal helper，跳过）')
    else:
        print('SKIP Metal Swift编译：本机无swiftc，仅静态审查')

    # ---------- 3. 检测诚实 + 选 GPU 明确报错 ----------
    print('检测结果:', json.dumps(info, ensure_ascii=False)[:300])
    if not info['available']:
        check('无GPU检测如实不可用带原因', bool(info['reason'])
              and 'GPU mining unavailable' in info['reason'])
    node, datadir = make_node('detect')
    st = node.state()
    # state 后台检测：等缓存落定再断言
    for _ in range(100):
        if not node.gpu_info().get('detecting'):
            break
        time.sleep(0.1)
    st = node.state()
    check('state含gpu/mining_device/mine_stats GPU计数',
          'gpu' in st and st['mining_device'] == 'gpu'
          and st['mine_stats']['live_gpu_attempts'] == 0
          and st['gpu']['available'] == info['available'],
          f"gpu.available={st['gpu']['available']}")
    check('gpu_miner与metal源码物化到数据目录',
          os.path.isfile(os.path.join(datadir, '.gpu-miner.py'))
          and os.path.isfile(os.path.join(datadir, 'metal-miner.swift')))
    addr = st['addresses'][0]['address']
    if not info['available']:
        for device in ('gpu', 'cpu', 'cpu+gpu'):
            try:
                node.start_mining(addr, threads=2, device=device)
                check(f'startmining device={device} 无GPU明确报错', False,
                      '未报错（冒充GPU！）')
            except cycd.CycError as e:
                check(f'startmining device={device} 无GPU明确报错',
                      not node.mining and 'GPU mining unavailable' in str(e),
                      str(e)[:100])
        try:
            node.generate_to_address(1, addr, device='gpu')
            check('generate device=gpu 无GPU明确报错', False, '未报错')
        except cycd.CycError as e:
            check('generate device=gpu 无GPU明确报错',
                  'GPU mining unavailable' in str(e), str(e)[:80])
    try:
        node.start_mining(addr, device='tpu')
        check('非法device明确报错', False, '未报错')
    except cycd.CycError as e:
        check('非法device明确报错', 'unknown mining device' in str(e),
              str(e)[:80])

    # UI 静态：Device 固定 GPU（无下拉/CPU 选项）、无 Threads 摆设
    ui = open(os.path.join(SRC, 'ui.html'), encoding='utf-8').read()
    check('UI只留GPU无CPU选项无Threads', 'id="m-gpu"' in ui
          and 'id="m-device"' not in ui and 'CPU+GPU' not in ui
          and '>CPU<' not in ui and 'm-threads' not in ui
          and 'No GPU available' in ui and 'updateGpuOptions' in ui
          and "device:'gpu'" in ui)
    check('旧device设置迁移为gpu',
          [cycd.normalize_mining_device(d) for d in
           ('cpu', 'cpu+gpu', 'gpu+cpu', 'both', '', None, 'gpu')] ==
          ['gpu'] * 7)

    # 构建脚本清单
    for script in ('build_package.py', 'build_windows_package.py',
                   'build_linux_package.py'):
        text = open(os.path.join(ROOT, script), encoding='utf-8').read()
        check(f'{script}含GPU文件清单', 'gpu_miner.py' in text
              and 'metal-miner.swift' in text)
    win = open(os.path.join(ROOT, 'build_windows_package.py'),
               encoding='utf-8').read()
    check('Win瘦身保留ctypes(OpenCL必需)',
          "'_ctypes.pyd'" in win.split('PY_KEEP_FILES')[1].split('}')[0]
          and "'ctypes'," in win)

    # ---------- 4. 组合调度（假 GPU worker，同协议） ----------
    fake = os.path.join(datadir, 'fake-gpu-worker.py')
    job_file = os.path.join(datadir, 'fake-job.json')
    mode_file = os.path.join(datadir, 'fake-mode.txt')
    with open(mode_file, 'w') as f:
        f.write('search')
    with open(fake, 'w') as f:
        f.write(FAKE_GPU_WORKER.replace('__JOB_FILE__', job_file)
                .replace('__MODE_FILE__', mode_file))
    real_cmd = gpu_miner.gpu_worker_command
    gpu_miner.gpu_worker_command = lambda d: [sys.executable, fake]
    # _require_gpu 在真机无 GPU 时会拦；调度单测绕过硬门直测 _mine_combined
    # 与 mine_one_block 的计数/复验（硬门已在上面单独验过）。
    node._require_gpu = lambda idx, force=False: 'Fake GPU (test double)'
    try:
        # GPU-only 真挖一块（低难度注入）
        block = node.mine_one_block(addr, threads=1, device='gpu')
        rec = json.load(open(job_file))
        check('GPU-only调度挖出块且CPU复验入链',
              block is not None and node.height == 1
              and int(block['hash'], 16)
              <= cycd.target_from_nbits(block['nbits']),
              f"height={node.height} gpu_attempts={node.mine_stats['gpu_attempts']}")
        check('GPU-only nonce区间为全区间且计数含GPU',
              rec['job']['start'] == 0
              and node.mine_stats['gpu_attempts'] > 0
              and node.mine_stats['attempts']
              == node.mine_stats['gpu_attempts'])
        # 旧 cpu+gpu 设置迁移：只走 GPU 全区间，CPU 尝试恒 0
        block2 = node.mine_one_block(addr, threads=2, device='cpu+gpu')
        rec2 = json.load(open(job_file))
        check('旧cpu+gpu迁移只GPU挖且cpu_attempts为0',
              block2 is not None and node.height == 2
              and rec2['job']['start'] == 0
              and node.mine_stats['cpu_attempts'] == 0
              and node.mine_stats['device'] == 'gpu',
              f"gpu_start={rec2['job']['start']} "
              f"cpu_attempts={node.mine_stats['cpu_attempts']} "
              f"gpu_attempts={node.mine_stats['gpu_attempts']}")
        check('链校验通过', node.validate_chain()['valid'])
        # 停挖：hang 模式 GPU worker 必须被终止、无孤儿
        open(mode_file, 'w').write('hang')
        node2, datadir2 = make_node('stop')
        node2._require_gpu = lambda idx, force=False: 'Fake GPU'
        addr2 = node2.state()['addresses'][0]['address']
        stop = threading.Event()
        result = {}
        t = threading.Thread(target=lambda: result.update(
            block=node2.mine_one_block(addr2, device='gpu',
                                       stop_event=stop)), daemon=True)
        t.start()
        time.sleep(1.5)
        pid = json.load(open(job_file))['pid']
        stop.set()
        t.join(timeout=10)
        alive = True
        try:
            os.kill(pid, 0)
        except OSError:
            alive = False
        check('停挖GPU worker真停无孤儿', not t.is_alive()
              and result.get('block') is None and not alive,
              f'pid={pid} alive={alive}')
    finally:
        gpu_miner.gpu_worker_command = real_cmd

    # ---------- 5. 默认入口只 GPU：无 GPU 时 Generate/RPC 拒绝 ----------
    node3, _ = make_node('nogpu')
    addr3 = node3.state()['addresses'][0]['address']
    if not info['available']:
        for name, fn in (
                ('generate默认无GPU拒绝不回退CPU',
                 lambda: node3.generate_to_address(1, addr3)),
                ('generate旧cpu设置无GPU拒绝不回退CPU',
                 lambda: node3.generate_to_address(1, addr3, device='cpu')),
                ('RPC generatetoaddress默认无GPU拒绝',
                 lambda: node3.rpc('generatetoaddress', [1, addr3])),
                ('RPC startmining旧cpu无GPU拒绝',
                 lambda: node3.rpc('startmining', [addr3, 1, 'p2pkh', 'cpu']))):
            try:
                fn()
                check(name, False, '未报错（回退CPU！）')
            except cycd.CycError as e:
                check(name, 'GPU mining unavailable' in str(e)
                      and node3.height == 0 and not node3.mining,
                      str(e)[:80])

    passed = sum(RESULTS)
    print(f'\n{passed}/{len(RESULTS)} 通过')
    return 0 if passed == len(RESULTS) else 1


if __name__ == '__main__':
    sys.exit(main())
