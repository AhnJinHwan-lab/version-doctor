"""python3 test_doctor.py. 임시 폴더에서만 돈다. 처음 한 번은 작은 패키지를 내려받는다."""
import contextlib, http.server, io, json, os, subprocess, sys, tempfile, threading, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TMP = tempfile.TemporaryDirectory(prefix="doctor-test-")
T = Path(TMP.name)
os.environ |= {"VERSION_DOCTOR_STATE": str(T / "state"), "VERSION_DOCTOR_CONFIG": str(T / "config.json"),
               "UV_TOOL_DIR": str(T / "tools"), "UV_TOOL_BIN_DIR": str(T / "bin"), "PIP_CONFIG_FILE": os.devnull, "UV_LINK_MODE": "copy"}  # 하드링크면 시험이 uv 캐시를 망가뜨릴 수 있다
WIN = os.name == "nt"
os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)
sys.path.insert(0, str(Path(__file__).parent))
import doctor as d


def sh(*a):
    subprocess.run([str(x) for x in a], check=True, capture_output=True)


def quiet(fn, *a):
    buf, code = io.StringIO(), None
    with contextlib.redirect_stdout(buf):
        try:
            code = fn(*a)
        except SystemExit as e:
            code = str(e)
    return code, buf.getvalue()


def test_python():
    """이번 사고 재현: pandas 2.0.3 이 있는 환경에서 numpy 가 2 로 올라감"""
    py = d.venv_python(T / "venv")
    sh(d.UV, "venv", "--seed", "--python", "3.10", T / "venv")
    sh(d.UV, "pip", "install", "--python", py, "numpy==1.26.4", "pandas==2.0.3")
    work = T / "research"
    work.mkdir()
    (work / "exp.py").write_text("import pandas as pd, os, helper\ntry:\n    import nope1\nexcept ImportError: pass\ndef f():\n    import nope2\nraise SystemExit('실행되면 안 됨')\n")
    (work / "helper.py").write_text("")
    env = {"python": str(py), "files": [f"{work}/*.py"], "extra": []}
    (T / "config.json").write_text(json.dumps({"python_envs": {"t": env}, "uv_tools": {}, "services": {}, "project_dir": str(T)}))
    assert d.wanted(env) == {"pandas": (True, set()), "nope2": (False, set())}, d.wanted(env)
    first = d.check_env("t", env)
    assert not [i for i in first if i["level"] == d.ERROR] and d.good_file("t").exists(), first
    sh(d.UV, "pip", "install", "--python", py, "--no-deps", "numpy==2.2.6")
    before = d.versions(py)
    bad = next(i for i in d.check_env("t", env) if i["level"] == d.ERROR)
    assert bad["suggest"] == ["numpy==1.26.4"] and "auto" not in bad, bad
    assert json.loads(d.good_file("t").read_text())["numpy"] == "1.26.4"  # 고장 난 상태를 정상으로 적지 않는다
    assert quiet(d.try_fix, "t", ["numpy==1.26.4"])[0] is True
    assert quiet(d.try_fix, "t", ["numpy==2.1.0"])[0] is False
    assert "동의" in quiet(d.apply, "t", ["numpy==1.26.4"], False)[0]
    p = subprocess.Popen([py, "-c", "import time; time.sleep(60)"], cwd=work)  # 도는 실험
    time.sleep(.3)
    assert WIN or "도는 프로그램" in quiet(d.apply, "t", ["numpy==1.26.4"], True)[0]
    p.kill(), p.wait()
    assert d.versions(py) == before  # 여기까지 아무것도 안 바뀜
    code, out = quiet(d.apply, "t", ["numpy==2.1.0", "six==1.15.0"], True)  # 안 고쳐지는 수정
    assert code is False and "원래 버전으로" in out and d.versions(py) == before, out
    code, out = quiet(d.apply, "t", ["numpy==1.26.4"], True)
    assert code is True and d.versions(py)["numpy"] == "1.26.4", out


