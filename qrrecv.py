"""二维码隔离传输 · 接收端：从手机录像还原文件

    pip install segno zxing-cpp opencv-python
    python qrrecv.py 录像1.mp4 [录像2.mp4 ...] -o 输出目录

多段录像会合并计算；还原出的每个文件都会核对 SHA-256，不一致就不会写出。
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import cv2
import zxingcpp

import qrsend


class Segment:
    """GF(2) 上的增量高斯消元，每个方程是 (块掩码, 块内容)。"""

    def __init__(self, n: int):
        self.n, self.pivots = n, {}

    def add(self, mask: int, value: int):
        while mask:
            top = mask.bit_length() - 1
            pivot = self.pivots.get(top)
            if pivot is None:
                self.pivots[top] = (mask, value)
                return
            mask ^= pivot[0]
            value ^= pivot[1]

    @property
    def done(self) -> bool:
        return len(self.pivots) == self.n

    def solve(self):
        out = [0] * self.n
        for top in range(self.n):
            mask, value = self.pivots[top]
            for j, bit in enumerate(bin(mask ^ (1 << top))[:1:-1]):
                if bit == "1":
                    value ^= out[j]
            out[top] = value
        return out


class Stream:
    def __init__(self, session: int, block_size: int, length: int):
        self.session, self.block_size, self.length = session, block_size, length
        self.k = -(-length // block_size)
        self.segs = -(-self.k // qrsend.SEGMENT_BLOCKS)
        self.segments = [Segment((self.k - s + self.segs - 1) // self.segs) for s in range(self.segs)]
        self.seen = set()
        self.lo = self.hi = None

    def add(self, seq: int, value: int):
        if seq in self.seen:
            return
        self.seen.add(seq)
        self.lo = seq if self.lo is None else min(self.lo, seq)
        self.hi = seq if self.hi is None else max(self.hi, seq)
        if seq < self.k:
            s, mask = seq % self.segs, 1 << (seq // self.segs)
        else:
            s, _, mask = qrsend.repair_spec(self.session, self.k, seq)
        if not self.segments[s].done:
            self.segments[s].add(mask, value)

    @property
    def rank(self) -> int:
        return sum(len(g.pivots) for g in self.segments)

    @property
    def done(self) -> bool:
        return all(g.done for g in self.segments)

    def container(self) -> bytes:
        blocks = [0] * self.k
        for s, g in enumerate(self.segments):
            for j, v in enumerate(g.solve()):
                blocks[s + j * self.segs] = v
        return b"".join(v.to_bytes(self.block_size, "little") for v in blocks)[:self.length]


class Receiver:
    def __init__(self):
        self.streams = {}

    def feed(self, text: str) -> bool:
        try:
            pkt = qrsend.parse_packet(qrsend.b45decode(text))
        except (KeyError, ValueError):
            return False
        if pkt is None:
            return False
        session, block_size, length, seq, value = pkt
        key = (session, block_size, length)
        if key not in self.streams:
            self.streams[key] = Stream(*key)
        self.streams[key].add(seq, value)
        return True

    @property
    def done(self) -> bool:
        return any(st.done for st in self.streams.values())


def decode_video(path: str, rx: Receiver, step: int = 1):
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        raise SystemExit(f"打不开视频：{path}")
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 0
    idx, t0, shown = 0, time.perf_counter(), 0.0
    while not rx.done and cap.grab():
        if idx % step == 0:
            ok, frame = cap.retrieve()
            if ok:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                for r in zxingcpp.read_barcodes(gray, formats=zxingcpp.BarcodeFormat.QRCode):
                    rx.feed(r.text)
        idx += 1
        if time.perf_counter() - shown > 2:
            shown = time.perf_counter()
            print(f"  {os.path.basename(path)}  帧 {idx}/{total}  " + _progress(rx), flush=True)
    cap.release()
    print(f"  {os.path.basename(path)}  读完 {idx} 帧，用时 {time.perf_counter() - t0:.0f}s  " + _progress(rx))


def _progress(rx: Receiver) -> str:
    return "  ".join(f"[{key[0]:08X}] {st.rank}/{st.k}" for key, st in rx.streams.items()) or "尚未识别到二维码"


def _safe_parts(rel: str):
    parts = rel.split("/")
    if not rel or os.path.isabs(rel) or ".." in parts or ":" in parts[0]:
        raise ValueError(f"可疑路径：{rel}")
    return parts


def write_files(container: bytes, out_dir: str):
    for entry, data in qrsend.read_container(container):
        dst = os.path.join(out_dir, *_safe_parts(entry["path"]))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as f:
            f.write(data)
        os.utime(dst, (entry["mtime"], entry["mtime"]))
        print(f"  OK  {entry['path']}  {qrsend.fmt_size(entry['size'])}  sha256 {entry['sha256'][:16]}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="二维码隔离传输 · 接收端")
    ap.add_argument("videos", nargs="+", help="手机录的视频，可多段")
    ap.add_argument("-o", "--out", default="received", help="输出目录（默认 ./received）")
    ap.add_argument("--step", type=int, default=1, help="每隔几帧识别一次，录像帧率远高于播放帧率时可调大提速")
    args = ap.parse_args(argv)

    rx = Receiver()
    for path in args.videos:
        decode_video(path, rx, args.step)
        if rx.done:
            break

    for key, st in rx.streams.items():
        span = st.hi - st.lo + 1
        print(f"会话 {key[0]:08X}：收到 {len(st.seen)} 个不同的包，序号 {st.lo}~{st.hi}，"
              f"估计丢包 {1 - len(st.seen) / span:.0%}（丢包很低可以调高 --fps 或 --qr-version 提速）")
    finished = [st for st in rx.streams.values() if st.done]
    if not finished:
        for key, st in rx.streams.items():
            print(f"会话 {key[0]:08X} 还差 {st.k - st.rank} 个有效包：在发送端用 --start 接着播，再录一段一起解码")
        sys.exit(1)
    for st in finished:
        print(f"会话 {st.session:08X} 解码完成，校验并写出到 {os.path.abspath(args.out)}：")
        write_files(st.container(), args.out)


if __name__ == "__main__":
    main()
