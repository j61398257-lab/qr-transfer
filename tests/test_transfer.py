import random

import cv2
import numpy as np
import pytest
import zxingcpp

import qrrecv
import qrsend


@pytest.fixture
def source(tmp_path):
    rng = random.Random(7)
    root = tmp_path / "资料"
    (root / "图纸").mkdir(parents=True)
    words = ["设备编号", "温度", "report", "数据", "0.25", "合格", "\r\n", "，"]
    (root / "说明.txt").write_text("".join(rng.choice(words) for _ in range(40000)), encoding="utf-8")
    (root / "图纸" / "总装.dwg").write_bytes(rng.randbytes(90_000))
    (root / "汇报.pptx").write_bytes(rng.randbytes(30_000))
    (root / "空表.xlsx").write_bytes(b"")
    return root


def originals(root):
    return {p.relative_to(root.parent).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def container_of(root):
    return qrsend.build_container(qrsend.collect_files([str(root)]), log=lambda _: None)


def run_fountain(container, block_size, loss, start=0, burst_every=0, seed=1):
    """模拟丢帧传输，返回 (接收端数据流, 播放的包数, 收到的包数)。"""
    rng = random.Random(seed)
    enc = qrsend.Encoder(container, block_size)
    rx = qrrecv.Receiver()
    seq = start
    received = 0
    while not rx.done:
        dropped = rng.random() < loss or (burst_every and seq % burst_every < 15)
        if not dropped:
            assert rx.feed(qrsend.b45encode(enc.packet(seq)))
            received += 1
        seq += 1
        assert seq - start < 10 * enc.k + 1000, "迟迟解不出来"
    (stream,) = rx.streams.values()
    return stream, seq - start, received


def test_base45_roundtrip():
    rng = random.Random(3)
    for n in list(range(10)) + [999, 1000, 2864]:
        data = rng.randbytes(n)
        text = qrsend.b45encode(data)
        assert set(text) <= set(qrsend.B45)
        assert qrsend.b45decode(text) == data


def test_container_is_byte_exact(source):
    container = container_of(source)
    restored = {e["path"]: data for e, data in qrsend.read_container(container)}
    assert restored == originals(source)


def test_container_tamper_detected(source):
    container = bytearray(container_of(source))
    container[100] ^= 1
    with pytest.raises(ValueError):
        qrsend.read_container(bytes(container))


@pytest.mark.parametrize("loss", [0.0, 0.1, 0.3])
def test_fountain_single_segment(source, loss):
    container = container_of(source)
    stream, shown, received = run_fountain(container, 1200, loss)
    assert stream.container() == container
    assert received <= stream.k + 12, (stream.k, received)


def test_fountain_multi_segment_with_bursts():
    container = random.Random(5).randbytes(1_500_000)
    stream, shown, received = run_fountain(container, 1000, loss=0.2, burst_every=400)
    assert stream.segs == 2
    assert stream.container() == container
    assert received <= stream.k * 1.06, (stream.k, received)


def test_late_start_only_repair_packets(source):
    container = container_of(source)
    k = -(-len(container) // 900)
    stream, shown, received = run_fountain(container, 900, loss=0.25, start=k + 37)
    assert stream.container() == container
    assert received <= stream.k + 12


def test_corrupted_qr_text_rejected(source):
    enc = qrsend.Encoder(container_of(source), 1200)
    text = qrsend.b45encode(enc.packet(3))
    for i in range(0, len(text), 97):
        bad = text[:i] + ("0" if text[i] != "0" else "1") + text[i + 1:]
        assert not qrrecv.Receiver().feed(bad)


def camera_like(gray, w, h, scale):
    img = np.frombuffer(gray, np.uint8).reshape(h, w)
    img = cv2.resize(img, (w * scale, h * scale), interpolation=cv2.INTER_NEAREST)
    img = cv2.GaussianBlur(img, (5, 5), 1.2)
    img = cv2.resize(img, None, fx=0.7, fy=0.7, interpolation=cv2.INTER_AREA)
    ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 60])
    return cv2.imdecode(jpg, cv2.IMREAD_GRAYSCALE)


@pytest.mark.parametrize("version,grid", [(25, (2, 1)), (40, (2, 1))])
def test_optical_roundtrip(source, tmp_path, version, grid):
    container = container_of(source)
    layout = qrsend.Layout(version, "L", *grid)
    enc = qrsend.Encoder(container, layout.block_size)
    rx = qrrecv.Receiver()
    seq = 0
    while not rx.done:
        img = camera_like(layout.render([enc.packet(s) for s in range(seq, seq + layout.per_frame)]),
                          layout.width, layout.height, scale=7 if version == 25 else 5)
        found = zxingcpp.read_barcodes(img, formats=zxingcpp.BarcodeFormat.QRCode)
        assert len(found) == layout.per_frame
        for r in found:
            assert rx.feed(r.text)
        seq += layout.per_frame
    qrrecv.write_files(next(iter(rx.streams.values())).container(), str(tmp_path / "out"))
    out = tmp_path / "out" / "资料"
    assert originals(out) == originals(source)


def test_video_roundtrip_with_dropped_frames(source, tmp_path):
    container = container_of(source)
    layout = qrsend.Layout(25, "L", 2, 1)
    enc = qrsend.Encoder(container, layout.block_size)
    scale = 4
    size = (layout.width * scale, layout.height * scale)
    path = str(tmp_path / "capture.mp4")
    writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), 30, size)
    rng = random.Random(9)
    frames = -(-enc.k // layout.per_frame) * 2
    for i in range(frames):
        if rng.random() < 0.25:
            continue
        seq = i * layout.per_frame
        gray = layout.render([enc.packet(s) for s in range(seq, seq + layout.per_frame)])
        img = np.frombuffer(gray, np.uint8).reshape(layout.height, layout.width)
        img = cv2.cvtColor(cv2.resize(img, size, interpolation=cv2.INTER_NEAREST), cv2.COLOR_GRAY2BGR)
        for _ in range(3):
            writer.write(img)
    writer.release()

    qrrecv.main([path, "-o", str(tmp_path / "out")])
    assert originals(tmp_path / "out" / "资料") == originals(source)
