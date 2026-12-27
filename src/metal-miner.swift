// metal-miner.swift — CYC GPU 挖矿 Metal helper（macOS，M 系列集成 GPU）
//
// 来源审计：只用 Apple 系统框架 Metal + Foundation，零第三方依赖。
// 源码随包发布；节点首次 GPU 检测/挖矿时用系统 xcrun swiftc 编译并
// 缓存到数据目录 gpu-cache/（源码哈希变化自动重编，同 mac-shell.swift
// 模式）。缺命令行工具时节点明确报错引导 xcode-select --install，
// 不偷偷只跑 CPU 冒充 GPU。
//
// 协议与 CPU 矿工 / OpenCL worker 一致：
//   --detect：打印一行 JSON {available, backend, devices, reason}
//   挖矿：stdin 第一行 JSON {prefix: b64, suffix: b64, target: hex,
//         start, nonce_max, gpu_index}；stdout 逐行
//         "G <设备名>"、"C <累计尝试数>"（每批一报，尝试数 = 真实
//         启动的 thread 数）、"F <nonce> <累计>"、"D <累计>"（扫完）。
// 内核算与 cycd._block_hash 完全相同的 JSON 区块头双重 SHA-256
// （midstate 优化见 gpu_miner.py 说明）；nonce 回节点 CPU 复验才出块，
// 共识/区块格式一字不变。父进程终止本进程即停挖；每批也检查父进程
// 是否已死，不留孤儿。

import Darwin
import Foundation
import Metal

private func emit(_ line: String) {
    FileHandle.standardOutput.write(Data((line + "\n").utf8))
}

private func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(3)
}

// ---------------- Metal 着色器（与 OpenCL 内核同一算法） ----------------

private let metalSource = """
#include <metal_stdlib>
using namespace metal;
#ifndef CYC_DIGITS
#define CYC_DIGITS 10
#endif
#ifndef CYC_NONCE_POS
#define CYC_NONCE_POS 45
#endif

constant uint CYC_K[64] = {
    0x428A2F98u, 0x71374491u, 0xB5C0FBCFu, 0xE9B5DBA5u,
    0x3956C25Bu, 0x59F111F1u, 0x923F82A4u, 0xAB1C5ED5u,
    0xD807AA98u, 0x12835B01u, 0x243185BEu, 0x550C7DC3u,
    0x72BE5D74u, 0x80DEB1FEu, 0x9BDC06A7u, 0xC19BF174u,
    0xE49B69C1u, 0xEFBE4786u, 0x0FC19DC6u, 0x240CA1CCu,
    0x2DE92C6Fu, 0x4A7484AAu, 0x5CB0A9DCu, 0x76F988DAu,
    0x983E5152u, 0xA831C66Du, 0xB00327C8u, 0xBF597FC7u,
    0xC6E00BF3u, 0xD5A79147u, 0x06CA6351u, 0x14292967u,
    0x27B70A85u, 0x2E1B2138u, 0x4D2C6DFCu, 0x53380D13u,
    0x650A7354u, 0x766A0ABBu, 0x81C2C92Eu, 0x92722C85u,
    0xA2BFE8A1u, 0xA81A664Bu, 0xC24B8B70u, 0xC76C51A3u,
    0xD192E819u, 0xD6990624u, 0xF40E3585u, 0x106AA070u,
    0x19A4C116u, 0x1E376C08u, 0x2748774Cu, 0x34B0BCB5u,
    0x391C0CB3u, 0x4ED8AA4Au, 0x5B9CCA4Fu, 0x682E6FF3u,
    0x748F82EEu, 0x78A5636Fu, 0x84C87814u, 0x8CC70208u,
    0x90BEFFFAu, 0xA4506CEBu, 0xBEF9A3F7u, 0xC67178F2u,
};

#define ROTR(x, n) (((x) >> (n)) | ((x) << (32 - (n))))

static void sha256_compress(thread uint *state, thread uint *block_words) {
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

kernel void cyc_mine(constant uint *midstate [[buffer(0)]],
                     constant uint *block2 [[buffer(1)]],
                     constant uint *fixed34 [[buffer(2)]],
                     constant uint *target [[buffer(3)]],
                     device atomic_uint *result [[buffer(4)]],
                     constant uint &base_nonce [[buffer(5)]],
                     uint gid [[thread_position_in_grid]]) {
    uint nonce = base_nonce + gid;
    uint state[8];
    for (int i = 0; i < 8; i++) state[i] = midstate[i];
    uint w2[16];
    for (int i = 0; i < 16; i++) w2[i] = block2[i];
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
        // result[1] counts finders; the first one claims the nonce slot.
        if (atomic_fetch_add_explicit(&result[1], 1u,
                                      memory_order_relaxed) == 0u) {
            atomic_store_explicit(&result[0], nonce, memory_order_relaxed);
        }
    }
}
"""

