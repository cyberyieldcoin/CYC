#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CYC 一机多卡同时挖验收（无多卡真硬件，假 worker 同协议模拟）。

运行：python3 tests/multi_gpu_tests.py
覆盖：区间切分不重叠/并集完整、3 卡同时挖出块且计数合并、
一卡失败其余继续并如实上报、旧cpu+gpu迁移多卡、Generate 多卡、
停挖全部 worker 无孤儿、空选明确报错、旧 gpu_index 单卡兼容、
全部卡失败明确停挖、逐卡实时算力、UI 勾选静态检查。
真多卡硬件算力不在本测试范围（待 king 真机验）。
"""
import glob
import json
import os
import shutil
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


def make_node(name):
    datadir = f'/tmp/cyc-multigpu-test-{name}'
    shutil.rmtree(datadir, ignore_errors=True)
    node = cycd.Node(datadir, rpcport=39042, p2pport=39043,
                     _test_pow_limit_target=1 << 240, seed_nodes=[])
    node._require_gpu = lambda idx, force=False: f'Fake GPU {idx}'
    return node, datadir


FAKE_WORKER = '''\
import base64, hashlib, json, os, sys, time
JOB_DIR = '__JOB_DIR__'
MODE_FILE = '__MODE_FILE__'
job = json.loads(sys.stdin.readline())
index = int(job.get("gpu_index", 0))
with open(os.path.join(JOB_DIR, "job-%d.json" % index), "w") as f:
    json.dump({"job": job, "pid": os.getpid()}, f)
modes = json.load(open(MODE_FILE))
mode = modes.get(str(index), "search")
print("G Fake GPU %d" % index, flush=True)
if mode == "fail":
    print("fake GPU %d driver exploded" % index, file=sys.stderr, flush=True)
    sys.exit(3)
prefix = base64.b64decode(job["prefix"]); suffix = base64.b64decode(job["suffix"])
target = bytes.fromhex(job["target"])
nonce = int(job["start"]); nonce_max = int(job["nonce_max"])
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
    # ---------- 1. 归一化与区间切分 ----------
    check('gpu_indices归一化去重保序',
          cycd.normalize_gpu_indices([2, 0, 2]) == [2, 0]
          and cycd.normalize_gpu_indices('0,2') == [0, 2]
          and cycd.normalize_gpu_indices(None, 3) == [3]
          and cycd.normalize_gpu_indices([]) == [])
    for start, end, parts in [(0, 0xFFFFFFFF, 3), (1 << 28, 0xFFFFFFFF, 4),
                              (0, 10, 3), (5, 6, 4), (0, 0, 2)]:
        ranges = cycd.partition_nonce_range(start, end, parts)
        nonempty = [(s, e) for s, e in ranges if s <= e]
        ok = len(ranges) == parts and nonempty \
            and nonempty[0][0] == start and nonempty[-1][1] == end \
            and all(nonempty[i][1] + 1 == nonempty[i + 1][0]
                    for i in range(len(nonempty) - 1)) \
            and sum(e - s + 1 for s, e in nonempty) == end - start + 1
        check(f'区间切分不重叠并集完整 [{start},{end}]x{parts}',
              ok, str(ranges)[:90])

    node, datadir = make_node('main')
    job_dir = os.path.join(datadir, 'jobs')
    os.makedirs(job_dir, exist_ok=True)
    mode_file = os.path.join(datadir, 'modes.json')
    fake = os.path.join(datadir, 'fake-multi-gpu-worker.py')
    with open(fake, 'w') as f:
        f.write(FAKE_WORKER.replace('__JOB_DIR__', job_dir)
                .replace('__MODE_FILE__', mode_file))
    real_cmd = gpu_miner.gpu_worker_command
    gpu_miner.gpu_worker_command = lambda d: [sys.executable, fake]
    addr = node.state()['addresses'][0]['address']

    def set_modes(modes):
        with open(mode_file, 'w') as f:
            json.dump({str(k): v for k, v in modes.items()}, f)
        for p in glob.glob(os.path.join(job_dir, 'job-*.json')):
            os.remove(p)

    def jobs():
        out = {}
        for p in glob.glob(os.path.join(job_dir, 'job-*.json')):
            rec = json.load(open(p))
            out[rec['job']['gpu_index']] = rec
        return out

    try:
        # ---------- 2. 三卡同时挖（GPU-only） ----------
        set_modes({})
        block = node.mine_one_block(addr, device='gpu',
                                    gpu_indices=[0, 1, 2])
        recs = jobs()
        ranges = sorted((r['job']['start'], r['job']['nonce_max'])
                        for r in recs.values())
        disjoint = all(ranges[i][1] < ranges[i + 1][0]
                       for i in range(len(ranges) - 1))
        check('三卡同时挖出块', block is not None and node.height == 1
              and len(recs) == 3
              and len({r['pid'] for r in recs.values()}) == 3,
              f"height={node.height} jobs={sorted(recs)}")
        check('三卡nonce区间不重叠且覆盖全区间',
              disjoint and ranges[0][0] == 0
              and ranges[-1][1] == 0xFFFFFFFF
              and all(ranges[i][1] + 1 == ranges[i + 1][0]
                      for i in range(len(ranges) - 1)),
              str(ranges))
        live = node._gpu_live_stats()
        check('逐卡计数合并等于GPU总尝试',
              [g['index'] for g in live] == [0, 1, 2]
              and sum(g['attempts'] for g in live)
              == node.mine_stats['gpu_attempts'] > 0
              and node.mine_stats['attempts']
              == node.mine_stats['gpu_attempts'],
              f"per-card={[g['attempts'] for g in live]} "
              f"total={node.mine_stats['gpu_attempts']}")

        # ---------- 3. 一卡失败其余继续 ----------
        set_modes({1: 'fail'})
        block = node.mine_one_block(addr, device='gpu',
                                    gpu_indices=[0, 1, 2])
        check('一卡失败其余两卡继续挖出块',
              block is not None and node.height == 2
              and 1 in node._mine_gpu_errors
              and 'GPU 1' in node._mine_gpu_errors[1]
              and 'exploded' in node._mine_gpu_errors[1],
              f"errors={node._mine_gpu_errors}")
        st = node.state()
        check('state如实报失败卡不冒充',
              st['mine_stats']['gpus'][1]['error'] != ''
              and st['mine_stats']['gpus'][1]['active'] is False
              and st['mining_gpu_indices'] == [0, 1, 2])

        # ---------- 4. 旧 cpu+gpu 设置迁移为纯 GPU 多卡 ----------
        set_modes({})
        block = node.mine_one_block(addr, threads=2, device='cpu+gpu',
                                    gpu_indices=[0, 2])
        recs = jobs()
        ranges = sorted((r['job']['start'], r['job']['nonce_max'])
                        for r in recs.values())
        check('旧cpu+gpu迁移双卡全区间不重叠且cpu_attempts为0',
              block is not None and node.height == 3
              and ranges[0][0] == 0
              and ranges[0][1] < ranges[1][0]
              and ranges[-1][1] == 0xFFFFFFFF
              and node.mine_stats['cpu_attempts'] == 0,
              f"ranges={ranges} cpu_attempts="
              f"{node.mine_stats['cpu_attempts']}")

        # ---------- 5. Generate 多卡 + 旧 gpu_index 兼容 ----------
        set_modes({})
        hashes = node.generate_to_address(2, addr, device='gpu',
                                          gpu_indices=[0, 1])
        check('Generate双卡挖2块', len(hashes) == 2 and node.height == 5
              and set(jobs()) == {0, 1}, f"height={node.height}")
        set_modes({})
        block = node.mine_one_block(addr, device='gpu', gpu_index=2)
        check('旧gpu_index单卡兼容', block is not None
              and set(jobs()) == {2}
              and jobs()[2]['job']['start'] == 0)

        # ---------- 6. 空选明确报错 ----------
        try:
            node.mine_one_block(addr, device='gpu', gpu_indices=[])
            check('空选显卡明确报错', False, '未报错')
        except cycd.CycError as e:
            check('空选显卡明确报错', 'No GPU selected' in str(e),
                  str(e)[:80])
        try:
            node.start_mining(addr, device='gpu', gpu_indices=[])
            check('空选Start明确报错', False, '未报错')
        except cycd.CycError as e:
            check('空选Start明确报错',
                  'No GPU selected' in str(e) and not node.mining)

        # ---------- 7. 全部卡失败明确停挖 ----------
        set_modes({0: 'fail', 1: 'fail'})
        try:
            node.mine_one_block(addr, device='gpu', gpu_indices=[0, 1])
            check('全部卡失败明确停挖', False, '未报错')
        except cycd.CycError as e:
            check('全部卡失败明确停挖',
                  'GPU 0' in str(e) and 'GPU 1' in str(e)
                  and 'not falling back' in str(e), str(e)[:140])

        # ---------- 8. 逐卡实时算力 + 停挖无孤儿 ----------
        set_modes({0: 'hang', 1: 'hang', 2: 'hang'})
        node2, _ = make_node('hang')
        addr2 = node2.state()['addresses'][0]['address']
        # hang 模式 job 文件写同一目录；用 node2 的 datadir 隔离计数
        stop = threading.Event()
        result = {}
        t = threading.Thread(
            target=lambda: result.update(block=node2.mine_one_block(
                addr2, device='gpu', gpu_indices=[0, 1, 2],
                stop_event=stop)), daemon=True)
        node2.mining = True  # live stats 按 mining 标志折算算力
        t.start()
        time.sleep(2.0)
        st2 = node2.state()
        gpus = st2['mine_stats']['gpus']
        pids = [r['pid'] for r in jobs().values()]
        check('逐卡实时算力都有数且合并',
              len(gpus) == 3 and all(g['hashrate'] > 0 for g in gpus)
              and all(g['active'] for g in gpus)
              and abs(sum(g['attempts'] for g in gpus)
                      - st2['mine_stats']['live_gpu_attempts'])
              <= 3000,
              f"hashrates={[g['hashrate'] for g in gpus]} "
              f"attempts={[g['attempts'] for g in gpus]}")
        stop.set()
        t.join(timeout=10)
        alive = []
        for pid in pids:
            try:
                os.kill(pid, 0)
                alive.append(pid)
            except OSError:
                pass
        check('停挖三卡worker全停无孤儿',
              not t.is_alive() and result.get('block') is None
              and not alive and len(pids) == 3,
              f'pids={pids} alive={alive}')
        # ---------- 8b. nonce 耗尽换 extranonce / 新模板全停 ----------
        set_modes({})
        node3, _ = make_node('exhaust')
        node3._mine_nonce_max = 99
        addr3 = node3.state()['addresses'][0]['address']
        stop3 = threading.Event()
        result3 = {}
        t3 = threading.Thread(
            target=lambda: result3.update(block=node3.mine_one_block(
                addr3, device='gpu', gpu_indices=[0, 1, 2],
                stop_event=stop3)), daemon=True)
        t3.start()
        time.sleep(1.5)
        recs3 = jobs()
        ranges3 = sorted((r['job']['start'], r['job']['nonce_max'])
                         for r in recs3.values())
        stop3.set()
        t3.join(timeout=10)
        check('小nonce区间三卡切分耗尽换extranonce不报错',
              not t3.is_alive() and result3.get('block') is None
              and ranges3 == [(0, 33), (34, 66), (67, 99)]
              and not node3._mine_gpu_errors,
              f'ranges={ranges3} errors={node3._mine_gpu_errors}')
        # 新块到达（template_version 变化）全部 hang worker 立刻停
        set_modes({0: 'hang', 1: 'hang'})
        node4, _ = make_node('newblock')
        addr4 = node4.state()['addresses'][0]['address']
        result4 = {}
        stop4 = threading.Event()
        t4 = threading.Thread(
            target=lambda: result4.update(block=node4.mine_one_block(
                addr4, device='gpu', gpu_indices=[0, 1],
                stop_event=stop4)), daemon=True)
        t4.start()
        time.sleep(1.5)
        pids4 = [r['pid'] for r in jobs().values()]
        node4.template_version += 1
        time.sleep(1.0)
        # 旧模板 worker 已全停（新模板会拉新 worker 继续挖，属持续
        # 挖矿正常行为）；再发 Stop 收尾。
        old_alive = []
        for pid in pids4:
            try:
                os.kill(pid, 0)
                old_alive.append(pid)
            except OSError:
                pass
        stop4.set()
        t4.join(timeout=10)
        alive4 = []
        for pid in pids4:
            try:
                os.kill(pid, 0)
                alive4.append(pid)
            except OSError:
                pass
        check('新块到达旧模板worker全停无孤儿',
              not t4.is_alive() and not old_alive and not alive4
              and len(pids4) == 2,
              f'pids={pids4} old_alive={old_alive}')
        check('链校验通过', node.validate_chain()['valid'])
    finally:
        gpu_miner.gpu_worker_command = real_cmd

    # ---------- 9. UI 静态 ----------
    ui = open(os.path.join(SRC, 'ui.html'), encoding='utf-8').read()
    check('UI逐张勾选默认全选',
          'm-gpu-check' in ui and 'selectedGpuIndices' in ui
          and "' checked'" in ui and 'gpu_indices:gpuIndices' in ui)
    check('UI空选提示与逐卡算力位',
          'Select at least one GPU' in ui and 'm-gpu-rate-' in ui
          and 'No GPU available' in ui)

    passed = sum(RESULTS)
    print(f'\n{passed}/{len(RESULTS)} 通过')
    return 0 if passed == len(RESULTS) else 1


if __name__ == '__main__':
    sys.exit(main())
