#!/usr/bin/env python3
"""智能问答同步(2026-12-22 深检)的沙盘模拟脚本 —— 真实 HTTP 打本地栈,只测边界与对抗输入。

主路径回归在 tools/e2e_sync_20261221.py;本脚本只放"容易断、平时不走"的场景:
  upload-block  上传大 PDF 期间事件循环是否被堵(并发探针量另一端点的最大延迟)
  no-evidence   范围内问题 × 零召回库:检索层是否仍调 LLM、是否回 no_evidence 状态位
  route-price   价目/证书类问句的一级路由落点(metrology 还是 knowledge_graph)
  hypernym      find_entities 四级匹配的上位词通道(3/4 级是否生效)
  selector      选择器提示词里各判定规则是否齐、语序是否与上游一致

用法:
  .venv/Scripts/python.exe tools/sandbox_sync_20261222.py --base http://127.0.0.1:18082 <场景>...
"""
import argparse
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime

BASE = "http://127.0.0.1:18080"


def _req(path, body=None, method="GET", timeout=300, headers=None, raw=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    hdrs = {"Content-Type": "application/json"}
    hdrs.update(headers or {})
    req = urllib.request.Request(BASE + path, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def _get(path, **kw):
    return json.loads(_req(path, **kw))


def _post(path, body, **kw):
    return json.loads(_req(path, body=body, method="POST", **kw))


def _delete(path, **kw):
    try:
        return json.loads(_req(path, method="DELETE", **kw))
    except urllib.error.HTTPError as e:
        return {"httpError": e.code, "body": e.read().decode("utf-8", "replace")[:200]}


def _upload(kb_id, filename, content, ctype):
    boundary = "----sandbox" + str(int(time.time() * 1000))
    crlf = b"\r\n"
    body = b"".join([
        ("--%s" % boundary).encode() + crlf,
        ('Content-Disposition: form-data; name="files"; filename="%s"' % filename).encode() + crlf + crlf,
        ("Content-Type: %s" % ctype).encode() + crlf + crlf,
        content,
        crlf + ("--%s--" % boundary).encode() + crlf,
    ])
    return json.loads(_req("/api/packs/knowledge_graph/kbs/%s/documents" % kb_id, raw=body,
                           method="POST", timeout=600,
                           headers={"Content-Type": "multipart/form-data; boundary=%s" % boundary}))


def _new_kb(name, description="沙盘临时库"):
    return _post("/api/packs/knowledge_graph/kbs", {"name": name, "description": description})


def _drop_kb(kb_id):
    if kb_id:
        _delete("/api/packs/knowledge_graph/kbs/%s" % kb_id)


def chat(message, packs=("metrology_assistant",), conv=None, timeout=300, pack_params=None):
    body = {"message": message}
    if packs is not None:
        body["packs"] = list(packs)
    if pack_params:
        body["pack_params"] = pack_params
    if conv:
        body["conversation_id"] = conv
    raw = _req("/api/config/chat", body=body, method="POST", timeout=timeout)
    events, name = [], None
    for line in raw.split("\n"):
        if line.startswith("event: "):
            name = line[7:].strip()
        elif line.startswith("data: "):
            try:
                data = json.loads(line[6:])
            except Exception:
                data = line[6:]
            events.append((name, data))
    return events


def _result_of(events):
    for name, data in events:
        if name == "result" and isinstance(data, dict):
            return data
    return {}


# ── 场景 1:上传期事件循环阻塞 ─────────────────────────────────
def scenario_upload_block(args):
    sys.path.insert(0, "tools")
    from make_pdf_fixture import make_cjk_pdf
    page = ("第一章 总则\n本规程规定了压力表、扭矩扳手与数字压力计的强制检定要求,"
            "适用于贸易结算、安全防护、医疗卫生与环境监测用计量器具。\n" * 12)
    pdf = make_cjk_pdf([page] * args.pages)
    # 离线量一次纯解析耗时,给"卡了多久"一个对照
    from sdk.doc_parser import parse_to_text
    t0 = time.perf_counter()
    parse_to_text("大文件.pdf", pdf, ocr=False)
    parse_s = time.perf_counter() - t0

    kb = _new_kb("沙盘-上传卡顿-%s" % datetime.now().strftime("%H%M%S"))
    kb_id = kb.get("id")
    lat, stop = [], threading.Event()

    def probe():
        while not stop.is_set():
            t = time.perf_counter()
            try:
                urllib.request.urlopen(BASE + "/api/auth/config", timeout=120).read()
            except Exception as e:  # noqa: BLE001
                lat.append((t, -1.0, str(e)[:60]))
                continue
            lat.append((t, time.perf_counter() - t, ""))
            time.sleep(0.05)

    th = threading.Thread(target=probe, daemon=True)
    th.start()
    time.sleep(0.6)
    t0 = time.perf_counter()
    resp = _upload(kb_id, "沙盘大文件.pdf", pdf, "application/pdf")
    up_s = time.perf_counter() - t0
    time.sleep(0.6)
    stop.set()
    th.join(timeout=5)
    in_window = [l for l in lat if t0 - 0.05 <= l[0] <= t0 + up_s + 0.2]
    quiet = [l[1] for l in lat if l[1] >= 0 and not (t0 - 0.05 <= l[0] <= t0 + up_s + 0.2)]
    print("PDF: %d 页 / %.1f MB | 离线纯解析 %.2fs" % (args.pages, len(pdf) / 1e6, parse_s))
    print("上传响应: %s" % json.dumps(resp, ensure_ascii=False)[:160])
    print("上传端点耗时: %.2fs" % up_s)
    print("探针(并发 GET /api/auth/config): 上传窗口内最大延迟 %.2fs | 窗口外基线最大 %.3fs | 采样 %d 次"
          % (max([l[1] for l in in_window] or [0]), max(quiet or [0]), len(lat)))
    blocked = max([l[1] for l in in_window] or [0])
    print("结论: %s" % ("上传期间事件循环被堵(其它请求排队等解析)" if blocked > 1.0
                       else "上传期间其它请求不被阻塞"))
    for it in resp.get("items", []):
        if it.get("ok"):
            doc = (it.get("document") or {}).get("id")
            if doc:
                _delete("/api/packs/knowledge_graph/kbs/%s/documents/%s" % (kb_id, doc))
    _drop_kb(kb_id)


# ── 场景 2:范围内问题 × 零召回 ───────────────────────────────
def scenario_no_evidence(args):
    """空库 + 宽泛收录范围声明 → 问题在范围内但库里没有任何文档片段。"""
    kb = _new_kb("沙盘-零召回-%s" % datetime.now().strftime("%H%M%S"),
                 "本库收录计量器具检定规程、校准规范及其技术要求。")
    kb_id = kb.get("id")
    try:
        # 检索测试端点:只打这个空库(kb=库名),直接看检索层返回(是否带 no_evidence、answer 是什么)
        r = _post("/api/packs/knowledge_graph/search",
                  {"query": "压力表的检定周期是多久", "kb": kb.get("name")})
        print("检索层返回键: %s" % sorted(r.keys()))
        print("  intent.out_of_scope = %s | no_evidence = %s | chunks = %d | answer = %r"
              % ((r.get("intent") or {}).get("out_of_scope"), r.get("no_evidence"),
                 len(r.get("chunks") or []), (r.get("answer") or "")[:60]))
        # 对话链同库再走一遍:零召回时是否仍产生回答流(answer_delta = LLM 在生成)
        ev = chat("压力表的检定周期是多久", packs=("knowledge_graph",),
                  pack_params={"knowledge_graph": {"kb": kb.get("name")}})
        deltas = [d for n, d in ev if n == "answer_delta"]
        res = _result_of(ev)
        art = res.get("data") or {}
        print("对话链(knowledge_graph,指定空库): answer_delta 事件 %d 个, 累计 %d 字"
              % (len(deltas), len("".join(str(d) for d in deltas))))
        print("  artifact.type=%s answer_kind=%s | answer=%r"
              % (art.get("type"), art.get("answer_kind"), (art.get("answer") or "")[:60]))
    finally:
        _drop_kb(kb_id)


# ── 场景 3:价目/证书类问句路由 ───────────────────────────────
def scenario_route_price(args):
    """不带 packs 声明 → 走全量一级路由(独立页/门户入口同款),看落点。"""
    for q in args.questions.split("||"):
        ev = chat(q, packs=None)
        res = _result_of(ev)
        art = res.get("data") or {}
        stages = [(d.get("stage"), d.get("detail") or {}) for n, d in ev if n == "stage" and isinstance(d, dict)]
        route = next((det for st, det in stages if st == "classify_intent"), {})
        print("问: %s\n  → 一级路由: %s | 制品 pack=%s type=%s | 阶段: %s"
              % (q, {k: route.get(k) for k in ("pack", "tool", "reason") if k in route} or route,
                 art.get("pack"), art.get("type"), [st for st, _ in stages][:7]))


# ── 场景 4:上位词通道四级匹配 ────────────────────────────────
def scenario_hypernym(args):
    """直接在图存储层造带 extra.hypernyms 的节点,逐级验证。"""
    from sdk.graph_store import get_graph_store, normalize_name
    # scope 必须是 UUID(服务端签发口径):随机 UUID 建临时子图,场景结束 delete_scope 清掉
    import uuid
    scope = str(uuid.uuid4())
    g = get_graph_store("knowledge_graph")
    ents = [
        {"normalized_name": "精密压力表", "name": "精密压力表", "type": "instrument",
         "hypernyms": ["压力仪表"], "chunk_id": "c1"},
        {"normalized_name": "数字压力计", "name": "数字压力计", "type": "instrument",
         "hypernyms": ["压力仪表"], "chunk_id": "c1"},
    ]
    try:
        g.upsert_batch(scope, "doc-sandbox", ents, [])
    except Exception as e:  # noqa: BLE001
        print("造数失败(跳过): %r" % e)
        return
    try:
        def names(terms):
            return sorted(x["name"] for x in g.find_entities(scope, terms, limit=20))
        print("节点上位词:", {x["name"]: x.get("hypernyms") for x in g.list_entities(scope)})
        print("L1 精确  词=压力仪表            →", names(["压力仪表"]), " (期望含2个下位)")
        print("L2 前缀  词=压力仪(前缀命中上位词) →", names(["压力仪"]), " (上游期望含2个)")
        print("L3 包含  词=压力仪表检定规程      →", names(["压力仪表检定规程"]), " (上游期望含2个)")
        print("L4 反向  词=关于压力仪表的相关要求 →", names(["关于压力仪表的相关要求"]), " (上游期望含2个)")
        print("对照 词=扭矩扳手(无关节点)      →", names(["扭矩扳手"]), " (期望空)")
    finally:
        g.delete_scope(scope)


# ── 场景 5:选择器提示词规则清单 ──────────────────────────────
def scenario_selector(args):
    from domains.metrology_assistant.tools import assistant as m
    captured = {}

    class _LLM:
        def chat_json(self, messages, **kw):
            captured["prompt"] = messages[0]["content"]
            return {"scenario": "other"}

    m._select_capability(_LLM(), "那压力表呢", {}, None, {"s1": {"label": "强检判定", "intent": "x"}},
                         flow={"scenario": "s1", "slots": {"instrument": "扭矩扳手"}})
    p = captured.get("prompt") or ""
    rules = [
        ("意图优先于名词匹配", "问句表达的意图" in p and "优先于句中名词匹配" in p),
        ("判 other 前确认意图不在能力范围", "判 other 前" in p),
        ("纯编号判进度查询", "仅由一个编号组成" in p),
        ("省略问法沿用最近话题", "沿用背景中最近话题的能力" in p),
        ("继承优先于按新对象名匹配", "继承优先于按新对象名匹配" in p),
        ("省略问法 standalone 写成完整问句", "standalone 把新对象与该能力的意图写成完整问句" in p),
        ("不得仅因出现他能力可接受的值就切换(带编号例)", "如某个编号" in p),
        ("进行中 flow 锚定行", "进行中的能力(最新话题)" in p),
        ("「判定规则」标签只出现一次", p.count("判定规则:") == 1),
    ]
    for name, ok in rules:
        print("  %s | %s" % ("PASS" if ok else "FAIL", name))
    order = [p.find(k) for k in ("优先于句中名词匹配", "仅由一个编号组成", "沿用背景中最近话题的能力", "继承优先于")]
    print("  规则出现位置(上游顺序应为 意图优先<编号<省略<继承):", order,
          "PASS" if order == sorted(order) and -1 not in order else "FAIL")


SCENARIOS = {
    "upload-block": scenario_upload_block,
    "no-evidence": scenario_no_evidence,
    "route-price": scenario_route_price,
    "hypernym": scenario_hypernym,
    "selector": scenario_selector,
}


def main():
    global BASE
    # 图存储/解析器的进程内直调(hypernym/upload-block 场景)需要 <backend>/src 与 tools 在路径上
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    # 进程内直调图存储要 DATABASE_URL:沿用 .env(项目根 .env 与 backend/.env,已存在的环境变量优先)
    for env_file in (os.path.join(os.path.dirname(root), ".env"), os.path.join(root, ".env")):
        if not os.path.isfile(env_file):
            continue
        for ln in open(env_file, encoding="utf-8"):
            m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", ln)
            if m and m.group(1) not in os.environ:
                os.environ[m.group(1)] = m.group(2).strip('"').strip("'")
    sys.path.insert(0, os.path.join(root, "src"))
    sys.path.insert(0, os.path.join(root, "tools"))
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--pages", type=int, default=1500)
    ap.add_argument("--questions", default="数字压力表检测费多少钱||委托单 BJ2026 检测到哪一步了||你们能检角膜曲率计吗")
    ap.add_argument("scenarios", nargs="+", choices=sorted(SCENARIOS))
    args = ap.parse_args()
    BASE = args.base.rstrip("/")
    for s in args.scenarios:
        print("\n===== 沙盘场景: %s =====" % s)
        try:
            SCENARIOS[s](args)
        except Exception as e:  # noqa: BLE001
            print("场景异常: %r" % e)


if __name__ == "__main__":
    main()
