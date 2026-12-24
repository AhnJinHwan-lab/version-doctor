#!/usr/bin/env python3
"""설치된 것끼리 버전이 안 맞아 실제로 실패하는 것을 찾고 고친다.
사용법: doctor.py check                              점검만 한다. 아무것도 바꾸지 않는다
        doctor.py fix                                묻지 않아도 되는 것(쓰이지 않는 uv 프로그램, 백업이 있는 스킬·플러그인, 꺼진 headroom 압축)만 고친다
        doctor.py try <환경> <패키지==버전>...        임시 폴더에서 해결책을 시험한다
        doctor.py apply <환경> <패키지==버전>... --user-approved   사용자가 동의한 뒤에만
        doctor.py hook | notify                      세션 시작 훅 | 메시지 훅"""
import ast, contextlib, datetime, glob, importlib.util, json, os, re, shlex, shutil, signal, socket, subprocess, sys, tempfile, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOME = Path.home()
CLAUDE = Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude")
STATE = Path(os.environ.get("VERSION_DOCTOR_STATE") or CLAUDE / "version-doctor")
CONFIG = Path(os.environ.get("VERSION_DOCTOR_CONFIG") or Path(__file__).with_name("config.json"))
EXAMPLE = Path(__file__).with_name("config.example.json")
WINDOWS = os.name == "nt"
UPDATER = CLAUDE / "skills" / "skill-updater" / "update.py"
UV = shutil.which("uv") or str(HOME / ".local/bin" / ("uv.exe" if WINDOWS else "uv"))
ERROR, WARN = "오류", "주의"
# 도는 실험을 방해하지 않게 코어 하나씩만 쓰고 GPU는 보지 않는다
QUIET = {"OMP_NUM_THREADS": "1", "CUDA_VISIBLE_DEVICES": "", "MPLBACKEND": "Agg", "TF_CPP_MIN_LOG_LEVEL": "3", "PYTHONDONTWRITEBYTECODE": "1"}
VERSIONS = """import importlib.metadata as m, json
out = {}
for d in m.distributions():
    n = (d.metadata["Name"] or "").lower().replace("_", "-")
    if n and n not in out: out[n] = None if d.read_text("direct_url.json") else d.version
print(json.dumps(out))"""


def config():
    c = json.loads((CONFIG if CONFIG.exists() else EXAMPLE).read_text(encoding="utf-8").replace('"~/', f'"{HOME.as_posix()}/'))
    for env in c["python_envs"].values():
        env["python"] = env.get("python") or sys.executable
    return c


def run(*args, timeout=60, env=None, cwd="/"):
    """(끝난 코드, 출력). 시간이 넘으면 코드가 None"""
    try:
        p = subprocess.run([str(a) for a in args], capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                           timeout=timeout, cwd=cwd, env=os.environ | {"PYTHONUTF8": "1"} | (env or {}))
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return None, f"{timeout}초 안에 끝나지 않음"
    except OSError as e:
        return 127, str(e)


def pmap(fn, items):
    with ThreadPoolExecutor(4) as ex:
        return list(ex.map(fn, items))


def detach(args, env=None, log=subprocess.DEVNULL):
    """이 프로그램이 끝나도 계속 도는 프로세스"""
    extra = {"creationflags": 0x08000000 | 0x00000200} if WINDOWS else {"start_new_session": True}  # 창 없이, 따로
    return subprocess.Popen([str(a) for a in args], stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=HOME, env=env, **extra)


def procs():
    """{번호: (부모 번호, 명령 단어들, 작업 폴더)}. 윈도우에서는 작업 폴더를 알 수 없어 None"""
    out = {}
    if WINDOWS:
        code, text = run("powershell", "-NoProfile", "-Command", "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                         "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,CommandLine | ConvertTo-Json -Compress")
        if code:
            raise RuntimeError(f"프로세스 목록을 못 읽음: {text[-200:]}")  # 모르면 바꾸지 않는다
        for p in json.loads(text):
            words = [w.strip('"').replace("\\", "/") for w in re.findall(r'"[^"]*"|\S+', p["CommandLine"] or "")]
            out[p["ProcessId"]] = (p["ParentProcessId"], words, None)
        return out
    for p in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError, IndexError, ValueError):
            words = (p / "cmdline").read_bytes().decode(errors="replace").split("\0")[:-1]
            out[int(p.name)] = (int((p / "stat").read_text().rpartition(")")[2].split()[1]), words, Path(os.readlink(p / "cwd")))
    return out


def venv_python(root):
    return root / "Scripts" / "python.exe" if WINDOWS else root / "bin" / "python"


def issue(level, area, name, detail, **fix):
    return {"level": level, "area": area, "name": name, "detail": detail.strip()[-300:], **fix}


# ---- 파이썬 환경 ----

