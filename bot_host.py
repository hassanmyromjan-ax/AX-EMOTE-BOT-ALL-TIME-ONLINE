# -*- coding: utf-8 -*-
"""
AX BOT HOST — JSON pool-এর সব bot একটাই Python process-এ (asyncio task হিসেবে)

আগে:  প্রতিটি bot = আলাদা Python process + আলাদা Flask + আলাদা queue thread
      (১৭০টা account = ১৭০টা process → RAM/CPU শেষ → website crash)
এখন: একটাই process, একটাই HTTP API, প্রতিটি bot শুধু একটা asyncio task (+ ২টা TCP connection)

ইমোট লজিক (bot_worker.py) একটা অক্ষরও বদলানো হয়নি — ফাইলটা প্রতিটি bot-এর জন্য
আলাদা namespace-এ লোড হয়, তাই প্রতিটি bot-এর নিজস্ব key/iv/writer/join state থাকে
এবং আগের মতোই কাজ করে।

main.py এই process চালু করে এবং 127.0.0.1 এর উপর token সহ HTTP দিয়ে কথা বলে।
"""
import os, sys, json, time, asyncio, threading, hmac, builtins
sys.dont_write_bytecode = True
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

PORT = int(os.environ.get("AX_HOST_PORT", "0"))
TOKEN = os.environ.get("AX_HOST_TOKEN", "")
PARENT_PID = int(os.environ.get("PARENT_PID", "0") or 0)
LOGIN_CONCURRENCY = max(1, int(os.environ.get("AX_LOGIN_CONCURRENCY", "3")))   # একসাথে কয়টা login চলবে
LOGIN_GAP = float(os.environ.get("AX_LOGIN_GAP", "0.6"))                        # প্রতি login এর পর বিরতি (সেকেন্ড)
SRC_FILE = os.environ.get("AX_BOT_SOURCE", os.path.join(BASE_DIR, "bot_worker.py"))

try:
    import login_engine as _REAL_LOGIN
except Exception as _e:          # শুধু test এর সময় (httpx ছাড়া) এখানে আসবে
    _REAL_LOGIN = None

# ───────────────────────── bot_worker.py লোড (একবার compile) ─────────────────────────
# bot_worker.py আগে env থেকে uid/password পড়ত এবং নিজের Flask চালাত। এখানে শুধু এই
# ৪টা লাইন বদলানো হয় (বাকি সব — emote/join/leave/chat logic — অক্ষরে অক্ষরে এক):
_PATCHES = [
    ('app = Flask(__name__)', 'app = _DummyApp()'),
    ('Uid = os.environ.get("BOT_GUEST_UID", "")', 'Uid = _CFG["uid"]'),
    ('Pw = os.environ.get("BOT_GUEST_PW", "")', 'Pw = _CFG["pw"]'),
    ('REGION_CODE = os.environ.get("BOT_REGION", "BD")', 'REGION_CODE = _CFG["region"]'),
]

def _load_source():
    with open(SRC_FILE, "r", encoding="utf-8") as f:
        src = f.read()
    for old, new in _PATCHES:
        if old not in src:
            raise RuntimeError("bot_worker.py এর গঠন বদলে গেছে, patch করা যায়নি: " + old)
        src = src.replace(old, new, 1)
    return compile(src, SRC_FILE, "exec")

CODE = _load_source()

class _DummyApp:
    """bot_worker এর @app.route গুলো এখানে দরকার নেই (HTTP API এই host নিজেই দেয়)"""
    def route(self, *a, **k):
        return lambda f: f

def _noop(*a, **k):
    pass

LOGIN_SEM = None   # event loop তৈরির পর বসে

class _LoginProxy:
    """অনেক bot একসাথে login করতে গেলে burst এড়াতে: সীমিত concurrency + বিরতি"""
    def __init__(self):
        self.LAST_ERROR = ""
    async def do_login(self, uid, pw, region):
        async with LOGIN_SEM:
            try:
                res = await _REAL_LOGIN.do_login(uid, pw, region)
                self.LAST_ERROR = "" if res else (_REAL_LOGIN.LAST_ERROR or "Login failed")
                return res
            finally:
                await asyncio.sleep(LOGIN_GAP)