def test_tool():
    sh(d.UV, "tool", "install", "pycowsay==0.0.0.2")
    root = d.tool_root() / "pycowsay"
    assert d.check_tool("pycowsay", root, {}) == []
    main = next(root.rglob("site-packages/pycowsay/main.py"))
    main.unlink()
    i, = d.check_tool("pycowsay", root, {})
    assert i["level"] == d.ERROR and i["auto"] == "tool", i
    assert "how" in d.check_tool("pycowsay", root, {"ask": "x"})[0]
    p = subprocess.Popen([d.venv_python(root), "-c", "import time; time.sleep(60)"])
    time.sleep(.3)
    assert "auto" not in d.check_tool("pycowsay", root, {})[0]
    assert "건드리지 않음" in d.fix_tool("pycowsay", root, {})
    p.kill(), p.wait()
    out = d.fix_tool("pycowsay", root, {"imports": ["no_such_module"]})  # 다시 깔아도 안 되면 원래대로
    assert "되돌림" in out and not next(root.rglob("site-packages/pycowsay/main.py"), None), out
    out = d.fix_tool("pycowsay", root, {})
    assert out == "다시 깔아서 고침" and d.tool_broken("pycowsay", root, {}) is None, out
    if not WIN:  # 파이썬 링크가 끊긴 프로그램
        link = root / "bin/python"
        link.unlink(), link.symlink_to("/nonexistent/python3")
        out = d.fix_tool("pycowsay", root, {})
        assert "고침" in out and d.tool_broken("pycowsay", root, {}) is None, out
    assert not list(root.parent.glob(".*doctor-backup"))


def test_health():
    state = {"enabled": True, "ready": False, "status": "degraded"}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200), self.end_headers(), self.wfile.write(json.dumps({"checks": {"kompress": state}}).encode())

        def log_message(self, *a): pass
    s = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{s.server_port}/"
    assert "꺼져" in d.kompress(url, wait=0)
    state["ready"] = True
    assert d.kompress(url, wait=0) is None
    s.shutdown()
    s.server_close()
    assert d.kompress(url, wait=0) is None  # 꺼진 것은 오류가 아니다


def test_claude():
    old, d.CLAUDE = d.CLAUDE, T / "claude"
    try:
        (d.CLAUDE / "skills").mkdir(parents=True)
        (d.CLAUDE / "skills/gone").symlink_to(T / "nowhere", target_is_directory=True)
        (d.CLAUDE / "settings.json").write_text(json.dumps({"hooks": {"X": [{"hooks": [{"command": f"python3 {T}/no.py"}, {"command": "jq -r '.a | b'"}, {"command": "no-such-cmd x"}]}]}}))
        assert any(i["name"] == "gone" and i["level"] == d.ERROR for i in d.check_skills())
        why = [i["detail"] for i in d.check_hooks(T)]
        assert len(why) == 2 and any("no.py" in w for w in why) and any("no-such-cmd" in w for w in why), why
    finally:
        d.CLAUDE = old
    rows = d.parse_mcp("Checking\n\na b: https://x/mcp - ✔ Connected\nc: https://x - ! Needs authentication\nd: https://x - ✗ Failed to connect\nf: /bin/y - ⏸ Pending approval\ne: /bin/x serve - ✗ Failed to connect")
    assert [(i["name"], i["level"]) for i in rows] == [("d", d.WARN), ("e", d.ERROR)], rows


def test_notify():
    d.STATE.mkdir(parents=True, exist_ok=True)
    (d.STATE / "pending-daily").write_text("오류 1개", encoding="utf-8")
    assert "오류 1개" in quiet(d.notify)[1] and quiet(d.notify)[1] == ""


