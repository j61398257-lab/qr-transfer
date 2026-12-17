"""二维码隔离传输 · 发送端

把文件或文件夹打包成喷泉码，生成一个完全离线的网页（浏览器里循环播放二维码）
和一个 GIF 动图。用手机对着播放画面录像，再在接收端用 qrrecv.py 还原出逐字节一致的文件。

    pip install segno
    python qrsend.py                       # 用下面 FILES 里填好的地址
    python qrsend.py 资料文件夹 报表.xlsx   # 或者临时在命令行指定，优先于 FILES
    python qrsend.py --play                # 不生成文件，直接全屏播放

网页播放时：空格 暂停/继续。只依赖 segno。
"""
from __future__ import annotations

# ==================== 在这里填要传的文件 ====================
# 每行一个地址，文件或文件夹都可以；地址前保留 r，避免反斜杠被转义。
FILES = [
    # r"D:\资料\报表.xlsx",
    # r"D:\资料\汇报.pptx",
    # r"D:\资料\说明.docx",
    # r"D:\资料\图纸文件夹",
]

OUTPUT_DIR = ""   # 网页和 GIF 存放位置；留空则放在本脚本旁边的「二维码输出」文件夹
MAKE_GIF = True   # 同时生成 GIF 动图
QR_VERSION = 25   # 二维码版本 1-40，越大每码装得越多，也越难识别
GRID = "2x1"      # 每屏二维码数量：列x行
FPS = 10          # 每秒切换几屏
# ============================================================

import argparse
import base64
import hashlib
import json
import lzma
import math
import os
import re
import struct
import sys
import time
import webbrowser
import zlib
from pathlib import Path

import segno

PROTOCOL_VERSION = 1
# 修复包只在一个分段内做线性组合，把接收端解方程的规模限制在 1024 元以内
SEGMENT_BLOCKS = 1024
QUIET = 4
# 载荷经过压缩/异或/Base45 已接近随机，挑选掩码没有收益，固定掩码可省掉约 3/4 的生成时间
QR_MASK = 0
HEADER = struct.Struct(">BIHQI")  # 协议版本, 会话号, 块大小, 数据总长, 包序号
CRC = struct.Struct(">I")
OVERHEAD = HEADER.size + CRC.size

CONTAINER_MAGIC = b"QRC1"
SAMPLE = 1 << 18
B45 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:"
B45_INDEX = {c: i for i, c in enumerate(B45)}
TO_GRAY = bytes.maketrans(b"\x00\x01", b"\xff\x00")
M64 = (1 << 64) - 1


# ---------- Base45（RFC 9285），配合二维码字母数字模式，效率约为原始字节的 97% ----------

def b45encode(data: bytes) -> str:
    out = []
    end = len(data) - len(data) % 2
    for i in range(0, end, 2):
        n, c = divmod((data[i] << 8) | data[i + 1], 45)
        e, d = divmod(n, 45)
        out += (B45[c], B45[d], B45[e])
    if end < len(data):
        d, c = divmod(data[end], 45)
        out += (B45[c], B45[d])
    return "".join(out)


def b45decode(text: str) -> bytes:
    vals = [B45_INDEX[ch] for ch in text]
    out = bytearray()
    end = len(vals) - len(vals) % 3
    for i in range(0, end, 3):
        n = vals[i] + vals[i + 1] * 45 + vals[i + 2] * 2025
        if n > 0xFFFF:
            raise ValueError("base45 越界")
        out.extend((n >> 8, n & 0xFF))
    rest = len(vals) - end
    if rest == 2:
        n = vals[end] + vals[end + 1] * 45
        if n > 0xFF:
            raise ValueError("base45 越界")
        out.append(n)
    elif rest == 1:
        raise ValueError("base45 长度不对")
    return bytes(out)


# ---------- 打包：保留相对路径和修改时间，能压就压，每个文件单独记 SHA-256 ----------

def fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def fmt_duration(sec: float) -> str:
    return f"{sec:.0f} 秒" if sec < 90 else f"{sec / 60:.1f} 分钟"


def collect_files(paths):
    items = []
    for p in paths:
        p = os.path.abspath(p)
        if os.path.isdir(p):
            parent = os.path.dirname(p.rstrip("\\/"))
            for root, dirs, files in os.walk(p):
                dirs.sort()
                for name in sorted(files):
                    full = os.path.join(root, name)
                    items.append((os.path.relpath(full, parent).replace(os.sep, "/"), full))
        elif os.path.isfile(p):
            items.append((os.path.basename(p), p))
        else:
            raise SystemExit(f"找不到：{p}")
    seen = set()
    for arc, _ in items:
        if arc in seen:
            raise SystemExit(f"重名文件：{arc}")
        seen.add(arc)
    return items


def _xz(data: bytes) -> bytes:
    # 字典按文件大小收缩，避免 preset 9 固定占用约 700 MB 内存
    dict_size = max(1 << 16, min(1 << 26, len(data)))
    filters = [{"id": lzma.FILTER_LZMA2, "preset": 9 | lzma.PRESET_EXTREME, "dict_size": dict_size}]
    return lzma.compress(data, format=lzma.FORMAT_XZ, check=lzma.CHECK_NONE, filters=filters)


def _compressible(data: bytes) -> bool:
    sample = data[:SAMPLE]
    if not sample:
        return False
    quick = lzma.compress(sample, format=lzma.FORMAT_RAW, filters=[{"id": lzma.FILTER_LZMA2, "preset": 1}])
    return len(quick) < 0.97 * len(sample)


