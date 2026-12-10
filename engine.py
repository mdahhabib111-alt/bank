import unicodedata
from datetime import date, datetime

TR, CASH, CARD, BILL = "TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"
LOGIN, DEV, SIM, RESET = "LOGIN", "DEVICE_CHANGE", "SIM_SWAP", "PASSWORD_RESET"
OUT = (TR, CASH, CARD, BILL)
IN = ("SALARY_CREDIT", "REMITTANCE_IN")
KEYS = {"acc": "account_id", "cust": "customer.id", "card": "card_id",
        "dev": "device_id", "cp": "counterparty.account_id"}

def get(e, path):
    for p in path.split("."):
        e = e.get(p) if isinstance(e, dict) else None
    return e

FILTERS = {
    "": lambda e: True,
    "login failed": lambda e: e.get("success") is False,
    "login succeeded": lambda e: e.get("success") is True,
    "amount at least 10000": lambda e: e.get("amount", 0) >= 10000,
    "amount at most 100": lambda e: "amount" in e and e["amount"] <= 100,
    "payee never paid before": lambda e: get(e, "counterparty.first_seen") is None,
}

# name: (aggregate, field, types, key, window_minutes, filter, current_counts)
F = {}
def add(name, agg, types, key, win=None, field=None, flt="", inc=False):
    F["f." + name] = (agg, field, types, key, win, flt, inc)

add("agents_90m", "distinct", (CASH,), "acc", 90, "agent_id", inc=True)
add("bills_20m", "count", (BILL,), "acc", 20)
for n, w in (("card_30m", 30), ("card_cnt_5m", 5), ("card_count_10m", 10), ("card_txn_15m", 15)):
    add(n, "count", (CARD,), "card", w)
add("card_max_120m", "max", (CARD,), "card", 120, "amount", inc=True)
add("card_max_30m", "max", (CARD,), "card", 30, "amount")
add("cash_count_60m", "count", (CASH,), "cust", 60)
add("cash_max_45m", "max", (CASH,), "acc", 45, "amount")
add("cashouts_10m", "count", (CASH,), "acc", 10)
add("cp_senders_30m", "distinct", (TR,), "cp", 30, "account_id", inc=True)
add("cust_amt_60m", "sum", (TR, LOGIN), "cust", 60, "amount")
add("dev_big_60m", "count", (TR, CASH), "dev", 60, flt="amount at least 10000")
add("dev_fail_30m", "count", (LOGIN,), "dev", 30, flt="login failed")
add("dev_people_60m", "distinct", (LOGIN, TR), "dev", 60, "customer.id")
add("devices_60m", "distinct", (LOGIN,), "cust", 60, "device_id")
add("failed_25m", "count", (LOGIN,), "cust", 25, flt="login failed")
for w in (20, 30, 45, 60):
    add(f"failed_logins_{w}m", "count", (LOGIN,), "cust", w, flt="login failed")
add("last_memo", "last", (TR,), "acc", field="memo")
add("last_out_memo", "last", (TR, CASH), "acc", field="memo")
add("last_reset_method", "last", (RESET,), "cust", field="method")
add("new_device", "last", (DEV,), "cust", field="new_device_id")
for n, t, k, flt in (("device_change", (DEV,), "cust", ""), ("fail", (LOGIN,), "cust", "login failed"),
                     ("login", (LOGIN,), "cust", "login succeeded"), ("out", OUT, "acc", ""),
                     ("reset", (RESET,), "cust", ""), ("sim_swap", (SIM,), "cust", "")):
    add("mins_since_" + n, "since", t, k, flt=flt)
add("out_cnt_60m", "count", OUT, "acc", 60)
for w in (10, 15, 20, 25, 30):
    add(f"out_count_{w}m", "count", OUT, "acc", w)
add("out_new_sum_90m", "sum", (TR,), "acc", 90, "amount", "payee never paid before")
add("out_sum_30m_inc", "sum", OUT, "acc", 30, "amount", inc=True)
for w in (15, 30, 60, 90):
    add(f"out_sum_{w}m", "sum", OUT, "acc", w, "amount")
add("payers_60m", "distinct", (TR,), "cp", 60, "account_id")
add("senders_15m", "distinct", (TR,), "cp", 15, "account_id", inc=True)
add("senders_to_cp_60m", "distinct", (TR,), "cp", 60, "account_id", inc=True)
add("small_card_10m", "count", (CARD,), "card", 10, flt="amount at most 100")
add("tr_max_60m", "max", (TR,), "acc", 60, "amount")

def epoch(ts):
    return datetime.fromisoformat(ts).timestamp()

