"""端到端验证显示链路：真实全屏播放 qrsend，截屏识别后还原并逐字节比对。

    python tools/screen_e2e.py [传给 qrsend 的参数，如 --fps 15 --qr-version 30]

会在本机全屏播放几十秒。设置环境变量 QR_SENDER_PY 可指定发送端用的 Python。
"""
import os
import random
import subprocess
import sys
import tempfile
import time

import cv2
import mss
import numpy as np
import zxingcpp

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import qrrecv  # noqa: E402
import qrsend  # noqa: E402


def make_sample(root):
    rng = random.Random(11)
    os.makedirs(os.path.join(root, "图纸"), exist_ok=True)
    words = ["设备编号", "温度", "report", "数据", "0.25", "合格", "\r\n", "，"]
    with open(os.path.join(root, "说明.txt"), "w", encoding="utf-8") as f:
        f.write("".join(rng.choice(words) for _ in range(60000)))
    with open(os.path.join(root, "图纸", "总装.dwg"), "wb") as f:
        f.write(rng.randbytes(120_000))
    with open(os.path.join(root, "汇报.pptx"), "wb") as f:
        f.write(rng.randbytes(60_000))


def main(args):
    work = tempfile.mkdtemp(prefix="qr_e2e_")
    root = os.path.join(work, "资料")
    make_sample(root)
    log_path = os.path.join(work, "qrsend.log")
    env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    sender = os.environ.get("QR_SENDER_PY", sys.executable)
    rx, marks = qrrecv.Receiver(), []
    with open(log_path, "w", encoding="utf-8") as log:
        proc = subprocess.Popen([sender, os.path.join(HERE, "qrsend.py"), root] + args,
                                stdout=log, stderr=log, env=env)
        try:
            with mss.MSS() as sct:
                mon = sct.monitors[1]
                time.sleep(2.5)
                t0 = time.time()
                while time.time() - t0 < 60 and not rx.done and proc.poll() is None:
                    gray = cv2.cvtColor(np.array(sct.grab(mon))[:, :, :3], cv2.COLOR_BGR2GRAY)
                    now = time.time()
                    for r in zxingcpp.read_barcodes(gray, formats=zxingcpp.BarcodeFormat.QRCode):
                        if rx.feed(r.text):
                            marks.append((now, qrsend.parse_packet(qrsend.b45decode(r.text))[3]))
        finally:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    print(open(log_path, encoding="utf-8").read())

    if len(marks) > 2:
        layout_arg = args[args.index("--grid") + 1] if "--grid" in args else "2x1"
        cols, rows = (int(x) for x in layout_arg.lower().split("x"))
        per = cols * rows
        (ta, sa), (tb, sb) = marks[0], marks[-1]
        print(f"屏幕 {mon['width']}x{mon['height']}，实际显示约 {(sb - sa) / per / (tb - ta):.1f} 屏/秒")
    if not rx.done:
        sys.exit("未能在 60 秒内还原")
    out = os.path.join(work, "out")
    qrrecv.write_files(next(s for s in rx.streams.values() if s.done).container(), out)
    bad = 0
    for dirpath, _, files in os.walk(root):
        for name in files:
            src = os.path.join(dirpath, name)
            rel = os.path.relpath(src, work)
            same = open(src, "rb").read() == open(os.path.join(out, rel), "rb").read()
            bad += not same
            print("一致  " if same else "不一致", rel)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main(sys.argv[1:])
