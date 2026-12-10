import asyncio, json, re, time
from datetime import datetime
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import engine
from compiler import compile_rules

app = FastAPI()
SESSIONS = {}
S, I, B = str, int, bool
CUSTOMER = {"id": S, "segment": {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"},
            "age_band": {"18-25", "26-35", "36-45", "46-59", "60+"}, "account_age_days": I,
            "last_active_days": I, "avg_monthly_out": I, "home_geo": S}
PAY = {"customer": CUSTOMER, "account_id": S, "amount": "amount"}
RULESET = {"version": S, "default": {"decision": S, "reason": S},
           "rules": [{"id": S, "priority": I, "enabled": B, "text": S}]}
SCHEMA = {
    "ANALYST_VERDICT": {"ref_seq": I, "verdict": {"FRAUD", "LEGIT"}},
    "BENEFICIARY_ADD": {"customer": CUSTOMER, "beneficiary": {"account_id": S, "bank": S, "name": S}},
    "BILL_PAY": {**PAY, "biller_category": S},
    "CARD_TXN": {**PAY, "card_id": S, "merchant": {"id": S, "category": S, "country": S},
                 "entry_mode": {"ONLINE", "POS"}},
    "DEVICE_CHANGE": {"customer": CUSTOMER, "old_device_id": S, "new_device_id": S},
    "LOGIN": {"customer": CUSTOMER, "device_id": S, "geo": S, "success": B},
    "MFS_CASHOUT": {**PAY, "agent_id": S, "geo": S, "memo": "memo"},
    "PASSWORD_RESET": {"customer": CUSTOMER, "device_id": S, "method": S},
    "REMITTANCE_IN": {**PAY, "source_country": S},
    "RULES_UPDATE": {"rules": RULESET},
    "SALARY_CREDIT": {**PAY, "source": S},
    "SESSION_END": {},
    "SESSION_START": {"config": {"night_start": "ts", "night_end": "ts", "hold_capacity_per_hour": I,
        "gap_timeout_ms": I, "accounts": [{"account_id": S, "customer_id": S, "balance": I}], "rules": RULESET}},
    "SIM_SWAP": {"customer": CUSTOMER},
    "TRANSFER": {**PAY, "rail": {"NPSB", "BEFTN", "RTGS", "INTERNAL"}, "device_id": S, "geo": S,
        "counterparty": {"account_id": S, "bank": S, "name": S, "first_seen": "date"}, "memo": "memo"},
}

class Bad(Exception):
    def __init__(self, code, status=400):
        self.code, self.status = code, status

def clean(v, spec):
    """Validate v and drop fields that are not listed."""
    if isinstance(spec, dict):
        if not isinstance(v, dict):
            raise Bad("INVALID_FIELD")
        out = {}
        for k, s in spec.items():
            if s == "memo" and v.get(k) is None:
                continue
            if k not in v or (v[k] is None and s != "date"):
                raise Bad("MISSING_FIELD")
            out[k] = clean(v[k], s)
        return out
    ok = True
    if isinstance(spec, list):
        if isinstance(v, list):
            return [clean(x, spec[0]) for x in v]
        ok = False
    elif isinstance(spec, set):
        ok = isinstance(v, str) and v in spec
    elif spec == "amount":
        ok = type(v) is int and v > 0
    elif spec == "memo":
        ok = isinstance(v, str)
    elif spec in ("ts", "date"):
        pat = r"\d{4}-\d\d-\d\d" + (r"T\d\d:\d\d:\d\d\+06:00" if spec == "ts" else "")
        ok = v is None or (isinstance(v, str) and bool(re.fullmatch(pat, v)))
        if ok and v:
            try:
                datetime.fromisoformat(v)
            except ValueError:
                ok = False
    else:
        ok = type(v) is spec
    if not ok:
        raise Bad("INVALID_FIELD")
    return v

class Night:
    def __init__(self, cfg):
        self.next, self.pending, self.done = 1, {}, {}
        self.lock, self.watcher = asyncio.Lock(), None
        self.gap = cfg["gap_timeout_ms"] / 1000
        self.capacity = cfg["hold_capacity_per_hour"]
        self.balance = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        self.history, self.holds, self.used = [], {}, {}
        self.frozen, self.fraud = set(), set()
        self.rules = {"default": cfg["rules"]["default"], "rules": []}

def reply(decision="ACK", reasons=("NONE",), matched=(), actions=()):
    return {"decision": decision, "reason_codes": list(reasons),
            "matched_rules": list(matched), "actions": list(actions)}

def money(n, ev):
    acc, amt, bal = ev["account_id"], ev["amount"], n.balance
    internal = ev.get("rail") == "INTERNAL" and ev["counterparty"]["account_id"]
    facts, rules_text = {}, "pipeline check"
    if ev["type"] in engine.IN:
        bal[acc] += amt
        res = reply("APPROVE")
    elif acc in n.frozen:
        res = reply("DECLINE", ["ACCOUNT_FROZEN"])
    elif bal[acc] < amt:
        res = reply("DECLINE", ["INSUFFICIENT_FUNDS"])
    else:
        matched, facts = engine.evaluate(n.rules, ev, n.history, bal[acc], n.fraud)
        decision, reasons = engine.combine(matched, n.rules["default"])
        hour = ev["ts"][:13]
        if decision == "HOLD":
            if n.used.get(hour, 0) >= n.capacity:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                n.used[hour] = n.used.get(hour, 0) + 1
                n.holds[ev["seq"]] = (acc, amt, internal)
                bal[acc] -= amt
        actions = []
        if decision == "APPROVE":
            bal[acc] -= amt
            if internal:
                bal[internal] += amt
        elif decision == "DECLINE" and any(
                r["then"]["decision"] == "DECLINE" and r["then"].get("freeze") for r in matched):
            n.frozen.add(acc)
            actions = [{"type": "FREEZE", "account_id": acc}]
        ids = [r["id"] for r in matched]
        rules_text = "rules " + (", ".join(ids) or "none (default)")
        res = reply(decision, reasons, ids, actions)
    res.update(balance_after=bal[acc], facts=facts,
               explanation=f"{res['decision']} ({', '.join(res['reason_codes'])}) by {rules_text}.")
    return res

def verdict(n, ev):
    ref = ev["ref_seq"]
    old = next((e for e in n.history if e["seq"] == ref), None)
    hold = n.holds.pop(ref, None)
    if hold:
        acc, amt, internal = hold
        if ev["verdict"] == "FRAUD":
            n.balance[acc] += amt
        elif internal:
            n.balance[internal] += amt
    if old and old["type"] == "TRANSFER" and ev["verdict"] == "FRAUD":
        n.fraud.add(old["counterparty"]["account_id"])

async def process(n, ev, task):
    status, body = 200, reply()
    t = ev["type"]
    if t in ("SESSION_START", "RULES_UPDATE"):
        compiled = await task
        if compiled:
            n.rules = compiled
        else:
            status, body = 422, {"error": "COMPILATION_FAILED"}
    elif "amount" in ev:
        body = money(n, ev)
    elif t == "ANALYST_VERDICT":
        verdict(n, ev)
    n.history.append(ev)
    return status, body

async def drain(n):
    async with n.lock:
        while n.next in n.pending:
            key, ev, task, fut = n.pending[n.next]
            try:
                result = await process(n, ev, task)
            except Exception as e:
                print("error:", repr(e))
                result = 500, {"error": "INTERNAL"}
            n.done[n.next] = (key, result)
            del n.pending[n.next]
            n.next += 1
            fut.set_result(result)

async def watch(n):
    seen, since = None, 0
    while n.pending:
        await asyncio.sleep(0.05)
        if not n.pending or n.next in n.pending:
            continue
        if seen != n.next:
            seen, since = n.next, time.monotonic()
        elif time.monotonic() - since >= n.gap:
            n.next = min(n.pending)
            await drain(n)

async def handle(raw):
    sid, seq, t = raw.get("session_id"), raw.get("seq"), raw.get("type")
    for k in ("session_id", "seq", "type", "ts", "received_at"):
        if raw.get(k) is None:
            raise Bad("MISSING_FIELD")
    if type(t) is not str or type(sid) is not str or type(seq) is not int or seq < 1:
        raise Bad("INVALID_FIELD")
    if t not in SCHEMA:
        raise Bad("UNKNOWN_TYPE")
    ev = clean(raw, {"session_id": S, "seq": I, "type": S, "ts": "ts", "received_at": "ts", **SCHEMA[t]})
    key = json.dumps(raw, sort_keys=True)
    n = SESSIONS.get(sid)
    if n:
        old = n.done.get(seq) or n.pending.get(seq)
        if old:
            if old[0] != key:
                raise Bad("PAYLOAD_MISMATCH", 409)
            return await asyncio.shield(old[3]) if seq in n.pending else old[1]
        if seq < n.next:
            raise Bad("STALE_SEQ", 409)
    elif t != "SESSION_START":
        raise Bad("UNKNOWN_SESSION")
    else:
        n = SESSIONS[sid] = Night(ev["config"])
    if "amount" in ev:
        cp = ev["counterparty"]["account_id"] if ev.get("rail") == "INTERNAL" else None
        if ev["account_id"] not in n.balance or (cp and cp not in n.balance):
            raise Bad("UNKNOWN_ACCOUNT")
    rs = ev["config"]["rules"] if t == "SESSION_START" else ev.get("rules")
    task = asyncio.create_task(compile_rules(rs)) if rs else None
    fut = asyncio.get_running_loop().create_future()
    n.pending[seq] = (key, ev, task, fut)
    asyncio.create_task(drain(n))
    if n.watcher is None or n.watcher.done():
        n.watcher = asyncio.create_task(watch(n))
    return await asyncio.shield(fut)

@app.get("/health")
async def health():
    return {"status": "ok"}

@app.post("/decide")
async def decide(request: Request):
    try:
        try:
            raw = json.loads(await request.body())
            assert isinstance(raw, dict)
        except Exception:
            raise Bad("MALFORMED_JSON")
        status, body = await handle(raw)
    except Bad as e:
        status, body = e.status, {"error": e.code}
    return JSONResponse(body, status)
