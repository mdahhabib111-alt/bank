import asyncio, json, os
import httpx
from engine import F, BUILTINS, KEYS, RANK

EVENT_FIELDS = """type amount account_id customer.id customer.segment customer.age_band customer.account_age_days
customer.last_active_days customer.avg_monthly_out customer.home_geo geo device_id rail memo
counterparty.account_id counterparty.bank counterparty.name counterparty.first_seen agent_id card_id
merchant.id merchant.category merchant.country entry_mode biller_category source source_country success
old_device_id new_device_id method beneficiary.account_id beneficiary.bank beneficiary.name ref_seq verdict""".split()

def catalogue():
    lines = ["event." + f for f in EVENT_FIELDS]
    lines += [f"{k}: {v}" for k, v in BUILTINS.items()]
    for n, (agg, field, types, key, win, flt, inc) in F.items():
        lines.append(f"{n}: {agg} {field or ''} of {'/'.join(types)}, same {KEYS[key]}, "
                     f"{f'last {win} min' if win else 'latest'}, {flt}, current event {'counts' if inc else 'excluded'}")
    return "\n".join(lines)

SYSTEM = """Translate each fraud rule's English text into JSON, exactly. Add nothing, fix nothing.
Reply with JSON only: {"rules":[{"id":..,"when":COND,"then":{"decision":"APPROVE|HOLD|DECLINE",
"reason":"ACCOUNT_TAKEOVER|MULE_ACTIVITY|SOCIAL_ENGINEERING_SCAM|CARD_TESTING|DORMANT_REACTIVATION|NONE",
"freeze":bool},"stop":bool}]}
COND is {"fact":k,"op":o,"value":v} or {"all":[..]} or {"any":[..]} or {"not":COND}.
ops: eq neq gt gte lt lte in not_in contains_any is_missing.
"X or more/at least"=gte, "more than"=gt, "X or less/no more than"=lte, "less than"=lt.
"don't check any further rules" => stop true; "keep checking the rest" => false.
freeze true only if the text says to freeze. Keep quoted strings, number types and list order exactly.
If the text mentions something not in the keyword list below, use fact "undefined".
KEYWORDS:
""" + catalogue()

OPS = set("eq neq gt gte lt lte in not_in contains_any is_missing".split())
CACHE = {}

def check(c):
    if "all" in c or "any" in c:
        for x in c.get("all", c.get("any")):
            check(x)
    elif "not" in c:
        check(c["not"])
    else:
        assert isinstance(c["fact"], str) and c["op"] in OPS

async def ask(todo):
    async with httpx.AsyncClient(timeout=6) as client:
        r = await client.post(os.environ["LLM_URL"],
            headers={"Authorization": "Bearer " + os.environ["LLM_API_KEY"]},
            json={"model": os.environ["LLM_MODEL"], "temperature": 0,
                  "messages": [{"role": "system", "content": SYSTEM},
                               {"role": "user", "content": json.dumps(todo, ensure_ascii=False)}]})
        r.raise_for_status()
    text = r.json()["choices"][0]["message"]["content"]
    out = {x["id"]: x for x in json.loads(text[text.index("{"):text.rindex("}") + 1])["rules"]}
    for item in todo:
        x = out[item["id"]]
        check(x["when"])
        assert x["then"]["decision"] in RANK and isinstance(x["stop"], bool) and "reason" in x["then"]
        CACHE[item["text"]] = {k: x[k] for k in ("when", "then", "stop")}

async def attempts(ruleset):
    for n in range(2):
        todo = [{"id": r["id"], "text": r["text"]} for r in ruleset["rules"] if r["text"] not in CACHE]
        try:
            if todo:
                await ask(todo)
            return {"default": ruleset["default"], "rules": [{**r, **CACHE[r["text"]]} for r in ruleset["rules"]]}
        except Exception as e:
            print("compile failed:", repr(e))
    return None

async def compile_rules(ruleset):
    try:
        return await asyncio.wait_for(attempts(ruleset), 7)
    except asyncio.TimeoutError:
        return None
