"""真浏览器端到端：打开离线网页，边播边截图识别，直到还原出逐字节一致的原文件。

    pip install playwright
    python tools/browser_e2e.py 播放页.html 原文件 [原文件 ...] [--fps 10] [--channel msedge]
"""
import argparse
import hashlib
import os
import sys
import tempfile
import time
from pathlib import Path

import cv2
import numpy as np
import zxingcpp
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import qrrecv  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("html")
    ap.add_argument("originals", nargs="+")
    ap.add_argument("--fps", type=float, default=10)
    ap.add_argument("--start", type=int, default=0, help="从第几个包开始播，大于源块数时全是修复包")
    ap.add_argument("--channel", default="msedge")
    ap.add_argument("--timeout", type=float, default=600)
    args = ap.parse_args()

    rx, errors, shots, t0 = qrrecv.Receiver(), [], 0, time.perf_counter()
    with sync_playwright() as p:
        browser = p.chromium.launch(channel=args.channel, headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 760})
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: m.type == "error" and errors.append(m.text))
        page.goto(Path(args.html).resolve().as_uri() + f"#fps={args.fps:g}&start={args.start}")
        page.wait_for_selector("#status:not(:empty)", timeout=60000)
        size = page.eval_on_selector("#cv", "c => c.width + 'x' + c.height")
        print(f"网页加载 {time.perf_counter() - t0:.1f}s，画布 {size}")
        canvas = page.locator("#cv")
        while not rx.done and time.perf_counter() - t0 < args.timeout:
            img = cv2.imdecode(np.frombuffer(canvas.screenshot(), np.uint8), cv2.IMREAD_GRAYSCALE)
            shots += 1
            for r in zxingcpp.read_barcodes(img, formats=zxingcpp.BarcodeFormat.QRCode):
                rx.feed(r.text)
        status = page.inner_text("#status")
        browser.close()

    print(f"截图 {shots} 张，用时 {time.perf_counter() - t0:.0f}s，页面状态：{status}")
    if errors:
        print("页面报错：", errors)
    for st in rx.streams.values():
        print(f"会话 {st.session:08X}：收到 {len(st.seen)} 个不同的包，需要 {st.k}，已解 {st.rank}")
    if not rx.done:
        raise SystemExit("没能在限定时间内凑齐")
    out = tempfile.mkdtemp(prefix="browser_e2e_")
    qrrecv.write_files(next(st for st in rx.streams.values() if st.done).container(), out)
    ok = True
    for orig in args.originals:
        got = os.path.join(out, os.path.basename(orig))
        same = hashlib.sha256(Path(got).read_bytes()).digest() == hashlib.sha256(Path(orig).read_bytes()).digest()
        print(f"  {'一致' if same else '不一致！'}  {os.path.basename(orig)}")
        ok &= same
    if errors or not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