def build_container(items, log=print) -> bytes:
    entries, blobs, offset = [], [], 0
    for arc, path in items:
        with open(path, "rb") as f:
            data = f.read()
        codec, blob = "raw", data
        if _compressible(data):
            packed = _xz(data)
            if len(packed) < len(data):
                codec, blob = "xz", packed
        entries.append({"path": arc, "size": len(data), "mtime": os.path.getmtime(path),
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "codec": codec, "offset": offset, "length": len(blob)})
        blobs.append(blob)
        offset += len(blob)
        log(f"  {arc}  {fmt_size(len(data))}" + (f" -> 压缩到 {fmt_size(len(blob))}" if codec == "xz" else ""))
    manifest = _xz(json.dumps({"files": entries}, ensure_ascii=False).encode("utf-8"))
    body = CONTAINER_MAGIC + struct.pack(">I", len(manifest)) + manifest + b"".join(blobs)
    return body + hashlib.sha256(body).digest()


def read_container(container: bytes):
    """校验并拆包，返回 [(条目, 文件内容)]；任何不一致都抛 ValueError。"""
    body, digest = container[:-32], container[-32:]
    if hashlib.sha256(body).digest() != digest:
        raise ValueError("整体 SHA-256 不一致")
    if body[:4] != CONTAINER_MAGIC:
        raise ValueError("不是有效的数据包")
    (mlen,) = struct.unpack_from(">I", body, 4)
    manifest = json.loads(lzma.decompress(body[8:8 + mlen]))
    base = 8 + mlen
    out = []
    for e in manifest["files"]:
        blob = body[base + e["offset"]:base + e["offset"] + e["length"]]
        data = lzma.decompress(blob) if e["codec"] == "xz" else blob
        if len(data) != e["size"] or hashlib.sha256(data).hexdigest() != e["sha256"]:
            raise ValueError(f"文件校验失败：{e['path']}")
        out.append((e, data))
    return out


# ---------- 喷泉码：先按序发全部源块，之后无限发修复包（分段内随机异或组合） ----------

