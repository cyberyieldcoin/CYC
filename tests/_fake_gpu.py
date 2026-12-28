#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测试专用假 GPU（1.0.29 只留 GPU 挖后，低难度回归靠它出块）。

只在测试进程内 monkeypatch：_require_gpu(s) 放行一张假卡，
gpu_worker_command 指向同协议假 worker（真算双 SHA-256 找 nonce）。
生产代码无此后门；没 GPU 明确报错的用例不要 install()。
"""
import os
import sys

FAKE_WORKER = '''\
import base64, hashlib, json, sys
job = json.loads(sys.stdin.readline())
prefix = base64.b64decode(job["prefix"]); suffix = base64.b64decode(job["suffix"])
target = bytes.fromhex(job["target"])
nonce = int(job["start"]); nonce_max = int(job["nonce_max"])
print("G Fake GPU (test double)", flush=True)
local = 0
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


def install(cycd, gpu_miner=None):
    path = '/tmp/cyc-fake-gpu-worker.py'
    with open(path, 'w', encoding='utf-8') as f:
        f.write(FAKE_WORKER)
    if gpu_miner is None:
        gpu_miner = cycd.gpu_miner
    gpu_miner.gpu_worker_command = lambda datadir: [sys.executable, path]
    cycd.Node._require_gpu = lambda self, idx, force=False: \
        'Fake GPU (test double)'
    return path
