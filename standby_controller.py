#!/usr/bin/env python3
"""render-no3 — wrapper HTTP + controlador STANDBY do 3o no do OpenBot (Render Free).

- Escuta em 0.0.0.0:$PORT (padrao 10000) e responde GET /health com JSON sem segredos.
- Consulta o arbitro Cloudflare (GET /status, Authorization: Bearer) a cada POLL_INTERVAL s.
- Anti-split-brain: /opt/OpenBot/app/resources/hosting/openbot-container fica PARADO em STANDBY.
  So sobe se o arbitro conceder lease explicito ao no3 (holder == "no3" e lease nao expirado),
  e se os heartbeats dos nos prioritarios (fusiora, pc-casa) no witness estiverem velhos.
  Em modo "manual" (padrao) o lease so e pedido quando um operador chama POST /activate
  (protegido pelo token do arbitro). Em modo "auto" o no pede o lease sozinho quando ele
  esta expirado E os dois nos prioritarios estao sem heartbeat recente.
- Perde o lease, arbitro inacessivel ou heartbeat de no prioritario => OpenBot e parado.
- Python 3 stdlib apenas. Nunca imprime nem devolve o token.
"""
import hmac, json, os, signal, ssl, subprocess, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NODE_PUBLIC = os.environ.get("NODE_PUBLIC_NAME", "render-no3")
ARBITER_NODE = os.environ.get("ARBITER_NODE", "no3")  # nome aceito pelo arbitro (fusiora|pc-casa|no3)
PRIORITY = 3
PORT = int(os.environ.get("PORT", "10000"))
ARBITER_URL = os.environ.get("ARBITER_URL", "https://openbot-arbitro.wmm-fusiora.workers.dev").rstrip("/")
WITNESS_URL = os.environ.get("WITNESS_URL", "").rstrip("/")  # opcional: health do witness (heartbeats)
POLL_INTERVAL = max(5, int(os.environ.get("POLL_INTERVAL", "30")))
RENEW_INTERVAL = max(5, int(os.environ.get("RENEW_INTERVAL", "15")))  # lease do arbitro dura 45 s
ACTIVATE_MODE = os.environ.get("ACTIVATE_MODE", "manual").strip().lower()  # manual | auto
PRIMARY_NODES = [n.strip() for n in os.environ.get("PRIMARY_NODES", "fusiora,pc-casa").split(",") if n.strip()]
PRIMARY_STALE_S = int(os.environ.get("PRIMARY_STALE_S", "180"))
OPENBOT_BIN = os.environ.get("OPENBOT_BIN", "/opt/OpenBot/app/resources/hosting/openbot-container")
OPENBOT_START_ALLOWED = os.environ.get("OPENBOT_START_ALLOWED", "1") == "1"
MAX_STATUS_AGE = POLL_INTERVAL * 2 + 10


def _token():
    t = os.environ.get("ARBITER_TOKEN", "").strip()
    f = os.environ.get("ARBITER_TOKEN_FILE", "")
    if not t and f and os.path.exists(f):
        with open(f) as fh:
            t = fh.read().strip()
    return t


TOKEN = _token()
LOCK = threading.RLock()
S = {
    "mode": "standby", "arbiter_ok": False, "leader": None, "fencing_token": None,
    "expired": None, "last_status_ok": 0.0, "last_error": None, "armed": False,
    "primaries_recent": None, "proc": None, "proc_started": 0.0, "last_action": None,
}


def log(msg):
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " render-no3 " + msg, flush=True)


def arbiter(op, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        ARBITER_URL + "/" + op, data=data, method="GET" if body is None else "POST",
        headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
                 "User-Agent": "openbot-render-no3/1"})
    try:
        with urllib.request.urlopen(req, timeout=10, context=ssl.create_default_context()) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}


