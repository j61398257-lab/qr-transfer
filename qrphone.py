"""手机扫码接收。

电脑上先运行本程序，再用 qrsend.py 播放二维码。手机和电脑连同一个 WiFi，
用 Chrome 打开下面的 https 地址（不要用微信扫一扫），允许摄像头并对准屏幕。
包凑齐后，文件自动写到输出目录，同时手机下载一个 zip。

    python qrphone.py -o received\\live
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import ssl
import subprocess
import sys
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import qrrecv

PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>扫码接收</title>
<style>
  body { margin: 0; background: #fff; color: #222; font-family: "Microsoft YaHei", sans-serif; }
  video { width: 100%; max-height: 42vh; background: #111; object-fit: cover; display: block; }
  main { padding: 16px; }
  #bar { height: 14px; background: #eee; }
  #fill { height: 100%; width: 0; background: #0b57d0; }
  #pct { font-size: 28px; margin: 10px 0; }
  button { font-size: 18px; padding: 12px 16px; }
</style>
</head>
<body>
<video id="cam" autoplay playsinline muted></video>
<main>
  <div id="pct">等待摄像头</div>
  <div id="bar"><div id="fill"></div></div>
  <p id="msg">允许摄像头后，把电脑屏幕上的二维码全部放进画面，拿稳。</p>
  <ul id="files"></ul>
  <button id="save" hidden>下载还原的文件</button>
</main>
<script>
const pct = document.getElementById("pct");
const fill = document.getElementById("fill");
const msg = document.getElementById("msg");
const files = document.getElementById("files");
const save = document.getElementById("save");
const cam = document.getElementById("cam");
const seen = new Set();
let detector = null;
let saved = false;

function show(st) {
  const k = st.k || 0;
  const rank = st.rank || 0;
  const p = k ? Math.min(100, Math.floor(rank / k * 100)) : 0;
  pct.textContent = st.done ? "已完成" : (k ? (p + "%") : "正在寻找二维码");
  fill.style.width = (st.done ? 100 : p) + "%";
  if (st.error) msg.textContent = st.error;
  else if (st.done) msg.textContent = "文件已自动保存到电脑。若手机没有开始下载，点下面的按钮。";
  else if (k) msg.textContent = "已确认 " + rank + " / " + k + " 个有效包。保持对准，漏几帧没关系。";
  files.replaceChildren();
  (st.files || []).forEach(name => {
    const li = document.createElement("li");
    li.textContent = name;
    files.appendChild(li);
  });
  if (st.done) {
    save.hidden = false;
    if (!saved) {
      saved = true;
      save.click();
    }
  }
}

save.addEventListener("click", () => {
  const a = document.createElement("a");
  a.href = "/bundle.zip";
  a.download = "还原文件.zip";
  document.body.appendChild(a);
  a.click();
  a.remove();
});

async function loop() {
  try {
    const found = await detector.detect(cam);
    const fresh = [];
    for (const code of found) {
      const text = (code.rawValue || "").trim();
      if (text && !seen.has(text)) {
        seen.add(text);
        fresh.push(text);
      }
    }
    const resp = fresh.length
      ? await fetch("/ingest", {method: "POST", body: fresh.join(String.fromCharCode(10))})
      : await fetch("/status");
    show(await resp.json());
  } catch (err) {
    msg.textContent = "识别中断：" + err;
  }
  if (!saved) setTimeout(loop, 80);
}

async function start() {
  if (!window.isSecureContext) {
    msg.textContent = "需要用 https 打开本页，手机才能调用摄像头。";
    return;
  }
  if (!("BarcodeDetector" in window)) {
    msg.textContent = "这个浏览器不能连续识别二维码。请换 Android 版 Chrome 打开，不要用微信里的浏览器。";
    return;
  }
  try {
    cam.srcObject = await navigator.mediaDevices.getUserMedia({
      video: {facingMode: "environment", width: {ideal: 1920}, height: {ideal: 1080}},
      audio: false
    });
  } catch (err) {
    msg.textContent = "没有拿到摄像头权限。请允许本页使用摄像头，然后刷新。";
    return;
  }
  detector = new BarcodeDetector({formats: ["qr_code"]});
  loop();
}
start();
</script>
</body>
</html>
"""