# ───────────────────────── একটা bot ─────────────────────────
class PoolBot:
    def __init__(self, key, uid, pw, name, region, auto_leave):
        self.key, self.uid, self.pw, self.name, self.region = key, uid, pw, name, region
        self.auto_leave = bool(auto_leave)
        self.ns = None
        self.task = None
        self.qtask = None
        self.q = asyncio.Queue()
        self.team_code = ""
        self.in_squad = False
        self.last_leave = 0

    def start(self):
        ns = {"__name__": "ax_pool_bot", "__builtins__": builtins,
              "_DummyApp": _DummyApp, "_CFG": {"uid": self.uid, "pw": self.pw, "region": self.region}}
        exec(CODE, ns)
        ns["print"] = _noop                      # token/hex print বন্ধ — CPU ও log দুটোই বাঁচে
        ns["AUTO_LEAVE"] = self.auto_leave
        if _REAL_LOGIN is not None and "login_engine" in ns:
            ns["login_engine"] = _LoginProxy()
        self.ns = ns
        self.task = asyncio.get_running_loop().create_task(self._run())
        self.qtask = asyncio.get_running_loop().create_task(self._worker())

    async def _run(self):
        try:
            await self.ns["StarTinG"]()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    # ---- status ----
    def status(self):
        ns = self.ns
        if ns is None: return "offline"
        st = ns["WORKER_STATE"]
        if st.get("phase") == "login_failed": return "error"
        if ns.get("online_writer") is not None: return "online"
        return "connecting" if st.get("phase") in ("starting", "running") else "offline"

    def view(self):
        ns = self.ns or {}
        bu = ns.get("BOT_UID")
        return {"status": self.status(), "bot_uid": str(bu) if bu else None,
                "error": (ns.get("WORKER_STATE") or {}).get("error", ""),
                "queue": self.q.qsize(), "team_code": self.team_code, "in_squad": self.in_squad}

    # ---- emote job (পুরনো queue-thread এর জায়গায়) ----
    async def enqueue(self, tc, uids, emote_id):
        if self.status() != "online" or self.ns.get("online_writer") is None:
            raise RuntimeError("Bot is offline right now")
        rid = int(time.time() * 1000) % 10000
        self.team_code = tc
        self.in_squad = True
        pos = self.q.qsize() + 1
        self.q.put_nowait((tc, uids, emote_id, rid))
        return rid, pos

    async def _worker(self):
        while True:
            tc, uids, emote_id, rid = await self.q.get()
            ok = True
            try:
                await asyncio.wait_for(self.ns["perform_emote"](tc, uids, emote_id, rid), 45)
            except asyncio.CancelledError:
                raise
            except Exception:
                ok = False
            # emote শেষে bot squad ছেড়ে থাকলে (Auto Leave ON) অথবা কাজ ব্যর্থ হলে lobby থেকে সরবে
            if self.q.empty() and (self.ns.get("AUTO_LEAVE") or not ok):
                self.team_code = ""
                self.in_squad = False
            await asyncio.sleep(0.5)

    async def leave(self):
        """Leave & Solo — squad ছাড়ে, queue খালি করে, lobby থেকে সরে যায় (bot অনলাইনই থাকে)"""
        while not self.q.empty():
            try: self.q.get_nowait()
            except Exception: break
        self.team_code = ""
        self.in_squad = False
        self.last_leave = time.time()
        ns = self.ns
        if ns is None: return False
        w, bu = ns.get("online_writer"), ns.get("BOT_UID")
        if w is None or not bu: return False
        try:
            pkt = await ns["ExiT"](bu, ns["key"], ns["iv"])
            await ns["SEndPacKeT"](None, w, "OnLine", pkt)
            return True
        except Exception:
            return False

    async def stop(self):
        for t in (self.task, self.qtask):
            if t: t.cancel()
        await asyncio.gather(*[t for t in (self.task, self.qtask) if t], return_exceptions=True)
        for n in ("online_writer", "whisper_writer"):
            try:
                w = (self.ns or {}).get(n)
                if w: w.close()
            except Exception:
                pass

# ───────────────────────── registry ─────────────────────────
LOOP = None
BOTS = {}
STATE = {"auto_leave": False}

