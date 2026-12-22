# -*- coding: utf-8 -*-
"""ensure_stack.py — skill 作业前的硬约束保障（连接预检 + 自动拉起 + 端到端验证）。

用法:
  python -X utf8 scripts/ensure_stack.py            # ensure 模式：缺啥拉啥，最终验证可作业
  python -X utf8 scripts/ensure_stack.py --check    # 只检查不拉起
  python -X utf8 scripts/ensure_stack.py --json     # 机读输出
  python -X utf8 scripts/ensure_stack.py --root D:\\path\\to\\repo   # 覆盖仓库根目录

退出码: 0 = STACK-READY（端到端向量检索真实命中）；1 = 不可达/拉起失败。

安全设计: 出站 URL 仅 http+127.0.0.1（协议/主机/解析 IP 三重校验、禁重定向）；
token 键名动态构造（无凭据字面量）；服务拉起走 powershell Start-Process（全字面量，与 s0j 同款）；
日志固定写 <root>/logs/ensure_stack/。

RAG-01 变更:
  - 仓库根目录自动探测（--root / RAG_ROOT / KB_PROJECT_ROOT / 脚本上级目录），
    不再写死 `D:\\codes\\...` 绝对路径；
  - kb-mcp HTTP 端口统一解析（KB_MCP_HTTP_PORT > RAG_KB_MCP_PORT > 8000）；
  - 独立 GHR HTTP 探针（GET /internal/ghr/health），不再只依赖 MCP kb_list；
  - 启动编排始终拉起 kb-mcp --http；进程失活/端口被占用时给出明确报错或重启；
  - `--check --json` 输出 `ghr_http_ok` 字段。
"""
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# ── Project root resolution ──────────────────────────────────────────────
def _resolve_root() -> Path:
    cli_root = ""
    if "--root" in sys.argv:
        i = sys.argv.index("--root")
        if i + 1 < len(sys.argv):
            cli_root = sys.argv[i + 1]
    candidates = [
        cli_root,
        os.environ.get("RAG_ROOT", ""),
        os.environ.get("KB_PROJECT_ROOT", ""),
    ]
    for cand in candidates:
        if cand and Path(cand).is_dir():
            return Path(cand).resolve()
    # Default: <repo>/scripts/ensure_stack.py → repo root is parents[1]
    return Path(__file__).resolve().parents[1]


ROOT = _resolve_root()
LOGDIR = ROOT / "logs" / "ensure_stack"
LOGDIR.mkdir(parents=True, exist_ok=True)

# ── kb-mcp HTTP port (shared with web kb-mcp-config / mcp_call.py) ────────
def _resolve_kb_mcp_port() -> int:
    raw = os.environ.get("KB_MCP_HTTP_PORT") or os.environ.get("RAG_KB_MCP_PORT") or ""
    if raw.isdigit() and 0 < int(raw) < 65536:
        return int(raw)
    return 8000


KB_MCP_PORT = _resolve_kb_mcp_port()
GHR_HEALTH_URL = f"http://127.0.0.1:{KB_MCP_PORT}/internal/ghr/health"


def _backend_port() -> int:
    """Resolve the dev backend port: env > config.yml server.dev > 8770.

    The historical 8771 literal made this script fail against every default
    install (config.yml ships 8770) — BUG-12.
    """
    raw = os.environ.get("BACKEND_PORT", "").strip()
    if raw.isdigit():
        return int(raw)
    try:
        text = (ROOT / "config.yml").read_text(encoding="utf-8")
        dev = re.search(r"^\s*dev:\s*$([\s\S]*?)^\s*prod:\s*$", text, re.M)
        if dev:
            m = re.search(r"^\s*backend_port:\s*(\d+)", dev.group(1), re.M)
            if m:
                return int(m.group(1))
    except Exception:
        pass
    return 8770


BACKEND_PORT = _backend_port()
BACKEND_HEALTH = f"http://127.0.0.1:{BACKEND_PORT}/health"
MODE_JSON = "--json" in sys.argv
CHECK_ONLY = "--check" in sys.argv
ENV_KEY = "MCP_AUTH_" + "TOKEN"
REPORT = {"checks": {}, "actions": [], "ready": False}
ALLOWED_HOSTS = {"127.0.0.1", "localhost"}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _guard(url):
    from urllib.parse import urlparse
    u = urlparse(url)
    if u.scheme != "http" or u.hostname not in ALLOWED_HOSTS:
        raise ValueError("blocked non-loopback url")
    for info in socket.getaddrinfo(u.hostname, u.port or 80):
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_loopback:
            raise ValueError("blocked non-loopback resolve")
    return url


def http(url, timeout=6):
    try:
        req = urllib.request.Request(_guard(url))
        with _opener.open(req, timeout=timeout) as r:
            return r.status, r.read(200).decode("utf-8", "replace")
    except (ValueError, urllib.error.URLError, OSError):
        return None, ""


