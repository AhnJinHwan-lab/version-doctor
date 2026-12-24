"""python3 test_headroom.py. 진짜 headroom을 임시 폴더와 시험 포트에 깔아 고장 내고 고친다. 실제 프록시는 건드리지 않는다.
디스크 약 7GB를 잠깐 쓰고(uv 캐시에 있으면 거의 안 씀) 약 5분 걸린다."""
import json, os, signal, socket, subprocess, sys, tempfile, time
from pathlib import Path

TMP = tempfile.TemporaryDirectory(prefix="doctor-headroom-", dir=os.environ.get("DOCTOR_TEST_DIR"), ignore_cleanup_errors=True)
T = Path(TMP.name)
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    PORT = s.getsockname()[1]
os.environ |= {"VERSION_DOCTOR_STATE": str(T / "state"), "VERSION_DOCTOR_CONFIG": str(T / "config.json"), "UV_TOOL_DIR": str(T / "tools"),
               "UV_TOOL_BIN_DIR": str(T / "bin"), "HEADROOM_WORKSPACE_DIR": str(T / "ws")}
sys.path.insert(0, str(Path(__file__).parent))
import doctor as d

URL, NAME = f"http://127.0.0.1:{PORT}/health", "headroom-ai"
conf = {"imports": ["transformers", "onnxruntime"], "health": URL}
(T / "config.json").write_text(json.dumps({"python_envs": {}, "uv_tools": {NAME: conf}}))
d.STATE.mkdir()
t0 = time.time()
say = lambda *a: print(f"{time.time() - t0:5.0f}s", *a, flush=True)
pid = lambda: d.health(URL)["config"]["pid"]


def start():
    d.detach([d.venv_python(root), "-m", "headroom.cli", "proxy", "--port", PORT, "--workers", "1", "--mode", "token"],
             d.proxy_env(HEADROOM_WORKSPACE_DIR=str(T / "ws"), HEADROOM_BEACON="off", HEADROOM_TELEMETRY="off"))
    end = time.time() + 60
    while not d.health(URL) and time.time() < end:
        time.sleep(.3)


root = d.tool_root() / NAME
code, out = d.run(d.UV, "tool", "install", "--python", "3.12", "headroom-ai[all]==0.40.0", timeout=900)
assert code == 0, out
say("설치")
victim = next(root.rglob("site-packages/transformers/__init__.py"))
try:
    start()
    assert d.wait_ready(URL, 60), "처음부터 압축이 안 켜짐"
    assert not [i for i in d.check_tool(NAME, root, conf) if i["level"] == d.ERROR] and d.load_versions(f"tool-{NAME}")
    say("정상 상태 기록")
    victim.unlink()
    d.stop(pid()), start()
    time.sleep(8)
    i = d.check_tool(NAME, root, conf)[0]
    assert i["level"] == d.ERROR and i["auto"] == "headroom", i
    say("고장 감지:", i["detail"])
    broken = pid()

    other = subprocess.Popen([sys.executable, "-c", f"import socket,time; s=socket.create_connection(('127.0.0.1',{PORT})); time.sleep(60)"], start_new_session=True)
    time.sleep(.5)
    out = d.fix_headroom(NAME, root, conf)
    assert "미룸" in out and pid() == broken and (d.STATE / "deferred").exists(), out
    other.kill(), other.wait()
    say("다른 세션이 쓰면 미룸")

    out = d.fix_headroom(NAME, root, conf | {"imports": ["no_such_module"]})
    assert "아무것도 바꾸지 않음" in out and pid() == broken and not victim.exists() and d.failed_today(), out
    assert "how" in d.check_tool(NAME, root, conf)[0]  # 실패한 날에는 자동으로 다시 하지 않는다
    (d.STATE / "headroom-failed").unlink()
    say("후보가 나쁘면 그대로 둠")

    real_restart, calls = d.restart, []

    def flaky(*a):
        calls.append(1)
        if len(calls) == 1:
            d.stop(pid())
            return False
        return real_restart(*a)
    d.restart = flaky
    out = d.fix_headroom(NAME, root, conf)
    d.restart = real_restart
    assert "되돌림" in out and "켜짐" in out and not victim.exists() and d.health(URL), out
    (d.STATE / "headroom-failed").unlink()
    say("바꾼 뒤 실패하면 되돌리고 프록시는 켜 둠")

    d.stop(pid()), start()
    time.sleep(5)
    out = d.fix_headroom(NAME, root, conf)
    h = d.health(URL)
    assert "고침" in out and not d.dead(h) and h["config"]["mode"] == "token", out
    assert not [p for p in root.parent.glob(".*") if "doctor" in p.name], list(root.parent.iterdir())
    say("고침:", out)
finally:
    if d.health(URL):
        d.stop(pid())
print("ok")
