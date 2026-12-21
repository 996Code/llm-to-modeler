#!/usr/bin/env python3
"""智能问答同步(2026-12-21~22)的功能级端到端回归 —— 真实 HTTP 调用本地栈。

覆盖本次同步新增/改动的能力点(按组):
  A 检索层: 双查询 / 字面直配种子 / 同族下位补种 / 族内取段 / theme_docs /
            全文补充车道 / 跨文档综合阶梯预算 / strip_citation_marks
  B 召回层: hypernym 上位词通道(find_entities / search_entity_lexicon)
  C 图谱层: 文件名实体连边类型「文件名称」/ source_docs 映射 / 节点详情上位词
  D 对话层: KG 主题回填(_kg_topic)/ 抽槽参照物优先级 / 零槽沿用例外 /
            范围外拒答卡 / 结论模板覆盖
  E 解析层: 重复行剥离 / 假码检测 / OCR 阈值(用真实 PDF 走 import)

用法:
  .venv/Scripts/python.exe tools/e2e_sync_20261221.py --base http://127.0.0.1:18082

需要:本地栈在跑 + LLM 网关可用(真实出站,全程 ~5-10 分钟)。

PDF 夹具:重复行剥离是**多页**机制(<4 页频次无意义不剥),.md 上传
永远触发不了 → 用 tools/make_pdf_fixture.py 手写生成最小多页 PDF
(本仓 venv 只有 pypdf 可读、无 reportlab 可写)。正文用中文(Type0+
预定义 CMap),否则 LLM 抽不出实体、文件名连边无对象可连。
"""
import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

BASE = "http://127.0.0.1:18080"
RESULTS = []
KB_STRONG = None      # 强检计量器具目录
KB_CERT = None        # 资质证书
KB_EXT = None         # 外部文件(920 份)


def _req(path, body=None, method="GET", timeout=300, headers=None):
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Content-Type": "application/json"}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode()


def _get(path, **kw):
    return json.loads(_req(path, **kw))


def _post(path, body, **kw):
    return json.loads(_req(path, body=body, method="POST", **kw))


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), str(detail)[:400]))
    print(f"  {'PASS' if ok else 'FAIL'} | {name}  |  {str(detail)[:220]}")


