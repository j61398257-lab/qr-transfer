"""二维码隔离传输 · 发送端

把文件或文件夹打包后编码成二维码动画全屏播放。用手机对着屏幕录像，
再在接收端用 qrrecv.py 从录像还原出逐字节一致的文件。

    pip install segno
    python qrsend.py                       # 用下面 FILES 里填好的地址
    python qrsend.py 资料文件夹 报表.xlsx   # 或者临时在命令行指定，优先于 FILES

播放时：空格 暂停/继续，Esc 退出。只依赖 segno，界面用 Python 自带的 tkinter。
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

QR_VERSION = 25  # 二维码版本 1-40，越大每码装得越多，也越难识别
GRID = "2x1"     # 每屏二维码数量：列x行
FPS = 10         # 每秒切换几屏
# ============================================================

import argparse
import hashlib
import json
import lzma
import os
import struct
import sys
import time
import zlib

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
    ap.add_argument("--start", type=int, default=0, help="从第几个包开始播；补录时填上次退出时显示的包数，只播新的修复包")
    ap.add_argument("--hint", default="", help="开播前显示的网址。有内容时先展示说明，按空格才开始播放")
    ap.add_argument("--note", default="", help="开播说明里额外的一行，例如要连接的 WiFi")
    args = ap.parse_args(argv)
    cols, rows = (int(x) for x in args.grid.lower().split("x"))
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
    last = play(container, layout, args.fps, args.start, args.hint, args.note)
    print(f"已播放到第 {last} 个包；如需补录：python qrsend.py ... --start {last}")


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
