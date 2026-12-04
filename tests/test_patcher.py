"""Patches and pull requests: the generated code is safe and correct, and each PR holds exactly one adapter."""
import os
import pathlib
import subprocess
import sys

import pytest

from healer import patcher
from upstream import mock_maps

COMBO = [  # what the proxy saves for the demo's "combo" change
    {"target": "city", "source": "province", "transform": "identity", "factor": 1, "confidence": 0.9,
     "rationale": "renamed"},
    {"target": "lat", "source": "location.lat", "transform": "identity", "factor": 1, "confidence": 0.95,
     "rationale": "moved"},
    {"target": "lng", "source": "location.lng", "transform": "identity", "factor": 1, "confidence": 0.95,
     "rationale": "moved"},
    {"target": "distance_km", "source": "distance_m", "transform": "scale", "factor": 0.001, "confidence": 0.9,
     "rationale": "metres to km"},
]


def load(code: str):
    ns: dict = {}
    exec(compile(code, "<patch>", "exec"), ns)  # noqa: S102 - our own generated, checked code
    return next(v for k, v in ns.items() if k.startswith("normalize_"))


def test_generated_patch_actually_fixes_the_payload():
    fix = load(patcher.render(3, "GET /geocode", COMBO))
    good, bad = mock_maps.render("DXB-01", "none"), mock_maps.render("DXB-01", "combo")
    out = fix(bad)
    for k in ("city", "lat", "lng"):
        assert out[k] == good[k]
    assert out["distance_km"] == pytest.approx(good["distance_km"])


@pytest.mark.parametrize("evil", [
    "renamed\n    import os; os.system('echo PWNED')",
    "renamed\r\n    __import__('os').system('x')",
    "renamed\u2028    eval('1')",
    "x" * 5000,
])
def test_model_text_can_never_become_code(evil):
    code = patcher.render(1, "GET /geocode", [{**COMBO[0], "rationale": evil}])
    body = code.split("def normalize_", 1)[1].splitlines()
    assert len(body) == 5                                  # def, docstring, out = ..., one mapping, return
    assert "import" not in "".join(l.split("#")[0] for l in body)
    load(code)                                             # still valid Python


def test_a_patch_with_anything_but_mappings_is_refused():
    with pytest.raises(ValueError):
        patcher.check_generated("import os\n")
    with pytest.raises(ValueError):
        patcher.check_generated("def f(p):\n    return eval(p)\n")
    patcher.check_generated("def f(p):\n    out = dict(p)\n    out['a'] = round(float(p['b']) * 0.001, 6)\n"
                            "    return out\n")


def test_odd_endpoint_and_factor_values_stay_inert():
    code = patcher.render(1, 'GET /x"""\nimport os', [{**COMBO[3], "factor": "0.001"}])
    assert not any(l.lstrip().startswith("import") for l in code.splitlines())   # stays inside the docstring
    assert code.count('"""') == 4                          # module and function docstrings, nothing escaped
    load(code)


def test_patch_and_description_written(tmp_path, monkeypatch):
    monkeypatch.delenv("HEALER_PR_REPO", raising=False)
    monkeypatch.setenv("HEALER_PATCH_DIR", str(tmp_path / "p"))
    r = patcher.write_patch(4, "GET /geocode", COMBO)
    assert r["pr"] is None and pathlib.Path(r["file"]).parent == tmp_path / "p"
    md = (tmp_path / "p" / "adapter_4.md").read_text(encoding="utf-8")
    assert "| `distance_km` | `distance_m` | scale ×0.001 |" in md and "Review before merging" in md


# ------------------------------------------------------------------ pull requests, against a local "GitHub"
def git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def github(tmp_path, monkeypatch):
    """A bare repo plays GitHub, a clone plays HEALER_PR_WORKDIR, and a fake `gh` records the PR it was asked for."""
    origin, seed, work, binp = (tmp_path / n for n in ("origin.git", "seed", "work", "bin"))
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", str(origin), str(seed))
    (seed / "app.py").write_text("print('careem')\n", encoding="utf-8")
    git(seed, "add", ".")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "app")
    git(seed, "push", "origin", "HEAD:main")
    git(tmp_path, "clone", str(origin), str(work))
    binp.mkdir()
    gh = binp / "gh"
    script = (f"#!{sys.executable}\nimport json,sys,pathlib\n"
              f"pathlib.Path({str(tmp_path / 'gh.json')!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
              "print('https://github.com/acme/careem-backend/pull/7')\n")
    gh.write_text(script, encoding="utf-8")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binp}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HEALER_PR_REPO", "acme/careem-backend")
    monkeypatch.setenv("HEALER_PR_WORKDIR", str(work))
    monkeypatch.setenv("HEALER_PATCH_DIR", str(tmp_path / "patches"))
    return origin, tmp_path


@pytest.mark.skipif(os.name == "nt", reason="the fake gh is a script; Windows only runs .exe from subprocess")
def test_each_pr_holds_exactly_one_adapter(github):
    import json
    origin, tmp = github
    r1 = patcher.write_patch(1, "GET /geocode", COMBO[:1])
    r2 = patcher.write_patch(2, "GET /geocode", COMBO)
    assert r1["pr"] == r2["pr"] == "https://github.com/acme/careem-backend/pull/7", (r1, r2)
    branches = git(origin, "branch", "--format=%(refname:short)").split()
    b2 = next(b for b in branches if b.startswith("living-api/adapter-2-"))
    files = git(origin, "ls-tree", "-r", "--name-only", b2).split()
    assert sorted(files) == ["adapters/adapter_2.py", "app.py"]            # not adapter_1: based on main
    assert "adapter_1" not in git(origin, "ls-tree", "-r", "--name-only", "main")
    args = json.loads((tmp / "gh.json").read_text(encoding="utf-8"))
    assert args[:2] == ["pr", "create"] and args[args.index("--base") + 1] == "main"
    assert args[args.index("--head") + 1] == b2
    assert "Review before merging" in args[args.index("--body") + 1]


def test_pr_problems_are_reported_not_raised(tmp_path, monkeypatch):
    monkeypatch.setenv("HEALER_PATCH_DIR", str(tmp_path / "p"))
    monkeypatch.setenv("HEALER_PR_REPO", "acme/careem-backend")
    monkeypatch.setenv("HEALER_PR_WORKDIR", str(tmp_path / "not-a-clone"))
    r = patcher.write_patch(5, "GET /geocode", COMBO[:1])
    assert r["pr"] is None and "not a git clone" in r["pr_error"]