async def do_sync(accounts, auto_leave):
    STATE["auto_leave"] = bool(auto_leave)
    want = {a["key"]: a for a in accounts}
    for key in list(BOTS):
        b, a = BOTS[key], want.get(key)
        if a is None or (b.uid, b.pw, b.region) != (str(a["uid"]), str(a["password"]), a["region"]):
            await BOTS.pop(key).stop()
    added = 0
    for key, a in want.items():
        if key in BOTS: continue
        b = PoolBot(key, str(a["uid"]), str(a["password"]), a.get("name", ""), a["region"], auto_leave)
        BOTS[key] = b
        b.start()
        added += 1
    return {"ok": True, "added": added, "total": len(BOTS)}

async def do_set_auto_leave(value):
    STATE["auto_leave"] = bool(value)
    for b in list(BOTS.values()):
        b.auto_leave = bool(value)
        if b.ns is not None: b.ns["AUTO_LEAVE"] = bool(value)
    return {"ok": True}

async def do_job(key, tc, uids, emote_id):
    b = BOTS.get(key)
    if not b: return {"status": "error", "message": "Bot not found"}
    try:
        rid, pos = await b.enqueue(tc, uids, emote_id)
    except Exception as e:
        return {"status": "error", "message": str(e)}
    return {"status": "queued", "request_id": rid, "team_code": tc, "uids": uids,
            "emote_id": str(emote_id), "queue_position": pos,
            "message": f"Added to queue at position {pos}. Bot will process soon."}

async def do_leave(keys):
    done = 0
    for k in keys:
        b = BOTS.get(k)
        if b and await b.leave(): done += 1
    return {"ok": True, "count": len(keys), "sent": done}

def snapshot():
    bots = {k: b.view() for k, b in list(BOTS.items())}
    online = sum(1 for v in bots.values() if v["status"] == "online")
    return {"ok": True, "bots": bots, "total": len(bots), "online": online, "ts": time.time()}

# ───────────────────────── HTTP (127.0.0.1 only, token সহ) ─────────────────────────
def run(coro, timeout=8):
    return asyncio.run_coroutine_threadsafe(coro, LOOP).result(timeout)

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def _send(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def _authed(self):
        return bool(TOKEN) and hmac.compare_digest(self.headers.get("X-AX-Token", ""), TOKEN)
    def do_GET(self):
        if not self._authed(): return self._send(401, {"ok": False})
        if self.path == "/ping": return self._send(200, {"ok": True})
        if self.path == "/snapshot": return self._send(200, snapshot())
        self._send(404, {"ok": False})
    def do_POST(self):
        if not self._authed(): return self._send(401, {"ok": False})
        try:
            n = int(self.headers.get("Content-Length", "0") or 0)
            d = json.loads(self.rfile.read(n) or b"{}")
            if self.path == "/sync":
                return self._send(200, run(do_sync(d.get("accounts", []), d.get("auto_leave", False)), 30))
            if self.path == "/job":
                return self._send(200, run(do_job(d["key"], str(d["tc"]), [str(u) for u in d["uids"]], int(d["emote_id"]))))
            if self.path == "/leave":
                return self._send(200, run(do_leave(d.get("keys", []))))
            if self.path == "/auto_leave":
                return self._send(200, run(do_set_auto_leave(d.get("value", False))))
        except Exception as e:
            return self._send(500, {"ok": False, "error": str(e)[:200]})
        self._send(404, {"ok": False})

def _parent_watchdog():
    """manager বন্ধ/crash হলে এই host ও বন্ধ হয় (orphan এড়াতে)"""
    if not PARENT_PID: return
    while True:
        time.sleep(3)
        if os.getppid() != PARENT_PID:
            os._exit(0)

def main():
    global LOOP, LOGIN_SEM
    if not PORT or not TOKEN:
        print("AX_HOST_PORT / AX_HOST_TOKEN দরকার"); sys.exit(2)
    LOOP = asyncio.new_event_loop()
    asyncio.set_event_loop(LOOP)
    LOGIN_SEM = asyncio.Semaphore(LOGIN_CONCURRENCY)
    threading.Thread(target=_parent_watchdog, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    LOOP.run_forever()

if __name__ == "__main__":
    main()