def wanted(env):
    """{모듈: (꼭 필요한가, 가져오는 이름들)}. 연구 파일을 실행하지 않고 import 문만 읽는다. ImportError에 대비한 것은 없어도 되는 것이라 뺀다."""
    out = {m: (True, set()) for m in env.get("extra", [])}
    for f in (Path(p) for g in env["files"] for p in glob.glob(g)):
        local = {p.stem for p in f.parent.glob("*.py")} | set(sys.stdlib_module_names)

        def visit(node, top):
            for n in ast.iter_child_nodes(node):
                mods = [(a.name, ()) for a in n.names] if isinstance(n, ast.Import) else [(n.module, [a.name for a in n.names if a.name != "*"])] if isinstance(n, ast.ImportFrom) and not n.level else []
                for m, names in mods:
                    if m.split(".")[0] not in local:
                        need, old = out.get(m, (False, set()))
                        out[m] = (need or top, old | set(names))
                caught = " ".join(ast.unparse(h.type) for h in n.handlers if h.type) if isinstance(n, ast.Try) else ""
                if "ImportError" not in caught and "ModuleNotFoundError" not in caught:
                    visit(n, top and not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.Try)))
        with contextlib.suppress(SyntaxError):
            visit(ast.parse(f.read_bytes()), True)
    return out


def imports(python, modules, overlay=None):
    """{모듈: (수준, 이유)}. 실패한 것만"""
    def one(m):
        need, names = modules[m]
        test = f"import {m}" + (f"\nfrom {m} import {', '.join(sorted(names))}" if names else "")
        code, out = run(python, "-W", "ignore", "-c", test, env=QUIET | ({"PYTHONPATH": str(overlay)} if overlay else {}))
        if code == 0:
            return m, None
        last = out.splitlines()[-1] if out else f"종료 코드 {code}"
        absent = last == f"ModuleNotFoundError: No module named '{m.split('.')[0]}'"
        return m, (WARN if code is None or (absent and not need) else ERROR, last)
    return {m: r for m, r in pmap(one, modules) if r}


def versions(python):
    code, out = run(python, "-c", VERSIONS)
    return json.loads(out.splitlines()[-1]) if code == 0 else {}


def good_file(name):
    return STATE / "good" / f"{name}.json"


def save_versions(name, now):
    if now:
        good_file(name).parent.mkdir(parents=True, exist_ok=True)
        good_file(name).write_text(json.dumps(now, indent=1), encoding="utf-8")


