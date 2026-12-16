"""脚本顶部 FILES 里填的地址，不带命令行参数运行时就会被打包播放。"""
import pytest

import qrsend


def test_files_in_script_are_used(tmp_path, monkeypatch):
    report = tmp_path / "报表.xlsx"
    report.write_bytes(b"PK\x03\x04" + b"\x01" * 3000)
    monkeypatch.setattr(qrsend, "FILES", [str(report)])
    played = {}

    def fake_play(container, layout, fps, start, hint="", note=""):
        played["files"] = [e["path"] for e, _ in qrsend.read_container(container)]
        played["fps"] = fps
        return 0

    monkeypatch.setattr(qrsend, "play", fake_play)
    qrsend.main([])
    assert played == {"files": ["报表.xlsx"], "fps": qrsend.FPS}


def test_command_line_paths_override_script(tmp_path, monkeypatch):
    a, b = tmp_path / "a.docx", tmp_path / "b.docx"
    a.write_bytes(b"a" * 10)
    b.write_bytes(b"b" * 10)
    monkeypatch.setattr(qrsend, "FILES", [str(a)])
    played = {}
    monkeypatch.setattr(qrsend, "play",
                        lambda c, *args: played.setdefault("files", [e["path"] for e, _ in qrsend.read_container(c)]))
    qrsend.main([str(b)])
    assert played["files"] == ["b.docx"]


def test_no_files_gives_clear_message(monkeypatch):
    monkeypatch.setattr(qrsend, "FILES", [])
    with pytest.raises(SystemExit, match="FILES"):
        qrsend.main([])