// ---------------- 布局与 midstate（与 gpu_miner.py 同一逻辑） ----------------

private let sha256IV: [UInt32] = [0x6A09E667, 0xBB67AE85, 0x3C6EF372,
                                  0xA54FF53A, 0x510E527F, 0x9B05688C,
                                  0x1F83D9AB, 0x5BE0CD19]
private let sha256K: [UInt32] = [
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
    0x90BEFFFA, 0xA4506CEB, 0xBEF9A3F7, 0xC67178F2]

private func rotr(_ x: UInt32, _ n: UInt32) -> UInt32 {
    return (x >> n) | (x << (32 - n))
}

private func sha256Compress(_ state: [UInt32], _ block: [UInt32]) -> [UInt32] {
    var w = block
    var a = state[0], b = state[1], c = state[2], d = state[3]
    var e = state[4], f = state[5], g = state[6], h = state[7]
    for i in 0..<64 {
        if i >= 16 {
            let x = w[(i - 15) & 15]
            let s0 = rotr(x, 7) ^ rotr(x, 18) ^ (x >> 3)
            let y = w[(i - 2) & 15]
            let s1 = rotr(y, 17) ^ rotr(y, 19) ^ (y >> 10)
            w[i & 15] = w[i & 15] &+ s0 &+ w[(i - 7) & 15] &+ s1
        }
        let bigS1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)
        let ch = (e & f) ^ (~e & g)
        let t1 = h &+ bigS1 &+ ch &+ sha256K[i] &+ w[i & 15]
        let bigS0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)
        let maj = (a & b) ^ (a & c) ^ (b & c)
        let t2 = bigS0 &+ maj
        h = g; g = f; f = e; e = d &+ t1
        d = c; c = b; b = a; a = t1 &+ t2
    }
    let v = [a, b, c, d, e, f, g, h]
    return (0..<8).map { state[$0] &+ v[$0] }
}

private func wordsBE(_ data: [UInt8]) -> [UInt32] {
    var out: [UInt32] = []
    var i = 0
    while i + 4 <= data.count {
        out.append((UInt32(data[i]) << 24) | (UInt32(data[i + 1]) << 16)
                   | (UInt32(data[i + 2]) << 8) | UInt32(data[i + 3]))
        i += 4
    }
    return out
}

private struct Layout {
    let midstate: [UInt32]
    let block2: [UInt32]
    let fixed34: [UInt32]
    let noncePos: Int
}

private func prepareLayout(prefix: [UInt8], suffix: [UInt8],
                           digits: Int) -> Layout {
    if digits < 1 || digits > 10 {
        fail("GPU mining failed: nonce digits out of range: \(digits)")
    }
    if prefix.count < 128 {
        fail("GPU mining failed: header prefix too short for midstate "
             + "layout: \(prefix.count) bytes")
    }
    if prefix.count + digits > 192 {
        fail("GPU mining failed: nonce digits cross the third SHA-256 "
             + "block; GPU layout does not support this header")
    }
    var msg = prefix
    msg += [UInt8](repeating: 0x30, count: digits)  // '0' placeholders
    msg += suffix
    let total = msg.count
    if total <= 247 || total > 311 {
        fail("GPU mining failed: header length \(total) outside GPU layout "
             + "envelope (248..311 bytes, 5 SHA-256 blocks)")
    }
    var padded = msg
    padded.append(0x80)
    while padded.count < 312 { padded.append(0) }
    let bitLen = UInt64(total) * 8
    for i in (0..<8).reversed() {
        padded.append(UInt8((bitLen >> UInt64(i * 8)) & 0xFF))
    }
    // padded.count == 320 (5 blocks)
    let midstate = sha256Compress(
        sha256Compress(sha256IV, wordsBE(Array(padded[0..<64]))),
        wordsBE(Array(padded[64..<128])))
    return Layout(midstate: midstate,
                  block2: wordsBE(Array(padded[128..<192])),
                  fixed34: wordsBE(Array(padded[192..<320])),
                  noncePos: prefix.count - 128)
}