def test_watch():
    """꺼진 압축은 한 번만 확인을 맡기고, 미뤄 둔 것은 다른 세션이 끝나야 다시 확인한다"""
    calls, state = [], {"others": [1]}
    keep = d.spawn, d.health, d.other_clients, d.config
    off = {"checks": {"kompress": {"enabled": True, "ready": False}}}
    d.spawn, d.health, d.other_clients, d.config = calls.append, lambda *a: off, lambda u: state["others"], lambda: {"uv_tools": {"h": {"health": "http://x:1/"}}}
    try:
        d.watch(), d.watch()
        assert calls == ["background-headroom"], calls
        (d.STATE / "deferred").touch()
        d.watch()
        assert len(calls) == 1
        state["others"] = []
        d.watch()
        assert len(calls) == 2 and not (d.STATE / "deferred").exists()
        d.health = lambda *a: None
        d.watch()
        assert len(calls) == 2  # 프록시가 꺼진 것은 고장이 아니다
    finally:
        d.spawn, d.health, d.other_clients, d.config = keep


def test_review():
    """검토에서 재현된 문제들"""
    py, site, w = d.venv_python(T / "v2"), None, T / "w2"
    w.mkdir()
    sh(d.UV, "venv", "--seed", "--python", "3.10", T / "v2")
    sh(d.UV, "pip", "install", "--python", py, "six==1.16.0")
    di = next((T / "v2").rglob("six-*.dist-info"))
    (di.parent / "mymod.py").write_text("x = 1\n")
    env = {"python": str(py), "files": [f"{w}/*.py"], "extra": []}
    (w / "a.py").write_text("from mymod import gone\n")
    assert "gone" in d.imports(str(py), d.wanted(env))["mymod"][1]  # 사라진 이름
    assert d.compare({"m": (d.ERROR, "")}, {"m": (d.WARN, "")})[0] == []  # 멈춤은 고쳐진 것이 아니다
    if not WIN:
        p = subprocess.Popen([py, "-c", "import time; time.sleep(30)"], cwd="/")  # 다른 폴더의 실험
        time.sleep(.3)
        assert d.experiments(env)
        p.kill(), p.wait()
    # 다시 내려받을 수 없는 버전도 되돌린다
    m, rec = di / "METADATA", di / "RECORD"
    m.write_text(m.read_text(encoding="utf-8").replace("Version: 1.16.0", "Version: 1.16.0+cpu"), encoding="utf-8")
    rec.write_text(rec.read_text(encoding="utf-8").replace("six-1.16.0.dist", "six-1.16.0+cpu.dist"), encoding="utf-8")
    di.rename(di.with_name("six-1.16.0+cpu.dist-info"))
    keep, d.pick_env = d.pick_env, lambda n: env
    try:
        out = quiet(d.apply, "x", ["six==1.15.0"], True)[1]
    finally:
        d.pick_env = keep
    assert "원래 버전으로" in out and d.versions(py)["six"] == "1.16.0+cpu", out
    old, d.CLAUDE = d.CLAUDE, T / "claude2"
    try:
        d.CLAUDE.mkdir()
        (T / "h.sh").write_text("true\n"), (T / "h.sh").chmod(0o755)
        cmds = ["cd /tmp && ls", "FOO=1 python3 -V"] + ([] if WIN else ['"$CLAUDE_PROJECT_DIR"/h.sh'])
        (d.CLAUDE / "settings.json").write_text(json.dumps({"hooks": {"X": [{"hooks": [{"command": c} for c in cmds]}]}}))
        assert d.check_hooks(T) == []
    finally:
        d.CLAUDE = old


tests = [test_python, test_tool, test_health, test_notify]
test_claude()  # 전역 경로를 잠깐 바꾸므로 먼저 혼자 돈다
with ThreadPoolExecutor(4) as ex:  # redirect_stdout 은 test_python 과 test_notify 가 겹치면 섞이므로 notify 는 따로
    for f in [ex.submit(t) for t in tests[:3]]:
        f.result()
test_notify()
test_watch()
test_review()
print("ok")