def feature(name, ev, history):
    agg, field, types, key, win, flt, inc = F[name]
    path = KEYS[key]
    k = get(ev, path)
    if k is None:
        return None
    t = epoch(ev["ts"])
    pool = history + [ev] if inc else history
    m = [e for e in pool if e["type"] in types and get(e, path) == k and FILTERS[flt](e)
         and (win is None or t - win * 60 <= epoch(e["ts"]) <= t)]
    if agg == "count":
        return len(m)
    if agg == "since":
        return int(t - epoch(m[-1]["ts"])) // 60 if m else None
    if agg == "last":
        return get(m[-1], field) if m else None
    vals = [v for v in (get(e, field) for e in m) if v is not None]
    if agg == "distinct":
        return len({(type(v).__name__, v) for v in vals})
    if agg == "sum":
        return sum(vals)
    return max(vals) if vals else None

BUILTINS = {
    "account.balance": "spendable balance before this payment",
    "txn.hour": "hour of day in Dhaka, 0-23",
    "txn.geo_is_home": "location is exactly the home location",
    "txn.amount_pct_of_monthly_avg": "amount as percent of average monthly outgoing",
    "counterparty.is_new": "transfer to a payee never paid before",
    "counterparty.first_seen_days": "days since first paying this payee",
    "counterparty.confirmed_fraud": "payee confirmed as fraudster by analysts",
    "counterparty.mins_since_beneficiary_add": "minutes since this customer added this payee as beneficiary",
}

def builtins(ev, history, balance, fraud):
    pay_avg = ev["amount"] * 100 // max(1, ev["customer"]["avg_monthly_out"])
    out = {"account.balance": balance, "txn.hour": int(ev["ts"][11:13]),
           "txn.geo_is_home": ev["geo"] == ev["customer"]["home_geo"] if "geo" in ev else None,
           "txn.amount_pct_of_monthly_avg": pay_avg}
    if ev["type"] == TR:
        cp, first = ev["counterparty"]["account_id"], ev["counterparty"]["first_seen"]
        out["counterparty.is_new"] = first is None
        out["counterparty.first_seen_days"] = None if first is None else (
            date.fromisoformat(ev["ts"][:10]) - date.fromisoformat(first)).days
        out["counterparty.confirmed_fraud"] = cp in fraud
        adds = [e for e in history if e["type"] == "BENEFICIARY_ADD" and e["customer"]["id"] == ev["customer"]["id"]
                and e["beneficiary"]["account_id"] == cp]
        if adds:
            out["counterparty.mins_since_beneficiary_add"] = int(epoch(ev["ts"]) - epoch(adds[-1]["ts"])) // 60
    return out

def norm(s):
    return unicodedata.normalize("NFC", s).lower()

def test(c, look):
    if "all" in c:
        return all(test(x, look) for x in c["all"])
    if "any" in c:
        return any(test(x, look) for x in c["any"])
    if "not" in c:
        return not test(c["not"], look)
    v, op, w = look(c["fact"]), c["op"], c.get("value")
    if op == "is_missing":
        return v is None
    if v is None:
        return False
    same = lambda a: type(a) is type(v) and a == v
    if op in ("eq", "neq"):
        return type(v) is type(w) and (v == w) == (op == "eq")
    if op in ("gt", "gte", "lt", "lte"):
        if type(v) is not int or type(w) is not int:
            return False
        return {"gt": v > w, "gte": v >= w, "lt": v < w, "lte": v <= w}[op]
    if not isinstance(w, list):
        return False
    if op in ("in", "not_in"):
        return any(map(same, w)) == (op == "in")
    return isinstance(v, str) and any(isinstance(x, str) and norm(x) in norm(v) for x in w)

def facts_in(c):
    if "fact" in c:
        yield c["fact"]
    for x in c.get("all", []) + c.get("any", []) + ([c["not"]] if "not" in c else []):
        yield from facts_in(x)

RANK = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}

def combine(matched, default):
    """ASSUMPTION (verify with Night 0): the strictest decision wins."""
    if not matched:
        return default["decision"], [default["reason"]]
    final = max((r["then"]["decision"] for r in matched), key=RANK.get)
    reasons = [r["then"]["reason"] for r in matched
               if r["then"]["decision"] == final and r["then"]["reason"] != "NONE"]
    return final, list(dict.fromkeys(reasons)) or ["NONE"]

def evaluate(ruleset, ev, history, balance, fraud):
    base = builtins(ev, history, balance, fraud)
    cache = {}
    def look(name):
        if name not in cache:
            if name in F:
                cache[name] = feature(name, ev, history)
            elif name in BUILTINS:
                cache[name] = base.get(name)
            elif name.startswith("event."):
                v = get(ev, name[6:])
                cache[name] = None if isinstance(v, (dict, list)) else v
            else:
                cache[name] = None
        return cache[name]
    rules = sorted((r for r in ruleset["rules"] if r["enabled"]), key=lambda r: (r["priority"], r["id"]))
    facts = {n: look(n) for r in rules for n in facts_in(r["when"]) if n in F or n in BUILTINS}
    matched = []
    for r in rules:
        if test(r["when"], look):
            matched.append(r)
            if r["stop"]:
                break
    return matched, facts