def load_versions(name):
    try:
        return json.loads(good_file(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def check_env(name, env):
    bad, now = imports(env["python"], wanted(env)), versions(env["python"])
    out = []
    errors = [m for m, (level, _) in bad.items() if level == ERROR]
    if errors:
        # 마지막 정상 때와 달라진 패키지가 1순위 용의자다
        suggest = [f"{p}=={v}" for p, v in load_versions(name).items() if v and now.get(p) != v]
        out.append(issue(ERROR, "파이썬", name, "; ".join(f"{m}: {bad[m][1][:110]}" for m in errors[:3]) + (f" 외 {len(errors) - 3}개" if len(errors) > 3 else ""),
                         failed=errors, suggest=suggest, how="try 로 시험한 뒤 사용자에게 묻기"))
    else:
        save_versions(name, now)
    out += [issue(WARN, "파이썬", f"{name}: {m}", why) for m, (level, why) in bad.items() if level == WARN]
    code, text = run(env["python"], "-m", "pip", "check")
    if code:
        out += [issue(WARN, "버전 표기", name, line) for line in text.splitlines() if "requirement" in line or "requires" in line]
    return out


# ---- uv 프로그램 ----

def tool_root():
    return Path(run(UV, "tool", "dir")[1].splitlines()[-1])


def entrypoints(root):
    return re.findall(r'install-path = "([^"]+)"', (root / "uv-receipt.toml").read_text(encoding="utf-8"))


def in_use(root):
    """이 폴더의 파이썬이나 명령으로 도는 프로세스 번호"""
    here = root.as_posix() + "/"
    return [pid for pid, (_, words, _) in procs().items() if any(w.startswith(here) for w in words[:2])]


def tool_broken(name, root, conf, strict=False):
    """실패 이유. 멀쩡하면 None. strict 면 시간 초과도 실패다 (고친 뒤 확인할 때)"""
    try:
        paths = entrypoints(root)
    except OSError as e:
        return str(e)
    for p in paths:
        code, out = run(p, "--help")
        if code in (126, 127) or (code or 0) < 0 or (strict and code is None) or (code and "Traceback" in out):
            return f"{Path(p).name}: {out.splitlines()[-1] if out else code}"
    bad = imports(venv_python(root), {m: (True, set()) for m in conf.get("imports", [])})
    return next((f"{m}: {why}" for m, (level, why) in bad.items() if strict or level == ERROR), None)


def check_tool(name, root, conf):
    why, out, auto = tool_broken(name, root, conf), [], None
    if conf.get("health"):
        dead = kompress(conf["health"])
        why, auto = dead or why, dead and "headroom"
    if why:
        ask = conf.get("ask") or (not auto and in_use(root) and "지금 쓰이고 있어서 다시 깔면 세션이 끊길 수 있음")
        if auto and failed_today():
            ask = "오늘 자동 수리에 실패함. 원인을 보고 묻기"
        try:
            install_args(root)
        except (RuntimeError, OSError) as e:
            ask = ask or f"설치 기록이 없어 다시 깔 수 없음 ({e})"
        out.append(issue(ERROR, "프로그램", name, why, **({"how": f"먼저 묻기: {ask}"} if ask else {"auto": auto or "tool"})))
    else:
        save_versions(f"tool-{name}", versions(venv_python(root)))
    code, text = run(UV, "pip", "check", "--python", venv_python(root))
    if code:
        out += [issue(WARN, "버전 표기", name, line) for line in text.splitlines() if "requires" in line]
    return out


def health(url, timeout=5):
    try:
        return json.load(urllib.request.urlopen(url, timeout=timeout))
    except (OSError, ValueError):
        return None


def dead(h):
    """프록시는 켜져 있는데 압축 모델만 꺼져 있으면 True. 프록시가 꺼진 것은 버전 오류가 아니다"""
    k = ((h or {}).get("checks") or {}).get("kompress") or {}
    return bool(k.get("enabled") and not k.get("ready"))


def kompress(url, wait=30):
    """막 켜져서 불러오는 중일 수 있으니 기다려 본다."""
    end = time.time() + wait
    while dead(health(url)):
        if time.time() > end:
            return "압축(Kompress)이 꺼져 있음"
        time.sleep(2)


# ---- 스킬, 플러그인, 훅, MCP ----

def updater():
    if not UPDATER.exists():
        return None
    spec = importlib.util.spec_from_file_location("skill_updater", UPDATER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def check_skills():
    up, out = updater(), []
    applied = (json.loads(up.STATE.read_text(encoding="utf-8")).get("applied", {}) if up and up.STATE.exists() else {})
    for d in sorted((CLAUDE / "skills").glob("[!.]*")):
        fix = {"auto": "rollback"} if d.name in applied else {"how": "원인을 보고 묻기"}
        if d.name == "synced":
            continue
        if not d.exists():
            out.append(issue(ERROR, "스킬", d.name, f"끊어진 링크: {os.readlink(d)}", **fix))
        elif d.is_dir():
            for why in up.problems(d) if up else [] if (d / "SKILL.md").exists() else ["SKILL.md: 없음"]:
                bad = why.startswith("SKILL.md")
                out.append(issue(ERROR if bad else WARN, "스킬", d.name, why, **(fix if bad else {})))
    exe = shutil.which("claude")
    if exe:
        code, text = run(exe, "plugin", "list", "--json")
        try:
            rows = json.loads(text[text.index("["):])
        except ValueError:
            return out + [issue(WARN, "플러그인", "목록", text or f"종료 코드 {code}")]
        for p in rows:
            gone = p.get("installPath") and not Path(p["installPath"]).exists()
            if p.get("enabled") and (p.get("errors") or gone):
                out.append(issue(ERROR, "플러그인", p["id"], str(p.get("errors") or "설치 폴더가 없음"),
                                 **({"auto": "rollback"} if p["id"] in applied else {"how": "원인을 보고 묻기"})))
    return out


def check_hooks(project):
    out = []
    for f in (CLAUDE / "settings.json", project / ".claude/settings.json", project / ".claude/settings.local.json"):
        if not f.exists():
            continue
        try:
            hooks = json.loads(f.read_text(encoding="utf-8")).get("hooks") or {}
        except ValueError as e:
            out.append(issue(ERROR, "훅", str(f), f"읽을 수 없음: {e}", how="원인을 보고 묻기"))
            continue
        for h in [h for groups in hooks.values() for g in groups for h in g.get("hooks", []) if h.get("command")]:
            try:
                words = shlex.split(h["command"].replace("$HOME", HOME.as_posix()).replace("$CLAUDE_PROJECT_DIR", project.as_posix()), posix=not WINDOWS) if not h.get("args") else [h["command"], *h["args"]]
            except ValueError:
                continue
            words = [os.path.expanduser(os.path.expandvars(w.strip('"'))) for w in words]
            shell = re.search(r"[|;&(){}$]|^\w+=", words[0]) or words[0] in ("cd", "source", ".", "export", "if", "for", "while", "test", "[", "[[", "true", "exec", "eval")
            why = None if shell or shutil.which(words[0]) else f"명령이 없음: {words[0]}"
            for w in words:
                if re.fullmatch(r"(/|[A-Za-z]:[/\\])[^|;&]*\.(py|sh|js|mjs|cjs)", w):
                    if not Path(w).exists():
                        why = f"파일이 없음: {w}"
                    elif w.endswith(".py"):
                        try:
                            ast.parse(Path(w).read_bytes())
                        except SyntaxError as e:
                            why = f"{w}: {e}"
                    elif w.endswith(".sh") and not WINDOWS:
                        code, text = run("bash", "-n", w)
                        why = text if code else why
            if why:
                out.append(issue(ERROR, "훅", f.name, why, how="원인을 보고 묻기"))
    return out


def parse_mcp(text):
    out = []
    for m in re.finditer(r"^(.+?): (.+) - (.+)$", text, re.M):
        name, target, status = m.groups()
        if "Failed" not in status:  # 로그인·승인을 기다리는 것은 고장이 아니다
            continue
        cloud = target.startswith("http")  # 인터넷 서버는 이 컴퓨터의 버전 문제가 아니다
        out.append(issue(WARN if cloud else ERROR, "MCP", name, status, **({} if cloud else {"how": "원인을 보고 묻기"})))
    return out


def check_mcp(project):
    exe = shutil.which("claude")
    if not exe:
        return []
    code, text = run(exe, "mcp", "list", timeout=90, cwd=project)
    return parse_mcp(text) if code == 0 else [issue(WARN, "MCP", "목록", text or f"종료 코드 {code}")]


# ---- 대시보드 ----

def check_service(name, port):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/_stcore/health", timeout=5).close()
    except OSError as e:
        return [issue(ERROR, "대시보드", name, f"응답 없음: {e}", how="사용자가 직접 재시작")]
    if not shutil.which("systemctl"):
        return []  # 언제 켜졌는지 알 수 없다
    pid = run("systemctl", "show", name, "-p", "MainPID", "--value")[1]
    age = run("ps", "-o", "etimes=", "-p", pid)[1]
    site = run("/usr/bin/python3", "-c", "import site; print(site.getusersitepackages())")[1]
    if age.isdigit():
        new = [d.name.split("-")[0] for d in Path(site).glob("*.dist-info") if d.stat().st_mtime > time.time() - int(age)]
        if new:
            return [issue(WARN, "대시보드", name, f"켜진 뒤 바뀐 패키지가 있어 재시작 필요: {', '.join(new[:5])}")]
    return []


# ---- 점검과 보고 ----

def check():
    c = config()
    project, jobs = Path(c.get("project_dir") or HOME), []
    jobs += [("파이썬 " + n, lambda n=n, e=e: check_env(n, e)) for n, e in c["python_envs"].items()]
    tools = sorted(d for d in tool_root().glob("[!.]*") if d.is_dir()) if run(UV, "--version")[0] == 0 else []
    jobs += [("프로그램 " + d.name, lambda d=d: check_tool(d.name, d, c["uv_tools"].get(d.name, {}))) for d in tools]
    jobs += [("스킬", check_skills), ("훅", lambda: check_hooks(project)), ("MCP", lambda: check_mcp(project))]
    jobs += [("대시보드 " + n, lambda n=n, p=p: check_service(n, p)) for n, p in c.get("services", {}).items()]

    def safe(job):
        try:
            return job[1]()
        except Exception as e:  # 하나가 죽어도 나머지는 점검한다
            return [issue(ERROR, "점검 실패", job[0], f"{type(e).__name__}: {e}", how="doctor.py 를 고치기")]
    found = [i for r in pmap(safe, jobs) for i in r]
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / "last.json").write_text(json.dumps({"time": f"{datetime.datetime.now():%F %T}", "issues": found}, ensure_ascii=False, indent=1), encoding="utf-8")
    return found


def report(found):
    lines = []
    for level in (ERROR, WARN):
        rows = [i for i in found if i["level"] == level]
        lines.append(f"{level} {len(rows)}개")
        for i in rows:
            lines.append(f"- [{i['area']}] {i['name']}: {i['detail']}")
            if i.get("suggest"):
                lines.append(f"    마지막 정상 버전: {' '.join(i['suggest'])}")
            if i.get("auto") or i.get("how"):
                lines.append(f"    고치기: {'자동 (doctor.py fix)' if i.get('auto') else i['how']}")
    return "\n".join(lines + [f"참고: {n}" for n in config().get("notes", [])])


# ---- 고치기 ----

def fix():
    todo = [i for i in check() if i.get("auto")]
    if not todo:
        print("자동으로 고칠 것이 없음")
    for i in todo:
        print(f"[{i['area']}] {i['name']}: {i['detail']}")
        if i["auto"] == "tool":
            print("  ", fix_tool(i["name"], tool_root() / i["name"], config()["uv_tools"].get(i["name"], {})))
        elif i["auto"] == "headroom":
            print("  ", fix_headroom(i["name"], tool_root() / i["name"], config()["uv_tools"][i["name"]]))
        else:
            now = CLAUDE / "skills" / i["name"]
            if now.is_dir():  # 업데이트 뒤에 사용자가 고친 내용이 사라지지 않게
                kept = STATE / "before-rollback" / f"{i['name']}-{datetime.datetime.now():%Y%m%d-%H%M%S}"
                shutil.copytree(now, kept, symlinks=True)
                print("   지금 상태를 복사해 둠:", kept)
            print("  ", run(sys.executable, UPDATER, "rollback", i["name"], timeout=300)[1])
    if todo:
        print("\n고친 뒤 다시 점검:\n" + report(check()))


def rmtree(path):
    shutil.rmtree(path, ignore_errors=True)


@contextlib.contextmanager
def swapped(name, root):
    """안에서 오류가 나면 프로그램 폴더를 원래대로 돌려놓는다."""
    backup = root.with_name(f".{name}.doctor-backup")
    if backup.exists():
        raise RuntimeError(f"지난번 백업이 남아 있어 멈춤: {backup}")
    try:
        shutil.copytree(root, backup, symlinks=True, copy_function=os.link)  # 하드링크라 용량을 거의 안 쓴다
    except (OSError, shutil.Error) as e:
        rmtree(backup)
        raise RuntimeError(f"백업 실패, 그대로 둠: {str(e)[-200:]}")
    links = {}
    with contextlib.suppress(OSError):
        links = {p: os.readlink(p) for p in entrypoints(root) if os.path.islink(p)}
    try:
        yield
    except BaseException:
        rmtree(root)
        os.rename(backup, root)
        for p, target in links.items():
            if not os.path.lexists(p):
                os.symlink(target, p)
        raise
    rmtree(backup)


def fix_tool(name, root, conf):
    if in_use(root):
        return "그사이 쓰이기 시작해서 건드리지 않음"
    try:
        with swapped(name, root):
            code, out = run(UV, *install_args(root), timeout=900)
            why = out[-300:] if code else tool_broken(name, root, conf, True)
            if why:
                raise RuntimeError(f"다시 깔아도 안 되어 원래 상태로 되돌림: {why}")
    except (RuntimeError, OSError) as e:
        return str(e)
    old, new = load_versions(f"tool-{name}").get(name), versions(venv_python(root)).get(name)
    return "다시 깔아서 고침" + (f" ({old} -> {new})" if old and old != new else "")


# ---- headroom 압축 되살리기 ----

def failed_today():
    f = STATE / "headroom-failed"
    return f.exists() and f.read_text() == f"{datetime.date.today()}"


def other_clients(url):
    """이 세션 말고 프록시를 쓰는 프로세스 번호"""
    port, ps = url.split(":")[2].split("/")[0], procs()
    mine, p = set(), os.getpid()
    while p in ps and p not in mine:
        mine.add(p)
        p = ps[p][0]
    pids = set()
    clients = Path(os.environ.get("HEADROOM_WORKSPACE_DIR") or HOME / ".headroom") / "clients" / port
    for f in clients.glob("*.json"):  # headroom wrap 이 남기는 접속 기록
        if f.stem.isdigit() and any("headroom" in w for w in ps.get(int(f.stem), (0, [], 0))[1]):
            pids.add(int(f.stem))
    # 주소만 바꿔서 붙은 세션은 기록이 없으므로 연결을 직접 본다
    code, text = run("netstat", "-ano", "-p", "tcp") if WINDOWS else run("ss", "-tnpH", "state", "established", f"( dport = :{port} )")
    if code:
        raise RuntimeError(f"연결 목록을 못 읽음: {text[-200:]}")
    pids |= {int(x) for x in (re.findall(rf"127\.0\.0\.1:{port}\s+ESTABLISHED\s+(\d+)", text) if WINDOWS else re.findall(r"pid=(\d+)", text))}
    mcp = {p for p, (_, words, _) in ps.items() if "mcp" in words and any("headroom" in w for w in words)}  # 원문 찾기용이라 끊겨도 된다
    return sorted(p for p in pids - mine - mcp if p in ps)


def wait_ready(url, seconds, proc=None, need=True):
    end = time.time() + seconds
    while time.time() < end and (proc is None or proc.poll() is None):
        h = health(url, 2)
        if h and h.get("ready") and not (need and dead(h)):
            return h
        time.sleep(.5)
    return None


def proxy_env(**extra):
    # 이 세션의 주소가 남아 있으면 프록시가 자기 자신에게 요청을 보낸다
    return {k: v for k, v in os.environ.items() if k != "ANTHROPIC_BASE_URL" and not k.startswith("HEADROOM_")} | {"PYTHONSAFEPATH": "1", "PYTHONUTF8": "1"} | extra


def stop(proc):
    if WINDOWS:
        run("taskkill", "/F", "/T", "/PID", proc)
    else:
        with contextlib.suppress(ProcessLookupError):
            os.kill(proc, signal.SIGTERM)
    end = time.time() + 20
    while time.time() < end:
        if proc not in procs() or not procs()[proc][1]:  # 끝난 자식은 명령이 비어 있다
            return
        time.sleep(.3)
    if not WINDOWS:
        os.kill(proc, signal.SIGKILL)
        time.sleep(1)


def probe(root):
    """시험 포트에서 실제로 압축이 켜지는지 본다. 안 되면 이유"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with tempfile.TemporaryDirectory(prefix="version-doctor-", ignore_cleanup_errors=True) as tmp:
        p = detach([venv_python(root), "-m", "headroom.cli", "proxy", "--port", port, "--workers", "1"],
                   proxy_env(HEADROOM_WORKSPACE_DIR=tmp, HEADROOM_BEACON="off", HEADROOM_TELEMETRY="off"))
        try:
            return None if wait_ready(f"http://127.0.0.1:{port}/health", 60, p) else "시험 포트에서도 압축이 안 켜짐"
        finally:
            stop(p.pid)
            p.wait()


def restart(url, root, need=True):
    """전과 같은 설정으로 다시 켠다. 성공하면 True. need 가 거짓이면 압축이 꺼져 있어도 된다 (되돌릴 때)"""
    old = health(url)
    port = url.split(":")[2].split("/")[0]
    args = ["-m", "headroom.cli", "proxy", "--port", port, "--workers", "1"]
    env = proxy_env(HEADROOM_AGENT_TYPE="claude", HEADROOM_STACK="wrap_claude", HEADROOM_WRAP_OWNED="1")
    if old:
        pid, c = old["config"]["pid"], old["config"]
        words = procs().get(pid, (0, [], 0))[1]
        if not any("headroom" in w for w in words):
            raise RuntimeError(f"{port} 포트의 프로그램이 headroom이 아님")
        if WINDOWS:
            args += ["--mode", c["mode"]] + [f"--{k}" for k in ("memory", "learn") if c.get(k)]
        else:
            args = words[1:]
            env = dict(x.split("=", 1) for x in Path(f"/proc/{pid}/environ").read_bytes().decode(errors="replace").split("\0") if "=" in x)
        stop(pid)
    logs = Path(env.get("HEADROOM_WORKSPACE_DIR") or HOME / ".headroom") / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    with open(logs / f"proxy-stdio-{port}.log", "a") as log:
        p = detach([venv_python(root), *args], env, log)
    new = wait_ready(url, 60, p, need)
    if new and old and any(new["config"].get(k) != old["config"].get(k) for k in ("mode", "savings_profile", "memory", "learn")):
        print("   주의: 재시작한 프록시의 설정이 전과 다름")
    return bool(new)


def install_args(root, good=None):
    """설치 기록 그대로 다시 까는 명령. good 이 있으면 그 버전들로 고정한다. 기록이 없거나 모르는 꼴이면 오류"""
    text = (root / "uv-receipt.toml").read_text(encoding="utf-8")
    m = re.search(r"requirements = \[\s*\{([^}]*)\}", text)
    if not m:
        raise RuntimeError("설치 기록을 읽을 수 없음")
    get = lambda key: (re.search(rf'\b{key} = "([^"]+)"', m[1]) or ["", ""])[1]
    if re.search(r"\b(git|path|directory|editable) = ", m[1]):
        raise RuntimeError("깃이나 폴더에서 설치한 프로그램이라 자동으로 다시 깔 수 없음")
    extras = re.search(r"extras = \[([^\]]*)\]", m[1])
    spec = get("name") + (f"[{extras[1]}]".replace('"', "").replace(" ", "") if extras else "") + (f" @ {get('url')}" if get("url") else get("specifier"))
    # 파이썬 링크가 끊겨 있을 수 있어 실행하지 않고 기록을 읽는다
    v = re.search(r"^version(?:_info)? = (3\.\d+)", (root / "pyvenv.cfg").read_text(encoding="utf-8"), re.M)
    return ["tool", "install", "--force", "--reinstall", *(["--python", v[1]] if v else []), *(["--constraints", good] if good else []), spec]


def fix_headroom(name, root, conf):
    url = conf["health"]
    others = other_clients(url)
    if others:
        (STATE / "deferred").touch()
        return f"다른 세션 {len(others)}개가 프록시를 쓰고 있어 미룸 (PID {', '.join(map(str, others))}). 끝나면 다시 알림"
    if not WINDOWS:  # 프록시가 꺼진 순간에 명령이 끊기면 안 된다
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(sig, signal.SIG_IGN)
    (STATE / "deferred").unlink(missing_ok=True)
    if not tool_broken(name, root, conf) and not probe(root):
        if restart(url, root):
            return "프로그램은 멀쩡해서 프록시만 다시 켜서 고침"
    elif WINDOWS and in_use(root):
        return "윈도우는 쓰이는 파일을 바꿀 수 없음. Claude를 모두 닫고 PowerShell에서 doctor.py fix 를 실행할 것"
    with tempfile.TemporaryDirectory(prefix=".doctor-try-", dir=root.parent, ignore_cleanup_errors=True) as tmp:
        tmp, pins = Path(tmp), Path(tmp) / "good.txt"
        pins.write_text("".join(f"{p}=={v}\n" for p, v in load_versions(f"tool-{name}").items() if v), encoding="utf-8")
        why = "후보가 없음"
        for good in ([pins] if pins.stat().st_size else []) + [None]:  # 마지막 정상 버전 먼저, 안 되면 새로 고른 버전
            args = install_args(root, good)
            code, out = run(UV, *args, timeout=900, env={"UV_TOOL_DIR": str(tmp / "tools"), "UV_TOOL_BIN_DIR": str(tmp / "bin")})
            why = out[-300:] if code else tool_broken(name, tmp / "tools" / name, conf, True) or probe(tmp / "tools" / name)
            if not why:
                break
        else:
            (STATE / "headroom-failed").write_text(f"{datetime.date.today()}")
            return f"새 환경에서도 압축이 안 켜져서 아무것도 바꾸지 않음: {why}"
        try:
            with swapped(name, root):
                code, out = run(UV, *args, timeout=900)
                if code or tool_broken(name, root, conf, True) or not restart(url, root):
                    raise RuntimeError(f"바꾼 뒤 압축이 안 켜져 원래 환경으로 되돌림: {out[-200:] if code else ''}")
        except RuntimeError as e:
            (STATE / "headroom-failed").write_text(f"{datetime.date.today()}")
            restart(url, root, False)
            return f"{e} / 프록시: {'켜짐' if health(url) else '꺼짐, 직접 확인 필요'}"
    return "새 환경을 시험한 뒤 바꾸고 프록시를 다시 켜서 고침"


def pick_env(name):
    envs = config()["python_envs"]
    if name not in envs:
        sys.exit(f"환경 이름은 {', '.join(envs)} 중 하나")
    return envs[name]


def compare(before, after):
    """(고쳐진 것, 새로 실패한 것, 아직 실패하는 것). 고친 뒤의 시간 초과는 실패로 센다"""
    old = {m for m, (level, _) in before.items() if level == ERROR}
    return sorted(old - set(after)), sorted(set(after) - set(before)), sorted(old & set(after))


def show(before, after):
    fixed, new, still = compare(before, after)
    print(f"고쳐짐: {', '.join(fixed) or '없음'}\n새로 실패: {', '.join(new) or '없음'}\n아직 실패: {', '.join(still) or '없음'}")
    for m in new + still:
        print(f"  {m}: {after[m][1][:200]}")
    return bool(fixed) and not new and not still


def try_fix(name, specs):
    env = pick_env(name)
    mods = wanted(env)
    with tempfile.TemporaryDirectory(prefix="version-doctor-") as tmp:
        code, out = run(UV, "pip", "install", "--python", env["python"], "--no-deps", "--target", tmp, *specs, timeout=600)
        if code:
            sys.exit(f"내려받기 실패: {out[-500:]}")
        return show(imports(env["python"], mods), imports(env["python"], mods, tmp))


def experiments(env):
    """연구 폴더에서 돌거나 이 환경의 파이썬으로 도는 것. 대시보드와 Claude가 쓰는 도구는 뺀다"""
    dirs, ps, out = {Path(g).parent for g in env["files"]}, procs(), []
    venv = "" if env.get("user_site") else Path(env["python"]).parent.parent.as_posix() + "/"
    hidden = tuple(f"{HOME.as_posix()}/.{d}/" for d in ("local", "cache", "claude", "config", "agent-reach", "vscode"))
    mine, p = set(), os.getpid()
    while p in ps and p not in mine:
        mine.add(p)
        p = ps[p][0]
    for pid, (_, words, cwd) in ps.items():
        line = " ".join(words)
        if pid in mine or not words or not re.match(r"python|ipython|jupyter", Path(words[0]).name) or re.search(r"streamlit|\bmcp|start-mcp-server|headroom", line):
            continue
        script = next((w for w in words[1:] if w.endswith(".py")), "")
        script = (cwd / script).as_posix() if cwd and script else script
        inside = any((cwd and (d == cwd or d in cwd.parents)) or f"{d.as_posix()}/" in line for d in dirs)
        same = words[0].startswith(venv) if venv else script.startswith(HOME.as_posix() + "/") and not script.startswith(hidden)
        if inside or same or "ipykernel" in line:
            out.append(f"{pid} {line[:100]}")
    return out


FILES = """import importlib.metadata as m, json, os, sys
out = []
for n in sys.argv[1:]:
    try: d = m.distribution(n)
    except m.PackageNotFoundError: continue
    out += [os.path.abspath(d.locate_file(f)) for f in d.files or []]
print(json.dumps([f for f in out if os.path.isfile(f)]))"""


def apply(name, specs, approved):
    env = pick_env(name)
    if not approved:
        sys.exit("사용자가 동의한 뒤 --user-approved 를 붙여 실행할 것")
    if any(not re.fullmatch(r"[\w.-]+==[\w.!+-]+", s) for s in specs):
        sys.exit("패키지==버전 꼴로만 쓸 것")
    busy = experiments(env)
    if busy:
        sys.exit("도는 프로그램이 있어 멈춤:\n" + "\n".join(busy))
    python, mods, old = env["python"], wanted(env), versions(env["python"])
    names = [s.split("==")[0].lower().replace("_", "-") for s in specs]
    local = [n for n in names if n in old and old[n] is None]
    if local:
        sys.exit(f"직접 만든 폴더에서 설치한 것이라 바꾸지 않음: {', '.join(local)}")
    before = imports(python, mods)
    # 다시 내려받을 수 없는 버전(+cpu 등)도 되돌릴 수 있게 파일째 옮겨 둔다
    keep = STATE / f"keep-{datetime.datetime.now():%Y%m%d-%H%M%S}"
    code, text = run(python, "-c", FILES, *names)
    if code:
        sys.exit(f"지금 파일 목록을 못 읽어 멈춤: {text[-300:]}")
    files = json.loads(text.splitlines()[-1])
    keep.mkdir(parents=True)
    for i, f in enumerate(files):
        try:
            os.link(f, keep / str(i))
        except OSError:
            shutil.copy2(f, keep / str(i))
    (keep / "files.json").write_text(json.dumps(files), encoding="utf-8")  # 도중에 꺼지면 이걸 보고 되돌린다

    def pip(*args):
        return run(python, "-m", "pip", *args, timeout=900)
    print("바꾸기 전:", ", ".join(f"{n}=={old.get(n, '없음')}" for n in names))
    code, out = pip("install", "--no-deps", *(["--user"] if env.get("user_site") else []), *specs)
    if code == 0 and show(before, imports(python, mods)):
        rmtree(keep)
        print("적용함. 이 환경을 쓰는 대시보드는 재시작해야 함")
        return True
    if code:
        print("설치 실패:", out[-400:])
    now = versions(python)
    changed = [n for n in names if n in now and now[n] != old.get(n)]
    if changed:
        pip("uninstall", "-y", *changed)
    for i, f in enumerate(files):
        if not os.path.exists(f):
            os.makedirs(os.path.dirname(f), exist_ok=True)
            shutil.copy2(keep / str(i), f)
    now, after = versions(python), imports(python, mods)
    wrong = [n for n in names if now.get(n) != old.get(n)] + compare(before, after)[1]
    if wrong:
        print(f"되돌리기 실패, 직접 확인 필요: {', '.join(wrong)}. 원래 파일: {keep}")
    else:
        rmtree(keep)
        print("원래 버전으로 되돌림")
    return False


# ---- 훅 ----

def spawn(cmd):
    STATE.mkdir(parents=True, exist_ok=True)
    nice = ["nice", "-n", "10"] if shutil.which("nice") and not WINDOWS else []
    with open(STATE / f"{cmd}.log", "w") as log:
        detach([*nice, sys.executable, Path(__file__).resolve(), cmd], log=log)


def watch():
    """세션을 켤 때와 메시지마다 압축이 꺼졌는지 짧게 본다. 꺼져 보이면 뒤에서 다시 확인한다."""
    for conf in config()["uv_tools"].values():
        url, deferred, stamp = conf.get("health"), STATE / "deferred", STATE / "headroom-seen"
        if not url:
            continue
        if not dead(health(url, .5)):
            deferred.unlink(missing_ok=True)
        elif deferred.exists():
            if not other_clients(url):
                deferred.unlink(missing_ok=True)
                spawn("background-headroom")
        elif not stamp.exists() or time.time() - stamp.stat().st_mtime > 3600:  # 한 시간에 한 번만
            STATE.mkdir(parents=True, exist_ok=True)
            stamp.touch()
            spawn("background-headroom")


def hook():
    """하루 첫 세션에서 점검을 뒤에서 돌린다. 세션 시작은 기다리게 하지 않는다."""
    STATE.mkdir(parents=True, exist_ok=True)
    today = STATE / f"checked-{datetime.date.today()}"
    try:
        today.touch(exist_ok=False)
    except FileExistsError:
        return watch()
    for f in STATE.glob("checked-*"):
        if f != today:
            f.unlink(missing_ok=True)
    spawn("background")


def pend(kind, errors):
    f = STATE / f"pending-{kind}"
    if errors:
        f.write_text(report(errors), encoding="utf-8")
    else:
        f.unlink(missing_ok=True)


def background_headroom():
    c = config()["uv_tools"]
    pend("headroom", [i for n, conf in c.items() if conf.get("health") for i in check_tool(n, tool_root() / n, conf) if i["level"] == ERROR])


def notify():
    texts = []
    for f in STATE.glob("pending-*"):
        mine = STATE / f"shown-{os.getpid()}-{f.name}"
        with contextlib.suppress(FileNotFoundError):  # 여러 세션이 동시에 물어도 한 번만 알린다
            os.rename(f, mine)
            texts.append(mine.read_text(encoding="utf-8"))
            mine.unlink()
    if texts:
        print("[버전 점검 훅] " + "\n".join(texts) + "\n사용자의 요청을 먼저 끝낸 뒤 version-doctor 스킬을 Skill 도구로 호출해 처리할 것. 먼저 보고하고, 자동으로 표시된 것만 묻지 않고 고칠 것.")
    else:
        watch()


def main():
    for f in (sys.stdout, sys.stderr):
        f.reconfigure(encoding="utf-8")  # 윈도우 기본값(cp949)이면 한글이 깨진다
    cmd, *args = sys.argv[1:] or ["help"]
    if cmd in ("hook", "notify"):
        if os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk"):
            return
        try:
            hook() if cmd == "hook" else notify()
        except Exception as e:  # 오류가 나도 세션은 막지 않는다
            print(f"version-doctor: {e}", file=sys.stderr)
    elif cmd == "check":
        print(report(check()))
        for f in STATE.glob("pending-*"):
            f.unlink(missing_ok=True)  # 방금 직접 봤으니 또 알리지 않는다
    elif cmd == "background":
        pend("daily", [i for i in check() if i["level"] == ERROR])
    elif cmd == "background-headroom":
        background_headroom()
    elif cmd == "fix":
        fix()
    elif cmd == "try" and len(args) > 1:
        sys.exit(0 if try_fix(args[0], args[1:]) else 1)
    elif cmd == "apply" and len(args) > 1:
        specs = [a for a in args[1:] if a != "--user-approved"]
        sys.exit(0 if apply(args[0], specs, len(specs) < len(args) - 1) else 1)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