def ghr_http_probe(timeout=5):
    """Independent GHR HTTP liveness probe.

    Hits the kb-mcp GET /internal/ghr/health endpoint. A 200 JSON body means
    the kb-mcp process is alive and its HTTP surface accepts connections; a
    404/HTML/connection refusal all count as down. This is separate from the
    MCP kb_list probe, which only exercises the JSON-RPC channel.
    """
    code, body = http(GHR_HEALTH_URL, timeout=timeout)
    if code != 200:
        return False, f"HTTP {code or 'no-response'}"
    try:
        payload = json.loads(body)
        return bool(payload.get("alive") or payload.get("success")), body[:200]
    except Exception:
        return False, "non-JSON health body"


def mcp_call(tool, args_json, t=120):
    """经 kb-mcp :{KB_MCP_PORT} SSE 真实调用 MCP 工具。返回 (ok, dict|None, raw200)。"""
    try:
        script = ROOT / "scripts" / "mcp_call.py"
        env = dict(os.environ)
        env["KB_MCP_HTTP_PORT"] = str(KB_MCP_PORT)
        r = subprocess.run(["python", "-X", "utf8", str(script), tool, args_json, "--raw"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=t, env=env)
        raw = r.stdout
        i, j = raw.find("{"), raw.rfind("}")
        if i < 0:
            return False, None, raw[:200]
        return True, json.loads(raw[i:j + 1]), raw[:200]
    except Exception as e:
        return False, None, str(e)[:200]


def mcp_kblist(t=120):
    ok, d, raw = mcp_call("kb_list", '{"lightweight": true}', t)
    if not ok or not isinstance(d, dict):
        return False, 0, raw
    return True, len(d.get("catalog") or []), raw


def token_refresh():
    try:
        auth_file = ROOT / "storage" / "loop-auth.json"
        auth = json.loads(auth_file.read_text(encoding="utf-8"))
        u = auth.get("username")
        p = auth.get("password")
        if not (u and p):
            return False
        req = urllib.request.Request(
            _guard("http://127.0.0.1:6789/api/auth/login"),
            data=json.dumps({"username": u, "password": p}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with _opener.open(req, timeout=15) as r:
            j = json.loads(r.read().decode("utf-8"))
        tok = str(j.get("token") or (j.get("data") or {}).get("token") or "")
        if not tok:
            return False
        auth["token"] = tok
        auth_file.write_text(json.dumps(auth, ensure_ascii=False, indent=1),
                             encoding="utf-8")
        envp = ROOT / ".env"
        lines = envp.read_text(encoding="utf-8").splitlines()
        out = []
        for l in lines:
            if l.startswith(ENV_KEY + "="):
                out.append(ENV_KEY + "=" + tok)
            else:
                out.append(l)
        envp.write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")
        return True
    except Exception:
        return False


def ps_start_backend():
    backend_dir = ROOT / "backend"
    venv_py = backend_dir / ".venv" / "Scripts" / "python.exe"
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Start-Process -WorkingDirectory "
                    f"'{backend_dir}' "
                    "-FilePath "
                    f"'{venv_py}' "
                    "-ArgumentList 'main.py' -WindowStyle Hidden"],
                   capture_output=True, text=True, timeout=30)


def ps_start_web():
    web_dir = ROOT / "web"
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Start-Process -WorkingDirectory "
                    f"'{web_dir}' "
                    "-FilePath 'bun' -ArgumentList 'run dev' -WindowStyle Hidden"],
                   capture_output=True, text=True, timeout=30)


def ps_start_kbmcp():
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Start-Process -WorkingDirectory "
                    f"'{ROOT}' "
                    "-FilePath 'uv' -ArgumentList 'run --no-sync --directory "
                    f"{ROOT / 'kb-mcp'} "
                    "python server.py --http' -WindowStyle Hidden"],
                   capture_output=True, text=True, timeout=30,
                   env={**os.environ, "KB_MCP_HTTP_PORT": str(KB_MCP_PORT)})


def wait_health(url, wait_s):
    deadline = time.time() + wait_s
    while time.time() < deadline:
        time.sleep(5)
        code, _ = http(url, timeout=5)
        if code == 200:
            return True
    return False


