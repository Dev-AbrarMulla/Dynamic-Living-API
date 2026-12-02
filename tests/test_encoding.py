"""Windows reads text files as cp1252 unless told otherwise. Every text read/write in the project must
name its encoding (a missing one broke the label-tool test on Windows, 1 Dec 2026)."""
import os
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent
CALL = re.compile(r"\b(read_text|write_text|open)\(")


def test_every_text_read_and_write_names_its_encoding():
    bad = []
    for f in ROOT.rglob("*.py"):
        if any(part in (".venv", "venv", "__pycache__") for part in f.parts):
            continue
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if CALL.search(line) and "encoding=" not in line and not re.search(r"['\"][rw]b['\"]", line) \
                    and "re.compile" not in line and "urlopen" not in line:
                bad.append(f"{f.relative_to(ROOT)}:{n}: {line.strip()}")
    assert not bad, "missing encoding=:\n" + "\n".join(bad)


def test_dotenv_loader_fills_only_unset_values(tmp_path, monkeypatch):
    from healer import settings
    f = tmp_path / ".env"
    f.write_text('# comment\nHEALER_T1="from-file"  # note\nHEALER_T2=from-file\nexport HEALER_T3=x\n\n', encoding="utf-8")
    monkeypatch.delenv("HEALER_NO_DOTENV", raising=False)
    monkeypatch.setenv("HEALER_T2", "typed")
    for k in ("HEALER_T1", "HEALER_T3"):
        monkeypatch.delenv(k, raising=False)
    loaded = settings.load(f)
    assert os.environ["HEALER_T1"] == "from-file" and os.environ["HEALER_T2"] == "typed"
    assert os.environ["HEALER_T3"] == "x" and sorted(loaded) == ["HEALER_T1", "HEALER_T3"]
    for k in ("HEALER_T1", "HEALER_T3"):
        monkeypatch.delenv(k)


def test_tests_never_read_the_real_env_file():
    assert os.environ.get("HEALER_NO_DOTENV") == "1"