class PhoneSession:
    def __init__(self, out_dir: str, on_done=None):
        self.out_dir = out_dir
        self.on_done = on_done
        self.rx = qrrecv.Receiver()
        self.lock = threading.Lock()
        self.written = False
        self.files = []
        self.zip_bytes = b""
        self.error = ""
        self._printed = -1

    def ingest(self, text: str) -> dict:
        callback = False
        with self.lock:
            for line in text.splitlines():
                line = line.strip()
                if line:
                    self.rx.feed(line)
            self._report()
            callback = self._maybe_write()
            status = self._status()
        if callback and self.on_done:
            self.on_done()
        return status

    def snapshot(self) -> dict:
        with self.lock:
            return self._status()

    def bundle(self) -> bytes:
        with self.lock:
            return self.zip_bytes

    def _report(self):
        if not self.rx.streams:
            return
        st = self._best()
        if st.rank != self._printed and (st.rank % 10 == 0 or st.done):
            self._printed = st.rank
            print(f"进度 {st.rank}/{st.k}", flush=True)

    def _maybe_write(self) -> bool:
        if self.written or not self.rx.done:
            return False
        st = next(item for item in self.rx.streams.values() if item.done)
        os.makedirs(self.out_dir, exist_ok=True)
        try:
            qrrecv.write_files(st.container(), self.out_dir)
        except (ValueError, OSError) as exc:
            self.error = str(exc)
            return False
        files = []
        for dirpath, _, names in os.walk(self.out_dir):
            for name in names:
                full = os.path.join(dirpath, name)
                files.append(os.path.relpath(full, self.out_dir).replace("\\", "/"))
        self.files = sorted(files)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
            for rel in self.files:
                zf.write(os.path.join(self.out_dir, *rel.split("/")), rel)
        self.zip_bytes = buf.getvalue()
        self.written = True
        print(f"已还原到 {os.path.abspath(self.out_dir)}", flush=True)
        return True

    def _best(self):
        return max(self.rx.streams.values(), key=lambda item: item.rank)

    def _status(self) -> dict:
        if not self.rx.streams:
            return {"done": False, "rank": 0, "k": None, "files": [], "error": self.error}
        st = self._best()
        return {"done": self.written, "rank": st.rank, "k": st.k, "files": self.files, "error": self.error}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            self._send(200, "text/html; charset=utf-8", PAGE.encode("utf-8"))
        elif path == "/status":
            self._send(200, "application/json; charset=utf-8", self._dump(self.server.session.snapshot()))
        elif path == "/bundle.zip":
            data = self.server.session.bundle()
            if not data:
                self.send_error(404)
                return
            self._send(200, "application/zip", data, {"Content-Disposition": "attachment; filename=restored.zip"})
        else:
            self.send_error(404)

    def do_POST(self):
        if urlparse(self.path).path != "/ingest":
            self.send_error(404)
            return
        n = int(self.headers.get("Content-Length", "0") or 0)
        text = self.rfile.read(n).decode("utf-8", "replace")
        self._send(200, "application/json; charset=utf-8", self._dump(self.server.session.ingest(text)))

    def _dump(self, obj) -> bytes:
        return json.dumps(obj, ensure_ascii=False).encode("utf-8")

    def _send(self, code, content_type, data, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)


class Running:
    def __init__(self, httpd, thread, url):
        self.httpd, self.thread, self.url = httpd, thread, url

    def shutdown(self):
        self.httpd.shutdown()
        self.thread.join(timeout=5)
        self.httpd.server_close()