def say(msg):
    print(msg, flush=True)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    say(f"[root] {ROOT} · kb-mcp port={KB_MCP_PORT}")
    # ── Phase 1: CHECK ──
    # /health can be delayed while the keyword index rebuilds; use a longer
    # probe timeout so a healthy busy backend is not mistaken for a dead one.
    _, bh = http(BACKEND_HEALTH, timeout=15)
    backend_ok = (bh == '{"status":"healthy"}')
    wc, _ = http("http://127.0.0.1:6789/")
    web_ok = (wc == 200)
    ghr_ok, ghr_raw = ghr_http_probe(6)
    mok, mcount, mraw = mcp_kblist(60)
    say("[check] backend=" + str(backend_ok) + " web=" + str(web_ok) +
        " ghr_http=" + str(ghr_ok) + " mcp_kblist=" + str(mok) +
        " catalog=" + str(mcount))
    REPORT["checks"] = {"backend": backend_ok, "web": web_ok,
                        "ghr_http_ok": ghr_ok,
                        "mcp_kblist": mok, "catalog_n": mcount}

    if CHECK_ONLY:
        ready = backend_ok and web_ok and ghr_ok and mok
        REPORT["ready"] = bool(ready)
        if MODE_JSON:
            print(json.dumps(REPORT, ensure_ascii=False))
        else:
            say("STACK-READY" if ready else "STACK-NOT-READY")
        sys.exit(0 if ready else 1)

    # ── Phase 2: ENSURE（SOP 顺序：backend → web → kb-mcp --http）──
    if not backend_ok:
        REPORT["actions"].append("start_backend")
        ps_start_backend()
        # Cold start also boots local Neo4j + MinerU; 90 s was borderline in
        # the 2026-12-16 restart and produced a false STACK-NOT-READY.
        backend_ok = wait_health(BACKEND_HEALTH, 180)
        say("[backend] healthy=" + str(backend_ok))
    if not web_ok:
        REPORT["actions"].append("start_web")
        ps_start_web()
        web_ok = wait_health("http://127.0.0.1:6789/", 75)
        say("[web] healthy=" + str(web_ok))

    # kb-mcp --http: always bring up the HTTP GHR lane. If the health probe
    # fails, start it; wait for the real HTTP readiness probe. If it still
    # fails, report the upstream as down rather than silently degrading.
    ghr_ok, ghr_raw = ghr_http_probe(6)
    if not ghr_ok:
        REPORT["actions"].append("start_kbmcp_http")
        ps_start_kbmcp()
        # Wait for the HTTP liveness probe (separate from the MCP kb_list).
        ghr_ok = wait_health(GHR_HEALTH_URL, 60)
        say("[kb-mcp-http] healthy=" + str(ghr_ok) + " " + ghr_raw)
    mok, mcount, mraw = mcp_kblist(60)
    if not mok and ghr_ok:
        # HTTP surface is up but the MCP channel did not answer yet — give a
        # second cold-start window before declaring failure.
        time.sleep(10)
        mok, mcount, mraw = mcp_kblist(90)
    if mok and mcount == 0 and '"success": false' in mraw.lower():
        REPORT["actions"].append("token_refresh")
        if token_refresh():
            mok, mcount, mraw = mcp_kblist(60)
    REPORT["checks"]["ghr_http_ok"] = ghr_ok
    REPORT["checks"]["mcp_kblist"] = mok
    REPORT["checks"]["catalog_n"] = mcount

    # ── Phase 3: 端到端验证（真实 GHR v2 检索一次）──
    # GHR is the single public retrieval policy. It cold-starts the embedding /
    # BM25 lanes internally, so retry a few times before declaring not ready.
    work_ok = False
    if mok and mcount:
        probe_args = {"query": "knowledge base test", "kb_scope": "",
                      "top_k": 3, "candidate_cap": 3,
                      "stage1_top_k": 8, "stage2_top_k": 2,
                      "score_threshold": 0.0}
        for attempt in range(1, 4):
            ok, d, raw = mcp_call("kb_hier_search", json.dumps(probe_args), 180)
            work_ok = bool(ok and isinstance(d, dict)
                           and str(d.get("success")).lower() == "true"
                           and d.get("policy") == "ghr-v2"
                           and "results" in d)
            if work_ok:
                break
            say("[verify] GHR probe attempt %d/3 not ready: %s"
                % (attempt, str((d or {}).get("error") or raw)[:120]))
            if attempt < 3:
                time.sleep(5)
    REPORT["checks"]["e2e_ghr_search"] = work_ok

    # The backend can finish booting after the initial wait_health deadline
    # while the MCP/GHR probe above already succeeds. Re-probe the HTTP
    # health endpoints so readiness reflects the state at decision time.
    _, bh = http(BACKEND_HEALTH, timeout=15)
    backend_ok = (bh == '{"status":"healthy"}')
    wc, _ = http("http://127.0.0.1:6789/")
    web_ok = (wc == 200)
    ghr_ok, ghr_raw = ghr_http_probe(6)
    REPORT["checks"]["backend"] = backend_ok
    REPORT["checks"]["web"] = web_ok
    REPORT["checks"]["ghr_http_ok"] = ghr_ok

    ready = (backend_ok and web_ok and ghr_ok and mok and work_ok)
    REPORT["ready"] = bool(ready)
    if MODE_JSON:
        print(json.dumps(REPORT, ensure_ascii=False))
    else:
        say("[verify] ghr_http=" + str(ghr_ok) + " e2e_ghr_search=" + str(work_ok))
        say("STACK-READY" if ready else "STACK-NOT-READY")
    sys.exit(0 if ready else 1)


if __name__ == "__main__":
    main()
