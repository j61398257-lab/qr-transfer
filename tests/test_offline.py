"""离线网页里的 JS 必须和 Python 发出完全相同的包、画出完全相同的二维码；GIF 要能被独立解码器读回。"""
import base64
import json
import random
import shutil
import subprocess

import cv2
import numpy as np
import pytest
import segno
import zxingcpp
from segno import consts

import qrrecv
import qrsend

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="没有 node，跳过网页脚本对拍")

DRIVER = """
const fs = require("fs");
const job = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const hex = a => Buffer.from(a).toString("hex");
const out = {qr: [], packets: [], frames: []};
for (const [spec, vals] of job.qr) out.qr.push(hex(makeQR(spec)(Uint8Array.from(vals))));
if (job.core) {
  const core = makeCore(job.core, Uint8Array.from(Buffer.from(job.container, "base64")));
  for (const s of job.seqs) out.packets.push(hex(core.packet(s)));
  for (const s of job.frameSeqs) out.frames.push(hex(core.frame(s)));
}
process.stdout.write(JSON.stringify(out));
"""


def run_js(tmp_path, job):
    script = tmp_path / "driver.js"
    script.write_text(qrsend.JS_CORE + DRIVER, encoding="utf-8")
    data = tmp_path / "job.json"
    data.write_text(json.dumps(job), encoding="utf-8")
    res = subprocess.run([NODE, str(script), str(data)], capture_output=True, text=True, timeout=600)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def max_chars(version, ecc):
    cap = consts.SYMBOL_CAPACITY[version][consts.ERROR_MAPPING[ecc]]
    cc = qrsend.qr_spec(version, ecc)["cc"]
    c = (cap - 4 - cc) // 11 * 2
    return c + 1 if 4 + cc + c // 2 * 11 + 6 <= cap else c


def segno_hex(text, version, ecc):
    m = segno.make_qr(text, version=version, error=ecc, mode="alphanumeric", mask=qrsend.QR_MASK,
                      boost_error=False).matrix
    return b"".join(bytes(row) for row in m).hex()


@needs_node
def test_js_qr_matches_segno_all_versions(tmp_path):
    rng = random.Random(42)
    cases = []
    for version in range(1, 41):
        for ecc in "LMQH":
            top = max_chars(version, ecc)
            for n in {top, rng.randint(1, top), rng.randint(1, max(1, top // 3))}:
                cases.append((version, ecc, [rng.randrange(45) for _ in range(n)]))
    got = run_js(tmp_path, {"qr": [[qrsend.qr_spec(v, e), vals] for v, e, vals in cases]})["qr"]
    for (version, ecc, vals), js in zip(cases, got):
        text = "".join(qrsend.B45[v] for v in vals)
        assert js == segno_hex(text, version, ecc), (version, ecc, len(vals))


@needs_node
def test_js_packets_and_frames_match_python(tmp_path):
    container = random.Random(8).randbytes(1_500_000)
    layout = qrsend.Layout(25, "L", 2, 1)
    enc = qrsend.Encoder(container, layout.block_size)
    params = qrsend.player_params(enc, layout, 10)
    assert params["segs"] == 2
    seqs = [0, 1, enc.k - 1, enc.k, enc.k + 1, enc.k + 7, enc.k + 1000, 123457]
    frame_seqs = [0, enc.k + 3]
    got = run_js(tmp_path, {"qr": [], "core": params, "container": base64.b64encode(container).decode(),
                            "seqs": seqs, "frameSeqs": frame_seqs})
    for s, js in zip(seqs, got["packets"]):
        assert js == enc.packet(s).hex(), s
    for s, js in zip(frame_seqs, got["frames"]):
        gray = layout.render([enc.packet(q) for q in range(s, s + layout.per_frame)])
        assert js == gray.translate(qrsend.TO_INDEX).hex(), s


def test_html_is_self_contained(tmp_path):
    container = random.Random(3).randbytes(2_000_000)
    layout = qrsend.Layout(25, "L", 2, 1)
    path = tmp_path / "a.html"
    qrsend.write_html(str(path), container, layout, 10, "说明 </script> 不会截断页面")
    html = path.read_text(encoding="utf-8")
    assert "<title>warehouse</title>" in html
    assert "http://" not in html and "https://" not in html and "src=" not in html
    assert html.count("</script>") == html.count("<script>")
    chunks = [line[len('<script>D.push("'):-len('")</script>')] for line in html.splitlines()
              if line.startswith("<script>D.push(")]
    assert b"".join(base64.b64decode(c) for c in chunks) == container


def read_gif_frames(path):
    cap = cv2.VideoCapture(str(path))
    frames = []
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        frames.append(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
    cap.release()
    return frames


def test_gif_roundtrip(tmp_path):
    src = tmp_path / "资料"
    src.mkdir()
    rng = random.Random(4)
    (src / "图纸.dwg").write_bytes(rng.randbytes(20_000))
    (src / "说明.txt").write_text("合格 " * 3000, encoding="utf-8")
    container = qrsend.build_container(qrsend.collect_files([str(src)]), log=lambda _: None)
    layout = qrsend.Layout(25, "L", 2, 1)
    path = tmp_path / "a.gif"
    frames = qrsend.write_gif(str(path), container, layout, 10, log=lambda _: None)

    decoded = read_gif_frames(path)
    assert len(decoded) == frames
    assert decoded[0].shape == (layout.height * qrsend.GIF_SCALE, layout.width * qrsend.GIF_SCALE)
    assert set(np.unique(decoded[0])) <= {0, 255}

    # 从循环中间开始录、丢掉四分之一的帧，跟着 GIF 循环播放一直录到解出
    rx, drop, seen = qrrecv.Receiver(), random.Random(6), 0
    loop = decoded[frames // 2:] + decoded[:frames // 2]
    for img in loop * 2:
        seen += 1
        if drop.random() < 0.25:
            continue
        for r in zxingcpp.read_barcodes(img, formats=zxingcpp.BarcodeFormat.QRCode):
            assert rx.feed(r.text)
        if rx.done:
            break
    assert rx.done
    assert seen < frames * 1.5
    qrrecv.write_files(next(iter(rx.streams.values())).container(), str(tmp_path / "out"))
    for f in src.iterdir():
        assert (tmp_path / "out" / "资料" / f.name).read_bytes() == f.read_bytes()


def test_gif_lzw_long_runs_and_table_reset(tmp_path):
    """大面积同色加随机噪声，会反复填满 4096 项码表并清空重来。"""
    rng = random.Random(1)
    w, h = 640, 400
    pixels = bytes(rng.random() < 0.3 if (x // 7 + y // 5) % 3 == 0 else 0 for y in range(h) for x in range(w))
    gif = (b"GIF89a" + qrsend.struct.pack("<HHBBB", w, h, 0x80, 0, 0) + b"\xff\xff\xff\x00\x00\x00"
           + b"\x2c" + qrsend.struct.pack("<HHHHB", 0, 0, w, h, 0) + qrsend._gif_lzw(pixels) + b"\x3b")
    path = tmp_path / "noise.gif"
    path.write_bytes(gif)
    (img,) = read_gif_frames(path)
    assert (img == 0).astype(np.uint8).tobytes() == pixels
