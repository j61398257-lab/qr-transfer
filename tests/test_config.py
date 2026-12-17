"""脚本顶部 FILES 里填的地址，不带命令行参数运行时就会被打包，生成网页和 GIF。"""
import pytest

import qrsend


def run(tmp_path, *args):
    out = tmp_path / "输出"
    qrsend.main(["--out", str(out), "--no-open", *args])
    return sorted(p.name for p in out.iterdir())


def test_files_in_script_are_used(tmp_path, monkeypatch):
    report = tmp_path / "报表.xlsx"
    report.write_bytes(b"PK\x03\x04" + b"\x01" * 3000)
    monkeypatch.setattr(qrsend, "FILES", [str(report)])
    names = run(tmp_path)
    assert len(names) == 2
    assert names[0].startswith("报表_") and names[0].endswith(".gif")
    assert names[1] == names[0][:-4] + ".html"


def test_command_line_paths_override_script(tmp_path, monkeypatch):
    a, b = tmp_path / "a.docx", tmp_path / "b.docx"
    a.write_bytes(b"a" * 10)
    b.write_bytes(b"b" * 10)
    monkeypatch.setattr(qrsend, "FILES", [str(a)])
    names = run(tmp_path, str(b), "--no-gif")
    assert len(names) == 1 and names[0].startswith("b_") and names[0].endswith(".html")


def test_folder_with_many_files_named_after_folder(tmp_path, monkeypatch):
    folder = tmp_path / "图纸 资料"
    folder.mkdir()
    for i in range(3):
        (folder / f"{i}.dwg").write_bytes(bytes([i]) * 100)
    monkeypatch.setattr(qrsend, "FILES", [str(folder)])
    (name,) = run(tmp_path, "--no-gif")
    assert name.startswith("图纸_资料等3个文件_")


def test_play_flag_uses_fullscreen(tmp_path, monkeypatch):
    report = tmp_path / "报表.xlsx"
    report.write_bytes(b"x" * 50)
    monkeypatch.setattr(qrsend, "FILES", [str(report)])
    played = {}

    def fake_play(container, layout, fps, start, hint="", note=""):
        played["files"] = [e["path"] for e, _ in qrsend.read_container(container)]
        return 0

    monkeypatch.setattr(qrsend, "play", fake_play)
    qrsend.main(["--play"])
    assert played["files"] == ["报表.xlsx"]


def test_no_files_gives_clear_message(monkeypatch):
    monkeypatch.setattr(qrsend, "FILES", [])
    with pytest.raises(SystemExit, match="FILES"):
        qrsend.main([])
