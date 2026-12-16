"""手机扫码后，本机自动还原出与原件逐字节相同的文件，并提供打包下载。"""
import io
import json
import random
import ssl
import urllib.request
import zipfile

import qrsend
import qrphone


def test_https_page_opens(tmp_path):
    cert, key = qrphone.write_cert(tmp_path, ["127.0.0.1", "localhost"])
    server = qrphone.serve(str(tmp_path / "out"), host="127.0.0.1", port=0, cert=cert, key=key)
    try:
        assert server.url.startswith("https://127.0.0.1:")
        assert "摄像头" in _raw(server, "/").decode("utf-8")
    finally:
        server.shutdown()


def test_scanned_codes_export_byte_exact_files(tmp_path):
    payload = {
        "表.xlsx": b"PK\x03\x04" + b"\x00" * 2000,
        "幻灯.pptx": bytes(range(256)) * 8,
        "稿.docx": "正文".encode("utf-8") * 50,
    }
    src = tmp_path / "in"
    src.mkdir()
    for name, data in payload.items():
        (src / name).write_bytes(data)
    out = tmp_path / "out"

    server = qrphone.serve(str(out), host="127.0.0.1", port=0)
    try:
        container = qrsend.build_container(
            qrsend.collect_files([str(src / name) for name in payload]), log=lambda *_: None)
        enc = qrsend.Encoder(container, qrsend.Layout(25, "L", 1, 1).block_size)
        rng = random.Random(0)
        seq = 0
        while True:
            if rng.random() < 0.2:
                status = _get(server, "/status")
            else:
                body = qrsend.b45encode(enc.packet(seq))
                if seq == 3:
                    body = "这不是二维码\n" + body
                status = _post(server, "/ingest", body)
            if not status["done"]:
                assert not out.exists() or list(out.rglob("*")) == []
            seq += 1
            if status["done"]:
                break
            assert seq < enc.k * 4

        for name, data in payload.items():
            assert (out / name).read_bytes() == data
        assert status["files"] == sorted(payload)
        with zipfile.ZipFile(io.BytesIO(_raw(server, "/bundle.zip"))) as zf:
            for name, data in payload.items():
                assert zf.read(name) == data
        page = _raw(server, "/").decode("utf-8")
        assert "摄像头" in page and "BarcodeDetector" in page
        assert "fromCharCode(10)" in page
    finally:
        server.shutdown()


def _post(server, path, text):
    req = urllib.request.Request(server.url + path, data=text.encode("utf-8"), method="POST")
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.load(resp)


def _get(server, path):
    return json.load(_open(server, path))


def _raw(server, path):
    with _open(server, path) as resp:
        return resp.read()


def _open(server, path):
    ctx = ssl._create_unverified_context() if server.url.startswith("https") else None
    return urllib.request.urlopen(server.url + path, timeout=5, context=ctx)
