"""Windows reads text files as cp1252 unless told otherwise. Every text read/write in the project must
name its encoding (a missing one broke the label-tool test on Windows, 1 Dec 2026)."""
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
