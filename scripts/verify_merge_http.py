"""End-to-end verification: two stale tabs + real simultaneous HTTP submits.

Two requests.Session objects stand in for two browser tabs: each GETs the
rendered page at "open time", serializes its own edit form including the
hidden baseline, and later POSTs that stale form with local edits.

Usage:
    pip install requests
    python scripts/verify_merge_http.py http://127.0.0.1:5000

WARNING: the script calls /reset on the target and rewrites its data.
"""
import json
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import requests

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:5000"
PASS = []
FAIL = []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  PASS " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))


def reset_and_seed():
    s = requests.Session()
    s.post(f"{BASE}/reset")
    s.post(f"{BASE}/props", data={"name": "杯子", "states": "满, 半, 空"})
    s.post(f"{BASE}/props", data={"name": "钥匙", "states": "挂墙, 桌面, 兜里"})
    for title in ("开场：桌面", "空镜：窗外", "特写：收回杯子"):
        s.post(f"{BASE}/shots", data={"title": title})
    # T1: both cup and key on screen.
    s.post("/shots/1/takes" if False else f"{BASE}/shots/1/takes", data={
        "label": "A 满→半 / 钥匙入兜",
        "prop_1_present": "on", "prop_1_entry": "满", "prop_1_exit": "半",
        "prop_2_present": "on", "prop_2_entry": "挂墙", "prop_2_exit": "兜里",
    })
    s.post(f"{BASE}/shots/1/takes", data={
        "label": "B 满→空",
        "prop_1_present": "on", "prop_1_entry": "满", "prop_1_exit": "空",
    })
    s.post(f"{BASE}/shots/2/takes", data={"label": "A 空镜"})
    s.post(f"{BASE}/shots/2/takes", data={"label": "B 空镜"})
    s.post(f"{BASE}/shots/3/takes", data={
        "label": "A 半→空",
        "prop_1_present": "on", "prop_1_entry": "半", "prop_1_exit": "空",
    })
    r = s.get(f"{BASE}/api/analysis")
    rep = r.json()
    check("seed film initially solvable", rep["valid"])
    check("initial selection [1,3,5]",
          [i["take_id"] for i in rep["selection"]] == [1, 3, 5],
          str([i["take_id"] for i in rep["selection"]]))


ATTR_RE = re.compile(r'([a-zA-Z_:.-]+)(?:\s*=\s*"([^"]*)"|\s*=\s*\'([^\']*)\')?')
TAG_RE = re.compile(r"<(input|select|textarea)\b([^>]*)>(.*?)</\1>|<(input)\b([^>]*)/?>", re.S)


def attrs(text):
    out = {}
    for m in ATTR_RE.finditer(text):
        out[m.group(1)] = m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else "")
    return out


def unescape(v):
    return (v or "").replace("&#34;", '"').replace("&quot;", '"').replace("&#39;", "'") \
        .replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")


def open_tab_form(take_id=1):
    """A 'tab': GET the page and serialize take edit form as the browser would."""
    s = requests.Session()
    html = s.get(f"{BASE}/").text
    m = re.search(
        rf'<form[^>]*action="/takes/{take_id}/edit"[^>]*>(.*?)</form>', html, re.S
    )
    assert m, f"edit form for take {take_id} not found"
    block = m.group(0)
    data = {}
    # inputs (including hidden / checkbox / text)
    for tag in re.finditer(r"<input\b([^>]*)>", block):
        a = attrs(tag.group(1))
        name = a.get("name")
        if not name:
            continue
        itype = a.get("type", "text").lower()
        if itype in ("checkbox", "radio"):
            if "checked" in a or a.get("checked") == "":
                data[name] = a.get("value", "on")
        else:
            data[name] = unescape(a.get("value", ""))
    # selects
    for sm in re.finditer(r"<select\b([^>]*)>(.*?)</select>", block, re.S):
        a = attrs(sm.group(1))
        name = a.get("name")
        if not name:
            continue
        options = re.findall(r"<option\b([^>]*)>(.*?)</option>", sm.group(2), re.S)
        chosen = None
        first = None
        for oa_text, otext in options:
            oa = attrs(oa_text)
            val = unescape(oa.get("value", re.sub(r"<.*?>", "", otext).strip()))
            if first is None:
                first = val
            if "selected" in oa:
                chosen = val
                break
        data[name] = chosen if chosen is not None else first
    # sanity: baseline present and matches snapshot API
    assert "baseline" in data
    return s, data, json.loads(data["baseline"])