def serve(out_dir: str, host: str = "127.0.0.1", port: int = 0, cert: str | None = None, key: str | None = None,
          on_done=None) -> Running:
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.session = PhoneSession(out_dir, on_done)
    scheme = "http"
    if cert and key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        scheme = "https"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    bound_host, bound_port = httpd.server_address[:2]
    shown = "127.0.0.1" if bound_host in ("0.0.0.0", "::") else bound_host
    return Running(httpd, thread, f"{scheme}://{shown}:{bound_port}")


def _openssl() -> str:
    found = shutil.which("openssl")
    if found:
        return found
    for path in (r"D:\Git\usr\bin\openssl.exe", r"C:\Program Files\Git\usr\bin\openssl.exe"):
        if os.path.isfile(path):
            return path
    raise SystemExit("找不到 openssl，无法生成 https 证书")


def write_cert(directory: str, hosts) -> tuple[str, str]:
    os.makedirs(directory, exist_ok=True)
    cert, key = os.path.join(directory, "cert.pem"), os.path.join(directory, "key.pem")
    san = []
    for host in dict.fromkeys(hosts):
        san.append(("IP:" if _is_ip(host) else "DNS:") + host)
    subprocess.check_call(
        [_openssl(), "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30",
         "-keyout", key, "-out", cert, "-subj", "/CN=qr-transfer", "-addext", "subjectAltName=" + ",".join(san)],
        stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    return cert, key


def _is_ip(host: str) -> bool:
    try:
        parts = host.split(".")
        return len(parts) == 4 and all(part.isdigit() and 0 <= int(part) <= 255 for part in parts)
    except ValueError:
        return False


def lan_ips() -> list[str]:
    script = (
        "Get-NetIPAddress -AddressFamily IPv4 | "
        "Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' "
        "-and $_.InterfaceAlias -notlike '*WSL*' -and $_.InterfaceAlias -notlike '*VMware*' "
        "-and $_.InterfaceAlias -notlike '*Virtual*' -and $_.InterfaceAlias -notlike '*Loopback*' "
        "-and $_.InterfaceAlias -notlike '*蓝牙*' } | "
        "ForEach-Object { '{0}|{1}' -f $_.InterfaceAlias, $_.IPAddress }"
    )
    try:
        out = subprocess.check_output(["powershell", "-NoProfile", "-Command", script], text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    wifi, other = [], []
    for line in out.splitlines():
        if "|" not in line:
            continue
        alias, ip = line.split("|", 1)
        ip = ip.strip()
        if not _is_ip(ip):
            continue
        (wifi if "WLAN" in alias.upper() or "WI-FI" in alias.upper() or "WIFI" in alias.upper() else other).append(ip)
    return list(dict.fromkeys(wifi + other))


def allow_port(port: int):
    subprocess.run(
        ["netsh", "advfirewall", "firewall", "add", "rule", f"name=qr-transfer-{port}",
         "dir=in", "action=allow", "protocol=TCP", f"localport={port}"],
        capture_output=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description="手机扫码接收，凑齐后自动还原文件")
    ap.add_argument("-o", "--out", default=os.path.join("received", "live"), help="还原目录")
    ap.add_argument("--port", type=int, default=8443)
    ap.add_argument("--host", default="0.0.0.0")
    args = ap.parse_args(argv)

    ips = lan_ips()
    cert, key = write_cert(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".certs"),
                           ["localhost", "127.0.0.1", *ips])
    allow_port(args.port)
    if os.path.isdir(args.out):
        shutil.rmtree(args.out)

    def open_folder():
        if sys.platform == "win32":
            os.startfile(os.path.abspath(args.out))  # noqa: S606

    server = serve(args.out, args.host, args.port, cert, key, on_done=open_folder)
    urls = [f"https://{ip}:{args.port}" for ip in ips] or [server.url]
    print("手机和电脑连同一个 WiFi，用 Chrome 打开（不要用微信）：")
    for url in urls:
        print(" ", url)
    print("若提示连接不安全：高级 → 继续前往，然后允许摄像头。")
    print("还原目录：", os.path.abspath(args.out))
    print("播放端加上：--hint", urls[0])
    try:
        server.thread.join()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