def primaries_recent():
    """True se algum no prioritario mandou heartbeat recente ao witness; None se nao da para saber."""
    if not WITNESS_URL:
        return None
    try:
        req = urllib.request.Request(WITNESS_URL + "/health", headers={"User-Agent": "openbot-render-no3/1"})
        with urllib.request.urlopen(req, timeout=8) as r:
            hb = (json.loads(r.read() or b"{}") or {}).get("heartbeats") or {}
        for n in PRIMARY_NODES:
            a = (hb.get(n) or {}).get("age_s")
            if isinstance(a, (int, float)) and a < PRIMARY_STALE_S:
                return True
        return False
    except Exception:
        return None


def openbot_running():
    p = S["proc"]
    return p is not None and p.poll() is None


def start_openbot():
    if openbot_running() or not OPENBOT_START_ALLOWED:
        return
    p = subprocess.Popen([OPENBOT_BIN], stdin=subprocess.DEVNULL, start_new_session=True)
    S["proc"], S["proc_started"] = p, time.time()
    S["last_action"] = "start"
    log("openbot iniciado (lease concedido ao no3)")


def stop_openbot(reason):
    p = S["proc"]
    if p is not None and p.poll() is None:
        try:
            os.killpg(p.pid, signal.SIGTERM)
            try:
                p.wait(timeout=10)  # renovacao(15)+rede(10)+parada(10+5) cabe no lease de 45 s
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait(timeout=5)
        except ProcessLookupError:
            pass
        S["last_action"] = "stop:" + reason
        log("openbot parado: " + reason)
    S["proc"] = None


def holds_lease(d):
    return d.get("holder") == ARBITER_NODE and d.get("expired") is False


def go_standby(reason, release=False):
    stop_openbot(reason)
    if S["mode"] != "standby":
        log("modo standby: " + reason)
    S["mode"] = "standby"
    if release and S.get("fencing_token") is not None:
        try:
            arbiter("release", {"node": ARBITER_NODE, "token": S["fencing_token"]})
        except Exception:
            pass


def evaluate():
    """Decide o modo a partir do ultimo /status conhecido e, se ativo, renova o lease."""
    with LOCK:
        fresh = S["arbiter_ok"] and (time.time() - S["last_status_ok"] <= MAX_STATUS_AGE)
        if not fresh:
            go_standby("arbitro_indisponivel")
            return
        if S["mode"] == "active":
            if S["primaries_recent"] is True:
                go_standby("no_prioritario_vivo", release=True)
                return
            try:
                code, d = arbiter("renew", {"node": ARBITER_NODE, "token": S["fencing_token"]})
            except Exception as e:
                S["last_error"] = type(e).__name__
                go_standby("renew_falhou")
                return
            if code == 200 and d.get("granted") and holds_lease(d):
                S["fencing_token"] = d.get("token")
                if d.get("preempt_by"):
                    go_standby("no_prioritario_pediu_a_vez", release=True)
                    return
                if not openbot_running() and time.time() - S["proc_started"] > 30:
                    start_openbot()  # reinicia se o OpenBot caiu e ainda temos o lease
                return
            S["leader"], S["expired"] = d.get("holder", S["leader"]), d.get("expired", S["expired"])
            go_standby("lease_perdido")
            return
        # standby
        stop_openbot("standby")
        wants = S["armed"] or ACTIVATE_MODE == "auto"
        if not wants:
            return
        if holds_lease({"holder": S["leader"], "expired": S["expired"]}):
            S["mode"], S["fencing_token"] = "active", S["fencing_token"]
            start_openbot()
            return
        if S["expired"] is False:
            return  # outro no detem lease valido: continua standby
        if WITNESS_URL and S["primaries_recent"] is not False:
            return  # sem prova de que os prioritarios cairam: nao pede lease
        try:
            code, d = arbiter("acquire", {"node": ARBITER_NODE})
        except Exception as e:
            S["last_error"] = type(e).__name__
            return
        if code == 200 and d.get("granted") and holds_lease(d):
            S.update(mode="active", leader=d.get("holder"), fencing_token=d.get("token"), expired=False)
            log("lease concedido ao no3, fencing_token=%s" % d.get("token"))
            start_openbot()
        else:
            S["leader"], S["expired"] = d.get("holder", S["leader"]), d.get("expired", S["expired"])