def post_tab(tab, take_id=1, json_mode=False):
    s, data, _ = tab
    headers = {"Accept": "application/json"} if json_mode else {}
    return s.post(f"{BASE}/takes/{take_id}/edit", data=data, headers=headers,
                  allow_redirects=True)


def snapshot(take_id=1):
    return requests.get(f"{BASE}/api/takes/{take_id}/snapshot").json()


print("== 0. seed ==")
reset_and_seed()

print("== 1. two tabs: disjoint merge (the reported bug) ==")
tabA = open_tab_form(1)
tabB = open_tab_form(1)
check("both tabs opened with identical baseline", tabA[2] == tabB[2])

# Tab A corrects the key exit 兜里 -> 桌面.
tabA[1]["prop_2_exit"] = "桌面"
rA = post_tab(tabA, json_mode=True)
check("tab A key correction saved (200)", rA.status_code == 200, str(rA.status_code))

# Tab B only changes the cup entry (first appearance is unconstrained),
# leaving every key field at its stale open-time values.
tabB[1]["prop_1_entry"] = "半"
rB = post_tab(tabB)  # normal browser form post -> redirect + flash
check("tab B stale save accepted", rB.status_code == 200)
check("tab B success flash shown", "已按合并后的场记更新" in rB.text)
cur = snapshot(1)
check("key correction survived stale cup-only save",
      cur["props"]["2"]["exit"] == "桌面", cur["props"]["2"]["exit"])
check("cup edit from stale tab applied",
      cur["props"]["1"]["entry"] == "半", cur["props"]["1"]["entry"])
rep = requests.get(f"{BASE}/api/analysis").json()
check("film still solvable after merge", rep["valid"], rep.get("reason") or "")
check("selection still [1,3,5]", [i["take_id"] for i in rep["selection"]] == [1, 3, 5])

print("== 2. two tabs: same item, different value -> conflict, whole submit rejected ==")
tabC = open_tab_form(1)
tabD = open_tab_form(1)
tabC[1]["prop_2_exit"] = "兜里"
check("C save", post_tab(tabC, json_mode=True).status_code == 200)
tabD[1]["prop_2_exit"] = "挂墙"
rD = post_tab(tabD)
check("D conflict page returns 200 after redirect", rD.status_code == 200)
check("conflict headline listed", "整次提交已退回" in rD.text)
check("conflict item names key prop", "钥匙" in rD.text and "出镜/入镜/离镜" in rD.text)
check("conflict shows other partys value", "兜里" in rD.text)
cur = snapshot(1)
check("D value not written; C value kept", cur["props"]["2"]["exit"] == "兜里",
      cur["props"]["2"]["exit"])

print("== 3. stale tab changes same item to the SAME value -> saved ==")
tabE = open_tab_form(1)  # current exit is 兜里
tabE[1]["prop_2_exit"] = "兜里"  # effectively no change from fresh baseline
rE = post_tab(tabE, json_mode=True)
check("same-value save accepted", rE.status_code == 200, str(rE.status_code))

print("== 4. label is an independent item ==")
tabF = open_tab_form(1)
tabG = open_tab_form(1)
tabF[1]["label"] = "A-改名"
check("F rename saved", post_tab(tabF, json_mode=True).status_code == 200)
tabG[1]["prop_1_exit"] = "半"  # restore/keep exit 半 explicitly
rG = post_tab(tabG, json_mode=True)
check("G prop save accepted on stale label", rG.status_code == 200)
sg = rG.json()["snapshot"]
check("renamed label preserved by G", sg["label"] == "A-改名", sg["label"])

print("== 5. merged continuity change updates viability ==")
tabH = open_tab_form(1)
tabH[1]["prop_1_exit"] = "空"  # now cannot feed T5 entering 半
rH = post_tab(tabH, json_mode=True)
check("breaking merge saved", rH.status_code == 200)
an = rH.json()["analysis"]
check("analysis flips unsolvable", an["valid"] is False)
check("first failing shot is #3", an["failing_shot_id"] == 3, str(an["failing_shot_id"]))
viable3 = an["shots"][2]["viable_take_ids"]
check("T5 no longer viable", 5 not in viable3, str(viable3))