private func digitSegment(start: Int64, nonceMax: Int64) -> (Int, Int64) {
    let digits = String(start).count
    var pow10: Int64 = 1
    for _ in 0..<digits { pow10 *= 10 }
    return (digits, min(nonceMax, pow10 - 1))
}

// ---------------- 设备检测 ----------------

private func allDevices() -> [MTLDevice] {
    let devices = MTLCopyAllDevices()
    if !devices.isEmpty { return devices }
    if let device = MTLCreateSystemDefaultDevice() { return [device] }
    return []
}

private func detect() -> Never {
    let devices = allDevices()
    var list: [[String: Any]] = []
    for (i, device) in devices.enumerated() {
        list.append(["index": i, "name": device.name, "vendor": "Apple",
                     "platform": "Metal", "backend": "metal"])
    }
    let info: [String: Any] = [
        "available": !devices.isEmpty,
        "backend": "metal",
        "devices": list,
        "reason": devices.isEmpty
            ? "GPU mining unavailable: no Metal GPU device found on this Mac."
            : "",
    ]
    if let data = try? JSONSerialization.data(withJSONObject: info),
       let text = String(data: data, encoding: .utf8) {
        emit(text)
    } else {
        emit("{\"available\": false, \"backend\": \"metal\", \"devices\": [], "
             + "\"reason\": \"GPU mining unavailable: Metal detection failed\"}")
    }
    exit(0)
}

// ---------------- 挖矿 ----------------

private func hexDecode(_ hex: String) -> [UInt8] {
    // 严格校验：偶数长度、全 hex 字符，否则直接失败（不静默丢字节）。
    if hex.count % 2 != 0
        || !hex.allSatisfy({ $0.isHexDigit }) {
        fail("GPU mining failed: target is not valid hex")
    }
    var out: [UInt8] = []
    var idx = hex.startIndex
    while idx < hex.endIndex {
        let next = hex.index(idx, offsetBy: 2)
        out.append(UInt8(hex[idx..<next], radix: 16)!)
        idx = next
    }
    return out
}

private func sanitizeDeviceName(_ name: String) -> String {
    let clean = String(name.unicodeScalars.filter {
        !CharacterSet.controlCharacters.contains($0)
    })
    return String(clean.prefix(128))
}

