#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CYC GPU 挖矿（OpenCL / Metal），纯标准库，零第三方包。

设计要点（共识一字不变）：
- 区块头仍是 cycd._block_hash 的 JSON 序列化：prefix + str(nonce) + suffix。
  本模块只把同一串字节搬到 GPU 上算双重 SHA-256，找 digest <= target 的
  nonce；nonce 回到节点后由 cycd 用现有 _block_hash 复验才出块。
- midstate 优化：区块头约 277-286 字节（5 个 SHA-256 块）。nonce 十进制
  串恒落在第 3 个块（偏移 128..191）内，前两个块（128 字节）与 nonce
  无关，CPU 预先算好 midstate；第 4、5 块（suffix+填充）在 nonce 位数
  固定时也不变，作为常量传给内核。内核每 work-item 只算 4 次压缩：
  第 3 块（插入 nonce 数字）、第 4 块、第 5 块、第二重 SHA-256 的单块。
  搜索按 nonce 位数分段（段内位数固定、总长固定），段界在 10 的幂处。
  布局超出上述包络时明确报错，绝不算错了还报成功。
- Win/Linux 走 OpenCL：ctypes 加载系统 OpenCL 运行时（Windows
  OpenCL.dll、Linux libOpenCL.so.1），不捆绑驱动、不装第三方包；
  缺运行时/缺 ICD/无 GPU 设备都明确报原因与安装指引，不假装可用，
  更不偷偷只跑 CPU 冒充 GPU。
- Mac 走 Metal：metal-miner.swift 随包，首次 GPU 检测/挖矿时用系统
  xcrun swiftc 编译并缓存到数据目录（同 mac-shell.swift 模式），
  M 系列集成 GPU 用 Metal compute 着色器（源码内嵌在 Swift 里）。
- GPU worker 是独立子进程，协议与 CPU 矿工一致：
    stdin 第一行 JSON {"prefix": b64, "suffix": b64, "target": hex,
                        "start": int, "nonce_max": int, "gpu_index": int}
    stdout 逐行 "G <设备名>"（首行）、"C <累计尝试数>"（每批一报，
    尝试数 = 真实启动的 work-item 数）、"F <nonce> <累计>"、
    "D <累计>"（nonce 区间正常扫完）。
  父进程终止子进程即停挖（批时长自适应约 0.2 秒，无孤儿：worker
  每批检查父进程是否已死）。
- 本文件可直接运行：--detect 打印 JSON 检测结果；无参数则作为
  OpenCL GPU worker 读 stdin 任务（Mac 上 worker 是 Swift helper，
  协议相同）。节点把本文件物化到数据目录再启动（避开 macOS
  AppTranslocation 下 .app 内脚本路径不可见的老问题）。