print("== 6. real simultaneous HTTP submits against gunicorn (2w x 4t) ==")
# restore a known base first
requests.post(f"{BASE}/reset")
requests.post(f"{BASE}/props", data={"name": "P", "states": "s0,s1,s2,s3,s4,s5,s6,s7,s8,s9,a,b"})
requests.post(f"{BASE}/shots", data={"title": "S"})
requests.post(f"{BASE}/shots/1/takes", data={
    "label": "base", "prop_1_present": "on",
    "prop_1_entry": "s0", "prop_1_exit": "s1"})
_snap0 = snapshot(1)
base_data = {"label": "base",
             "baseline": json.dumps({"label": _snap0["label"], "props": _snap0["props"]},
                                    ensure_ascii=False),
             "prop_1_present": "on", "prop_1_entry": "s0", "prop_1_exit": "s1"}

n = 12
barrier = threading.Barrier(n)


def unique_label_worker(i):
    barrier.wait()
    payload = dict(base_data, label=f"R{i}")
    r = requests.post(f"{BASE}/takes/1/edit?format=json", data=payload)
    return r.status_code


with ThreadPoolExecutor(max_workers=n) as ex:
    statuses = list(ex.map(unique_label_worker, range(n)))
check("unique-label race: exactly one 200", statuses.count(200) == 1, str(statuses))
check("unique-label race: other eleven 409", statuses.count(409) == n - 1, str(statuses))
final_label = snapshot(1)["label"]
check("final label is one of the racers", re.fullmatch(r"R\d+", final_label or "") is not None,
      final_label)

# same-value burst
base2 = {"label": final_label,
         "baseline": json.dumps({"label": final_label, "props": snapshot(1)["props"]},
                                ensure_ascii=False),
         "prop_1_present": "on", "prop_1_entry": "s0", "prop_1_exit": "s1"}
barrier2 = threading.Barrier(n)


def same_worker(_):
    barrier2.wait()
    payload = dict(base2, label="together", prop_1_exit="s2")
    r = requests.post(f"{BASE}/takes/1/edit", data=payload,
                       headers={"Accept": "application/json"})
    return r.status_code


with ThreadPoolExecutor(max_workers=n) as ex:
    statuses2 = list(ex.map(same_worker, range(n)))
check("identical-value race: all 200", statuses2 == [200] * n, str(statuses2))
cur = snapshot(1)
check("together label persisted", cur["label"] == "together", cur["label"])
check("s2 exit persisted", cur["props"]["1"]["exit"] == "s2", cur["props"]["1"]["exit"])

# mixed atomic race: unique label + unique exit in each tx
base3_obj = {"label": "together", "props": cur["props"]}
base3 = {"label": "together", "baseline": json.dumps(base3_obj, ensure_ascii=False),
         "prop_1_present": "on", "prop_1_entry": "s0", "prop_1_exit": "s2"}
barrier3 = threading.Barrier(8)
unique_exits = ["s3", "s4", "s5", "s6", "s7", "s8", "s9", "a"]


def mixed_worker(i):
    barrier3.wait()
    payload = dict(base3, label=f"M{i}", prop_1_exit=unique_exits[i])
    r = requests.post(f"{BASE}/takes/1/edit?format=json", data=payload)
    body = r.json() if r.headers.get("Content-Type", "").startswith("application/json") else {}
    return r.status_code, i, body


with ThreadPoolExecutor(max_workers=8) as ex:
    results = list(ex.map(mixed_worker, range(8)))
winners = [(sc, i) for sc, i, _ in results if sc == 200]
check("mixed race: exactly one winner", len(winners) == 1, str([r[0] for r in results]))
if winners:
    wi = winners[0][1]
    cur = snapshot(1)
    check("winner label+exit consistent",
          cur["label"] == f"M{wi}" and cur["props"]["1"]["exit"] == unique_exits[wi],
          f"{cur['label']} {cur['props']['1']['exit']} vs winner {wi}")
loser_conflict_counts = [len(b.get("conflicts", [])) for sc, _, b in results if sc == 409]
check("losers see both contested items (2 conflicts each)",
      loser_conflict_counts and all(c == 2 for c in loser_conflict_counts),
      str(loser_conflict_counts))

print()
print(f"PASSED {len(PASS)} / {len(PASS) + len(FAIL)}")
if FAIL:
    print("FAILURES:", FAIL)
    sys.exit(1)
print("ALL E2E CHECKS PASSED")