private func mine() -> Never {
    guard let line = readLine(), !line.isEmpty,
          let data = line.data(using: .utf8),
          let job = (try? JSONSerialization.jsonObject(with: data))
              as? [String: Any],
          let prefixB64 = job["prefix"] as? String,
          let suffixB64 = job["suffix"] as? String,
          let prefixData = Data(base64Encoded: prefixB64),
          let suffixData = Data(base64Encoded: suffixB64),
          let targetHex = job["target"] as? String else {
        fail("GPU mining failed: invalid job from node")
    }
    if line.count > 65536 || prefixB64.count > 2048
        || suffixB64.count > 2048 || targetHex.count != 64 {
        fail("GPU mining failed: job fields out of bounds")
    }
    let prefix = [UInt8](prefixData)
    let suffix = [UInt8](suffixData)
    if prefix.count > 1024 || suffix.count > 1024 {
        fail("GPU mining failed: header too large")
    }
    let targetWords = wordsBE(hexDecode(targetHex))
    if targetWords.count != 8 {
        fail("GPU mining failed: target must be 32 bytes")
    }
    let start = (job["start"] as? NSNumber)?.int64Value ?? -1
    let nonceMax = (job["nonce_max"] as? NSNumber)?.int64Value ?? 0xFFFF_FFFF
    let gpuIndex = (job["gpu_index"] as? NSNumber)?.intValue ?? 0
    if start < 0 || nonceMax < start || nonceMax > 0xFFFF_FFFF
        || gpuIndex < 0 || gpuIndex > 63 {
        fail("GPU mining failed: nonce/gpu range out of bounds")
    }

    let devices = allDevices()
    if devices.isEmpty {
        fail("GPU mining unavailable: no Metal GPU device found on this Mac.")
    }
    if gpuIndex < 0 || gpuIndex >= devices.count {
        fail("GPU mining unavailable: GPU index \(gpuIndex) out of range "
             + "(\(devices.count) device(s) found)")
    }
    let device = devices[gpuIndex]
    guard let queue = device.makeCommandQueue() else {
        fail("GPU mining unavailable: cannot create Metal command queue on "
             + device.name)
    }
    emit("G " + sanitizeDeviceName(device.name))

    var pipelines: [String: MTLComputePipelineState] = [:]
    func pipeline(digits: Int, noncePos: Int) -> MTLComputePipelineState {
        let key = "\(digits)/\(noncePos)"
        if let cached = pipelines[key] { return cached }
        let options = MTLCompileOptions()
        options.preprocessorMacros = [
            "CYC_DIGITS": NSNumber(value: digits),
            "CYC_NONCE_POS": NSNumber(value: noncePos),
        ]
        do {
            let library = try device.makeLibrary(source: metalSource,
                                                 options: options)
            guard let function = library.makeFunction(name: "cyc_mine") else {
                fail("GPU mining failed: Metal kernel cyc_mine not found")
            }
            let state = try device.makeComputePipelineState(function: function)
            pipelines[key] = state
            return state
        } catch {
            fail("GPU mining failed: Metal kernel build failed on "
                 + "\(device.name): \(error.localizedDescription)")
        }
    }

    func makeBuffer(_ words: [UInt32]) -> MTLBuffer {
        let buffer = words.withUnsafeBytes { raw -> MTLBuffer? in
            device.makeBuffer(bytes: raw.baseAddress!,
                              length: words.count * 4,
                              options: .storageModeShared)
        }
        guard let buffer = buffer else {
            fail("GPU mining failed: cannot allocate Metal buffer")
        }
        return buffer
    }

    guard let resultBuffer = device.makeBuffer(length: 8,
                                               options: .storageModeShared)
    else {
        fail("GPU mining failed: cannot allocate Metal result buffer")
    }

    let parentPid = getppid()
    var attempts: Int64 = 0
    var nonce = start
    var batch: Int64 = 1 << 18
    while nonce <= nonceMax {
        if getppid() != parentPid {
            fail("parent process exited; GPU worker stopping")
        }
        let (digits, segEnd) = digitSegment(start: nonce, nonceMax: nonceMax)
        let layout = prepareLayout(prefix: prefix, suffix: suffix,
                                   digits: digits)
        let pipe = pipeline(digits: digits, noncePos: layout.noncePos)
        let buffers = [makeBuffer(layout.midstate),
                       makeBuffer(layout.block2),
                       makeBuffer(layout.fixed34),
                       makeBuffer(targetWords)]
        while nonce <= segEnd {
            if getppid() != parentPid {
                fail("parent process exited; GPU worker stopping")
            }
            let count = min(batch, segEnd - nonce + 1)
            memset(resultBuffer.contents(), 0, 8)
            guard let commandBuffer = queue.makeCommandBuffer(),
                  let encoder = commandBuffer.makeComputeCommandEncoder()
            else {
                fail("GPU mining failed: cannot create Metal command buffer")
            }
            encoder.setComputePipelineState(pipe)
            for (i, buffer) in buffers.enumerated() {
                encoder.setBuffer(buffer, offset: 0, index: i)
            }
            encoder.setBuffer(resultBuffer, offset: 0, index: 4)
            var baseNonce = UInt32(nonce)
            encoder.setBytes(&baseNonce, length: 4, index: 5)
            let threadgroup = min(256, pipe.maxTotalThreadsPerThreadgroup)
            encoder.dispatchThreads(
                MTLSize(width: Int(count), height: 1, depth: 1),
                threadsPerThreadgroup: MTLSize(width: threadgroup,
                                               height: 1, depth: 1))
            encoder.endEncoding()
            let t0 = Date()
            commandBuffer.commit()
            commandBuffer.waitUntilCompleted()
            if let error = commandBuffer.error {
                fail("GPU mining failed: Metal command buffer error on "
                     + "\(device.name): \(error.localizedDescription)")
            }
            let elapsed = max(Date().timeIntervalSince(t0), 0.000_001)
            attempts += count
            nonce += count
            // 自适应批大小：目标约 0.2 秒/批，停挖响应快、计数新鲜
            batch = max(1 << 14,
                        min(1 << 22, Int64(Double(batch) * 0.2 / elapsed)))
            let result = resultBuffer.contents()
                .bindMemory(to: UInt32.self, capacity: 2)
            if result[1] != 0 {
                emit("F \(result[0]) \(attempts)")
                exit(0)
            }
            emit("C \(attempts)")
        }
    }
    emit("D \(attempts)")
    exit(0)
}

if CommandLine.arguments.contains("--detect") {
    detect()
} else {
    mine()
}