def poll_loop():
    last_renew = 0.0
    while True:
        try:
            code, d = arbiter("status")
            with LOCK:
                if code == 200 and "expired" in d:
                    S.update(arbiter_ok=True, leader=d.get("holder"), fencing_token=d.get("token") if S["mode"] != "active" or d.get("holder") == ARBITER_NODE else S["fencing_token"],
                             expired=bool(d.get("expired")), last_status_ok=time.time(), last_error=None)
                else:
                    S.update(arbiter_ok=False, last_error="http_%s" % code)
        except Exception as e:
            with LOCK:
                S.update(arbiter_ok=False, last_error=type(e).__name__)
        pr = primaries_recent()
        with LOCK:
            S["primaries_recent"] = pr
        try:
            evaluate()
        except Exception as e:
            log("erro no evaluate: " + type(e).__name__)
            with LOCK:
                go_standby("erro_interno")
        # espera POLL_INTERVAL, mas acorda a cada RENEW_INTERVAL quando ativo
        waited = 0
        while waited < POLL_INTERVAL:
            step = RENEW_INTERVAL if S["mode"] == "active" else POLL_INTERVAL
            time.sleep(min(step, POLL_INTERVAL - waited))
            waited += step
            if S["mode"] == "active" and waited < POLL_INTERVAL:
                with LOCK:
                    if S["mode"] == "active":
                        try:
                            code, d = arbiter("renew", {"node": ARBITER_NODE, "token": S["fencing_token"]})
                            if not (code == 200 and d.get("granted") and holds_lease(d)):
                                go_standby("lease_perdido")
                            elif d.get("preempt_by"):
                                go_standby("no_prioritario_pediu_a_vez", release=True)
                        except Exception:
                            go_standby("renew_falhou")


def health():
    with LOCK:
        fresh = S["arbiter_ok"] and (time.time() - S["last_status_ok"] <= MAX_STATUS_AGE)
        return {
            "node": NODE_PUBLIC, "priority": PRIORITY,
            "mode": "active" if S["mode"] == "active" else "standby",
            "arbiter_ok": bool(fresh),
            "leader": S["leader"],
            "fencing_token": S["fencing_token"],
            "openbot_running": openbot_running(),
        }


def authorized(h):
    a = h.headers.get("Authorization", "")
    return bool(TOKEN) and hmac.compare_digest(a.encode(), ("Bearer " + TOKEN).encode())


class H(BaseHTTPRequestHandler):
    server_version = "render-no3"
    sys_version = ""

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.split("?")[0] in ("/", "/health"):
            return self._send(200, health())
        self._send(404, {"error": "nao existe"})

    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in ("/activate", "/deactivate"):
            return self._send(404, {"error": "nao existe"})
        if not authorized(self):
            return self._send(401, {"error": "nao autorizado"})
        with LOCK:
            if path == "/activate":
                S["armed"] = True
            else:
                S["armed"] = False
                go_standby("desativado_pelo_operador", release=(S["mode"] == "active"))
        if path == "/activate":
            evaluate()
        self._send(200, health())

    def do_HEAD(self):
        self.do_GET()


def shutdown(*_):
    with LOCK:
        S["armed"] = False
        go_standby("encerrando", release=(S["mode"] == "active"))
    os._exit(0)


if __name__ == "__main__":
    if not TOKEN:
        log("aviso: ARBITER_TOKEN ausente; arbitro respondera 401 e o no fica em standby")
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    threading.Thread(target=poll_loop, daemon=True).start()
    log("escutando em 0.0.0.0:%d modo_ativacao=%s" % (PORT, ACTIVATE_MODE))
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