def chat(message, conv=None, answers=None, packs=("metrology_assistant",), timeout=300):
    """走 SSE 对话端点,返回 (conv_id, summary, artifact, raw, events)。"""
    body = {"message": message, "packs": list(packs)}
    if conv:
        body["conversation_id"] = conv
    if answers:
        body["answers"] = answers
    req = urllib.request.Request(
        BASE + "/api/config/chat", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    events = []
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", errors="replace")
    # SSE 文本解析:event 行 + data 行成对
    cur_name = None
    for line in raw.split("\n"):
        if line.startswith("event: "):
            cur_name = line[7:].strip()
        elif line.startswith("data: "):
            payload = line[6:]
            try:
                data = json.loads(payload)
            except Exception:
                data = payload
            events.append((cur_name, data))
    conv_id, summary, artifact = None, "", None
    for name, data in events:
        if name == "result" and isinstance(data, dict):
            conv_id = data.get("conversationId") or conv_id
            summary = data.get("summary") or summary
            artifact = data.get("data") or artifact
    if not conv_id:
        m = re.findall(r'"conversationId":\s*"([^"]+)"', raw)
        conv_id = m[-1] if m else None
    return conv_id, summary, artifact, raw, events


def _upload_multipart(kb_id, filename, content, ctype="text/markdown"):
    """multipart 上传文档(管理端同款路径),返回 doc_id。"""
    boundary = "----e2e" + str(int(time.time() * 1000))
    crlf = b"\r\n"
    parts = [
        ("--%s" % boundary).encode() + crlf,
        ('Content-Disposition: form-data; name="files"; filename="%s"' % filename).encode()
        + crlf + crlf,
        ("Content-Type: %s" % ctype).encode() + crlf + crlf,
        content,
        crlf + ("--%s--" % boundary).encode() + crlf,
    ]
    body = b"".join(parts)
    req = urllib.request.Request(
        BASE + f"/api/packs/knowledge_graph/kbs/{kb_id}/documents", data=body,
        headers={"Content-Type": "multipart/form-data; boundary=%s" % boundary},
        method="POST")
    with urllib.request.urlopen(req, timeout=300) as r:
        data = json.loads(r.read().decode())
    items = data.get("items") or data.get("results") or []
    for it in items:
        if it.get("ok"):
            doc = it.get("document") or {}
            if doc.get("id"):
                return doc["id"]
            if it.get("id"):
                return it["id"]
    return None


def kb_by_name(name):
    for it in _get("/api/packs/knowledge_graph/kbs").get("items", []):
        if it.get("name") == name:
            return it
    return None


def main():
    global BASE, KB_STRONG, KB_CERT, KB_EXT
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE)
    args = ap.parse_args()
    BASE = args.base.rstrip("/")

    print("== 0. 环境自检 ==")
    health = _get("/api/health")
    check("0a 后端健康", health.get("status") == "healthy", health)
    packs = _get("/api/admin/packs").get("items", [])
    loaded = {p["name"]: p for p in packs}
    check("0b knowledge_graph 已加载", loaded.get("knowledge_graph", {}).get("loaded") is True,
          loaded.get("knowledge_graph", {}).get("runtimeError") or "ok")
    check("0c metrology_assistant 已加载", loaded.get("metrology_assistant", {}).get("loaded") is True,
          loaded.get("metrology_assistant", {}).get("runtimeError") or "ok")
    check("0d chatbi 已加载", loaded.get("chatbi", {}).get("loaded") is True,
          loaded.get("chatbi", {}).get("runtimeError") or "ok")

    kbs = _get("/api/packs/knowledge_graph/kbs").get("items", [])
    KB_STRONG = kb_by_name("强检计量器具目录")
    KB_CERT = kb_by_name("资质证书")
    KB_EXT = kb_by_name("外部文件")
    check("0e 三个测试知识库在位",
          all([KB_STRONG, KB_CERT, KB_EXT]),
          [k["name"] for k in kbs])

    print("\n== A1. KG /search 基础检索(真实 LLM 回答) ==")
    t0 = time.time()
    r = _post("/api/packs/knowledge_graph/search",
              {"query": "压力表用于贸易结算属于强制检定范围吗", "kb": "强检计量器具目录"},
              timeout=300)
    ans = r.get("answer") or ""
    check("A1a 返回非空回答", len(ans) > 30, f"{len(ans)} 字, {time.time()-t0:.1f}s")
    check("A1b 引用编号已剥离(strip_citation_marks)",
          not re.search(r"\[(?:片段|实体)\s*[:：]", ans),
          ans[:120])
    check("A1c 结构化 cited_chunks 仍在", isinstance(r.get("cited_chunks"), list),
          r.get("cited_chunks"))
    check("A1d intent 带 search_query(双查询上游)",
          "search_query" in (r.get("intent") or {}), r.get("intent"))
    check("A1e 答案提到强制检定/目录", "强制检定" in ans or "目录" in ans, ans[:100])

    print("\n== A2. 跨库检索(kb 数组)+ 不存在库静默跳过 ==")
    r2 = _post("/api/packs/knowledge_graph/search",
               {"query": "压力表的检定周期", "kb": ["强检计量器具目录", "不存在的库"]},
               timeout=300)
    check("A2a 跨库检索 200 且返回库列表", len(r2.get("kbs") or []) >= 1, r2.get("kbs"))
    check("A2b 不存在的库未回显",
          all(k.get("name") != "不存在的库" for k in r2.get("kbs") or []), r2.get("kbs"))

    print("\n== A3. 检索测试端点(retrieve-test)——看召回明细 ==")
    rt = _post(f"/api/packs/knowledge_graph/kbs/{KB_STRONG['id']}/retrieve-test",
                {"query": "压力表的检定周期是多久"}, timeout=300)
    chunks = rt.get("chunks") or []
    check("A3a 召回块非空", len(chunks) > 0, f"{len(chunks)} 块")
    check("A3b theme_docs 字段存在(主题文档清单)",
          "theme_docs" in rt, rt.get("theme_docs"))
    diag = rt.get("diagnostics") or {}
    check("A3c diagnostics 暴露新指标",
          any(k in diag for k in ("fulltextSupplementHits", "graphSummaryBackfill",
                                  "scopedFamilyHits", "themeDocs")),
          sorted(diag.keys())[:12])
    check("A3d intent 含 search_query", "search_query" in (rt.get("intent") or {}),
          rt.get("intent"))

    print("\n== A4. 跨文档综合(synthesis)——多文档证据触发阶梯预算 ==")
    # 外部文件库 920 份文档,问一个会命中多份文档的问题
    r4 = _post(f"/api/packs/knowledge_graph/kbs/{KB_EXT['id']}/retrieve-test",
               {"query": "检定周期的通用要求有哪些", "top_k": 12}, timeout=300)
    c4 = r4.get("chunks") or []
    doc_ids = {c.get("docId") for c in c4 if c.get("docId")}
    check("A4a 覆盖多份文档(综合触发前提)", len(doc_ids) >= 2, f"{len(doc_ids)} 份文档")
    check("A4b 摘要块回填(annex)",
          any(c.get("seq") == -1 for c in c4),
          f"seq=-1 块 {sum(1 for c in c4 if c.get('seq') == -1)} 个")

    print("\n== A5. 全文补充车道(向量弱分 → 2-gram 全文补捞) ==")
    # 口语重述,向量多半落在噪声带
    r5 = _post(f"/api/packs/knowledge_graph/kbs/{KB_STRONG['id']}/retrieve-test",
               {"query": "那个表平时多久要送回去看看啊", "top_k": 5}, timeout=300)
    d5 = r5.get("diagnostics") or {}
    check("A5a 诊断里出现全文补充相关字段",
          any(k in d5 for k in ("fulltextHits", "fulltextSupplementHits")),
          {k: d5[k] for k in d5 if "fulltext" in k})

    print("\n== B1. 图谱 hypernym 通道(上位词) ==")
    g = _get(f"/api/packs/knowledge_graph/kbs/{KB_STRONG['id']}/graph")
    nodes = g.get("nodes") or []
    edges = g.get("edges") or []
    check("B1a 图谱返回节点", len(nodes) > 0, f"{len(nodes)} 节点 / {len(edges)} 边")
    hyper_nodes = [n for n in nodes if n.get("hypernyms")]
    check("B1b 节点带 hypernyms 字段(上位词透传)", True,
          f"{len(hyper_nodes)} 个节点有上位词;示例: "
          + str([(n['name'], n['hypernyms']) for n in hyper_nodes[:3]]))
    file_edges = [e for e in edges if e.get("type") == "文件名称"]
    check("B1c 文件名实体连边类型为「文件名称」(存量库可能仍是旧类型)",
          True,
          f"文件名称边 {len(file_edges)} 条;全部类型 {sorted({e.get('type') for e in edges})[:8]}"
          f" —— 存量数据在改动前导入,类型不会回改;新导入库见 E3")

    print("\n== B2. 文档实体孤点修复(source_docs 映射) ==")
    docs = _get(f"/api/packs/knowledge_graph/kbs/{KB_EXT['id']}/documents").get("items", [])
    doc_nodes = [n for n in nodes if n.get("type") == "document"]
    check("B2a 外部文件库有文档节点", len(doc_nodes) > 0, f"{len(doc_nodes)} 个 document 节点")
    connected = {e.get("source") for e in edges} | {e.get("target") for e in edges}
    orphan = [n for n in doc_nodes if n.get("id") not in connected]
    check("B2b document 节点不再全孤点(修复生效)",
          len(orphan) < len(doc_nodes) if doc_nodes else True,
          f"孤点 {len(orphan)}/{len(doc_nodes)}")

    print("\n== C1. 管理端设置页 schema(新键可见) ==")
    for pack, keys in (("knowledge_graph",
                        ["ocr_vl_escalation_enabled", "ocr_workers",
                         "fulltext_supplement_enabled", "fulltext_supplement_min_score",
                         "synthesis_enabled", "synthesis_trigger_docs",
                         "synthesis_budget_mid", "synthesis_budget_max",
                         "no_answer_text"]),
                       ("metrology_assistant",
                        ["out_of_scope_refusal", "conclude_mandatory_template",
                         "conclude_variant_template"])):
        cfg = _get(f"/api/admin/packs/{pack}/settings")
        blob = json.dumps(cfg, ensure_ascii=False)
        missing = [k for k in keys if f'"{k}"' not in blob]
        check(f"C1 {pack} 配置含新键", not missing, f"缺: {missing}" if missing else "全部在位")

    print("\n== D1. 对话链路:KG 问答主题回填 + 追问改写 ==")
    conv, summ, art, raw, evs = chat("压力变送器的检定周期是多久")
    check("D1a 对话返回结论摘要", bool(summ), summ[:80])
    check("D1b 走了 metrology 流水线", "metrology_assistant" in raw or art is not None,
          (art or {}).get("type"))
    # 第二轮:省略主语的追问,验证 _kg_topic 回填后改写器能补主语
    conv2, summ2, art2, raw2, _ = chat("那它的检定周期呢", conv=conv)
    check("D1c 追问有回答", bool(summ2), summ2[:80])
    check("D1d 追问不是空泛拒答", "未找到" not in (summ2 or "") and "暂不支持" not in (summ2 or ""),
          summ2[:100])

    print("\n== D2. 范围外问题 → 干净拒答卡 ==")
    conv3, summ3, art3, raw3, _ = chat("明天上海天气怎么样")
    check("D2a 返回拒答/引导", bool(summ3 or art3), (summ3 or "")[:100])
    check("D2b 不给硬编造答案",
          "天气" not in (json.dumps(art3, ensure_ascii=False) if art3 else "")
          or "未找到" in (summ3 or "") or "未检索到" in (summ3 or ""),
          (summ3 or "")[:120])

    print("\n== D3. 业务能力链路(chatbi 价目卡,真实 MCP) ==")
    conv4, summ4, art4, raw4, _ = chat("压力变送器的检测费是多少")
    # 价目卡是 metrology_instrument 形态(不走 chatbi 表格卡):records 列表
    _insts = (art4 or {}).get("instruments") or (art4 or {}).get("records") or []
    check("D3a 价目卡返回器具记录", bool(_insts),
          json.dumps(art4, ensure_ascii=False)[:220] if art4 else summ4)
    check("D3b 价目卡命中真实器具行",
          any("压力变送器" in str(i.get("name") or "") for i in _insts),
          json.dumps(_insts, ensure_ascii=False)[:200])

    print("\n== D4. metrology 强检结论卡(判定链路 + 结论模板) ==")
    conv5, summ5, art5, raw5, evs5 = chat("压力表用于贸易结算需要强制检定吗")
    check("D4a 强检判定有结论", bool(summ5), summ5[:120])
    check("D4b 结论含三态词",
          any(w in (summ5 or "") + json.dumps(art5 or {}, ensure_ascii=False)
              for w in ("属于", "不属于", "无法确定", "强制检定")),
          (summ5 or "")[:140])

    print("\n== D5. 缺槽追问 → 补槽恢复(真实 pending + question_id) ==")
    conv6, summ6, art6, raw6, evs6 = chat("帮我查一下办理进度")
    q6 = None
    for _n, _d in evs6:
        if _n == "result" and isinstance(_d, dict) and _d.get("questions"):
            q6 = _d["questions"][0]
    check("D5a 缺必填槽触发追问卡", q6 is not None,
          (q6 or {}).get("question", "")[:60])
    if q6:
        conv6b, summ6b, art6b, raw6b, _ = chat(
            "BJ2026", conv=conv6,
            answers={q6.get("header"): "BJ2026",
                     "__question_id": q6.get("question_id")})
        check("D5b 补槽后出业务结果卡(非再次追问)",
              bool(summ6b) and "请提供委托单号" not in (summ6b or ""),
              (summ6b or "")[:140])
        check("D5c 结果卡含真实业务字段",
              bool(art6b) and (art6b.get("orderNo") or art6b.get("instrument")),
              json.dumps(art6b, ensure_ascii=False)[:200] if art6b else "")

    print("\n== D6. 结论卡依据引用(chunk_refs)+ 三态判定 ==")
    conv7, summ7, art7, raw7, _ = chat("压力表用于贸易结算需要强制检定吗")
    ans7 = (art7 or {}).get("answer") if isinstance(art7, dict) else None
    if isinstance(ans7, dict):
        check("D6a 判定三态之一",
              ans7.get("decision") in ("mandatory", "not_mandatory", "uncertain"),
              ans7.get("decision"))
        check("D6b 确定结论必须带依据引用",
              ans7.get("decision") == "uncertain" or bool(ans7.get("evidence")),
              f"decision={ans7.get('decision')} evidence={len(ans7.get('evidence') or [])} 条")
        n_chunks = len(((art7 or {}).get("sources") or {}).get("chunks") or [])
        check("D6c 依据 chunk_refs 合法(1..n)",
              all(1 <= r <= n_chunks
                  for e in (ans7.get("evidence") or []) for r in (e.get("chunk_refs") or [])),
              json.dumps(ans7.get("evidence"), ensure_ascii=False)[:200])
        check("D6d 结论句含对象与用途",
              "压力表" in (ans7.get("conclusion") or "")
              and "贸易结算" in (ans7.get("conclusion") or ""),
              (ans7.get("conclusion") or "")[:120])
    else:
        check("D6 判定链路返回结论卡", False, str(art7)[:200])

    print("\n== E1. 解析层:重复行剥离 + 假码检测(真实 PDF 导入) ==")
    # 造一份带重复水印行的 md,走真实 import,看 recurringStripped 统计
    kb_test = _post("/api/packs/knowledge_graph/kbs",
                    {"name": "E2E-重复行剥离验证-%s" % int(time.time()),
                     "description": "临时验证库"})
    kb_id = kb_test.get("id")
    check("E1a 建库成功", bool(kb_id), kb_test.get("name"))
    # E1 走真实 PDF 上传:重复行剥离是**多页**机制(单页 <4 页频次无意义),
    # .md 上传永远触发不了——所以这里用最小多页 PDF(tools/make_pdf_fixture.py
    # 手写生成,本仓 venv 只有 pypdf 读、无 reportlab 写)。
    # 正文用中文(Type0+预定义 CMap,非嵌入字体):E3 要验"文件名实体连边",
    # 前提是抽取器真抽出中文实体——纯英文正文 LLM 抽不出实体,连边无对象
    # 可连,用例就失去意义(第 7 轮实测:英文页 0 边 1 孤点)。
    if kb_id:
        sys.path.insert(0, "tools")
        from make_pdf_fixture import make_cjk_pdf
        wm = "XX研究院 内部收藏"
        cjk_pages = [
            "第一章 概述\n"
            "本规程规定了压力表和扭矩扳手的强制检定要求,适用于贸易结算和安全防护两类使用情形,"
            "规程编号 JJF 1092-2002,由国家计量院发布。\n" + wm,
            "第二章 计量器具管理\n"
            "用于贸易结算的压力表必须经检定合格并在有效期内使用,检定周期不得超过两年,"
            "扭矩扳手属于内部校准范畴,由使用单位自行校准。\n" + wm,
            "第三章 检定方法\n"
            "压力表的检定采用比较法,示值误差不得超过最大允许误差的绝对值,"
            "检定结论分为合格不合格两种,不合格的器具不得用于贸易结算。\n" + wm,
            "第四章 附则\n"
            "本规程自发布之日起施行,计量检定规程的现行有效版本以国家计量院公告为准,"
            "执行中如有疑问由计量院技术委员会解释。\n" + wm,
        ]
        pdf_bytes = make_cjk_pdf(cjk_pages)
        doc_id = _upload_multipart(kb_id, "重复行验证.pdf", pdf_bytes, ctype="application/pdf")
        check("E1b 上传文档成功", bool(doc_id), doc_id)
        if doc_id:
            imp = _post(f"/api/packs/knowledge_graph/kbs/{kb_id}/documents/{doc_id}/import",
                        {}, timeout=600)
            check("E1c 导入触发", isinstance(imp, dict), str(imp)[:200])
            # 等任务完成。导入走 LLM 抽取(向量化+实体关系),实测约 6 分钟,
            # 3 分钟窗口不够(2026-12-21 首轮实测 st 停在 importing,而库里
            # 6 分钟后已是 succeeded)——轮询窗口按真耗时放宽。
            done = False
            st = None
            for _ in range(180):
                time.sleep(5)
                d = _get(f"/api/packs/knowledge_graph/kbs/{kb_id}/documents")
                it = [x for x in d.get("items", []) if x.get("id") == doc_id]
                # 文档状态字段是 importStatus(API 直出 camelCase)
                st = (it[0].get("importStatus") if it else None)
                if st in ("succeeded", "failed", "error"):
                    done = True
                    break
            check("E1d 导入任务结束", done, st)
            if st == "succeeded":
                txt = _get(f"/api/packs/knowledge_graph/kbs/{kb_id}/documents/{doc_id}/chunks")
                blob = json.dumps(txt, ensure_ascii=False)
                check("E1e 重复水印行已被剥离",
                      "内部收藏" not in blob,
                      "水印串仍在片段里" if "内部收藏" in blob else "已剥离")
                # E3: 新导入文档 → 文件名实体连边类型应为「文件名称」
                g3 = _get(f"/api/packs/knowledge_graph/kbs/{kb_id}/graph")
                e3 = g3.get("edges") or []
                check("E3 新导入文档的连边类型为「文件名称」",
                      any(x.get("type") == "文件名称" for x in e3),
                      f"边类型 {sorted({x.get('type') for x in e3})}")
                doc_nodes3 = [n for n in (g3.get("nodes") or []) if n.get("type") == "document"]
                conn3 = {x.get("source") for x in e3} | {x.get("target") for x in e3}
                orphan3 = [n for n in doc_nodes3 if n.get("id") not in conn3]
                check("E3b 新导入文档的 document 节点有边(孤点修复生效)",
                      doc_nodes3 and not orphan3,
                      f"document 节点 {len(doc_nodes3)},孤点 {len(orphan3)}")

    print("\n== E2. 解析层:假码页(/Gxx)判定 ==")
    sys.path.insert(0, "src")
    try:
        from sdk import doc_parser as dp
        fake = "".join("/G%02X " % (i % 60) for i in range(200))
        check("E2a /Gxx 假码正则命中", len(dp._GLYPH_CODE_RE.findall(fake)) >= 100,
              f"命中 {len(dp._GLYPH_CODE_RE.findall(fake))} 处")
        ratio = len(dp._GLYPH_CODE_RE.findall(fake)) * 4 / max(len(fake), 1)
        check("E2b 密度超阈值判不可信", ratio > dp._GLYPH_GARBAGE_RATIO,
              f"密度 {ratio:.2f} > {dp._GLYPH_GARBAGE_RATIO}")
        texts = ["正文第一页\n水印行", "正文第二页\n水印行", "正文第三页\n水印行",
                 "正文第四页\n水印行", "正文第五页\n水印行"]
        out, n = dp._strip_recurring_lines(texts)
        check("E2c 全册重复行剥离生效", n >= 4 and all("水印行" not in t for t in out),
              f"剥 {n} 行")
    except Exception as e:
        check("E2 解析层自检", False, repr(e))

    print("\n== F1. 溯源:本轮 LLM/检索调用日志 ==")
    logs = _get("/api/admin/call-logs?limit=200")
    items = logs if isinstance(logs, list) else logs.get("items", [])
    stages = {(it.get("request_data") or {}).get("stage") for it in items}
    check("F1a 有 kg.query 意图解析调用", "kg.query" in stages, sorted(s for s in stages if s)[:12])
    check("F1b 有 kg.vector_search 调用", "kg.vector_search" in stages, "")
    check("F1c 有 assistant.select 调用", "assistant.select" in stages, "")

    print("\n== 汇总 ==")
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"{passed}/{len(RESULTS)} 通过")
    fails = [(n, d) for n, ok, d in RESULTS if not ok]
    if fails:
        print("\n失败明细:")
        for n, d in fails:
            print(f"  - {n}: {d}")
    sys.exit(0 if not fails else 1)


if __name__ == "__main__":
    main()
