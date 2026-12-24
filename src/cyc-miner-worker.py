#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CYC 矿工子进程（独立脚本，由节点用 subprocess.Popen 启动）。

不用 multiprocessing spawn：macOS .app 启动环境下 spawn 子进程要
re-import __main__ 并 unpickle 入口，在 king 真机上静默 exit 1。
本脚本只依赖标准库、不 import 任何 CYC 模块，父进程用
sys.executable + 本脚本绝对路径启动，cwd/sys.path 都无关。

协议：
  stdin 第一行 JSON：{"prefix": b64, "suffix": b64, "target": hex,
                      "start": int, "step": int, "batch": int}
  stdout 逐行： "C <累计尝试数>"（每 batch 一报）
                "F <nonce> <累计尝试数>"（找到后退出）
                "D <累计尝试数>"（nonce 分区正常扫完后退出，父进程换
                extranonce 重启多核，不是故障）
  stderr：异常 traceback 原样输出，父进程捕获显示到界面红字。
父进程终止：SIGTERM 即可，本进程无状态、不用清理。
"""
import base64
import hashlib
import json
import sys


def main():
    job = json.loads(sys.stdin.readline())
    prefix = base64.b64decode(job['prefix'])
    suffix = base64.b64decode(job['suffix'])
    target = bytes.fromhex(job['target'])
    nonce = int(job['start'])
    step = int(job['step'])
    batch = int(job.get('batch') or 50000)
    nonce_max = int(job.get('nonce_max') or 0xFFFFFFFF)
    sha256 = hashlib.sha256
    out = sys.stdout
    local = 0
    while nonce <= nonce_max:
        batch_end = nonce + step * batch
        while nonce < batch_end and nonce <= nonce_max:
            digest = sha256(sha256(prefix + str(nonce).encode() + suffix).digest()).digest()
            local += 1
            if digest <= target:
                out.write('F %d %d\n' % (nonce, local))
                out.flush()
                return 0
            nonce += step
        out.write('C %d\n' % local)
        out.flush()
    out.write('D %d\n' % local)
    out.flush()
    return 0


if __name__ == '__main__':
    sys.exit(main())