def repair_spec(session: int, k: int, seq: int):
    """修复包 seq 落在哪个分段、组合了分段内哪些块。收发两端必须算出完全相同的结果。

    返回 (分段号 s, 分段数, 掩码)；掩码第 j 位对应全局第 s + j*分段数 块。
    """
    segs = -(-k // SEGMENT_BLOCKS)
    s = (seq - k) % segs
    n = (k - s + segs - 1) // segs
    state, mask = (session << 32) | seq, 0
    for shift in range(0, n, 64):
        state = (state + 0x9E3779B97F4A7C15) & M64
        z = state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & M64
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & M64
        mask |= (z ^ (z >> 31)) << shift
    return s, segs, (mask & ((1 << n) - 1)) or 1


class Encoder:
    def __init__(self, container: bytes, block_size: int):
        self.length, self.block_size = len(container), block_size
        self.session = int.from_bytes(container[-32:-28], "big")
        self.k = -(-self.length // block_size)
        padded = container.ljust(self.k * block_size, b"\0")
        self.blocks = [int.from_bytes(padded[i:i + block_size], "little")
                       for i in range(0, len(padded), block_size)]

    def packet(self, seq: int) -> bytes:
        if seq < self.k:
            value = self.blocks[seq]
        else:
            s, segs, mask = repair_spec(self.session, self.k, seq)
            value = 0
            for j, bit in enumerate(bin(mask)[:1:-1]):
                if bit == "1":
                    value ^= self.blocks[s + j * segs]
        body = HEADER.pack(PROTOCOL_VERSION, self.session, self.block_size, self.length, seq)
        body += value.to_bytes(self.block_size, "little")
        return body + CRC.pack(zlib.crc32(body))


def parse_packet(raw: bytes):
    """返回 (会话号, 块大小, 数据总长, 包序号, 块内容)；格式或 CRC 不对返回 None。"""
    if len(raw) <= OVERHEAD or CRC.unpack_from(raw, len(raw) - CRC.size)[0] != zlib.crc32(raw[:-CRC.size]):
        return None
    ver, session, block_size, length, seq = HEADER.unpack_from(raw)
    if ver != PROTOCOL_VERSION or len(raw) != OVERHEAD + block_size:
        return None
    return session, block_size, length, seq, int.from_bytes(raw[HEADER.size:-CRC.size], "little")


# ---------- 画面：一屏放 cols x rows 个同版本二维码 ----------

def qr_capacity(version: int, ecc: str) -> int:
    """该版本和纠错等级下，字母数字模式最多能放多少字符。"""
    lo, hi = 1, 4296
    while lo < hi:
        mid = (lo + hi + 1) // 2
        try:
            segno.make_qr("A" * mid, version=version, error=ecc, mode="alphanumeric", mask=QR_MASK, boost_error=False)
            lo = mid
        except segno.DataOverflowError:
            hi = mid - 1
    return lo


class Layout:
    def __init__(self, version: int, ecc: str, cols: int, rows: int):
        self.version, self.ecc, self.cols, self.rows = version, ecc, cols, rows
        chars = qr_capacity(version, ecc)
        self.block_size = chars // 3 * 2 + (chars % 3 == 2) - OVERHEAD
        self.n = 17 + 4 * version
        self.cell = self.n + 2 * QUIET
        self.width, self.height = cols * self.cell, rows * self.cell

    @property
    def per_frame(self) -> int:
        return self.cols * self.rows

    def render(self, packets) -> bytes:
        """把一屏的包画成灰度图：每个模块 1 像素，0 为黑、255 为白。"""
        mats = [segno.make_qr(b45encode(p), version=self.version, error=self.ecc, mode="alphanumeric",
                              mask=QR_MASK, boost_error=False).matrix for p in packets]
        white, quiet = b"\xff" * self.width, b"\xff" * QUIET
        out = []
        for r in range(self.rows):
            group = mats[r * self.cols:(r + 1) * self.cols]
            out += [white] * QUIET
            for y in range(self.n):
                out.append(b"".join(quiet + m[y].translate(TO_GRAY) + quiet for m in group))
            out += [white] * QUIET
        return b"".join(out)


# ---------- 离线网页：数据内嵌，浏览器里现场生成喷泉包和二维码 ----------

# 网页里的二维码编码与 segno 固定掩码的输出逐模块一致，测试会对拍
JS_CORE = r"""
function makeQR(spec) {
  const n = spec.n, EXP = new Uint8Array(512), LOG = new Uint8Array(256);
  for (let i = 0, x = 1; i < 255; i++) { EXP[i] = x; LOG[x] = i; x <<= 1; if (x & 0x100) x ^= 0x11D; }
  for (let i = 255; i < 512; i++) EXP[i] = EXP[i - 255];
  const gens = {};
  function gen(e) {
    if (gens[e]) return gens[e];
    let g = [1];
    for (let i = 0; i < e; i++) {
      const ng = new Array(g.length + 1).fill(0);
      for (let j = 0; j < g.length; j++) { ng[j] ^= g[j]; if (g[j]) ng[j + 1] ^= EXP[LOG[g[j]] + i]; }
      g = ng;
    }
    return (gens[e] = g);
  }
  function ecc(data, e) {
    const g = gen(e), buf = new Uint8Array(data.length + e);
    buf.set(data);
    for (let k = 0; k < data.length; k++) {
      const c = buf[k];
      if (!c) continue;
      const lc = LOG[c];
      for (let j = 1; j <= e; j++) if (g[j]) buf[k + j] ^= EXP[lc + LOG[g[j]]];
    }
    return buf.subarray(data.length);
  }

  const T = new Uint8Array(n * n).fill(2);
  const set = (r, c, v) => { T[r * n + c] = v; };
  if (n > 41) for (let i = 0; i < 6; i++) for (let k = 9; k <= 11; k++) { set(i, n - k, 0); set(n - k, i, 0); }
  for (let i = 0; i < 9; i++) { set(i, 8, 0); set(8, i, 0); set((n - i) % n, 8, 0); set(8, (n - i) % n, 0); }
  for (let i = 8, bit = 1; i < n - 8; i++, bit ^= 1) { set(i, 6, bit); set(6, i, bit); }
  for (const [r0, c0] of [[0, 0], [0, n - 8], [n - 8, 0]]) {
    for (let r = 0; r < 8; r++) for (let c = 0; c < 8; c++) {
      const fr = r0 === 0 ? r : r - 1, fc = c0 === 0 ? c : c - 1;
      const inside = fr >= 0 && fr < 7 && fc >= 0 && fc < 7;
      const dark = inside && (fr === 0 || fr === 6 || fc === 0 || fc === 6 || (fr >= 2 && fr <= 4 && fc >= 2 && fc <= 4));
      set(r0 + r, c0 + c, dark ? 1 : 0);
    }
  }
  const A = spec.align;
  if (A.length) {
    const lo = A[0], hi = A[A.length - 1];
    for (const x of A) for (const y of A) {
      if ((x === lo && y === lo) || (x === lo && y === hi) || (x === hi && y === lo)) continue;
      for (let r = 0; r < 5; r++) for (let c = 0; c < 5; c++)
        set(x - 2 + r, y - 2 + c, r === 0 || r === 4 || c === 0 || c === 4 || (r === 2 && c === 2) ? 1 : 0);
    }
  }
  const pos = [];
  for (let right = n - 1; right > 0; right -= 2) {
    const rr = right <= 6 ? right - 1 : right;
    for (let v = 0; v < n; v++) for (let z = 0; z < 2; z++) {
      const j = rr - z;
      const up = ((rr & 2) === 0) !== (j < 6);
      const i = up ? n - 1 - v : v;
      if (T[i * n + j] === 2) { pos.push(i * n + j); T[i * n + j] = 0; }
    }
  }
  const F = spec.fmt;
  for (let i = 0, vo = 0, ho = 0; i < 8; i++) {
    const vb = (F >> i) & 1, hb = (F >> (14 - i)) & 1;
    if (i === 6) { vo += 1; ho = 1; }
    set(i + vo, 8, vb); set(8, i + ho, hb); set(8, n - 1 - i, vb); set(n - 1 - i, 8, hb);
  }
  set(n - 8, 8, 1);
  if (n > 41) for (let i = 0; i < 6; i++) for (let b = 0; b < 3; b++) {
    const bit = (spec.ver >> (i * 3 + b)) & 1;
    set(n - 11 + b, i, bit); set(i, n - 11 + b, bit);
  }
  const maskbit = Uint8Array.from(pos, p => ((Math.floor(p / n) + p % n) % 2 === 0 ? 1 : 0));
  const blocks = [];
  for (const [count, total, data] of spec.blocks) for (let i = 0; i < count; i++) blocks.push([total, data]);
  const dataBytes = spec.cap >> 3;
  const maxData = Math.max(...blocks.map(b => b[1])), maxEc = Math.max(...blocks.map(b => b[0] - b[1]));

  return function encode(vals) {
    const cw = new Uint8Array(dataBytes);
    let len = 0;
    const put = (v, bits) => {
      for (let i = bits - 1; i >= 0; i--, len++) if (len < dataBytes * 8 && ((v >> i) & 1)) cw[len >> 3] |= 0x80 >> (len & 7);
    };
    put(2, 4);
    put(vals.length, spec.cc);
    for (let i = 0; i + 1 < vals.length; i += 2) put(vals[i] * 45 + vals[i + 1], 11);
    if (vals.length % 2) put(vals[vals.length - 1], 6);
    if (len > spec.cap) throw new Error("二维码装不下");
    put(0, Math.min(spec.cap - len, 4));
    put(0, 8 - (len % 8));
    for (let i = 0, cnt = (spec.cap >> 3) - (len >> 3); i < cnt; i++) put(i % 2 ? 0x11 : 0xEC, 8);

    const dBlocks = [], eBlocks = [];
    for (let i = 0, off = 0; i < blocks.length; i++) {
      const [total, data] = blocks[i];
      const d = cw.subarray(off, off + data);
      off += data;
      dBlocks.push(d);
      eBlocks.push(ecc(d, total - data));
    }
    const out = T.slice();
    let p = 0;
    const emit = byte => { for (let i = 7; i >= 0; i--, p++) out[pos[p]] = ((byte >> i) & 1) ^ maskbit[p]; };
    for (let i = 0; i < maxData; i++) for (const d of dBlocks) if (i < d.length) emit(d[i]);
    for (let i = 0; i < maxEc; i++) for (const e of eBlocks) if (i < e.length) emit(e[i]);
    for (; p < pos.length; p++) out[pos[p]] = maskbit[p];
    return out;
  };
}

function makeCore(P, C) {
  const BS = P.blockSize, K = P.k, SEGS = P.segs, M64 = (1n << 64n) - 1n;
  if (C.length < K * BS) { const t = new Uint8Array(K * BS); t.set(C); C = t; }
  const CRC = new Int32Array(256);
  for (let i = 0; i < 256; i++) { let c = i; for (let k = 0; k < 8; k++) c = c & 1 ? 0xEDB88320 ^ (c >>> 1) : c >>> 1; CRC[i] = c; }
  const crc32 = buf => { let c = -1; for (let i = 0; i < buf.length; i++) c = CRC[(c ^ buf[i]) & 0xFF] ^ (c >>> 8); return (c ^ -1) >>> 0; };

  function repairBlocks(seq) {
    const s = (seq - K) % SEGS, n = Math.floor((K - s + SEGS - 1) / SEGS), out = [];
    let state = (BigInt(P.session) << 32n) | BigInt(seq);
    for (let shift = 0; shift < n; shift += 64) {
      state = (state + 0x9E3779B97F4A7C15n) & M64;
      let z = state;
      z = ((z ^ (z >> 30n)) * 0xBF58476D1CE4E5B9n) & M64;
      z = ((z ^ (z >> 27n)) * 0x94D049BB133111EBn) & M64;
      z ^= z >> 31n;
      const lo = Number(z & 0xFFFFFFFFn), hi = Number(z >> 32n), top = Math.min(64, n - shift);
      for (let b = 0; b < top; b++) if (((b < 32 ? lo >>> b : hi >>> (b - 32)) & 1) === 1) out.push(s + (shift + b) * SEGS);
    }
    if (!out.length) out.push(s);
    return out;
  }

  function packet(seq) {
    const out = new Uint8Array(19 + BS + 4), dv = new DataView(out.buffer), body = out.subarray(19, 19 + BS);
    dv.setUint8(0, P.protocol); dv.setUint32(1, P.session); dv.setUint16(5, BS);
    dv.setBigUint64(7, BigInt(P.length)); dv.setUint32(15, seq);
    if (seq < K) body.set(C.subarray(seq * BS, seq * BS + BS));
    else for (const b of repairBlocks(seq)) { const off = b * BS; for (let i = 0; i < BS; i++) body[i] ^= C[off + i]; }
    dv.setUint32(19 + BS, crc32(out.subarray(0, 19 + BS)));
    return out;
  }

  function b45(bytes) {
    const n = bytes.length, out = new Uint8Array((n >> 1) * 3 + (n % 2 ? 2 : 0));
    let o = 0;
    for (let i = 0; i + 1 < n; i += 2) {
      const v = (bytes[i] << 8) | bytes[i + 1], q = Math.floor(v / 45);
      out[o++] = v % 45; out[o++] = q % 45; out[o++] = Math.floor(q / 45);
    }
    if (n % 2) { out[o++] = bytes[n - 1] % 45; out[o++] = Math.floor(bytes[n - 1] / 45); }
    return out;
  }

  const qr = makeQR(P.qr), N = P.qr.n, cell = N + 2 * P.quiet, W = P.cols * cell, H = P.rows * cell;
  function frame(seq) {
    const img = new Uint8Array(W * H);
    for (let q = 0; q < P.cols * P.rows; q++) {
      const m = qr(b45(packet(seq + q)));
      const ox = (q % P.cols) * cell + P.quiet, oy = Math.floor(q / P.cols) * cell + P.quiet;
      for (let r = 0; r < N; r++) img.set(m.subarray(r * N, (r + 1) * N), (oy + r) * W + ox);
    }
    return img;
  }
  return { packet, b45, qr, frame, width: W, height: H, perFrame: P.cols * P.rows };
}
"""

JS_UI = r"""
(function () {
  const $ = id => document.getElementById(id);
  const bytes = new Uint8Array(P.k * P.blockSize);
  for (let c = 0, o = 0; c < D.length; c++) {
    const s = atob(D[c]);
    for (let i = 0; i < s.length; i++) bytes[o++] = s.charCodeAt(i);
    D[c] = null;
  }
  const core = makeCore(P, bytes);
  const cv = $("cv"), ctx = cv.getContext("2d");
  const small = document.createElement("canvas");
  small.width = core.width; small.height = core.height;
  const sctx = small.getContext("2d"), img = sctx.createImageData(core.width, core.height);
  const opts = new URLSearchParams(location.hash.slice(1));
  let seq = Math.max(0, parseInt(opts.get("start") || "0", 10) || 0), first = seq;
  let fps = parseFloat(opts.get("fps")) || P.fps, playing = !opts.has("paused");
  let due = 0, statAt = performance.now(), statFrames = 0, actual = 0;
  $("info").textContent = P.info;
  $("fps").value = fps;
  $("jump").value = seq;

  const paint = () => { ctx.imageSmoothingEnabled = false; ctx.drawImage(small, 0, 0, cv.width, cv.height); };
  function fit() {
    const dpr = window.devicePixelRatio || 1, box = $("stage").getBoundingClientRect();
    const s = Math.floor(Math.min(box.width * dpr / core.width, box.height * dpr / core.height));
    cv.width = core.width * Math.max(1, s); cv.height = core.height * Math.max(1, s);
    cv.style.width = cv.width / dpr + "px"; cv.style.height = cv.height / dpr + "px";
    $("warn").textContent = s < 3 ? "窗口偏小，二维码可能拍不清：请放大窗口或按 F11" : "";
    paint();
  }
  function show(s) {
    const f = core.frame(s), d = img.data;
    for (let i = 0, j = 0; i < f.length; i++, j += 4) { const v = f[i] ? 0 : 255; d[j] = d[j + 1] = d[j + 2] = v; d[j + 3] = 255; }
    sctx.putImageData(img, 0, 0);
    paint();
  }
  function status() {
    const sent = seq - first;
    $("status").textContent = `当前第 ${seq} 包 · 本次已播 ${sent} 包 / 源块 ${P.k}（${Math.round(sent / P.k * 100)}%）· 实际 ${actual.toFixed(1)} 屏/秒` + (playing ? "" : " · 已暂停");
    $("toggle").textContent = playing ? "暂停" : "继续";
  }
  function toggle() { playing = !playing; due = 0; status(); }
  function loop(now) {
    if (playing && now >= due) {
      show(seq);
      seq += core.perFrame;
      statFrames++;
      const period = 1000 / fps;
      due = due && now - due < period ? due + period : now + period;
    }
    if (now - statAt >= 1000) { actual = statFrames * 1000 / (now - statAt); statAt = now; statFrames = 0; status(); }
    requestAnimationFrame(loop);
  }
  $("toggle").onclick = toggle;
  $("fps").oninput = () => { const v = parseFloat($("fps").value); if (v > 0) fps = v; };
  $("go").onclick = () => { seq = first = Math.max(0, parseInt($("jump").value, 10) || 0); show(seq); status(); };
  document.addEventListener("keydown", e => { if (e.code === "Space" && e.target.tagName !== "INPUT") { e.preventDefault(); toggle(); } });
  window.addEventListener("resize", fit);
  let lock = null;
  const keepAwake = () => { if (navigator.wakeLock && !lock) navigator.wakeLock.request("screen").then(l => { lock = l; l.onrelease = () => { lock = null; }; }, () => {}); };
  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") keepAwake(); });
  keepAwake();
  show(seq);
  fit();
  status();
  requestAnimationFrame(loop);
})();
"""

HTML_HEAD = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
  html, body { margin: 0; height: 100%; background: #fff; color: #222; font: 14px/1.6 "Microsoft YaHei", system-ui, sans-serif; }
  body { display: flex; flex-direction: column; }
  header, footer { padding: 6px 12px; }
  header { color: #555; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  main { flex: 1; min-height: 0; display: flex; align-items: center; justify-content: center; }
  footer { display: flex; gap: 14px; align-items: center; flex-wrap: wrap; }
  input { width: 5em; }
  #warn { color: #c00; }
</style>
</head>
<body>
<header id="info"></header>
<main id="stage"><canvas id="cv"></canvas></main>
<footer>
  <button id="toggle">暂停</button>
  <label>每秒 <input id="fps" type="number" min="1" max="60" step="1"> 屏</label>
  <label>从第 <input id="jump" type="number" min="0" step="1"> 包 <button id="go">跳转</button></label>
  <span id="status"></span><span id="warn"></span>
</footer>
<script>const P = __PARAMS__; const D = [];</script>
"""

HTML_CHUNK = 3 << 18


def qr_spec(version: int, ecc: str) -> dict:
    """网页端编码二维码所需的版本参数，取自 segno 的标准表。"""
    from segno import consts
    err = consts.ERROR_MAPPING[ecc]
    return {
        "n": 17 + 4 * version,
        "blocks": [list(b) for b in consts.ECC[version][err]],
        "align": list(consts.ALIGNMENT_POS[version - 2]) if version >= 2 else [],
        "fmt": consts.FORMAT_INFO[(err << 3) | QR_MASK],
        "ver": consts.VERSION_INFO[version - 7] if version >= 7 else 0,
        "cap": consts.SYMBOL_CAPACITY[version][err],
        "cc": 9 if version < 10 else 11 if version < 27 else 13,
    }


def player_params(enc: Encoder, layout: Layout, fps: float, info: str = "") -> dict:
    return {"protocol": PROTOCOL_VERSION, "session": enc.session, "blockSize": enc.block_size,
            "length": enc.length, "k": enc.k, "segs": -(-enc.k // SEGMENT_BLOCKS),
            "cols": layout.cols, "rows": layout.rows, "quiet": QUIET, "fps": fps,
            "qr": qr_spec(layout.version, layout.ecc), "info": info}


def write_html(path: str, container: bytes, layout: Layout, fps: float, info: str):
    enc = Encoder(container, layout.block_size)
    params = json.dumps(player_params(enc, layout, fps, info), ensure_ascii=False).replace("<", "\\u003c")
    title = f"二维码传输 · 会话 {enc.session:08X}"
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(HTML_HEAD.replace("__TITLE__", title).replace("__PARAMS__", params))
        for i in range(0, len(container), HTML_CHUNK):
            f.write('<script>D.push("' + base64.b64encode(container[i:i + HTML_CHUNK]).decode("ascii") + '")</script>\n')
        f.write("<script>" + JS_CORE + "</script>\n<script>" + JS_UI + "</script>\n</body>\n</html>\n")


# ---------- GIF：纯 Python 编码，循环播放源包加一部分修复包 ----------

GIF_SCALE = 4       # 每个二维码模块占几个像素
GIF_REPAIR = 0.3    # 源包之外再放多少比例的修复包，中途开始录也能凑齐
GIF_MAX_BYTES = 5 << 20  # GIF 约为打包后数据的 16 倍，再大看图软件就很难打开了
TO_INDEX = bytes.maketrans(b"\xff\x00", b"\x00\x01")


def _gif_lzw(pixels: bytes) -> bytes:
    """调色板 2 色、最小码长 2 的 GIF LZW 压缩，返回含码长字节和数据子块的图像数据。"""
    clear, eoi = 4, 5
    out = bytearray()
    acc, nbits, size, nxt = clear, 3, 3, 6
    table = {}
    get = table.get
    prefix = pixels[0]
    for px in memoryview(pixels)[1:]:
        key = (prefix << 1) | px
        code = get(key)
        if code is not None:
            prefix = code
            continue
        acc |= prefix << nbits
        nbits += size
        table[key] = nxt
        nxt += 1
        if nxt > (1 << size) and size < 12:
            size += 1
        if nxt == 4096:
            acc |= clear << nbits
            nbits += size
            table.clear()
            nxt, size = 6, 3
        while nbits >= 8:
            out.append(acc & 0xFF)
            acc >>= 8
            nbits -= 8
        prefix = px
    acc |= prefix << nbits
    nbits += size
    acc |= eoi << nbits
    nbits += size
    while nbits > 0:
        out.append(acc & 0xFF)
        acc >>= 8
        nbits -= 8
    blocks = b"".join(bytes([len(out[i:i + 255])]) + out[i:i + 255] for i in range(0, len(out), 255))
    return b"\x02" + blocks + b"\x00"


def gif_frame(layout: Layout, packets, scale: int) -> bytes:
    gray = layout.render(packets).translate(TO_INDEX)
    w, s = layout.width, scale
    big = b"".join(gray[y * w:(y + 1) * w].replace(b"\x00", b"\x00" * s).replace(b"\x01", b"\x01" * s) * s
                   for y in range(layout.height))
    return _gif_lzw(big)


def _worker_gif(task) -> bytes:
    seq, scale = task
    layout, enc = _worker["layout"], _worker["enc"]
    return gif_frame(layout, [enc.packet(s) for s in range(seq, seq + layout.per_frame)], scale)


def write_gif(path: str, container: bytes, layout: Layout, fps: float, scale: int = GIF_SCALE,
              repair: float = GIF_REPAIR, log=print):
    from concurrent.futures import ProcessPoolExecutor

    enc = Encoder(container, layout.block_size)
    frames = math.ceil(math.ceil(enc.k * (1 + repair)) / layout.per_frame)
    w, h = layout.width * scale, layout.height * scale
    delay = max(2, round(100 / fps))
    gce = b"\x21\xf9\x04\x04" + struct.pack("<H", delay) + b"\x00\x00"
    desc = b"\x2c" + struct.pack("<HHHHB", 0, 0, w, h, 0)
    workers = max(1, min(4, (os.cpu_count() or 2) - 1))
    t0 = shown = time.perf_counter()
    with open(path, "wb") as f, ProcessPoolExecutor(workers, initializer=_worker_init,
                                                    initargs=(container, layout.version, layout.ecc,
                                                              layout.cols, layout.rows)) as pool:
        f.write(b"GIF89a" + struct.pack("<HHBBB", w, h, 0x80, 0, 0) + b"\xff\xff\xff\x00\x00\x00")
        f.write(b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00")
        tasks = [(i * layout.per_frame, scale) for i in range(frames)]
        for i, data in enumerate(pool.map(_worker_gif, tasks, chunksize=4)):
            f.write(gce + desc + data)
            if time.perf_counter() - shown > 2:
                shown = time.perf_counter()
                log(f"  GIF 生成中 {i + 1}/{frames} 帧")
        f.write(b"\x3b")
    log(f"  GIF {frames} 帧，{w}x{h}，每帧 {delay / 100:g} 秒，用时 {time.perf_counter() - t0:.0f} 秒")
    return frames


def output_name(paths, items, session: int) -> str:
    stem = os.path.splitext(os.path.basename(os.path.normpath(paths[0])))[0] or "传输"
    if len(items) > 1:
        stem += f"等{len(items)}个文件"
    return re.sub(r'[\\/:*?"<>|\s]+', "_", stem) + f"_{session:08X}"


# ---------- 全屏播放 ----------

def _win32_setup():
    if sys.platform != "win32":
        return
    import ctypes
    # 不声明 DPI 感知时，Windows 缩放会把画面插值拉伸，二维码边缘发虚
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        ctypes.windll.user32.SetProcessDPIAware()
    # 长时间播放期间阻止息屏/休眠：ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
    ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x1 | 0x2)


_worker = {}


def _worker_init(container: bytes, version: int, ecc: str, cols: int, rows: int):
    layout = Layout(version, ecc, cols, rows)
    _worker.update(layout=layout, enc=Encoder(container, layout.block_size),
                   header=b"P5 %d %d 255\n" % (layout.width, layout.height))


def _worker_render(seq: int) -> bytes:
    layout, enc = _worker["layout"], _worker["enc"]
    return _worker["header"] + layout.render([enc.packet(s) for s in range(seq, seq + layout.per_frame)])


def _url_image(url: str):
    import base64
    import io
    import tkinter as tk

    buf = io.BytesIO()
    segno.make(url, error="m").save(buf, kind="png", scale=16, border=2)
    return tk.PhotoImage(data=base64.b64encode(buf.getvalue()).decode("ascii"))


def play(container: bytes, layout: Layout, fps: float, start: int, hint: str = "", note: str = ""):
    _win32_setup()
    import tkinter as tk
    from collections import deque
    from concurrent.futures import ProcessPoolExecutor

    enc = Encoder(container, layout.block_size)
    root = tk.Tk()
    root.title("qrsend")
    root.configure(bg="white", cursor="none")
    root.attributes("-fullscreen", True)
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    bar = 78 if hint else 36
    scale = min(sw // layout.width, (sh - bar) // layout.height)
    if scale < 2:
        root.destroy()
        raise SystemExit(f"屏幕 {sw}x{sh} 放不下：请调小 --qr-version 或减少 --grid")

    small = tk.PhotoImage(width=layout.width, height=layout.height)
    big = tk.PhotoImage(width=layout.width * scale, height=layout.height * scale)
    canvas = tk.Canvas(root, width=sw, height=sh - bar, bg="white", highlightthickness=0, cursor="none")
    canvas.pack()
    canvas.create_image(sw // 2, (sh - bar) // 2, image=big)
    status = tk.Label(root, bg="white", fg="#555", font=("Microsoft YaHei", 11), anchor="w", padx=12)
    status.pack(fill="x")
    if hint:
        tk.Label(root, text=hint, bg="white", fg="#111", font=("Microsoft YaHei", 16), anchor="w", padx=12).pack(fill="x")

    # 二维码生成是纯 Python 计算，放到多个进程里并行，主线程只管按节拍换画面
    workers = max(1, min(4, (os.cpu_count() or 2) - 1))
    pool = ProcessPoolExecutor(workers, initializer=_worker_init,
                               initargs=(container, layout.version, layout.ecc, layout.cols, layout.rows))
    queue = deque()
    period = 1.0 / fps
    st = {"seq": start, "next": start, "paused": bool(hint), "due": time.perf_counter(), "status_at": 0.0, "frames": 0}
    overlay = []
    if hint:
        cover = tk.Frame(root, bg="white")
        cover.place(relx=0, rely=0, relwidth=1, relheight=1)
        tk.Label(cover, text="第一步    用手机 Chrome 扫这个码打开网页", bg="white",
                 font=("Microsoft YaHei", 22)).pack(pady=(48, 8))
        tk.Label(cover, text=hint, bg="white", fg="#0b57d0", font=("Consolas", 22)).pack()
        try:
            image = _url_image(hint)
            shot = tk.Label(cover, image=image, bg="white")
            shot.image = image
            shot.pack(pady=12)
        except tk.TclError:
            pass
        tk.Label(cover, text=(
            (note + "\n" if note else "") +
            "若提示不安全：点「高级」再点「继续前往」，然后允许摄像头。不要用微信。\n"
            f"第二步    回到这里按空格。手机对准屏幕上的 {layout.per_frame} 个二维码，直到手机显示完成。"),
                 bg="white", font=("Microsoft YaHei", 16), justify="center").pack(pady=8)
        overlay.append(cover)

    def submit():
        queue.append(pool.submit(_worker_render, st["next"]))
        st["next"] += layout.per_frame

    for _ in range(workers * 3):
        submit()

    def tick():
        now = time.perf_counter()
        if not st["paused"]:
            small.configure(data=queue.popleft().result())
            big.tk.call(big, "copy", small, "-zoom", scale, scale)
            submit()
            st["seq"] += layout.per_frame
            st["frames"] += 1
        if now - st["status_at"] > 1:
            sent = st["seq"] - start
            actual = st["frames"] / (now - st["status_at"]) if st["status_at"] else 0
            status.configure(text=(
                f"会话 {enc.session:08X}    已播放 {sent} 包 / 源块 {enc.k}（{sent / enc.k:.0%}）"
                f"    实际 {actual:.1f} 屏/秒 × {layout.per_frame} 码    建议录到 130% 以上    "
                + ("【已暂停】空格继续" if st["paused"] else "空格 暂停    Esc 退出")))
            st["status_at"], st["frames"] = now, 0
        st["due"] += period
        delay = st["due"] - time.perf_counter()
        if delay < 0:
            st["due"] = time.perf_counter()
            delay = 0
        root.after(int(delay * 1000), tick)

    def on_space(_):
        if overlay:
            overlay.pop().destroy()
            st["paused"] = False
            st["due"] = time.perf_counter()
            return
        st["paused"] = not st["paused"]
        st["due"] = time.perf_counter()

    root.bind("<Escape>", lambda _: root.destroy())
    root.bind_all("<KeyRelease-space>", on_space)
    root.focus_force()
    root.after(200, tick)
    try:
        root.mainloop()
    finally:
        for f in queue:
            f.cancel()
        pool.shutdown()
    return st["seq"]


def main(argv=None):
    ap = argparse.ArgumentParser(description="二维码隔离传输 · 发送端")
    ap.add_argument("paths", nargs="*", help="要传的文件或文件夹；不填则用脚本顶部的 FILES")
    ap.add_argument("--qr-version", type=int, default=QR_VERSION, help="二维码版本 1-40，越大每码装得越多、越难识别")
    ap.add_argument("--ecc", default="L", choices="LMQH", help="二维码纠错等级（默认 L）")
    ap.add_argument("--grid", default=GRID, help="每屏二维码数量，列x行")
    ap.add_argument("--fps", type=float, default=FPS, help="每秒切换几屏")
    ap.add_argument("--out", default=OUTPUT_DIR, help="网页和 GIF 的存放目录，默认是本脚本旁边的「二维码输出」")
    ap.add_argument("--no-gif", action="store_true", help="只生成网页，不生成 GIF")
    ap.add_argument("--no-open", action="store_true", help="生成后不自动打开网页")
    ap.add_argument("--play", action="store_true", help="不生成文件，直接全屏播放")
    ap.add_argument("--start", type=int, default=0, help="全屏播放从第几个包开始；补录时填上次退出时显示的包数")
    ap.add_argument("--hint", default="", help="全屏播放开播前显示的网址。有内容时先展示说明，按空格才开始播放")
    ap.add_argument("--note", default="", help="开播说明里额外的一行，例如要连接的 WiFi")
    args = ap.parse_args(argv)
    cols, rows = (int(x) for x in args.grid.lower().split("x"))
    if args.play:
        try:
            import tkinter  # noqa: F401
        except ImportError:
            raise SystemExit("当前 Python 没有 tkinter：请用 python.org 的安装包重装，并勾选 tcl/tk and IDLE")

    paths = args.paths or FILES
    if not paths:
        raise SystemExit("还没有指定文件：请在 qrsend.py 顶部的 FILES 里填上地址，再运行")
    items = collect_files(paths)
    print(f"打包 {len(items)} 个文件：")
    container = build_container(items)
    layout = Layout(args.qr_version, args.ecc, cols, rows)
    enc = Encoder(container, layout.block_size)

    raw_total = sum(os.path.getsize(p) for _, p in items)
    rate = layout.block_size * layout.per_frame * args.fps
    print(f"原始 {fmt_size(raw_total)} -> 打包后 {fmt_size(len(container))}（会话 {enc.session:08X}）")
    print(f"二维码 v{args.qr_version}-{args.ecc}，每屏 {layout.per_frame} 个，每个装 {layout.block_size} 字节，"
          f"{args.fps:g} 屏/秒，约 {fmt_size(rate)}/s")
    print(f"共 {enc.k} 个源块，不丢帧约 {fmt_duration(enc.k / layout.per_frame / args.fps)}；建议录到进度 130% 以上")
    if args.play:
        last = play(container, layout, args.fps, args.start, args.hint, args.note)
        print(f"已播放到第 {last} 个包；如需补录：python qrsend.py ... --play --start {last}")
        return

    out_dir = args.out or os.path.join(os.path.dirname(os.path.abspath(__file__)), "二维码输出")
    os.makedirs(out_dir, exist_ok=True)
    base = os.path.join(out_dir, output_name(paths, items, enc.session))
    names = "、".join(arc for arc, _ in items[:3]) + (f" 等 {len(items)} 个文件" if len(items) > 3 else "")
    info = (f"会话 {enc.session:08X} · {names} · 原始 {fmt_size(raw_total)}，打包 {fmt_size(len(container))} · "
            f"建议录到进度 130% 以上 · 空格 暂停/继续")
    write_html(base + ".html", container, layout, args.fps, info)
    print(f"网页：{base}.html（{fmt_size(os.path.getsize(base + '.html'))}，浏览器打开即播放，不需要联网）")
    if args.no_gif or not MAKE_GIF:
        pass
    elif len(container) > GIF_MAX_BYTES:
        print(f"打包后超过 {fmt_size(GIF_MAX_BYTES)}，GIF 会非常大，已跳过；请用网页播放")
    else:
        write_gif(base + ".gif", container, layout, args.fps)
        print(f"GIF：{base}.gif（{fmt_size(os.path.getsize(base + '.gif'))}，用看图软件或浏览器打开，循环播放）")
    if not args.no_open:
        webbrowser.open(Path(base + ".html").resolve().as_uri())


if __name__ == "__main__":
    try:
        main()
    except SystemExit as exc:
        # 双击运行时窗口会立即关闭，出错信息停留在屏幕上直到按回车
        if exc.code in (None, 0) or len(sys.argv) > 1:
            raise
        print(exc.code if isinstance(exc.code, str) else f"退出码 {exc.code}")
        input("按回车键退出")
        sys.exit(1)