"""
import base64
import hashlib
import json
import os
import subprocess
import sys
import time

MASK32 = 0xFFFFFFFF
SHA256_IV = (0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A,
             0x510E527F, 0x9B05688C, 0x1F83D9AB, 0x5BE0CD19)
SHA256_K = (
    0x428A2F98, 0x71374491, 0xB5C0FBCF, 0xE9B5DBA5, 0x3956C25B, 0x59F111F1,
    0x923F82A4, 0xAB1C5ED5, 0xD807AA98, 0x12835B01, 0x243185BE, 0x550C7DC3,
    0x72BE5D74, 0x80DEB1FE, 0x9BDC06A7, 0xC19BF174, 0xE49B69C1, 0xEFBE4786,
    0x0FC19DC6, 0x240CA1CC, 0x2DE92C6F, 0x4A7484AA, 0x5CB0A9DC, 0x76F988DA,
    0x983E5152, 0xA831C66D, 0xB00327C8, 0xBF597FC7, 0xC6E00BF3, 0xD5A79147,
    0x06CA6351, 0x14292967, 0x27B70A85, 0x2E1B2138, 0x4D2C6DFC, 0x53380D13,
    0x650A7354, 0x766A0ABB, 0x81C2C92E, 0x92722C85, 0xA2BFE8A1, 0xA81A664B,
    0xC24B8B70, 0xC76C51A3, 0xD192E819, 0xD6990624, 0xF40E3585, 0x106AA070,
    0x19A4C116, 0x1E376C08, 0x2748774C, 0x34B0BCB5, 0x391C0CB3, 0x4ED8AA4A,
    0x5B9CCA4F, 0x682E6FF3, 0x748F82EE, 0x78A5636F, 0x84C87814, 0x8CC70208,
    0x90BEFFFA, 0xA4506CEB, 0xBEF9A3F7, 0xC67178F2)


class GpuError(Exception):
    """GPU 不可用/驱动错误/内核错误。消息可直接显示给用户。"""


# ---------------- 布局与 CPU 模拟（与内核同一路径） ----------------

def _rotr(x, n):
    return ((x >> n) | (x << (32 - n))) & MASK32


def sha256_compress(state, block_words):
    """单次 SHA-256 压缩：state 8 字 + block 16 字（大端），返回新 state。
    与 OpenCL/Metal 内核的 sha256_compress 逐行对应，供 midstate 与
    无 GPU 时的内核算法模拟验证。"""
    w = list(block_words)
    a, b, c, d, e, f, g, h = state
    for i in range(64):
        if i >= 16:
            x = w[(i - 15) & 15]
            s0 = _rotr(x, 7) ^ _rotr(x, 18) ^ (x >> 3)
            y = w[(i - 2) & 15]
            s1 = _rotr(y, 17) ^ _rotr(y, 19) ^ (y >> 10)
            w[i & 15] = (w[i & 15] + s0 + w[(i - 7) & 15] + s1) & MASK32
        big_s1 = _rotr(e, 6) ^ _rotr(e, 11) ^ _rotr(e, 25)
        ch = (e & f) ^ ((~e & MASK32) & g)
        t1 = (h + big_s1 + ch + SHA256_K[i] + w[i & 15]) & MASK32
        big_s0 = _rotr(a, 2) ^ _rotr(a, 13) ^ _rotr(a, 22)
        maj = (a & b) ^ (a & c) ^ (b & c)
        t2 = (big_s0 + maj) & MASK32
        h, g, f, e, d, c, b, a = g, f, e, (d + t1) & MASK32, c, b, a, \
            (t1 + t2) & MASK32
    return [(s + v) & MASK32 for s, v in zip(state, (a, b, c, d, e, f, g, h))]


def _words(data):
    return [int.from_bytes(data[i:i + 4], 'big') for i in range(0, len(data), 4)]


def prepare_layout(prefix, suffix, digits):
    """为固定 nonce 位数 digits 准备内核输入。

    返回 dict: midstate[8], block2[16]（nonce 数字位为 '0' 占位）、
    fixed34[32]（第 4、5 块，含 SHA-256 填充）、nonce_pos（nonce 首位
    数字在第 3 块内的字节偏移）、total_len。
    包络：len(prefix) >= 128、nonce 数字全落在第 3 块、总长使填充后
    恰为 5 块。真实 CYC 区块头恒满足（见模块 docstring）；不满足时
    抛 ValueError，调用方明确报错而不是算错。"""
    if digits < 1 or digits > 10:
        raise ValueError(f'nonce digits out of range: {digits}')
    if len(prefix) < 128:
        raise ValueError(f'header prefix too short for midstate layout: '
                         f'{len(prefix)} bytes')
    if len(prefix) + digits > 192:
        raise ValueError('nonce digits cross the third SHA-256 block; '
                         'GPU layout does not support this header')
    msg = prefix + b'0' * digits + suffix
    total = len(msg)
    if not (247 < total <= 311):
        raise ValueError(f'header length {total} outside GPU layout envelope '
                         f'(248..311 bytes, 5 SHA-256 blocks)')
    padded = msg + b'\x80' + b'\x00' * (320 - total - 9) \
        + (total * 8).to_bytes(8, 'big')
    assert len(padded) == 320
    midstate = sha256_compress(
        sha256_compress(list(SHA256_IV), _words(padded[0:64])),
        _words(padded[64:128]))
    return {'midstate': midstate,
            'block2': _words(padded[128:192]),
            'fixed34': _words(padded[192:320]),
            'nonce_pos': len(prefix) - 128,
            'total_len': total, 'digits': digits}


def insert_nonce_digits(block2, nonce_pos, nonce, digits):
    """把 nonce 十进制数字写入 block2 副本（与内核插入逻辑一致）。"""
    w = list(block2)
    text = str(nonce)
    if len(text) != digits:
        raise ValueError(f'nonce {nonce} is not {digits} digits')
    for i, ch in enumerate(text):
        pos = nonce_pos + i
        shift = 24 - 8 * (pos & 3)
        w[pos >> 2] = (w[pos >> 2] & ~(0xFF << shift)) | (ord(ch) << shift)
    return w


def simulate_kernel_digest(prefix, suffix, nonce):
    """CPU 模拟内核同一路径算出的双重 SHA-256 digest（32 字节）。
    无 GPU 时用它对 hashlib/_block_hash 做向量验证。"""
    digits = len(str(nonce))
    lay = prepare_layout(prefix, suffix, digits)
    state = list(lay['midstate'])
    state = sha256_compress(state, insert_nonce_digits(
        lay['block2'], lay['nonce_pos'], nonce, digits))
    state = sha256_compress(state, lay['fixed34'][0:16])
    state = sha256_compress(state, lay['fixed34'][16:32])
    second = state + [0x80000000] + [0] * 6 + [256]
    state2 = sha256_compress(list(SHA256_IV), second)
    return b''.join(v.to_bytes(4, 'big') for v in state2)


def simulate_kernel_search(prefix, suffix, target_bytes, start, nonce_max):
    """模拟内核搜索：返回 (found_nonce_or_None, attempts)。"""
    attempts = 0
    nonce = start
    while nonce <= nonce_max:
        attempts += 1
        if simulate_kernel_digest(prefix, suffix, nonce) <= target_bytes:
            return nonce, attempts
        nonce += 1
    return None, attempts


def digit_segment(start, nonce_max):
    """start 所在位数段：返回 (digits, segment_end)。段内位数固定。"""
    digits = len(str(start))
    return digits, min(nonce_max, 10 ** digits - 1)


# ---------------- 内核源码（OpenCL；Metal 版在 metal-miner.swift） ----------------

def _k_table_c():
    rows = []
    for i in range(0, 64, 4):
        rows.append('    ' + ', '.join('0x%08Xu' % v
                                       for v in SHA256_K[i:i + 4]) + ',')
    return '\n'.join(rows)


OPENCL_SOURCE = r'''
// CYC GPU miner kernel (OpenCL). Double SHA-256 over the exact CYC JSON
// block header: prefix + decimal(nonce) + suffix. The host precomputes
// the midstate (first 2 blocks) and the fixed blocks 4-5 for the current
// nonce digit count; each work-item inserts its nonce digits into block 3,
// compresses blocks 3, 4, 5, then the second SHA-256 single block, and
// reports the nonce if digest <= target (lexicographic word compare).
// CYC_DIGITS / CYC_NONCE_POS are compile-time defines set by the host.
#ifndef CYC_DIGITS
#define CYC_DIGITS 10
#endif
#ifndef CYC_NONCE_POS
#define CYC_NONCE_POS 45
#endif

__constant uint CYC_K[64] = {
__K_TABLE__
};

#define ROTR(x, n) (((x) >> (n)) | ((x) << (32 - (n))))

static void sha256_compress(uint *state, uint *block_words) {
    uint w[16];
    for (int i = 0; i < 16; i++) w[i] = block_words[i];
    uint a = state[0], b = state[1], c = state[2], d = state[3];
    uint e = state[4], f = state[5], g = state[6], h = state[7];
    for (int i = 0; i < 64; i++) {
        if (i >= 16) {
            uint x = w[(i - 15) & 15];
            uint s0 = ROTR(x, 7) ^ ROTR(x, 18) ^ (x >> 3);
            uint y = w[(i - 2) & 15];
            uint s1 = ROTR(y, 17) ^ ROTR(y, 19) ^ (y >> 10);
            w[i & 15] = w[i & 15] + s0 + w[(i - 7) & 15] + s1;
        }
        uint big_s1 = ROTR(e, 6) ^ ROTR(e, 11) ^ ROTR(e, 25);
        uint ch = (e & f) ^ ((~e) & g);
        uint t1 = h + big_s1 + ch + CYC_K[i] + w[i & 15];
        uint big_s0 = ROTR(a, 2) ^ ROTR(a, 13) ^ ROTR(a, 22);
        uint maj = (a & b) ^ (a & c) ^ (b & c);
        uint t2 = big_s0 + maj;
        h = g; g = f; f = e; e = d + t1;
        d = c; c = b; b = a; a = t1 + t2;
    }
    state[0] += a; state[1] += b; state[2] += c; state[3] += d;
    state[4] += e; state[5] += f; state[6] += g; state[7] += h;
}

__kernel void cyc_mine(__constant uint *midstate,
                       __constant uint *block2,
                       __constant uint *fixed34,
                       __constant uint *target,
                       __global uint *result,
                       uint base_nonce) {
    uint nonce = base_nonce + (uint)get_global_id(0);
    uint state[8];
    for (int i = 0; i < 8; i++) state[i] = midstate[i];
    uint w2[16];
    for (int i = 0; i < 16; i++) w2[i] = block2[i];
    // Insert decimal digits of nonce (exactly CYC_DIGITS, host-clamped).
    uint tmp = nonce;
    uint dig[CYC_DIGITS];
    for (int i = CYC_DIGITS - 1; i >= 0; i--) {
        dig[i] = tmp % 10u;
        tmp /= 10u;
    }
    for (int i = 0; i < CYC_DIGITS; i++) {
        int pos = CYC_NONCE_POS + i;
        uint shift = 24u - 8u * (uint)(pos & 3);
        w2[pos >> 2] = (w2[pos >> 2] & ~(0xFFu << shift)) |
                       ((0x30u + dig[i]) << shift);
    }
    sha256_compress(state, w2);
    uint w3[16];
    for (int i = 0; i < 16; i++) w3[i] = fixed34[i];
    sha256_compress(state, w3);
    uint w4[16];
    for (int i = 0; i < 16; i++) w4[i] = fixed34[16 + i];
    sha256_compress(state, w4);
    // Second SHA-256: 32-byte digest + padding in one block.
    uint second[16];
    for (int i = 0; i < 8; i++) second[i] = state[i];
    second[8] = 0x80000000u;
    for (int i = 9; i < 15; i++) second[i] = 0u;
    second[15] = 256u;
    uint state2[8] = {0x6A09E667u, 0xBB67AE85u, 0x3C6EF372u, 0xA54FF53Au,
                      0x510E527Fu, 0x9B05688Cu, 0x1F83D9ABu, 0x5BE0CD19u};
    sha256_compress(state2, second);
    int le = 1;
    for (int i = 0; i < 8; i++) {
        if (state2[i] < target[i]) { le = 1; break; }
        if (state2[i] > target[i]) { le = 0; break; }
    }
    if (le) {
        // result[1] is the found flag; first finder wins the nonce slot.
        if (atomic_cmpxchg(&result[1], 0u, 1u) == 0u) {
            result[0] = nonce;
        }
    }
}
'''.replace('__K_TABLE__', _k_table_c())


# ---------------- OpenCL host（ctypes，系统运行时） ----------------

_CL_ERR_NAMES = {
    -1: 'CL_DEVICE_NOT_FOUND', -2: 'CL_DEVICE_NOT_AVAILABLE',
    -3: 'CL_COMPILER_NOT_AVAILABLE', -4: 'CL_MEM_OBJECT_ALLOCATION_FAILURE',
    -5: 'CL_OUT_OF_RESOURCES', -6: 'CL_OUT_OF_HOST_MEMORY',
    -11: 'CL_BUILD_PROGRAM_FAILURE', -30: 'CL_INVALID_VALUE',
    -33: 'CL_INVALID_DEVICE', -34: 'CL_INVALID_CONTEXT',
    -36: 'CL_INVALID_COMMAND_QUEUE', -38: 'CL_INVALID_MEM_OBJECT',
    -44: 'CL_INVALID_PROGRAM', -45: 'CL_INVALID_PROGRAM_EXECUTABLE',
    -46: 'CL_INVALID_KERNEL_NAME', -47: 'CL_INVALID_KERNEL_DEFINITION',
    -48: 'CL_INVALID_KERNEL', -49: 'CL_INVALID_ARG_INDEX',
    -50: 'CL_INVALID_ARG_VALUE', -51: 'CL_INVALID_ARG_SIZE',
    -52: 'CL_INVALID_KERNEL_ARGS', -53: 'CL_INVALID_WORK_DIMENSION',
    -54: 'CL_INVALID_WORK_GROUP_SIZE', -55: 'CL_INVALID_WORK_ITEM_SIZE',
    -56: 'CL_INVALID_GLOBAL_OFFSET', -57: 'CL_INVALID_EVENT_WAIT_LIST',
    -59: 'CL_INVALID_OPERATION', -61: 'CL_INVALID_BUFFER_SIZE',
    -1001: 'CL_PLATFORM_NOT_FOUND_KHR',
}


def _cl_err(code):
    return '%s (%d)' % (_CL_ERR_NAMES.get(code, 'CL_ERROR'), code)


def _load_opencl():
    """加载系统 OpenCL 运行时；缺失时抛带安装指引的 GpuError。"""
    try:
        import ctypes
    except Exception as e:
        raise GpuError('GPU mining unavailable: ctypes is missing from this '
                       'Python build (%s). Reinstall CYC Core from the '
                       'official package.' % e)
    # 不接受环境变量指定任意 CDLL 路径（投毒面），只用系统运行时。
    if sys.platform == 'win32':
        candidates = ['OpenCL.dll']
    elif sys.platform == 'darwin':
        candidates = ['/System/Library/Frameworks/OpenCL.framework/OpenCL']
    else:
        candidates = ['libOpenCL.so.1', 'libOpenCL.so']
    last = None
    for name in candidates:
        try:
            return ctypes.CDLL(name)
        except OSError as e:
            last = e
    if sys.platform == 'win32':
        hint = ('Install your GPU vendor driver (NVIDIA / AMD / Intel), '
                'which provides OpenCL.dll, then restart CYC Core.')
    elif sys.platform == 'darwin':
        hint = 'This Mac should use the Metal backend instead of OpenCL.'
    else:
        hint = ('Install your GPU vendor driver plus the OpenCL ICD loader '
                '(e.g. ocl-icd-libopencl1 on Debian/Ubuntu), then restart '
                'CYC Core.')
    raise GpuError('GPU mining unavailable: OpenCL runtime not found '
                   '(%s). %s' % (last, hint))


def _opencl_devices(lib):
    """枚举全部平台的 GPU 设备。返回 (devices, platform_names)。
    devices: [{index, name, vendor, backend, _platform, _device}]，
    _platform/_device 为 ctypes 句柄（内部用，不进 JSON）。"""
    import ctypes
    c_void_p, c_uint, c_int = ctypes.c_void_p, ctypes.c_uint, ctypes.c_int
    lib.clGetPlatformIDs.argtypes = [c_uint, ctypes.POINTER(c_void_p),
                                     ctypes.POINTER(c_uint)]
    lib.clGetPlatformIDs.restype = c_int
    lib.clGetPlatformInfo.argtypes = [c_void_p, c_uint, ctypes.c_size_t,
                                      c_void_p, ctypes.POINTER(ctypes.c_size_t)]
    lib.clGetPlatformInfo.restype = c_int
    lib.clGetDeviceIDs.argtypes = [c_void_p, ctypes.c_ulonglong, c_uint,
                                   ctypes.POINTER(c_void_p),
                                   ctypes.POINTER(c_uint)]
    lib.clGetDeviceIDs.restype = c_int
    lib.clGetDeviceInfo.argtypes = [c_void_p, c_uint, ctypes.c_size_t,
                                    c_void_p, ctypes.POINTER(ctypes.c_size_t)]
    lib.clGetDeviceInfo.restype = c_int

    def info_str(fn, handle, param):
        size = ctypes.c_size_t(0)
        if fn(handle, param, 0, None, ctypes.byref(size)) != 0 or not size.value:
            return ''
        buf = ctypes.create_string_buffer(size.value)
        if fn(handle, param, size.value, buf, None) != 0:
            return ''
        return buf.value.decode('utf-8', 'replace').strip()

    def info_uint(handle, param):
        val = c_uint(0)
        if lib.clGetDeviceInfo(handle, param, 4, ctypes.byref(val), None) != 0:
            return 0
        return val.value

    num_platforms = c_uint(0)
    err = lib.clGetPlatformIDs(0, None, ctypes.byref(num_platforms))
    if err == -1001 or (err == 0 and num_platforms.value == 0):
        return [], []
    if err != 0:
        raise GpuError('GPU mining unavailable: clGetPlatformIDs failed: '
                       + _cl_err(err))
    platforms = (c_void_p * num_platforms.value)()
    err = lib.clGetPlatformIDs(num_platforms.value, platforms, None)
    if err != 0:
        raise GpuError('GPU mining unavailable: clGetPlatformIDs failed: '
                       + _cl_err(err))
    devices, platform_names = [], []
    CL_DEVICE_TYPE_GPU = 1 << 2
    for platform in platforms:
        pname = info_str(lib.clGetPlatformInfo, platform, 0x0902)  # NAME
        platform_names.append(pname or 'unknown platform')
        num_devices = c_uint(0)
        err = lib.clGetDeviceIDs(platform, CL_DEVICE_TYPE_GPU, 0, None,
                                 ctypes.byref(num_devices))
        if err == -1 or num_devices.value == 0:
            continue  # 该平台无 GPU（如纯 CPU 的 pocl），看下一个
        if err != 0:
            continue
        devs = (c_void_p * num_devices.value)()
        if lib.clGetDeviceIDs(platform, CL_DEVICE_TYPE_GPU,
                              num_devices.value, devs, None) != 0:
            continue
        for dev in devs:
            name = info_str(lib.clGetDeviceInfo, dev, 0x102B)  # DEVICE_NAME
            vendor = info_str(lib.clGetDeviceInfo, dev, 0x102C)
            devices.append({
                'index': len(devices),
                'name': name or 'OpenCL GPU',
                'vendor': vendor,
                'platform': pname,
                'compute_units': info_uint(dev, 0x1002),
                'backend': 'opencl',
                '_platform': platform, '_device': dev})
    return devices, platform_names


def detect_opencl():
    """OpenCL 检测：返回 {available, backend, devices, reason}。"""
    try:
        lib = _load_opencl()
        devices, platforms = _opencl_devices(lib)
    except GpuError as e:
        return {'available': False, 'backend': 'opencl', 'devices': [],
                'reason': str(e)}
    except Exception as e:
        return {'available': False, 'backend': 'opencl', 'devices': [],
                'reason': 'GPU mining unavailable: OpenCL detection failed: '
                          '%s: %s' % (type(e).__name__, e)}
    public = [{k: d[k] for k in ('index', 'name', 'vendor', 'platform',
                                 'compute_units', 'backend')}
              for d in devices]
    if devices:
        return {'available': True, 'backend': 'opencl', 'devices': public,
                'reason': ''}
    if not platforms:
        if sys.platform == 'win32':
            hint = ('Install your GPU vendor driver (NVIDIA / AMD / Intel), '
                    'then restart CYC Core.')
        else:
            hint = ('Install your GPU vendor driver (NVIDIA / AMD / Intel) '
                    'so an OpenCL ICD is registered under /etc/OpenCL, '
                    'then restart CYC Core.')
        reason = ('GPU mining unavailable: the OpenCL runtime is present '
                  'but no GPU platform/driver is installed (no ICD found). '
                  + hint)
    else:
        reason = ('GPU mining unavailable: OpenCL platform(s) found (%s) '
                  'but no GPU device. Install/update your GPU vendor '
                  'driver, then restart CYC Core. CPU mining still works.'
                  % ', '.join(platforms))
    return {'available': False, 'backend': 'opencl', 'devices': [],
            'reason': reason}


class _OpenCLMiner:
    """单个 OpenCL GPU 设备的挖矿执行器（worker 子进程内使用）。"""

    def __init__(self, gpu_index):
        import ctypes
        self.ctypes = ctypes
        self.lib = _load_opencl()
        devices, _ = _opencl_devices(self.lib)
        if not devices:
            raise GpuError(detect_opencl()['reason'])
        if gpu_index < 0 or gpu_index >= len(devices):
            raise GpuError('GPU mining unavailable: GPU index %d out of '
                           'range (%d device(s) found)'
                           % (gpu_index, len(devices)))
        self.device = devices[gpu_index]
        self._setup_signatures()
        self.context = self._create_context()
        self.queue = self._create_queue()
        self._programs = {}  # (digits, nonce_pos) -> (program, kernel)
        self._buffers = []

    def _setup_signatures(self):
        ct, lib = self.ctypes, self.lib
        vp, ui, i = ct.c_void_p, ct.c_uint, ct.c_int
        lib.clCreateContext.argtypes = [vp, ui, ct.POINTER(vp), vp, vp,
                                        ct.POINTER(i)]
        lib.clCreateContext.restype = vp
        if hasattr(lib, 'clCreateCommandQueueWithProperties'):
            lib.clCreateCommandQueueWithProperties.argtypes = \
                [vp, vp, vp, ct.POINTER(i)]
            lib.clCreateCommandQueueWithProperties.restype = vp
        lib.clCreateCommandQueue.argtypes = [vp, vp, ct.c_ulonglong,
                                             ct.POINTER(i)]
        lib.clCreateCommandQueue.restype = vp
        lib.clCreateProgramWithSource.argtypes = \
            [vp, ui, ct.POINTER(ct.c_char_p), ct.POINTER(ct.c_size_t),
             ct.POINTER(i)]
        lib.clCreateProgramWithSource.restype = vp
        lib.clBuildProgram.argtypes = [vp, ui, ct.POINTER(vp), ct.c_char_p,
                                       vp, vp]
        lib.clBuildProgram.restype = i
        lib.clGetProgramBuildInfo.argtypes = [vp, vp, ui, ct.c_size_t, vp,
                                              ct.POINTER(ct.c_size_t)]
        lib.clGetProgramBuildInfo.restype = i
        lib.clCreateKernel.argtypes = [vp, ct.c_char_p, ct.POINTER(i)]
        lib.clCreateKernel.restype = vp
        lib.clCreateBuffer.argtypes = [vp, ct.c_ulonglong, ct.c_size_t, vp,
                                       ct.POINTER(i)]
        lib.clCreateBuffer.restype = vp
        lib.clEnqueueWriteBuffer.argtypes = [vp, vp, ui, ct.c_size_t,
                                             ct.c_size_t, vp, ui, vp, vp]
        lib.clEnqueueWriteBuffer.restype = i
        lib.clEnqueueReadBuffer.argtypes = [vp, vp, ui, ct.c_size_t,
                                            ct.c_size_t, vp, ui, vp, vp]
        lib.clEnqueueReadBuffer.restype = i
        lib.clSetKernelArg.argtypes = [vp, ui, ct.c_size_t, vp]
        lib.clSetKernelArg.restype = i
        lib.clEnqueueNDRangeKernel.argtypes = [vp, vp, ui, vp,
                                               ct.POINTER(ct.c_size_t), vp,
                                               ui, vp, vp]
        lib.clEnqueueNDRangeKernel.restype = i
        lib.clFinish.argtypes = [vp]
        lib.clFinish.restype = i
        for name in ('clReleaseMemObject', 'clReleaseKernel',
                     'clReleaseProgram', 'clReleaseCommandQueue',
                     'clReleaseContext'):
            if hasattr(lib, name):
                getattr(lib, name).argtypes = [vp]
                getattr(lib, name).restype = i

    def _check(self, err, what):
        if err != 0:
            raise GpuError('GPU mining failed: %s: %s' % (what, _cl_err(err)))

    def _create_context(self):
        ct = self.ctypes
        err = ct.c_int(0)
        devs = (ct.c_void_p * 1)(self.device['_device'])
        ctx = self.lib.clCreateContext(None, 1, devs, None, None,
                                       ct.byref(err))
        if not ctx or err.value != 0:
            raise GpuError('GPU mining unavailable: clCreateContext failed: '
                           + _cl_err(err.value))
        return ctx

    def _create_queue(self):
        ct = self.ctypes
        err = ct.c_int(0)
        queue = None
        if hasattr(self.lib, 'clCreateCommandQueueWithProperties'):
            queue = self.lib.clCreateCommandQueueWithProperties(
                self.context, self.device['_device'], None, ct.byref(err))
        if not queue:
            err = ct.c_int(0)
            queue = self.lib.clCreateCommandQueue(
                self.context, self.device['_device'], 0, ct.byref(err))
        if not queue or err.value != 0:
            raise GpuError('GPU mining unavailable: creating OpenCL command '
                           'queue failed: ' + _cl_err(err.value))
        return queue

    def _kernel_for(self, digits, nonce_pos):
        key = (digits, nonce_pos)
        if key in self._programs:
            return self._programs[key][1]
        ct, lib = self.ctypes, self.lib
        err = ct.c_int(0)
        src = OPENCL_SOURCE.encode()
        srcs = (ct.c_char_p * 1)(src)
        lens = (ct.c_size_t * 1)(len(src))
        program = lib.clCreateProgramWithSource(self.context, 1, srcs, lens,
                                                ct.byref(err))
        if not program or err.value != 0:
            raise GpuError('GPU mining failed: clCreateProgramWithSource: '
                           + _cl_err(err.value))
        devs = (ct.c_void_p * 1)(self.device['_device'])
        options = ('-DCYC_DIGITS=%d -DCYC_NONCE_POS=%d'
                   % (digits, nonce_pos)).encode()
        err_code = lib.clBuildProgram(program, 1, devs, options, None, None)
        if err_code != 0:
            log = self._build_log(program)
            raise GpuError('GPU mining failed: OpenCL kernel build failed '
                           'on %s: %s. Build log: %s'
                           % (self.device['name'], _cl_err(err_code),
                              log[:800]))
        err = ct.c_int(0)
        kernel = lib.clCreateKernel(program, b'cyc_mine', ct.byref(err))
        if not kernel or err.value != 0:
            raise GpuError('GPU mining failed: clCreateKernel: '
                           + _cl_err(err.value))
        self._programs[key] = (program, kernel)
        return kernel

    def _build_log(self, program):
        ct = self.ctypes
        size = ct.c_size_t(0)
        self.lib.clGetProgramBuildInfo(program, self.device['_device'],
                                       0x1183, 0, None, ct.byref(size))
        if not size.value:
            return '(empty)'
        buf = ct.create_string_buffer(size.value)
        self.lib.clGetProgramBuildInfo(program, self.device['_device'],
                                       0x1183, size.value, buf, None)
        return buf.value.decode('utf-8', 'replace').strip()

    def _buffer(self, words, read_only=True):
        ct = self.ctypes
        arr = (ct.c_uint * len(words))(*words)
        err = ct.c_int(0)
        flags = (4 if read_only else 1) | 32  # READ_ONLY/READ_WRITE|COPY_HOST
        mem = self.lib.clCreateBuffer(self.context, flags,
                                      ct.sizeof(arr), arr, ct.byref(err))
        if not mem or err.value != 0:
            raise GpuError('GPU mining failed: clCreateBuffer: '
                           + _cl_err(err.value))
        self._buffers.append(mem)
        return mem

    def run(self, prefix, suffix, target_bytes, start, nonce_max, emit):
        """搜索 [start, nonce_max]。emit(line) 输出协议行。
        返回 (found_nonce_or_None, attempts)。"""
        ct, lib = self.ctypes, self.lib
        target_words = _words(target_bytes)
        result_mem = self._buffer([0, 0], read_only=False)
        attempts = 0
        nonce = start
        batch = 1 << 18
        parent_pid = os.getppid()
        while nonce <= nonce_max:
            if os.getppid() != parent_pid:
                raise GpuError('parent process exited; GPU worker stopping')
            digits, seg_end = digit_segment(nonce, nonce_max)
            try:
                lay = prepare_layout(prefix, suffix, digits)
            except ValueError as e:
                raise GpuError('GPU mining failed: %s' % e)
            kernel = self._kernel_for(digits, lay['nonce_pos'])
            seg_buffers = [self._buffer(lay['midstate']),
                           self._buffer(lay['block2']),
                           self._buffer(lay['fixed34']),
                           self._buffer(target_words)]
            try:
                while nonce <= seg_end:
                    if os.getppid() != parent_pid:
                        raise GpuError('parent process exited; GPU worker '
                                       'stopping')
                    count = min(batch, seg_end - nonce + 1)
                    zeros = (ct.c_uint * 2)(0, 0)
                    self._check(lib.clEnqueueWriteBuffer(
                        self.queue, result_mem, 1, 0, ct.sizeof(zeros),
                        zeros, 0, None, None), 'clearing result buffer')
                    for idx, mem in enumerate(seg_buffers):
                        handle = ct.c_void_p(mem)
                        self._check(lib.clSetKernelArg(
                            kernel, idx, ct.sizeof(handle),
                            ct.byref(handle)), 'clSetKernelArg')
                    handle = ct.c_void_p(result_mem)
                    self._check(lib.clSetKernelArg(
                        kernel, 4, ct.sizeof(handle), ct.byref(handle)),
                        'clSetKernelArg')
                    base = ct.c_uint(nonce)
                    self._check(lib.clSetKernelArg(
                        kernel, 5, ct.sizeof(base), ct.byref(base)),
                        'clSetKernelArg')
                    global_size = (ct.c_size_t * 1)(count)
                    t0 = time.time()
                    self._check(lib.clEnqueueNDRangeKernel(
                        self.queue, kernel, 1, None, global_size, None,
                        0, None, None), 'launching GPU kernel')
                    result = (ct.c_uint * 2)(0, 0)
                    self._check(lib.clEnqueueReadBuffer(
                        self.queue, result_mem, 1, 0, ct.sizeof(result),
                        result, 0, None, None), 'reading GPU result')
                    elapsed = max(time.time() - t0, 1e-6)
                    attempts += count
                    nonce += count
                    # 自适应批大小：目标约 0.2 秒/批，停挖响应快、计数新鲜
                    batch = int(max(1 << 14, min(1 << 22,
                                                  batch * 0.2 / elapsed)))
                    if result[1]:
                        emit('F %d %d' % (result[0], attempts))
                        return result[0], attempts
                    emit('C %d' % attempts)
            finally:
                for mem in seg_buffers:
                    if mem in self._buffers:
                        self._buffers.remove(mem)
                    try:
                        lib.clReleaseMemObject(mem)
                    except Exception:
                        pass
        emit('D %d' % attempts)
        return None, attempts

    def close(self):
        lib = self.lib
        try:
            lib.clFinish(self.queue)
        except Exception:
            pass
        for mem in self._buffers:
            try:
                lib.clReleaseMemObject(mem)
            except Exception:
                pass
        self._buffers = []
        for program, kernel in self._programs.values():
            try:
                lib.clReleaseKernel(kernel)
                lib.clReleaseProgram(program)
            except Exception:
                pass
        self._programs = {}
        for fn, handle in (('clReleaseCommandQueue', self.queue),
                           ('clReleaseContext', self.context)):
            try:
                getattr(lib, fn)(handle)
            except Exception:
                pass


# ---------------- Metal helper（Mac，Swift 源码随包） ----------------

def _metal_source_path(datadir=None):
    # 候选：本文件旁（包内布局）；数据目录（本文件被物化到数据目录后，
    # materialize_self 会把 metal-miner.swift 一并物化过去）。
    candidates = [os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               'metal-miner.swift')]
    if datadir:
        candidates.append(os.path.join(datadir, 'metal-miner.swift'))
    for path in candidates:
        if os.path.isfile(path):
            return path
    return candidates[0]


def _sanitize_device_name(name):
    clean = ''.join(c for c in str(name) if c.isprintable() and c not in '\r\n')
    return clean[:128] or 'GPU'

def ensure_metal_helper(datadir):
    """首次用 xcrun swiftc 编译 metal-miner.swift 并缓存到数据目录
    （源码哈希变化自动重编，同 mac-shell.swift 模式）。返回二进制路径。
    缺源码/缺命令行工具/编译失败都抛带指引的 GpuError。"""
    src = _metal_source_path(datadir)
    if not os.path.isfile(src):
        raise GpuError('GPU mining unavailable: metal-miner.swift is missing '
                       'from the CYC Core package. Reinstall CYC Core from '
                       'the official package.')
    with open(src, 'rb') as f:
        digest = hashlib.sha256(f.read()).hexdigest()[:16]
    cache = os.path.join(datadir, 'gpu-cache')
    os.makedirs(cache, mode=0o700, exist_ok=True)
    try:
        os.chmod(cache, 0o700)
    except OSError:
        pass
    binary = os.path.join(cache, 'metal-miner-' + digest)
    sidecar = binary + '.sha256'
    if os.path.isfile(binary) and not os.path.islink(binary) \
            and os.access(binary, os.X_OK):
        try:
            with open(binary, 'rb') as f:
                cur = hashlib.sha256(f.read()).hexdigest()
            with open(sidecar) as f:
                if f.read().strip() == cur:
                    return binary
        except OSError:
            pass  # 哈希对不上就重编，不执行被替换的缓存二进制
    xcrun = '/usr/bin/xcrun'
    if not os.path.isfile(xcrun):
        raise GpuError('GPU mining unavailable: Apple Command Line Tools '
                       'are required for Metal GPU mining. Run '
                       '"xcode-select --install" in Terminal, then restart '
                       'CYC Core.')
    import uuid
    tmp = binary + '.tmp-' + uuid.uuid4().hex
    try:
        proc = subprocess.run(
            [xcrun, 'swiftc', '-O', '-o', tmp, src,
             '-framework', 'Metal', '-framework', 'Foundation'],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=300)
    except subprocess.TimeoutExpired:
        raise GpuError('GPU mining unavailable: compiling the Metal helper '
                       'timed out. Check that Apple Command Line Tools are '
                       'installed (xcode-select --install).')
    except OSError as e:
        raise GpuError('GPU mining unavailable: cannot run xcrun swiftc '
                       '(%s). Install Apple Command Line Tools with '
                       '"xcode-select --install", then restart CYC Core.' % e)
    if proc.returncode != 0 or not os.path.isfile(tmp):
        tail = (proc.stdout or '').strip().splitlines()[-5:]
        raise GpuError('GPU mining unavailable: Metal helper compile '
                       'failed: ' + ' | '.join(tail)[:800])
    os.chmod(tmp, 0o700)
    os.replace(tmp, binary)
    with open(binary, 'rb') as f:
        digest_bin = hashlib.sha256(f.read()).hexdigest()
    with open(sidecar, 'w') as f:
        f.write(digest_bin + '\n')
    os.chmod(sidecar, 0o600)
    return binary


def detect_metal(datadir):
    """Metal 检测（Mac）：编译/复用 helper 后跑 --detect。"""
    try:
        helper = ensure_metal_helper(datadir)
        proc = subprocess.run([helper, '--detect'], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, timeout=60)
    except GpuError as e:
        return {'available': False, 'backend': 'metal', 'devices': [],
                'reason': str(e)}
    except Exception as e:
        return {'available': False, 'backend': 'metal', 'devices': [],
                'reason': 'GPU mining unavailable: Metal detection failed: '
                          '%s: %s' % (type(e).__name__, e)}
    for line in reversed((proc.stdout or '').strip().splitlines()):
        try:
            info = json.loads(line)
            break
        except ValueError:
            continue
    else:
        detail = (proc.stderr or proc.stdout or '').strip()[:300]
        return {'available': False, 'backend': 'metal', 'devices': [],
                'reason': 'GPU mining unavailable: Metal helper returned no '
                          'device info (%s)' % detail}
    info.setdefault('backend', 'metal')
    info.setdefault('devices', [])
    info.setdefault('reason', '')
    info['available'] = bool(info.get('available') and info['devices'])
    if not info['available'] and not info['reason']:
        info['reason'] = ('GPU mining unavailable: no Metal GPU device '
                          'found on this Mac.')
    return info


def detect_gpu(datadir):
    """按平台检测 GPU：Mac 走 Metal，Win/Linux 走 OpenCL。"""
    if sys.platform == 'darwin':
        return detect_metal(datadir)
    return detect_opencl()


def materialize_self(datadir):
    """把本文件物化到数据目录（内容一致不重写），返回路径。
    GPU worker 子进程从数据目录启动，避开 .app 隔离路径问题。
    metal-miner.swift 一并物化：物化后的本文件在数据目录里找它
    编译 Metal helper（Mac 检测子进程走这条路）。"""
    os.makedirs(datadir, mode=0o700, exist_ok=True)
    path = None
    for src_name, dst_name in ((os.path.abspath(__file__), '.gpu-miner.py'),
                               (_metal_source_path(), 'metal-miner.swift')):
        if not os.path.isfile(src_name):
            continue
        with open(src_name, 'rb') as f:
            content = f.read()
        dst = os.path.join(datadir, dst_name)
        try:
            with open(dst, 'rb') as f:
                if f.read() == content:
                    if path is None:
                        path = dst
                    continue
        except OSError:
            pass
        import uuid
        tmp = dst + '.tmp-' + uuid.uuid4().hex
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(fd, 'wb') as f:
            f.write(content)
        os.replace(tmp, dst)
        if path is None:
            path = dst
    return path


def gpu_worker_command(datadir):
    """GPU worker 启动命令（argv 列表）。Mac 为 Metal helper 二进制，
    Win/Linux 为数据目录里的本文件（OpenCL worker）。"""
    if sys.platform == 'darwin':
        return [ensure_metal_helper(datadir)]
    return [sys.executable, materialize_self(datadir)]


# ---------------- worker / detect 入口 ----------------

def _emit(line):
    sys.stdout.write(line + '\n')
    sys.stdout.flush()


def worker_main():
    line = sys.stdin.readline(65536)
    if len(line) >= 65536:
        raise GpuError('GPU mining failed: job too large')
    job = json.loads(line)
    if not isinstance(job, dict):
        raise GpuError('GPU mining failed: invalid job')
    prefix = base64.b64decode(job['prefix'], validate=True)
    suffix = base64.b64decode(job['suffix'], validate=True)
    if len(prefix) > 1024 or len(suffix) > 1024:
        raise GpuError('GPU mining failed: header too large')
    target_hex = job['target']
    if not isinstance(target_hex, str) or len(target_hex) != 64:
        raise GpuError('GPU mining failed: target must be 32 bytes hex')
    target = bytes.fromhex(target_hex)
    def _int_field(name, default=None):
        v = job.get(name, default)
        if isinstance(v, bool) or not isinstance(v, int):
            raise GpuError('GPU mining failed: %s must be an integer' % name)
        return v
    start = _int_field('start')
    nonce_max = _int_field('nonce_max', 0xFFFFFFFF)
    gpu_index = _int_field('gpu_index', 0)
    if not (0 <= start <= nonce_max <= 0xFFFFFFFF):
        raise GpuError('GPU mining failed: nonce range out of bounds')
    if not (0 <= gpu_index <= 63):
        raise GpuError('GPU mining failed: gpu_index out of bounds')
    if sys.platform == 'darwin':
        raise GpuError('GPU mining unavailable: on macOS the GPU worker is '
                       'the Metal helper, not the OpenCL worker')
    miner = _OpenCLMiner(gpu_index)
    try:
        _emit('G ' + _sanitize_device_name(miner.device['name']))
        miner.run(prefix, suffix, target, start, nonce_max, _emit)
    finally:
        miner.close()
    return 0


def main(argv):
    if '--detect' in argv:
        datadir = os.path.expanduser('~/.cyc')
        for i, arg in enumerate(argv):
            if arg == '--datadir' and i + 1 < len(argv):
                datadir = argv[i + 1]
        print(json.dumps(detect_gpu(datadir)))
        return 0
    try:
        return worker_main()
    except GpuError as e:
        sys.stderr.write(str(e) + '\n')
        sys.stderr.flush()
        return 3
    except Exception:
        import traceback
        traceback.print_exc()
        return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
