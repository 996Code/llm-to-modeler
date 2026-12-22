"""混合检索编排 —— 图谱子图 + 向量召回 → LLM 综合回答(GraphRAG)。

【检索链路】
  query →(query.j2)→ 检索意图{entities, keywords, hop}
        → 图谱路:find_entities 精确/包含匹配 → BFS 邻域子图(限量)
        → 全文兜底(P2#12):图谱零命中时 kg_chunks PG 全文检索
          (tsvector+GIN,2-gram 分词)补充召回原文片段
        → 向量路:query embedding → 该库 collection top-k chunk(可选)
        → 父子回带(Dify 对标):命中子段回带父块上下文窗口(句读对齐)
        → 三元组线性化 + 实体详情 + 片段原文
        →(answer.j2)→ 带来源引用的回答

【降级语义】
  - LLM 意图解析失败 → 抛异常(不静默降级,用户裁决)
  - 向量未启用/失败 → 只走图谱路(+零命中时的全文兜底)
  - 图谱无命中 → 全文兜底补充召回(开关 fulltext_fallback_enabled,
    默认开;兜底也失败/无命中 → 让 LLM 明确回答"未找到")

kb_search 对话工具与 POST /search REST 共用本模块;跨库(多库)检索走
answer_question_multi(意图解析一次/逐库检索/合并策略见其 docstring)。

【检索可观测】图谱/向量两路的每次调用入 call_logs(call_type='graph'/'vector'),
与 llm/upstream 同表同视图:请求(参数/种子词/top_k)、响应(召回量/匹配度
top 分数)、耗时全量留痕——检索质量与召回水位在调用日志里直接可查。
"""
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from domains.knowledge_graph import runtime
from domains.knowledge_graph.store import query_grams
from sdk.graph_store import normalize_name
from sdk.observability import (CALL_TYPE_GRAPH as CT_GRAPH,
                             CALL_TYPE_VECTOR as CT_VECTOR,
                             CALL_TYPE_FULLTEXT as CT_FULLTEXT)

logger = logging.getLogger(__name__)

# 模块级 PromptLoader(prompts 目录在本 pack 下;线程安全:Jinja2 env 只读)
_loader = None


def _prompt_loader():
    global _loader
    if _loader is None:
        from sdk.prompt_loader import PromptLoader
        _loader = PromptLoader(packs_root=Path(__file__).resolve().parent.parent)
    return _loader


# 与前端 ChatPanel.vue 同款正则:兼容 [片段:N]/[片段N]/[片段：N]
_CITED_CHUNK_RE = re.compile(r"\[片段[:：]?\s*(\d+)\]")


def parse_cited_chunks(answer: str) -> List[int]:
    """从回答文本解析被引用的片段编号([片段:N] → N 去重升序)。

    编号权威源是 sources.chunks 顺序(片段N ↔ sources.chunks[N-1]),
    这里只做文本解析回传,前端据此区分"已引用/已召回未引用"。
    """
    return sorted({int(m) for m in _CITED_CHUNK_RE.findall(answer or "")})


# LLM 按 answer.j2 规则照常标注(供 parse_cited_chunks 解析与命中统计),
# 出域前剥掉行内标记——cited_chunks/sources 结构化字段不受影响,前端
# "已引用"徽标与参考文档清单仍可用。
_CITATION_MARK_RE = re.compile(r"\[(?:片段|实体)\s*[:：]\s*[^\]]*\]")


def strip_citation_marks(text: str) -> str:
    """出域前去掉正文行内引用标记([片段:N]/[实体:X])。"""
    return _CITATION_MARK_RE.sub("", text or "")


# 无答案话术默认值(与筑基侧 623eb4f94 职责收口同源):检索层是共享组件,
# 只回结构化状态(answer 空 + no_evidence/out_of_scope 标记),对外文案由
# 各 pack 工具层负责——KG 侧经 settings no_answer_text 覆盖,metrology
# 兜底走自己的 no_evidence_notice。此常量仅作配置缺省与模板渲染默认,
# 不是检索层自己对外说话。
_NO_ANSWER_TEXT = "知识库中未找到相关内容,请联系相关业务人员人工确认"


def _cfg(app_state, key, default):
    return runtime.settings_reader(app_state).get(key, default)


def _reorder_lost_in_middle(chunks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """D15 首尾拉链重排(lost-in-middle 缓解):对**当前位置序**做两端交替。

    LLM 对长上下文的开头/结尾注意力强、中段弱。不重排序——顺序本身
    是相关度判断的结果(rerank 开时=rerank 序,关时=召回序),重排会
    把 rerank 的判序丢弃(审查修复:初版按陈旧 score 重排,rerank 白烧)。
    拉链铺位:当前位置第 1 名放 0,第 2 名放**末位**,第 3 名放 1,
    第 4 名放倒数第 2…两端向中间收拢——最高分占头、次高分占尾、
    中段留给末位块。

    纯顺序变换:chunks 顺序即引用编号权威源,重排后 [片段:N] 自动
    对齐新序,无数据增删。块数 ≤3 时无中段可言,原序返回(零成本)。
    """
    if len(chunks) <= 3:
        return chunks
    out: List[Dict[str, Any]] = []
    tail: List[Dict[str, Any]] = []
    for i, c in enumerate(chunks):
        (out if i % 2 == 0 else tail).append(c)
    out.extend(reversed(tail))
    return out


# ── 父子回带(Dify 对标) ─────────────────────────────────────
# 向量命中子段 → 回带父块(整章)上下文窗口进 prompt:子段小而聚焦
# (命中准),LLM 看到的是命中点前后的连贯上下文而非孤立碎段。
# 我们的父块是章节级(上限万级字符,远大于 Dify 父段 ~1024 字),整章
# 全文进 prompt 会撞上下文窗口——所以取"以命中子段为中心的窗口"
# (前后各 _PARENT_WINDOW_CHARS 字,句读对齐),窗口总量已超过 Dify
# 父段全文,连贯性不吃亏。
_PARENT_WINDOW_CHARS = 2000      # 命中子段前后各带的父块上下文
_PARENT_CONTEXT_MAX_CHARS = 5000  # 单块进 prompt 上限(窗口+子段+句读余量)
_CHUNK_TOTAL_BUDGET_CHARS = 24000  # 全部片段进 prompt 的总字数预算
_SNAP_SLACK_CHARS = 200           # 句读收口搜索半径
_SENT_BOUNDARY_RE = re.compile(r"[。！？；!?;\n]")


def _snap_start(text: str, start: int, slack: int = _SNAP_SLACK_CHARS) -> int:
    """窗口头向前收口到最近句读边界(找不到就硬切)。"""
    lo = max(0, start - slack)
    last = None
    for m in _SENT_BOUNDARY_RE.finditer(text, lo, start):
        last = m.end()
    return last if last is not None else start


def _snap_end(text: str, end: int, slack: int = _SNAP_SLACK_CHARS) -> int:
    """窗口尾向后收口到最近句读边界(找不到就硬切)。"""
    hi = min(len(text), end + slack)
    m = _SENT_BOUNDARY_RE.search(text, end, hi)
    return m.end() if m else end


def _compact(text: str):
    """压掉空白字符,返回 (紧凑文本, 紧凑索引→原索引映射)。

    子块文本经 _hard_split 重组:句间插入父块没有的 \n 连接符、split
    又吞掉标点后的空白——子块在父块里直接 find 永不命中。两侧压空白
    后匹配,窗口边界再映射回原文切片(进 prompt 的是父块原文,不是
    子块的重组文本)。
    """
    chars: List[str] = []
    idx: List[int] = []
    for i, ch in enumerate(text):
        if not ch.isspace():
            chars.append(ch)
            idx.append(i)
    return "".join(chars), idx


def parent_context_window(parent_text: str, child_text: str,
                          before: int = _PARENT_WINDOW_CHARS,
                          after: int = _PARENT_WINDOW_CHARS,
                          cap: int = _PARENT_CONTEXT_MAX_CHARS) -> Optional[str]:
    """以 child_text 在 parent_text 中的位置为中心取上下文窗口(句读对齐)。

    返回 None = 定位失败(child 不在 parent 中,如父块文本已变更),
    调用方降级用子段自身文本。窗口边界向句读边界收口——截在句中的
    窗口本身就不连贯,违背回带初衷。超 cap 时从更宽的一侧硬裁(裁剪
    边不再收口:护栏场景宁可硬切也不放大窗口);宽侧吸收不完 excess
    (子段自身接近 cap)时仍超,保子段头部硬切。
    定位取 find 首次命中:子段文本在父块中重复出现(模板句式)时窗口
    中心可能落在前一处——无偏移存储的已知取舍,内容相同不影响正确性。
    """
    if not parent_text or not child_text:
        return None
    compact_parent, idx_map = _compact(parent_text)
    compact_child = "".join(ch for ch in child_text if not ch.isspace())
    if not compact_child:
        return None
    pos_c = compact_parent.find(compact_child)
    if pos_c < 0:
        return None
    pos = idx_map[pos_c]
    c_end = idx_map[pos_c + len(compact_child) - 1] + 1
    start = _snap_start(parent_text, max(0, pos - before))
    end = _snap_end(parent_text, min(len(parent_text), c_end + after))
    if end - start > cap:
        excess = end - start - cap
        left, right = pos - start, end - c_end
        if left >= right:
            start = min(pos, start + excess)
        else:
            end = max(c_end, end - excess)
        if end - start > cap:  # 宽侧吸收不完 excess:保子段头部硬切
            end = start + cap
    return parent_text[start:end]


def _apply_parent_context(store, hits: List[Dict[str, Any]]) -> int:
    """向量命中子块原地回带父块上下文(改写 text,标注 childSeq)。

    子块 id 形如 {chunk_id}#i(父指针内嵌,无需 Dify 的 ChildChunk 中间
    表):拆父 id 批量回查 kg_chunks,以命中子段为中心取窗口替换 text。
    降级语义(不静默丢内容,也不拖垮检索):
      - 无 #i 的块(全文兜底整章块/旧数据)本就是父块,不回带;
      - 父块缺失(重导入后向量残留的孤儿子块)→ 保留子段原文;
      - 父块回查异常 → 整批保留子段原文(告警日志);
      - 定位失败(父块文本变更)→ 保留子段原文。
    返回成功回带的条数(诊断口径)。
    """
    by_parent: Dict[str, List[Dict[str, Any]]] = {}
    for h in hits:
        cid = str(h.get("chunkId") or "")
        if "#" not in cid:
            continue
        pid, _, sub = cid.partition("#")
        h["childSeq"] = int(sub) if sub.isdigit() else None
        by_parent.setdefault(pid, []).append(h)
    if not by_parent:
        return 0
    try:
        rows = {r["id"]: r for r in store.get_chunks_by_ids(list(by_parent))}
    except Exception as e:
        logger.warning(f"父块回查失败,回带降级子段原文: {e}")
        return 0
    n = 0
    for pid, group in by_parent.items():
        row = rows.get(pid)
        if not row:
            continue  # 孤儿子块:父块已删(重导入先删后插),保留子段原文
        ptext = row.get("text") or ""
        for h in group:
            h["childText"] = str(h.get("text") or "")  # 原子段留档(rerank/前端高亮用)
            window = parent_context_window(ptext, h["childText"])
            if window is None:
                continue  # 定位失败:保留子段原文
            h["text"] = window
            h["parentContext"] = True
            h["parentChars"] = len(ptext)
            n += 1
    return n


def _log_retrieval_call(app_state, call_type: str, endpoint: str,
                        request_data: Dict, response_data: Dict,
                        duration_ms: int, error: Optional[str] = None,
                        conv_id: Optional[str] = None) -> None:
    """图谱/向量检索调用入 call_logs——委托 SDK log_pack_call(P0-2)。"""
    from sdk.observability import log_pack_call
    log_pack_call(app_state, call_type, endpoint, request_data,
                  response_data, duration_ms, error=error, conv_id=conv_id)


# ── 检索意图解析 ─────────────────────────────────────────────

def _entity_lexicon_candidates(app_state, kbs: List[Dict], query: str) -> List[Dict]:
    """实体词典召回(纯 SQL 零模型调用,与筑基侧 9ad54365 同源):逐库查图谱
    name+aliases 双向字面匹配,合并去重截断——给意图解析提示词当
    「实体词表(候选)」。图存储未实现该方法(旧桩/测试假图)时静默
    返回空,行为同前。"""
    graph = runtime.get_graph(app_state)
    fn = getattr(graph, "search_entity_lexicon", None)
    if not callable(fn):
        return []
    out: List[Dict] = []
    seen: set = set()
    for kb in kbs:
        try:
            for c in fn(kb["id"], query, limit=40):
                key = str(c.get("normalized") or c.get("name") or "")
                if not key or key in seen:
                    continue
                seen.add(key)
                out.append(
                    {
                        "name": str(c.get("name") or ""),
                        "type": str(c.get("type") or ""),
                        "aliases": [str(a) for a in (c.get("aliases") or [])][:4],
                        # 上位词:候选渲染进 query 提示词时带出"上位:xxx",
                        # 家族映射规则的判定材料
                        "hypernyms": [str(a) for a in (c.get("hypernyms") or [])][:2],
                        "_norm": key,
                    }
                )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"实体词典召回失败(库 {kb.get('name')},降级跳过): {e}")
    # 排序:名字直配(实体名真出现在问题文本里)置顶——原按名字长度降序
    # 会被别名/上位词渠道的长名节点挤满(长问实测前 12 全是环境类,
    # "机械臂"3 字被 LIMIT 切掉,LLM 根本没见过被测对象候选)。直配组内
    # 仍按长度降序(长名=更具体),间接命中(别名/上位词)排后。
    _q = normalize_name(query)
    out.sort(key=lambda c: (0 if _q.find(c["_norm"]) >= 0 else 1, -len(c["_norm"])))
    for c in out:
        c.pop("_norm", None)
    return out[:30]


def parse_query_intent(app_state, query: str, relation_types: List[Dict],
                       conv_id: Optional[str] = None,
                       kb_scopes: Optional[List[str]] = None,
                       entity_candidates: Optional[List[Dict]] = None) -> Dict[str, Any]:
    """query → {entities, keywords, relation_types, hop, out_of_scope}。

    LLM 失败直接抛异常(不降级):降级出的"整句关键词找种子"在真图上
    基本零命中,给用户的是假可用——宁可让 /search 502/对话工具报错
    使用户感知,也不静默劣化(导入任务链路不经过此处,不受影响)。

    out_of_scope(与筑基侧 0ddddaef 同源):库收录范围声明(kb_scopes 非空,
    来自库 description)进 query prompt,问题主题明显落在所有声明之外时
    True——回答层据此在检索前干净拒答(零检索,拒答 16s→~5s)。判定保守:
    prompt 明示拿不准恒 False;无声明恒 False(无声明=行为同前)。

    entity_candidates(与筑基侧 9ad54365 同源,提示词动态化):图谱实体
    词典召回的候选(与关系词表同款模式注入)——entities 优先按词表写法
    输出,建图怎么映射查询就怎么映射,机构换库换图词表自动跟随。空=整节
    省略,行为同前。
    """
    llm = app_state.llm_client
    prompt = _prompt_loader().render(
        "knowledge_graph", "query",
        query=query, relation_types=relation_types or [],
        kb_scopes=[str(s).strip() for s in (kb_scopes or []) if str(s).strip()],
        entity_candidates=entity_candidates or [],
    )
    data = llm.chat_json([{"role": "user", "content": prompt}],
                         temperature=0.0, conv_id=conv_id, stage="kg.query")
    entities = [str(e).strip() for e in (data.get("entities") or []) if str(e).strip()][:10]
    keywords = [str(k).strip() for k in (data.get("keywords") or []) if str(k).strip()][:8]
    # 规范化检索用语:意图 LLM 把口语问题改写成知识库领域用语(口语器件名
    # →所属大类规范称谓,去修饰词)——双查询的第二路用它,替代
    # "entities 机械拼接"(机械拼接只剩"机械臂"一个词,太弱)
    search_query = str(data.get("search_query") or "").strip()[:60]
    hop = data.get("hop")
    hop = int(hop) if isinstance(hop, (int, str)) and str(hop).isdigit() else 1
    out_of_scope = bool(kb_scopes) and data.get("out_of_scope") is True
    return {"entities": entities, "keywords": keywords,
            "search_query": search_query,
            "hop": max(1, min(hop, 3)),
            "out_of_scope": out_of_scope}


# ── 两路检索 ─────────────────────────────────────────────────

def hybrid_retrieve(app_state, kb: Dict[str, Any], query: str,
                    conv_id: Optional[str] = None,
                    top_k: Optional[int] = None,
                    on_stage=None,
                    intent: Optional[Dict[str, Any]] = None,
                    doc_filter: Optional[set] = None,
                    auto_doc_scope_enabled: bool = True) -> Dict[str, Any]:
    """混合检索:返回 {intent, seeds, subgraph, chunks}。

    图谱路仅无文档范围时执行;向量路仅 kb.vector_enabled 时执行(失败降级为空)。
    on_stage(stage_key, message): 各阶段进度回调(可选)。
    intent: 预解析的检索意图(可选;跨库检索 answer_question_multi 传入
    ——所有库共享同一 query 意图,不逐库重复烧 LLM)。传入时跳过意图
    解析与对应 stage 事件(由调用方统一发)。
    doc_filter: 已解析的文档 ID 白名单,向量路与全文路均按此过滤。
    None 不过滤;空集零召回。实体属性跨文档合并,无法证明范围时
    省略图谱路(含种子与诊断),不把库级内容带入受限文档范围。
    """
    def _stage(key: str, message: str, detail: Optional[Dict] = None) -> None:
        if on_stage is not None:
            try:
                # detail 非空才走 3 参(兼容既有 2 参 on_stage 实现)
                if detail is not None:
                    on_stage(key, message, detail)
                else:
                    on_stage(key, message)
            except Exception:
                pass

    store = runtime.get_kg_store(app_state)
    graph = runtime.get_graph(app_state) if doc_filter is None else None
    schema = kb.get("schema") or {}
    if intent is None:
        _stage(
            "kb_search.intent",
            "解析检索意图(实体/关键词/跳数)…",
            {"kb": kb.get("name") or ""},
        )
        intent = parse_query_intent(
            app_state, query, schema.get("relation_types") or [], conv_id=conv_id
        )

    # 图谱路:实体/关键词找种子 → BFS 子图(两步各记一条 call_log:
    # 种子匹配的命中数/精确率,子图的召回量与截断水位)
    terms = intent["entities"] or intent["keywords"]
    # P0#2 检索测试页:召回明细/水位出返回体(此前只进 call_logs,管理端
    # 测试页与日志共用同一数据源;用户级 /search 不透传该键,防枚举口径不变)
    diagnostics: Dict[str, Any] = {"termDetail": [], "nodesTruncated": None,
                                   "edgesTruncated": None, "maxNodes": None,
                                   "maxEdges": None, "vectorDegraded": False,
                                   "parentContextHits": 0}
    seeds: List[Dict[str, Any]] = []
    subgraph = {"nodes": [], "edges": []}
    if doc_filter is not None:
        diagnostics["graphOmitted"] = "document_scope"
        _stage("kb_search.graph", "文档范围已限定,省略无法证明文档归属的图谱召回")
    if terms and doc_filter is None:
        _stage(
            "kb_search.graph",
            f"库「{kb.get('name')}」图谱实体匹配({len(terms)} 个种子词)…",
            {"terms": terms, "kb": kb.get("name") or ""},
        )
        _t0 = time.monotonic()
        _err = None
        try:
            seeds = graph.find_entities(kb["id"], terms, limit=10)
        except Exception as e:
            _err = str(e)
            raise
        finally:
            # 逐词匹配明细:哪个词命中了哪个实体(含归一化名/类型)——
            # "为什么没召回某实体"在调用日志里直接可答。
            # 归一化必须与 find_entities 同源(sdk.normalize_name 含全角→半角),
            # 用朴素 .lower() 会在全角 query 上记出 matched=null 的假阴性
            from sdk.graph_store import normalize_name as _norm
            _norm_hits = {_norm(str(s.get("normalized") or "")): s for s in seeds}
            _term_detail = []
            for t in terms:
                _nt = _norm(t)
                _hit = _norm_hits.get(_nt)
                if _hit is None:
                    # 包含匹配兜底(双向,与筑基侧 9ad54365 同源):词含实体名
                    # (第 4 级反向包含命中)或实体名含词——两种形态都要能在
                    # termDetail 里对上号,否则反向命中会被记成 matched=null
                    # 的假阴性。
                    _hit = next(
                        (
                            s
                            for s in seeds
                            if _nt in _norm(str(s.get("normalized") or ""))
                            or _norm(str(s.get("normalized") or "")) in _nt
                        ),
                        None,
                    )
                _term_detail.append({
                    "term": t,
                    "matched": _hit.get("name") if _hit else None,
                    "type": _hit.get("type") if _hit else None,
                })
            diagnostics["termDetail"] = list(_term_detail)
            # 字面直配种子兜底:意图 LLM 偶发只挑条件类实体、漏掉被测
            # 对象(长问"…机械臂…环境条件是否匹配"实测只给"环境条件")
            # ——find_entities 分级短路(0 级命中即返回),keywords 补不回;
            # 且三字实体名(机械臂)过不了反向包含护栏(≥4)。查询文本字面
            # 命中且名字≥3 字的词表节点直接并入种子(二字泛词"检测/性能"
            # 被长度挡住)——与词表召回同源,纯数据驱动零写死,任何被点名
            # 对象通用。
            #
            # 同族下位补种:种子的下位节点(hypernym 命中种子名,如 机器人→
            # 工业机器人/服务机器人)并入种子——图里常无 机器人→工业机器人
            # 直连边,BFS 到不了它们;而锚点③(同族下位枢纽)要靠它们枚举
            # 只挂其名下的族文档。find_entities 的上位词通道一次 SQL 带出,
            # 过滤=hypernym 命中种子名,纯数据驱动。取序=意图种子顺序
            # (去重保序):集合迭代顺序受 str 哈希随机化影响,种子>6 个时
            # "哪 6 个参与下位扩展"会随进程重启漂移,是答案方差的隐性来源
            # ——列表保序让行为可复现。
            try:
                _seed_norms = {str(s.get("normalized") or "") for s in seeds}
                _qn = normalize_name(query)
                # 词表渠道按名字长度降序取 top12 会被别名/上位词渠道的长名
                # 节点挤满(长问实测前 12 全是环境类,"机械臂"3 字排尾被切)
                # ——多取后客户端过滤:只认名字真出现在查询文本里的节点
                # (字面直配),别名/上位词渠道的间接命中留给 LLM 词表。
                for c in graph.search_entity_lexicon(kb["id"], query, limit=60):
                    _n = str(c.get("normalized") or "")
                    if (_n and len(_n) >= 3 and _n not in _seed_norms
                            and _qn.find(_n) >= 0):
                        seeds.append(c)
                        _seed_norms.add(_n)
                _seed_names = list(
                    dict.fromkeys(str(s.get("normalized") or "") for s in seeds)
                )
                for s in graph.find_entities(kb["id"], _seed_names[:6], limit=12):
                    _n = str(s.get("normalized") or "")
                    if (_n and _n not in _seed_norms
                            and any(str(h) in _seed_names
                                    for h in (s.get("hypernyms") or []))):
                        seeds.append(s)
                        _seed_norms.add(_n)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"字面直配种子兜底失败(不阻断): {e}")
            _log_retrieval_call(
                app_state, "graph", "graph:find_entities",
                request_data={"stage": "kg.find_entities", "kbId": kb["id"],
                              "kb": kb.get("name"), "terms": terms, "limit": 10,
                              "intent": {"entities": intent["entities"],
                                         "keywords": intent["keywords"]}},
                response_data={"hits": len(seeds), "termDetail": _term_detail},
                duration_ms=int((time.monotonic() - _t0) * 1000),
                error=_err, conv_id=conv_id)
    if seeds:
        _stage(
            "kb_search.subgraph",
            f"扩展关联子图({len(seeds)} 个种子,BFS 邻域)…",
            {
                "seeds": [f"{s.get('name')}({s.get('type') or '?'})" for s in seeds[:10]],
                "hops": int(intent["hop"]),
                "kb": kb.get("name") or "",
            },
        )
        _t0 = time.monotonic()
        _err = None
        _hops = int(intent["hop"])
        _max_nodes = int(_cfg(app_state, "graph_max_nodes", 80))
        _max_edges = int(_cfg(app_state, "graph_max_edges", 150))
        # 上位词种子扩展:种子实体的上位类属词并入子图起点(如 机械臂→
        # 机器人)。口语词种到的具体实体自身子图往往贫乏(机械臂 的邻域
        # 只有来源文档那几条边),借上位词把同族标准的邻域带进答案上下文。
        # 上限 3 个防子图爆开;词表数据驱动,随导入期上位词抽取不断增厚。
        _hyper_terms = [
            str(h)
            for s in seeds
            for h in (s.get("hypernyms") or [])
            if str(h).strip()
        ]
        _hyper_terms = list(dict.fromkeys(_hyper_terms))[:3]
        try:
            subgraph = graph.subgraph_around(
                kb["id"],
                [s["normalized"] for s in seeds if s.get("normalized")]
                + _hyper_terms,
                hops=_hops, max_nodes=_max_nodes, max_edges=_max_edges,
            )
        except Exception as e:
            _err = str(e)
            raise
        finally:
            _nodes = subgraph.get("nodes") or []
            _edges = subgraph.get("edges") or []
            _name_of = {n.get("id"): n.get("name") for n in _nodes}
            diagnostics.update(
                nodesTruncated=len(_nodes) >= _max_nodes,
                edgesTruncated=len(_edges) >= _max_edges,
                maxNodes=_max_nodes, maxEdges=_max_edges)
            _log_retrieval_call(
                app_state, "graph", "graph:subgraph_around",
                request_data={"stage": "kg.subgraph", "kbId": kb["id"],
                              "kb": kb.get("name"), "seeds": [s.get("normalized") for s in seeds],
                              "hops": _hops, "maxNodes": _max_nodes, "maxEdges": _max_edges},
                response_data={
                    "nodes": len(_nodes),
                    "edges": len(_edges),
                    # 截断水位:贴着上限说明子图被截,召回不完整(排查"为什么没召回某实体"的第一现场)
                    "nodesTruncated": len(_nodes) >= _max_nodes,
                    "edgesTruncated": len(_edges) >= _max_edges,
                    # 召回明细:实体名单(名+类型)与三元组线性概要(截断到可读量)
                    "nodeNames": [f"{n.get('name')}({n.get('type') or '?'})" for n in _nodes[:40]],
                    "triples": [
                        f"{_name_of.get(e.get('source'), '?')} -[{e.get('type')}]-> "
                        f"{_name_of.get(e.get('target'), '?')}"
                        for e in _edges[:40]
                    ],
                },
                duration_ms=int((time.monotonic() - _t0) * 1000),
                error=_err, conv_id=conv_id)

    # 全文兜底(P2#12 第三路):图谱零命中(意图实体/关键词在图上找不到
    # 种子——别名/错别字/部分匹配场景)时,kg_chunks PG 全文检索补充召回。
    # 旧路在此场景整体哑火(纯包含匹配对"孔明诸葛亮"这类查询永不命中),
    # 第三路按 2-gram 全文召回原文片段,让回答仍有资料可依。
    # 文档实体收敛(通用,零业务词):意图命中 document 类型实体且为
    # "点名"级强匹配时,该实体的来源文档就是用户所指范围——同模板
    # 批量库(兄弟文档条款文本几乎相同)的邻居片段不再混入。未命中
    # document 实体(用户没点名)不收敛,行为与原先完全一致。
    # 强匹配=归一化后 term 与实体名 相等/前缀/后缀(编号或完整标题);
    # 仅中段子串(如泛指型号词)不算点名——find_entities 的 CONTAINS
    # 兜底会让短词命中长文档名,弱信号触发收敛会误挡同类多文档素材。
    _DOC_SCOPE_MAX_DOCS = 3  # 来源文档超过此数=泛指而非点名,不收敛
    _NAMED_TERM_MIN_CHARS = 3  # 归一化后短于此=体裁词(大纲/规程/总纲),不算点名
    auto_doc_scope: Optional[set] = None
    if doc_filter is None and auto_doc_scope_enabled and seeds:
        from sdk.graph_store import normalize_name as _norm

        def _identifier_like(t: str) -> bool:
            # 编号特征(含数字)是跨命名体系的通用标识符信号——
            # GB/T、ISO、JJF、企标编号都含数字;不算业务硬编码
            return any(c.isdigit() for c in t)

        def _named(entity_name: str) -> bool:
            name = _norm(str(entity_name or ""))
            if not name:
                return False
            for t in {_norm(str(x)) for x in terms}:
                if len(t) < _NAMED_TERM_MIN_CHARS:
                    continue  # 体裁短词(大纲/总纲)不算点名
                if name == t:
                    return True
                # 前缀/后缀=引用了标题的头部(编号)或尾部(完整标题),
                # 但须防主题词误点名:通用词("压力表")恰是文档名
                # ("压力表检定规程")前缀时,要求 term 覆盖标题多数,
                # 或 term 带编号特征(引用的是标识符而非主题词)
                if (name.startswith(t) or name.endswith(t)) and (
                        len(t) * 2 >= len(name) or _identifier_like(t)):
                    return True
            return False

        scope_docs = set()
        for s in seeds:
            if str(s.get("type") or "") == "document" and _named(s.get("name")):
                scope_docs.update(s.get("sourceDocs") or [])
        if 0 < len(scope_docs) <= _DOC_SCOPE_MAX_DOCS:
            auto_doc_scope = scope_docs
            diagnostics["docScopeFromEntity"] = sorted(auto_doc_scope)
            _stage(
                "kb_search.vector",
                f"命中文档实体,检索收敛到 {len(auto_doc_scope)} 份指定文档…",
                {"kb": kb.get("name") or "", "docScope": len(auto_doc_scope)},
            )
    effective_filter = doc_filter if doc_filter is not None else auto_doc_scope
    # 设计取舍(留痕):自动收敛只过滤片段路(向量/全文),不过滤 BFS 子图
    # ——实体关系归属无法按文档证明(实体属性跨文档合并),过滤会连
    # 定位信息一起丢;kb_search 结论只消费 chunks,子图仅作定位/展示。

    chunks: List[Dict[str, Any]] = []
    fulltext_hits: List[Dict[str, Any]] = []

    def _run_fulltext(message: str, reason: str,
                       doc_names: Optional[Dict[str, str]] = None
                       ) -> List[Dict[str, Any]]:
        """全文兜底单次执行(图谱零命中路/片段空手救援路/弱分补充路共用
        同一实现,与筑基侧 9ad54365 同源)。"""
        _stage("kb_search.fulltext", message, {"kb": kb.get("name") or "", "reason": reason})
        hits: List[Dict[str, Any]] = []
        _t0 = time.monotonic()
        _err = None
        try:
            # doc_names 可注入(向量路已取过时复用,list_documents 全量加载
            # 是 fulltext 墙钟大头,补充车道增量因此只剩一次 GIN 查询)
            _doc_names = doc_names or {d["id"]: d["filename"]
                                       for d in store.list_documents(kb["id"])}
            hits = store.search_chunks_fulltext(kb["id"], query, limit=10)
            if effective_filter is not None:
                hits = [h for h in hits if h.get("docId") in effective_filter]
            for h in hits:
                h["docName"] = _doc_names.get(h.get("docId") or "", "")
        except Exception as e:
            _err = str(e)
            # 兜底失败不拖垮检索:降级为"图谱零命中"原语义(LLM 答未找到)
            logger.warning(f"全文兜底检索失败,降级跳过: {e}")
        finally:
            _log_retrieval_call(
                app_state, CT_FULLTEXT, "pg:search_chunks_fulltext",
                request_data={"stage": "kg.fulltext_fallback", "kbId": kb["id"],
                              "kb": kb.get("name"), "query": query[:500],
                              "limit": 10, "reason": reason},
                response_data={
                    "hits": len(hits),
                    "results": [
                        {"doc": h.get("docName") or h.get("docId") or "(未知文档)",
                         "seq": h.get("seq"),
                         "score": round(float(h.get("score") or 0.0), 4),
                         "text": (h.get("text") or "").strip()[:400]}
                        for h in hits
                    ],
                },
                duration_ms=int((time.monotonic() - _t0) * 1000),
                error=_err, conv_id=conv_id)
        return hits

    # 向量路只使用与当前编码器同模型的集合,不能等再次导入才保护。
    vector_enabled = bool(kb.get("vectorEnabled"))
    if vector_enabled and not runtime.vector_model_matches(app_state, kb):
        vector_enabled = False
        diagnostics["vectorDegraded"] = True
        diagnostics["vectorModelMismatch"] = True
        _log_retrieval_call(
            app_state, CT_VECTOR, f"{_vector_backend()}:search",
            request_data={"stage": "kg.vector_search", "kbId": kb["id"],
                          "degraded": True}, response_data={"hits": 0, "degraded": True},
            duration_ms=0, error="向量模型不兼容,请清空重建该库向量", conv_id=conv_id)

    # 零种子全文兜底(与筑基侧同款提速收紧):向量**已启用**的库跳过——
    # 向量路马上会跑,兜底捞回的同父块会被向量命中原地替换(质量更高),
    # 不同父块的边缘片段对回答增益极小,却让 fulltext 成为墙钟大头
    # (线上 trace:fulltext 合计 4.8s,多库并行下仍占最慢单库)。
    # 向量未启用的库保持原语义(兜底是它们唯一的正文来源);
    # 向量启用了但失败降级/零召回 → 下方"片段空手救援路"仍会兜底,不饿死。
    _fulltext_on = _cfg(app_state, "fulltext_fallback_enabled", True)
    if not seeds and vector_enabled and _fulltext_on:
        diagnostics["fulltextSkippedVectorEnabled"] = True
    if not seeds and not vector_enabled and _fulltext_on:
        fulltext_hits = _run_fulltext("图谱零命中,全文检索文档片段兜底…", reason="seeds_empty")
        chunks.extend(fulltext_hits)
    diagnostics["fulltextHits"] = len(fulltext_hits)

    if vector_enabled:
        _stage("kb_search.vector", "向量检索相似文档片段…", {"kb": kb.get("name") or ""})
        _t0 = time.monotonic()
        _err = None
        _search_failed = False
        hits: List[Dict[str, Any]] = []
        # qvecs/_doc_names 预定义(族内取段在向量路之后的锚点块里引用——
        # 向量路禁用/embeddings 抛错时不至于 NameError 靠 except 兜)
        qvecs: List[List[float]] = []
        _doc_names: Dict[str, str] = {}
        try:
            k = top_k or int(_cfg(app_state, "vector_top_k", 5))
            vector = runtime.get_vector(app_state)
            # 双查询:整句 embedding 会被口语修饰词带偏(实测"轻量仿人双足
            # 机械臂的全性能检测"被"仿人/双足"拖进汽车碰撞假人文档空间,
            # top 0.576 全是噪声)。第二路用意图 LLM 的规范化检索用语
            # (search_query:口语→领域规范称谓)——缺失时退回 entities+
            # keywords 机械拼接。两路各自检索、按子块去重取高分合并——
            # 原句语义保底,领域对齐语义补盲,数据驱动零写死。
            _sq = str(intent.get("search_query") or "").strip()
            _intent_terms = (
                (intent.get("entities") or []) + (intent.get("keywords") or [])
            )[:8]
            _terms_q = _sq or " ".join(str(t) for t in _intent_terms if str(t).strip())
            qtexts = [query]
            if _terms_q and _terms_q.replace(" ", "") != query.replace(" ", ""):
                qtexts.append(_terms_q)
            qvecs = app_state.llm_client.embeddings(
                qtexts, conv_id=conv_id, stage="kg.query_embed", mode="query")
            # doc 名映射提前(日志里直接给文档名而不是裸 ID)
            _doc_names = {d["id"]: d["filename"] for d in store.list_documents(kb["id"])}
            try:
                # 范围收敛时放大检索窗再过滤(而非全库 top_k 后过滤):
                # 同模板批量库的兄弟文档条款分数与本尊近乎相同,全库取
                # top_k 时兄弟占席,目标文档自己的高分章节可能排在
                # LIMIT 之外被系统性截断——先过滤后截断才拿得足块数
                search_k = (k * max(1, len(effective_filter) * 2)
                            if effective_filter is not None else k)
                _merged_hits: Dict[str, Dict[str, Any]] = {}
                for qi, qv in enumerate(qvecs):
                    # 第二路(归一化查询)窗口×2:族类问题(XX的全性能检测)的
                    # 答案是一族标准的摘要,分数带挤在 0.6x——窗口不放大,
                    # 摘要块竞争不过单点高分片段,整族进不了上下文
                    _k_i = search_k * 2 if (qi > 0 and len(qvecs) > 1) else search_k
                    for h in vector.search(kb["id"], qv, top_k=_k_i):
                        _cid = str(h.get("chunkId") or "")
                        _prev = _merged_hits.get(_cid)
                        if _prev is None or float(h.get("score") or 0) > float(
                            _prev.get("score") or 0
                        ):
                            _merged_hits[_cid] = h
                hits = sorted(
                    _merged_hits.values(),
                    # 摘要块(seq=-1,"抽象问法兜底"索引)排序加权:族类问题
                    # ("XX的全性能检测"要一族标准的主旨)在 0.6x 分数带里,
                    # 摘要挤不过同分的正文片段——+0.03 让主旨优先,
                    # 分值本身不动(展示/日志口径不变)
                    key=lambda h: -(_rank_key(h)),
                )[: search_k * 3]
                if effective_filter is not None:
                    # D7 元数据白名单/文档实体收敛:命中按文档过滤(空集=零召回)
                    hits = [h for h in hits if h.get("docId") in effective_filter][:k]
                for h in hits:
                    h["docName"] = _doc_names.get(h.get("docId") or "", "")
            except Exception as e:
                _err = str(e)
                _search_failed = True  # 内层已落日志,外层降级记录跳过(防双条)
                raise
            finally:
                _scores = [float(h.get("score") or 0.0) for h in hits]
                _log_retrieval_call(
                    app_state, CT_VECTOR, f"{_vector_backend()}:search",
                    request_data={"stage": "kg.vector_search", "kbId": kb["id"],
                                  "kb": kb.get("name"), "topK": k,
                                  "query": query[:500],
                                  # 双查询第二路(意图词表对齐查询);空=单查询
                                  # (意图词与原句重合)。链路视图据此区分
                                  # "哪路召回的"
                                  "termsQuery": (_terms_q[:200] if len(qtexts) > 1 else ""),
                                  "metric": "COSINE"},
                    response_data={
                        "hits": len(hits),
                        # COSINE 相似度:越高越相似。top/mean 给"这轮召回质量"一眼结论,
                        # 逐条明细(文档/块序号/分数/文本摘要)直接可查
                        "topScore": round(max(_scores), 4) if _scores else None,
                        "meanScore": round(sum(_scores) / len(_scores), 4) if _scores else None,
                        "results": [
                            {"doc": h.get("docName") or h.get("docId") or "(未知文档)",
                             "seq": h.get("seq"), "score": round(float(h.get("score") or 0.0), 4),
                             "text": (h.get("text") or "").strip()[:400]}
                            for h in hits
                        ],
                    },
                    duration_ms=int((time.monotonic() - _t0) * 1000),
                    error=_err, conv_id=conv_id)
            # chunk 文本进上下文(docName 已在日志前映射好)。
            # 父块去重:向量子块 id 形如 {chunk_id}#i,同一父块(一章)的
            # 多个段可能同时命中 top_k——按父块保留得分最高的一段,
            # 否则答案资料里同一章反复出现,挤占召回名额。
            # 全文兜底已入列的同父块:向量命中**替换**而非跳过——向量
            # 命中带语义分数+父子回带,整章兜底块只有裸 ts_rank 分;
            # 原地替换保住位置(引用编号稳定)。图谱零命中(别名/错字
            # 查询)时两路常同时命中同父,跳过会让回带静默失效。
            parent_idx = {str(h.get("chunkId") or "").split("#", 1)[0]: i
                          for i, h in enumerate(chunks)}
            kept: List[Dict[str, Any]] = []
            for h in hits:
                parent = str(h.get("chunkId") or "").split("#", 1)[0]
                idx = parent_idx.get(parent)
                if idx is not None:
                    if "#" in str(chunks[idx].get("chunkId") or ""):
                        continue   # 已是向量命中(同父多子段):留最高分
                    chunks[idx] = h  # 替换全文兜底块(向量命中质量更高)
                else:
                    chunks.append(h)
                    parent_idx[parent] = len(chunks) - 1
                kept.append(h)
            # 父子回带:命中子段回带父块上下文窗口(检索测试页与真实
            # 问答共用本函数,一处接线两路生效)。失败降级子段原文
            # (_apply_parent_context 内消化,不拖垮检索)
            diagnostics["parentContextHits"] = _apply_parent_context(store, kept)
        except Exception as e:
            # search 本身的失败内层 finally 已记日志,这里跳过防同一次
            # 失败落两条;前置失败(embeddings/元数据)在此补一条 degraded
            # 记录(否则"为什么只走了图谱路"不可查)。
            # 不提前 return:收敛场景仍需走下方 relax 兜底(检索失败恰是
            # 最该放开的时刻);无收敛时 relax 条件不满足,落到函数尾
            # 返回,语义与原提前 return 一致(全文兜底块仍保留)。
            if not _search_failed:
                _log_retrieval_call(
                    app_state, CT_VECTOR, f"{_vector_backend()}:search",
                    request_data={"stage": "kg.vector_search", "kbId": kb["id"],
                                  "kb": kb.get("name"), "degraded": True},
                    response_data={"hits": 0, "degraded": True},
                    duration_ms=int((time.monotonic() - _t0) * 1000),
                    error=str(e), conv_id=conv_id)
            logger.warning(f"向量检索失败,降级纯图谱: {e}")
            diagnostics["vectorDegraded"] = True

        # 全文补充车道:向量 top 分低于阈值=语义路没有强相关内容,但口语
        # 问法的答案块常"字面可匹配"(embedding 只认近逐字文本,口语重述
        # 全落 0.6x 噪声带;2-gram 全文一查即中)。既有兜底只在"图谱零种子"
        # 时跑(上方 fulltextSkippedVectorEnabled),有种子+向量弱分时字面块
        # 永不可达——检索缺口被 LLM 参数知识"碰巧答对"掩盖。
        # 补充=向量路成功后补捞一次:gram 覆盖率≥0.5 挡表行碎片(答案块对
        # 问题的 gram 覆盖 ~0.75,噪声行 ~0.15),只补不同父块、封顶 4 条,
        # 追加在向量块后(不与 cosine 分竞争排序位)。零种子兜底与"片段
        # 空手救援"语义不变;向量失败路 hits 为空,本块自然不触发。
        if (
            _cfg(app_state, "fulltext_supplement_enabled", True)
            and hits
            and float(hits[0].get("score") or 0.0)
            < float(_cfg(app_state, "fulltext_supplement_min_score", 700)) / 1000.0
        ):
            _sup_hits = _run_fulltext(
                "向量高分缺失,全文补捞字面命中片段…",
                reason="vector_weak",
                doc_names=_doc_names or None,
            )
            _qgrams = set(query_grams(query))

            def _gram_cover(text: str) -> float:
                if not _qgrams:
                    return 0.0
                return sum(1 for g in _qgrams if g in text) / len(_qgrams)

            _sup_kept = [
                h for h in _sup_hits if _gram_cover(str(h.get("text") or "")) >= 0.5
            ]
            _have_parents = {
                str(c.get("chunkId") or "").split("#", 1)[0] for c in chunks
            }
            _sup_added = 0
            for h in _sup_kept:
                _parent = str(h.get("chunkId") or "")
                if _parent and _parent not in _have_parents and _sup_added < 4:
                    # annex 豁免分数截断:ts_rank(~0.05)与 cosine 不同量纲,
                    # 按分数排序会被 merge 的 limit/回填上限切掉——靠
                    # annex+标记分豁免。标记分 0.75:高于回填 0.55 使其在
                    # annex 名单排前(不受回填上限挤压),低于强向量命中不
                    # 冒充语义分;真实 ts_rank 落 fulltext call_logs 可查。
                    h["score"] = 0.75
                    h["annex"] = True
                    chunks.append(h)
                    _have_parents.add(_parent)
                    _sup_added += 1
            diagnostics["fulltextSupplementHits"] = _sup_added
            diagnostics["fulltextSupplementFiltered"] = len(_sup_hits) - len(_sup_kept)
            logger.info(
                "全文补充(vector_weak): top=%.4f 取回%d 覆盖率过筛%d 入列%d",
                float(hits[0].get("score") or 0.0),
                len(_sup_hits),
                len(_sup_kept),
                _sup_added,
            )

    # 主题文档族回填(图谱枚举主路):族类问题(问某对象"涉及哪些文档/依据
    # 哪些文件")的答案是一族文档,不是单点片段——向量 top-k 在 0.6x 分数
    # 带里挤不出整族。图谱里有正确的结构:对象类别节点的 sourceDocs 就是
    # 同族文档清单,子图的文档实体是用户点名的文档。锚点按**族携带量**排
    # 优先级(锚点有 [:8] 截断,单文档锚点排前面会把携带整族的枢纽挤出):
    #   ① 种子上位词枢纽:seeds 经 hypernym 扩展命中的大类节点,
    #      其 sourceDocs=同族文档;
    #   ③ 同族下位枢纽 + ④ 种子自带文档族(见下);
    #   ② 子图 document 实体(点名的文档,只带自身 1 份)最后。
    # 回填=这些文档的摘要块(seq=-1),annex 豁免后续 merge 的分数截断;
    # 分值 0.55 不挤占向量排序位。
    if doc_filter is None and (seeds or (subgraph.get("nodes") or [])):
        _norm_of = {str(n.get("normalized") or ""): n for n in subgraph.get("nodes") or []}
        _anchor_nodes: List[Dict[str, Any]] = []
        # ① 上位词枢纽节点(种子实体的 hypernyms 在子图中命中的节点)
        for s in seeds:
            for h in (s.get("hypernyms") or []):
                n = _norm_of.get(str(h))
                if n and n not in _anchor_nodes:
                    _anchor_nodes.append(n)
        # ③ 同族下位枢纽:锚点的下位节点(hypernyms 命中①锚点)自带文档族,
        # 但不在种子上位词扩展路上——漏掉它,挂其名下的族文档永远缺席
        # 清单。判据纯数据驱动:hypernym 命中①锚点 且 sourceDocs≥3。
        _anchor_norms = {str(n.get("normalized") or "") for n in _anchor_nodes}
        for n in subgraph.get("nodes") or []:
            if n in _anchor_nodes or str(n.get("type") or "") == "document":
                continue
            if len(n.get("sourceDocs") or []) >= 3 and any(
                str(h) in _anchor_norms for h in (n.get("hypernyms") or [])
            ):
                _anchor_nodes.append(n)
        # ④ 种子自带文档族:用户点名的术语本身就是一个多文档节点——无
        # 上位词、非 document 类型时①③全不沾,其文档族永远缺席;但
        # "点名术语→该术语的文档族"正是最直接的枚举语义。判据=种子自身
        # sourceDocs≥3 且非 organization(组织节点的 sourceDocs 只是"提到
        # 过该机构的文档",实测一个技术委员会节点挂 17 份,会把异主题文档
        # 整族拉进族内检索),纯数据驱动。
        _org_types = {"organization", "organisation", "org"}
        for s in seeds:
            if s in _anchor_nodes or str(s.get("type") or "").lower() in _org_types:
                continue
            if len(s.get("sourceDocs") or []) >= 3:
                _anchor_nodes.append(s)
        # ② 子图 document 实体(用户点名的文档,单文档锚点)——族枢纽之后
        # 才轮到它(锚点截断下保族优先)。
        for n in subgraph.get("nodes") or []:
            if str(n.get("type") or "") == "document" and n not in _anchor_nodes:
                _anchor_nodes.append(n)
        _graph_docs: Dict[str, str] = {}
        for n in _anchor_nodes[:8]:
            for d in (n.get("sourceDocs") or [])[:16]:
                _graph_docs.setdefault(str(d), str(n.get("name") or ""))
        _hit_docs = {str(c.get("docId") or "") for c in chunks}
        _fill_ids = [d for d in _graph_docs if d not in _hit_docs][:14]
        # 主题文档清单:枚举出的标准族以**专门清单节**进回答 prompt——不与
        # 片段竞争注意力,回答层按清单组织体系答案("全性能检测涉及哪些
        # 标准"要的是清单,不是碰运气引到的三五段)
        theme_docs: List[str] = []
        if _fill_ids:
            logger.info(
                "图谱摘要回填: %d 份候选(锚点 %d) %s",
                len(_graph_docs),
                len(_anchor_nodes),
                [(_graph_docs.get(d) or d)[:40] for d in _fill_ids],
            )
            try:
                _names = {d["id"]: d["filename"] for d in store.list_documents(kb["id"])}
                for sc in store.get_summary_chunks(kb["id"], _fill_ids):
                    chunks.append(
                        {
                            "chunkId": sc["id"],
                            "docId": sc["docId"],
                            "kbId": sc["kbId"],
                            "seq": sc["seq"],
                            "text": sc["text"],
                            "score": 0.55,
                            "docName": _names.get(sc["docId"], ""),
                            "kbName": kb.get("name") or "",
                            "annex": True,
                        }
                    )
                    title = (sc["text"] or "").strip().split("。")[0][:70]
                    theme_docs.append(f"{_names.get(sc['docId'], '')}：《{title}…》")
                diagnostics["graphSummaryBackfill"] = len(_fill_ids)
            except Exception as e:
                logger.warning(f"图谱摘要回填失败(不阻断): {e}")
        diagnostics["themeDocs"] = theme_docs

        # 族内取段(图谱证族、向量取段):锚点文档族的**正文块**常被同库
        # 异族高分片段挤出 top_k(实测"共振点较多怎么处理"全库 top10 被
        # JJF 振动校准类占满,39266 的 4 点规则块进不了上下文,摘要块又不
        # 含细节)。对锚点文档集合做一次 scoped 向量检索,把族内最相关的
        # 正文块以 annex(豁免分数截断)带入上下文——图谱负责证明"哪些文档
        # 是答案",向量负责取出"文档里哪段是答案"。
        if _graph_docs and kb.get("vectorEnabled"):
            try:
                # 此处再取一次:上方向量路的 vector 赋值在 try 内,get_vector
                # 若失败过,这里引用会 NameError(被兜底吃掉但日志误导)。
                # 注册表查找零开销,取一次保证有定义。
                vector = runtime.get_vector(app_state)
                _have_ids = {str(c.get("chunkId") or "") for c in chunks}
                _scoped: Dict[str, Dict[str, Any]] = {}
                for qv in qvecs:
                    for h in vector.search(
                        kb["id"], qv, top_k=6, doc_ids=list(_graph_docs.keys())
                    ):
                        _cid = str(h.get("chunkId") or "")
                        _prev = _scoped.get(_cid)
                        if _prev is None or float(h.get("score") or 0) > float(
                            _prev.get("score") or 0
                        ):
                            _scoped[_cid] = h
                _scoped_hits = [
                    h for _cid, h in sorted(
                        _scoped.items(), key=lambda kv: -float(kv[1].get("score") or 0)
                    ) if _cid not in _have_ids
                ][:8]
                if _scoped_hits:
                    logger.info(
                        "族内取段: %d 块(锚点文档 %d 份) %s",
                        len(_scoped_hits),
                        len(_graph_docs),
                        [f"{_doc_names.get(str(h.get('docId') or ''), '')[:24]}" for h in _scoped_hits],
                    )
                    for h in _scoped_hits:
                        chunks.append(
                            {
                                "chunkId": h["chunkId"],
                                "docId": h["docId"],
                                "kbId": kb["id"],
                                "seq": h.get("seq"),
                                "text": h.get("text") or "",
                                "score": float(h.get("score") or 0.0),
                                "docName": _doc_names.get(str(h.get("docId") or ""), ""),
                                "kbName": kb.get("name") or "",
                                "annex": True,
                            }
                        )
                    diagnostics["scopedFamilyHits"] = len(_scoped_hits)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"族内取段失败(不阻断): {e}")

    # 文档实体收敛后零召回:实体指向的文档已删/未解析,或语义查询与
    # 该文档全部片段都不相似——放开范围全库重查一轮,不能空手而归
    # (标注短路/答案生成在 kb_search 层,这里保证 chunks 有料)。
    if auto_doc_scope is not None and not chunks and vector_enabled:
        _stage(
            "kb_search.vector",
            "指定文档内零召回,放开范围全库检索…",
            {"kb": kb.get("name") or "", "docScope": len(auto_doc_scope or set())},
        )
        diagnostics["docScopeRelaxed"] = True
        _t0 = time.monotonic()
        _err = None
        k = top_k or int(_cfg(app_state, "vector_top_k", 5))  # 先绑定:finally 引用它
        try:
            vector = runtime.get_vector(app_state)
            qvec = app_state.llm_client.embeddings(
                [query], conv_id=conv_id, stage="kg.query_embed", mode="query")[0]
            hits = sorted(vector.search(kb["id"], qvec, top_k=k),
                          key=lambda h: float(h.get("score") or 0.0), reverse=True)
            # 同父块去重(与主路同款):同一章多个子段只留最高分,
            # 不让同章挤占全部名额
            _seen_parents = set()
            hits = [h for h in hits
                    if (p := str(h.get("chunkId") or "").split("#", 1)[0])
                    not in _seen_parents and not _seen_parents.add(p)]
            _doc_names = {d["id"]: d["filename"]
                          for d in store.list_documents(kb["id"])}
            for h in hits:
                h["docName"] = _doc_names.get(h.get("docId") or "", "")
            chunks = hits
            diagnostics["parentContextHits"] = _apply_parent_context(store, hits)
        except Exception as e:
            _err = str(e)
            logger.warning("文档收敛回退全库检索失败", exc_info=True)
        finally:
            _log_retrieval_call(
                app_state, CT_VECTOR, f"{_vector_backend()}:search",
                request_data={"stage": "kg.vector_search", "kbId": kb["id"],
                              "kb": kb.get("name"), "topK": k,
                              "query": query[:500], "docScopeRelaxed": True},
                response_data={"hits": len(chunks),
                               "results": [
                                   {"doc": h.get("docName") or h.get("docId") or "(未知文档)",
                                    "seq": h.get("seq"),
                                    "score": round(float(h.get("score") or 0.0), 4),
                                    "text": (h.get("text") or "").strip()[:400]}
                                   for h in chunks]},
                duration_ms=int((time.monotonic() - _t0) * 1000),
                error=_err, conv_id=conv_id)

    # 兜底的兜底(与筑基侧 9ad54365 同源):图谱有命中但片段路空手
    # (seeds 命中使上文零命中兜底未触发,而向量未启用/失败/零召回)时,
    # 整轮回答只剩三元组可依——反向包含第 4 级匹配与意图拆词上线后,
    # 这类"种子命中、向量未开"的库会常态化出现。仍走全文捞原文,保证
    # "有命中也有片段";开关与零命中路共用。
    if not chunks and not fulltext_hits and _fulltext_on:
        fulltext_hits = _run_fulltext(
            "图谱命中无片段,全文检索文档片段兜底…", reason="seeds_hit_but_no_chunks"
        )
        chunks.extend(fulltext_hits)
        diagnostics["fulltextHits"] = len(fulltext_hits)
    return {"intent": intent, "seeds": seeds, "subgraph": subgraph,
            "chunks": chunks,
            # 主题文档清单(图谱枚举):回答层按清单组织体系答案,不与片段竞争
            "theme_docs": diagnostics.pop("themeDocs", []),
            "diagnostics": diagnostics}


def allocate_evidence_caps(
    chunks: List[Dict[str, Any]],
    *,
    total_budget: Optional[int] = None,
    per_chunk: Optional[int] = None,
) -> List[int]:
    """证据块进 prompt 的逐块截断上限(单一事实源,两路共用)。

    KG 回答路(linearize_context)与 metrology 场景判定路
    (_linearize_chunks)共用同一预算口径——600 是演示时代小块的旧
    口径,常规库块 target 1200 字、结构块(整表)可达 2700+ 字,600 会
    把依据腰斩(2026-11-19 线上实测:强检目录整表块 2735 字,"压力表"
    在 1136 位,判定路永远看不到 → uncertain)。同步自筑基AI
    (mindatlas develop 293860aa 同源修复)。

    total_budget/per_chunk(跨文档综合):证据来自多份文档时由
    _synthesis_budget 计算放大预算传入;缺省维持原口径不动。
    """
    caps = [600] * len(chunks)
    remaining = total_budget or _CHUNK_TOTAL_BUDGET_CHARS
    cap_max = per_chunk or _PARENT_CONTEXT_MAX_CHARS
    priority = sorted(
        range(len(chunks)),
        key=lambda i: (not chunks[i].get("parentContext"),
                       -float(chunks[i].get("score") or 0.0)))
    for i in priority:
        if remaining <= 600:
            break
        cap = min(cap_max, remaining)
        caps[i] = cap
        remaining -= min(len((chunks[i].get("text") or "").strip()), cap)
    return caps


def _synthesis_budget(app_state, doc_count: int) -> Optional[tuple]:
    """跨文档综合阶梯预算:返回 (总预算, 单块上限)。

    证据来自 ≥synthesis_trigger_docs 份文档时放大证据预算——模型上下文
    原口径 24000 字符只用了 2~3%,跨文档问题每份平均只摊 ~2400 字,只能
    列清单没法综合。放大后**调用次数不变**:单次回答调用直接吃全量证据,
    模型自己组织跨文档对比(answer.j2 synthesis_mode 指令配合)。时延
    代价=长 prompt 的 prefill,只在跨文档题发生。

    阶梯: <触发值 24000(现状) | 触发值~7 份 80000 | ≥8 份 150000。
    未启用/未触发返回 None=维持现状。
    """
    if not _cfg(app_state, "synthesis_enabled", True):
        return None
    trigger = int(_cfg(app_state, "synthesis_trigger_docs", 4))
    if doc_count < trigger:
        return None
    if doc_count >= 8:
        total = int(_cfg(app_state, "synthesis_budget_max", 150000))
    else:
        total = int(_cfg(app_state, "synthesis_budget_mid", 80000))
    return total, 8000


def _evidence_doc_count(chunks: List[Dict[str, Any]]) -> int:
    """证据覆盖的文档数(distinct docId,缺失退 docName)。"""
    keys = {
        (c.get("docId") or c.get("docName") or "?")
        for c in chunks or []
    }
    keys.discard("?")
    return len(keys)


def linearize_context(
    retrieved: Dict[str, Any],
    *,
    evidence_budget: Optional[tuple] = None,
) -> Dict[str, List[str]]:
    """检索结果 → answer.j2 需要的三段上下文(三元组/实体详情/片段)。

    evidence_budget(跨文档综合): (总预算, 单块上限) 阶梯预算,
    None=维持默认口径(24000/5000)。
    """
    sub = retrieved.get("subgraph") or {}
    nodes = {n["id"]: n for n in sub.get("nodes") or []}
    id_short = lambda nid: nodes.get(nid, {}).get("name", str(nid).rsplit(":", 1)[-1])  # noqa: E731

    def _defang(s) -> str:
        # 图谱字段(描述/别名/证据)源自不可信文档的 LLM 抽取,与 chunk 同款
        # defang,防内容里的 ``` 拆 answer 模板的围栏
        return str(s).replace("```", "~~~")

    triples: List[str] = []
    seen_triples = set()   # 同一 (source,type,target) 跨多块被抽到会存多条
    for e in (sub.get("edges") or []):
        key = (id_short(e["source"]), e.get("type"), id_short(e["target"]))
        if key in seen_triples:
            continue        # 块级留痕在图里,答案资料里重复列出只会稀释注意力
        seen_triples.add(key)
        desc = f"({_defang(e.get('description'))})" if e.get("description") else ""
        ev = f" 证据:「{_defang(e['evidence'])}」" if e.get("evidence") else ""
        triples.append(
            f"{_defang(id_short(e['source']))} -[{_defang(e.get('type'))}]{desc}-> "
            f"{_defang(id_short(e['target']))}{ev}")

    node_details: List[str] = []
    for n in (sub.get("nodes") or [])[:40]:
        parts = [f"{_defang(n['name'])}({n.get('type') or '未知类型'})"]
        if n.get("description"):
            parts.append(_defang(n["description"]))
        if n.get("aliases"):
            parts.append(f"别名: {'、'.join(_defang(a) for a in n['aliases'][:5])}")
        node_details.append(":".join(parts))

    raw_chunks = retrieved.get("chunks") or []
    # 备料:来源前缀 + defang 后文本(预算按实际长度扣,不虚占)
    srcs: List[str] = []
    texts: List[str] = []
    for c in raw_chunks:
        src = c.get("docName") or "文档"
        # 跨库检索的 chunk 带 kbName:资料前缀追加库名(〔库名/文档名〕),
        # LLM 回答能标注来源库;单库 chunk 无该键,前缀保持〔文档名〕不变
        if c.get("kbName"):
            src = f"{c['kbName']}/{src}"
        # 文档原文是不可信输入:反引号 defang,防片段内容干扰 answer 模板
        text = (c.get("text") or "").strip().replace("\n", " ").replace("```", "~~~")
        srcs.append(src)
        texts.append(text)
    # 预算分配与 chunks 顺序解耦:顺序是引用编号权威源([片段N]↔下标)
    # 不能动,但预算优先级独立——回带窗口(精准命中)先吃预算。否则图谱
    # 零命中时全文兜底的整章块先入列先吃光预算,更精准的向量回带窗口
    # 反被挤到 600 保底(顺序倒挂)。同优先级按分数降序;预算耗尽的
    # 块退 600 保底(条目保留不静默丢)。
    if evidence_budget:
        caps = allocate_evidence_caps(
            raw_chunks, total_budget=evidence_budget[0], per_chunk=evidence_budget[1]
        )
    else:
        caps = allocate_evidence_caps(raw_chunks)
    # 单块上限 5000:回带窗口整段进——600 的旧口径会把窗口腰斩,回带等于白做
    chunk_texts = [f"〔{srcs[i]}〕{texts[i][:caps[i]]}"
                   for i in range(len(raw_chunks))]

    # 主题文档清单(图谱枚举)原样透传:answer.j2 以专门清单节呈现,
    # 回答"涉及哪些标准"类问题时按此组织体系
    theme_docs = [str(d) for d in (retrieved.get("theme_docs") or [])][:16]

    return {
        "triples": triples,
        "node_details": node_details,
        "chunk_texts": chunk_texts,
        "theme_docs": theme_docs,
    }


# ── D17 检索自主循环(证据不足时补检一轮) ─────────────────────


def _judge_evidence(app_state, kbs, query: str, retrieved: Dict[str, Any],
                    conv_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """D17 证据充分性判定:需要补检时返回补检意图
    {entities, keywords, hop, better_query};无需补检返回 None。

    轻量 chat_json 判定,fail-open(异常/格式坏都 None=按原行为直接
    回答,补检是增强不是依赖)。零命中不判(摘要块/兜底路已尽力,
    同 query 补检无增益)。

    2026-11-28 收窄(全量 110 轮统计:补检 35 次仅 7 次真有效):
    - 判定输入修诚实:跨库合并结果如实标注库名(不再冒充 kbs[0]),
      预览 150→300 字,片段带来源库标签——窗口太窄是误判"不足"的
      主因之一(强检目录轮答案就在 top 片段里,150 字截断看不见);
    - verdict 加 relevant:范围外问题(闲聊/证照办理等,检索相似度
      高但主题无关)不再白跑补检——27/35 白补的最大来源;
    - 补检意图由判定顺带产出:省掉改写后的第二次 kg.query LLM 调用
      (实测 2.2~3.3s/轮,32% 的轮触发)。
    """
    chunks = retrieved.get("chunks") or []
    if not chunks:
        return None
    preview = "\n".join(
        f"- 〔{c.get('kbName') or c.get('docName') or '?'}〕{(c.get('text') or '')[:300]}"
        for c in chunks[:6])
    try:
        # render 在 try 内(评审 P2-1):模板缺失/损坏按"判定失败"处理,
        # 维持本函数 fail-open 契约(异常 → None → 按原行为直接回答)
        prompt = _prompt_loader().render(
            "knowledge_graph",
            "sufficiency",
            query=query,
            kb_names="、".join(kb.get("name") or "" for kb in kbs),
            preview=preview,
        )
        data = app_state.llm_client.chat_json(
            [{"role": "user", "content": prompt}],
            temperature=0.0, conv_id=conv_id, stage="kg.sufficiency")
        if not isinstance(data, dict) or data.get("sufficient") is not False:
            return None
        if data.get("relevant") is False:
            # 范围外:补检无增益,答案层按"资料无关"规则干净拒答
            return None
        bq = str(data.get("better_query") or "").strip()
        if not bq:
            return None

        def _clean_list(key: str, limit: int) -> List[str]:
            return [
                str(x).strip() for x in (data.get(key) or []) if str(x).strip()
            ][:limit]

        hop = data.get("hop")
        hop = int(hop) if isinstance(hop, (int, str)) and str(hop).isdigit() else 1
        return {
            "entities": _clean_list("entities", 10),
            "keywords": _clean_list("keywords", 8),
            "hop": max(1, min(hop, 3)),
            "better_query": bq[:120],
        }
    except Exception as e:
        logger.warning(f"D17 证据判定失败(跳过补检,按原行为回答): {e}")
        return None


def _rank_key(h: Dict[str, Any]) -> float:
    """片段排序键:分数 + 摘要块(seq=-1)微加权(0.03)。

    摘要块是文档主旨索引,族类问题的"一族标准"靠它整体进入上下文;
    正文片段在 0.6x 分数带与摘要同分时,主旨优先。只影响排序,不改分值。
    """
    score = float(h.get("score") or 0)
    return score + (0.03 if int(h.get("seq") or 0) == -1 else 0.0)


def _merge_retrieved(base: Dict[str, Any], extra: Dict[str, Any],
                     limit: int = 12) -> Dict[str, Any]:
    """补检结果融合:chunks 按父块 id 去重(同块保留高分),子图并集。

    limit=合并后块数上限(与检索预算同量级——补检也要克制,防上下文
    膨胀;D16 整文档被否的同一担忧)。
    """
    seen: Dict[str, Dict[str, Any]] = {}
    for c in (base.get("chunks") or []) + (extra.get("chunks") or []):
        pid = str(c.get("chunkId") or "").split("#", 1)[0]
        if not pid:
            continue
        if pid not in seen or float(c.get("score") or 0) > float(seen[pid].get("score") or 0):
            seen[pid] = c
    # 图谱回填块(annex)豁免分数截断:0.55 的标记分永远挤不过向量命中,
    # 按分数排序会被 limit 切掉——回填块是"图谱已证明相关"的族成员,
    # 作为附录保留(上限 20 已在回填处控制:摘要回填≤14+族内取段≤8)
    ranked = sorted(seen.values(), key=lambda c: -(_rank_key(c)))
    _fill = [c for c in ranked if c.get("annex")][:20]
    merged = [c for c in ranked[:limit] if not c.get("annex")] + _fill
    bsub, esub = base.get("subgraph") or {}, extra.get("subgraph") or {}
    nodes = {n["id"]: n for n in bsub.get("nodes") or []}
    for n in esub.get("nodes") or []:
        nodes.setdefault(n["id"], n)
    edges = {(e["source"], e["type"], e["target"]): e
             for e in bsub.get("edges") or []}
    for e in esub.get("edges") or []:
        edges.setdefault((e["source"], e["type"], e["target"]), e)
    return {**base, "chunks": merged,
            "subgraph": {"nodes": list(nodes.values()),
                         "edges": list(edges.values())}}


#: 多库关系词表合并上限(与筑基侧 9ad54365 同源):库一多时按 schema 多样性
#: (而非库数)有界增长,封顶防极端租户把意图 prompt 撑爆(超出截断,
#: 保持传入顺序=大库优先)
_RELATION_TYPES_MERGE_CAP = 40


def _merged_relation_types(kbs: List[Dict[str, Any]]) -> List[Any]:
    """多库 relation_types 合并去重(保持传入顺序)——意图解析的共享口径。"""
    rel_types, seen = [], set()
    for kb in kbs:
        for rt in (kb.get("schema") or {}).get("relation_types") or []:
            name = rt.get("name") if isinstance(rt, dict) else str(rt)
            if name and name not in seen:
                seen.add(name)
                rel_types.append(rt)
    return rel_types[:_RELATION_TYPES_MERGE_CAP]


def _requery_once(app_state, kbs, query: str, retrieved: Dict[str, Any],
                  conv_id: Optional[str], top_k: Optional[int],
                  _stage, doc_filter) -> Dict[str, Any]:
    """D17 公共接线:单库/多库共用的"判定→补检→融合"一段。

    多库补检走逐库 hybrid_retrieve+轻合并(不递归整个回答函数——
    那会白烧一次回答生成)。失败降级首轮结果。

    2026-11-28:判定器直接产出补检意图(entities/keywords/hop)——
    省掉改写后的第二次 parse_query_intent LLM 调用(线上实测
    2.2~3.3s/轮;对短改写词的意图解析本来就是判定顺带能做的)。
    逐库重解析白烧 N 次的老坑(2026-11-27 修)同样规避。
    """
    from domains.knowledge_graph import runtime as _rt  # noqa: F401(口径引用)
    _stage(
        "kb_search.requery",
        "核查检索证据是否充分…",
        {"kbs": "、".join(k.get("name") or "" for k in kbs)},
    )
    bq_intent = _judge_evidence(app_state, kbs, query, retrieved, conv_id)
    if not bq_intent:
        return retrieved
    bq = bq_intent["better_query"]
    _stage(
        "kb_search.requery",
        f"证据不足,换角度补检:{bq[:30]}…",
        {"requery": bq[:60], "kbs": "、".join(k.get("name") or "" for k in kbs)},
    )
    try:
        # 补检 chunks 必须带库标注(kbId/kbName,与筑基侧同源 2026-11-27):
        # 跨库补检经 _merge_retrieved 整体替换 merged_chunks,不标注则
        # sources.kbId 全 None,前端参考文档清单缺 kbId 不亮下载按钮
        per_extra = []
        for kb, _r in zip(
            kbs,
            _retrieve_kbs_parallel(
                app_state,
                kbs,
                bq,
                conv_id=conv_id,
                top_k=top_k,
                on_stage=_stage,
                intent=bq_intent,
                doc_filter=doc_filter,
                auto_doc_scope_enabled=False,
            ),
        ):
            for _c in _r.get("chunks") or []:
                _c["kbName"] = kb.get("name") or ""
                _c["kbId"] = kb["id"]
            per_extra.append(_r)
        extra = per_extra[0]
        for r in per_extra[1:]:
            extra = _merge_retrieved(extra, r)
        return _merge_retrieved(retrieved, extra)
    except Exception as e:
        logger.warning(f"D17 补检失败,降级首轮结果: {e}")
        return retrieved


# ── 综合回答 ─────────────────────────────────────────────────


def _answer_llm(
    app_state, prompt: str, temperature: float, conv_id: Optional[str], on_delta=None
) -> str:
    """综合回答的 LLM 调用(单/多库共用)。on_delta 提供时走流式
    (delta 逐段回调→前端打字机,首字时间从等整段生成降到 ~1s),
    否则与旧 chat() 同步调用完全一致。

    流式失败降级同步调用(增强不阻断;与 D17 fail-open 同哲学)。
    最终答案文本两路口径一致(拼接 strip)。
    """
    messages = [{"role": "user", "content": prompt}]
    if on_delta is None:
        return app_state.llm_client.chat(
            messages, temperature=temperature, conv_id=conv_id, stage="kg.answer"
        ).strip()
    try:
        parts: List[str] = []
        for delta in app_state.llm_client.chat_stream(
            messages, temperature=temperature, conv_id=conv_id, stage="kg.answer"
        ):
            parts.append(delta)
            try:
                on_delta(delta)
            except Exception:
                pass  # delta 回调失败不影响生成
        text = "".join(parts).strip()
        if text:
            return text
        # 流式拿到空结果(reasoning-only 等极端)——降级同步重取
        logger.warning("kg.answer 流式结果为空,降级同步调用")
    except Exception as e:
        logger.warning(f"kg.answer 流式失败,降级同步调用: {e}")
    return app_state.llm_client.chat(
        messages, temperature=temperature, conv_id=conv_id, stage="kg.answer"
    ).strip()


def _intent_query_note(retrieved: Dict[str, Any]) -> str:
    """归一化检索意图的单行提示(answer prompt 注入材料)。

    search_query 优先(口语→领域规范用语的完整改写);缺失时用 entities
    拼接(图谱词表对齐写法)。空=不注入,行为同前。
    """
    intent = retrieved.get("intent") or {}
    sq = str(intent.get("search_query") or "").strip()
    ents = [str(e) for e in (intent.get("entities") or []) if str(e).strip()]
    note = sq or "、".join(ents[:6])
    return note[:80]


def answer_question(app_state, kb: Dict[str, Any], query: str,
                    conv_id: Optional[str] = None,
                    retrieved: Optional[Dict[str, Any]] = None,
                    top_k: Optional[int] = None,
                    on_stage=None,
                    on_delta=None,
                    doc_filter: Optional[set] = None) -> Dict[str, Any]:
    """混合检索 + LLM 综合回答。Returns:
    {answer, cited_chunks, subgraph, chunks, intent, sources}

    on_stage(stage_key, message): 检索各阶段的进度回调(kb_search 透传给
    ctx.emit → 前端 pipeline 进度条)。None 时无副作用(REST /search 直调)。
    on_delta(text): 回答生成增量回调(前端打字机);None 走同步调用。
    """
    def _stage(key: str, message: str, detail: Optional[Dict] = None) -> None:
        if on_stage is not None:
            try:
                # detail 非空才走 3 参(兼容既有 2 参 on_stage 实现)
                if detail is not None:
                    on_stage(key, message, detail)
                else:
                    on_stage(key, message)
            except Exception:
                pass  # 进度回调失败不拖垮检索

    if retrieved is None:
        # 收录范围声明进意图解析(与筑基侧 0ddddaef 同源):范围外问题在
        # 检索前判 out_of_scope → 零检索干净拒答。intent 显式传入使
        # hybrid_retrieve 不再二次解析(零新增调用);无声明恒 False。
        kb_desc = (kb.get("description") or "").strip()
        kb_scopes = [f"{kb.get('name') or ''}：{kb_desc}"] if kb_desc else []
        # 实体词表候选(与筑基侧 9ad54365 同源,提示词动态化):图谱词典
        # 召回,零新增 LLM 调用——与关系词表同一次 kg.query 一起注入。
        candidates = _entity_lexicon_candidates(app_state, [kb], query)
        intent = parse_query_intent(
            app_state,
            query,
            (kb.get("schema") or {}).get("relation_types") or [],
            conv_id=conv_id,
            kb_scopes=kb_scopes,
            entity_candidates=candidates,
        )
        if intent.get("out_of_scope"):
            _stage("kb_search.out_of_scope", "问题超出知识库收录范围,建议人工确认")
            # 检索层只回状态(与筑基侧 623eb4f94 职责收口同源):answer 留空,
            # 对外文案由调用它的 pack 工具层定(metrology 走拒答话术配置,
            # kb_search/REST 走 no_answer_text)——组件不越权说话
            return {
                "answer": "",
                "no_evidence": True,
                "cited_chunks": [],
                "kb": {"id": kb["id"], "name": kb.get("name") or ""},
                "intent": intent,
                "subgraph": {"nodes": [], "edges": []},
                "chunks": [],
                "sources": {"entities": [], "chunks": []},
            }
        retrieved = hybrid_retrieve(app_state, kb, query, conv_id=conv_id,
                                    top_k=top_k, on_stage=_stage,
                                    intent=intent, doc_filter=doc_filter)
        # D17 检索自主循环(auto_retrieve_loop 默认开,仅补检一轮):
        # 判定 fail-open,补检失败降级首轮结果
        if _cfg(app_state, "auto_retrieve_loop", True):
            retrieved = _requery_once(app_state, [kb], query, retrieved,
                                      conv_id, top_k, _stage, doc_filter)
    # P0#4 rerank:linearize 前对 chunks 重排(排序对象=资料段非子图)。
    # 开关在 KG settings(默认关);失败降级原序不阻断(排序质量项,
    # 与向量路降级同语义)。重排发生在 sources.chunks 构造前——
    # 排序后顺序即编号权威源,[片段:N] 自动对齐。
    if retrieved.get("chunks") and _cfg(app_state, "rerank_enabled", False):
        _stage("kb_search.rerank", f"重排 {len(retrieved['chunks'])} 个片段…")
        try:
            order = app_state.llm_client.rerank(
                query, [((c.get("childText") or c.get("text") or "")[:600])
                        for c in retrieved["chunks"]],
                conv_id=conv_id, stage="kg.rerank")
            retrieved["chunks"] = [retrieved["chunks"][i] for i in order]
        except Exception as e:
            logger.warning(f"rerank 失败,降级原召回序: {e}")
    # D15 奇偶重排(默认开,纯顺序变换零成本):高分占头尾、低分沉中段,
    # lost-in-middle 缓解。发生在 rerank 之后(rerank 关时对原召回序做),
    # 编号权威源自动对齐新序——与 rerank 出站调用默认关的口径不同
    if retrieved.get("chunks") and _cfg(app_state, "reorder_enabled", True):
        retrieved["chunks"] = _reorder_lost_in_middle(retrieved["chunks"])
    _stage(
        "kb_search.assemble",
        "整理三元组与文档片段…",
        {
            "intent": {
                k: (retrieved.get("intent") or {}).get(k)
                for k in ("entities", "keywords", "hop")
            },
            "seeds": [
                f"{s.get('name')}({s.get('type') or '?'})"
                for s in (retrieved.get("seeds") or [])[:10]
            ],
            "triples": len(linearize_context(retrieved)["triples"]),
            "chunks": len(retrieved.get("chunks") or []),
            "kb": kb.get("name") or "",
        },
    )
    # 跨文档综合(路线A):证据覆盖多份文档时放大预算+综合指令,
    # 单次调用吃全量证据零新增调用;单文档(<触发值)维持原口径零影响
    _syn_budget = _synthesis_budget(
        app_state, _evidence_doc_count(retrieved.get("chunks") or [])
    )
    ctx = linearize_context(retrieved, evidence_budget=_syn_budget)

    _stage(
        "kb_search.answer",
        f"综合回答(依据 {len(ctx['triples'])} 条三元组 / {len(ctx['chunk_texts'])} 个文档片段)…",
        {"triples": len(ctx["triples"]), "chunks": len(ctx["chunk_texts"]), "kb": kb.get("name") or ""},
    )
    prompt = _prompt_loader().render(
        "knowledge_graph", "answer",
        no_answer_text=_cfg(app_state, "no_answer_text", _NO_ANSWER_TEXT),
        kb_name=kb.get("name") or "",
        # 库收录范围声明(管理页库描述):进回答 prompt 供模型判定范围外→干净
        # 拒答不罗列资料;空=不注入,行为同前(声明驱动,声明方维护)
        kb_scope=(kb.get("description") or "").strip(),
        # 归一化检索意图:意图层已把口语问题归一化成领域规范用语
        # (轻量仿人双足机械臂→工业机器人性能规范)——告诉回答模型这层翻译
        # 已发生,证据按同族规则呈现,不要再按"对象不同名"误判无关
        intent_query=_intent_query_note(retrieved),
        query=query,
        triples=ctx["triples"], node_details=ctx["node_details"],
        chunk_texts=ctx["chunk_texts"],
        theme_docs=ctx.get("theme_docs") or [],
        # 跨文档综合模式开关(证据覆盖多份文档时为 True):answer.j2 据此
        # 追加"按主题归纳/显式对比/结论先行"的综合指令
        synthesis_mode=_syn_budget is not None,
    )
    temperature = int(_cfg(app_state, "answer_temperature", 30)) / 100.0
    if not (retrieved.get("chunks") or []):
        # 零证据终态(与筑基侧 623eb4f94 同源):不调回答模型。此前零召回也
        # 照常生成,模型会凭自身知识编出具体规程号(沙盘实测空库答出
        # JJG 52—2013),证据红线失守;answer 留空由 pack 工具层定文案。
        answer = ""
    else:
        answer = _answer_llm(app_state, prompt, temperature, conv_id, on_delta)

    # D29 块命中统计:被引用块([片段:N] 解析)hit_count+1——"哪些知识
    # 真被用"的治理数据。编号权威源=chunks 顺序;子块 id 去掉 #i 归到
    # 父块;失败静默(统计项不拖垮回答主链路)。与筑基侧 9ad54365 同源
    # 起转后台守护线程:纯统计旁路,不占回答墙钟;进程退出丢当轮统计
    # 可接受。
    def _bump_hits_single():
        try:
            _cited = parse_cited_chunks(answer)
            _chunks_now = retrieved.get("chunks") or []
            _ids = {(_chunks_now[n - 1].get("chunkId") or "").split("#", 1)[0]
                    for n in _cited if 0 < n <= len(_chunks_now)}
            if _ids:
                runtime.get_kg_store(app_state).bump_chunk_hits(sorted(_ids))
        except Exception as e:
            logger.warning(f"hit_count 统计失败(不阻断): {e}")

    threading.Thread(target=_bump_hits_single, name="kg-hit-count", daemon=True).start()

    # 来源汇总(前端引用展示;chunk 带 text 摘要供点击查看)
    sub = retrieved.get("subgraph") or {}
    sources = {
        "entities": [n["name"] for n in sub.get("nodes") or []][:20],
        "chunks": [
            {
                # 来源库定位(前端"下载来源文件"用:kbId+docId 定位端点)
                "kbId": kb["id"],
                "docId": c.get("docId"),
                "docName": c.get("docName"),
                "score": c.get("score"),
                "seq": c.get("seq"),
                # 命中子段序号(父子回带标注:chip 显示"块N·子段M")
                "childSeq": c.get("childSeq"),
                # 是否真实回带了父块上下文(降级命中的子段序号照标,
                # 但徽标不亮——"回带"必须是真回带)
                "parentContext": c.get("parentContext"),
                # 片段原文(前端点击展开看内容):回带窗口整段给,与进
                # prompt 的口径一致——展开看到的就是 AI 依据的上下文
                "text": (c.get("text") or "").strip()[:_PARENT_CONTEXT_MAX_CHARS],
            }
            for c in retrieved.get("chunks") or []
        ],
    }
    return {
        # 统一状态标记:调用方(智能客服兜底/测试页)据它走无答案分支,
        # 不再靠解析 answer 文案猜
        "no_evidence": not bool(answer.strip()),
        # 出域前剥行内引用标记:正文不再展示 [片段:N]/[实体:X]
        "answer": strip_citation_marks(answer),
        # 被引用片段编号(从 answer 解析 [片段:N];编号权威源=sources.chunks 顺序)
        "cited_chunks": parse_cited_chunks(answer),  # 解析用原文(含标记)
        "kb": {"id": kb["id"], "name": kb.get("name") or ""},
        "intent": retrieved.get("intent"),
        "subgraph": sub,
        # 用户级 chunks 瘦身:childText/parentChars 是检索内部诊断字段
        # (rerank 输入/排障口径),诊断明细归 admin 门 retrieve-test;
        # childSeq/parentContext 是前端展示字段,保留
        "chunks": [{k: v for k, v in c.items()
                    if k not in ("childText", "parentChars")}
                   for c in retrieved.get("chunks") or []],
        "sources": sources,
    }


# ── 跨库(多库)综合回答 ─────────────────────────────────────


def _retrieve_kbs_parallel(
    app_state,
    kbs: List[Dict[str, Any]],
    query: str,
    *,
    conv_id: Optional[str],
    top_k: Optional[int],
    on_stage=None,
    intent: Optional[Dict[str, Any]],
    doc_filter: Optional[set],
    auto_doc_scope_enabled: bool = True,
) -> List[Dict[str, Any]]:
    """逐库 hybrid_retrieve,线程池并发、按索引保序(与筑基侧 9ad54365 同源)。

    worker 数=multi_kb_retrieve_workers(默认 4,1=退回串行);任一库
    失败向上抛(调用方既有异常语义不变——首轮抛给 kb_search 工具层,
    补检轮被 _requery_once 捕获降级)。
    """
    try:
        _workers_cfg = int(_cfg(app_state, "multi_kb_retrieve_workers", 4))
    except (TypeError, ValueError):
        _workers_cfg = 4
    workers = max(1, min(len(kbs), _workers_cfg))
    if workers == 1 or len(kbs) == 1:
        return [
            hybrid_retrieve(
                app_state,
                kb,
                query,
                conv_id=conv_id,
                top_k=top_k,
                on_stage=on_stage,
                intent=intent,
                doc_filter=doc_filter,
                auto_doc_scope_enabled=auto_doc_scope_enabled,
            )
            for kb in kbs
        ]
    from concurrent.futures import ThreadPoolExecutor

    def _one(kb: Dict[str, Any]):
        return hybrid_retrieve(
            app_state,
            kb,
            query,
            conv_id=conv_id,
            top_k=top_k,
            on_stage=on_stage,
            intent=intent,
            doc_filter=doc_filter,
            auto_doc_scope_enabled=auto_doc_scope_enabled,
        )

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="kg-retrieve") as ex:
        futs = [ex.submit(_one, kb) for kb in kbs]
        return [f.result() for f in futs]


def answer_question_multi(app_state, kbs: List[Dict[str, Any]], query: str,
                          conv_id: Optional[str] = None,
                          top_k: Optional[int] = None,
                          on_stage=None,
                          on_delta=None,
                          doc_filter: Optional[set] = None) -> Dict[str, Any]:
    """跨库检索 + LLM 综合回答(N3:知识库检索支持跨库)。

    on_delta(text): 回答生成增量回调(前端打字机);None 走同步调用。

    合并策略:
      - 意图解析**一次**:所有库共享同一 query 意图(硬约束——多库不重复
        烧 LLM;各库 schema 的 relation_types 合并去重后一起给意图解析)
      - 逐库 hybrid_retrieve(图谱+向量各库独立,共享意图)
      - chunks 跨库按相似度排序取全局 top_k(每库先各取 top_k,合并后再
        截全局 top_k),逐条带 kbName 库来源标注
      - subgraph 各库 concat(节点 id 天然带 kb 前缀,跨库不冲突)
      - LLM 综合回答**一次**:资料前缀〔库名/文档名〕(linearize_context
        对带 kbName 的 chunk 追加库名)
      - cited_chunks 编号权威源=合并后 chunks 顺序(P0#3 契约不变)

    单库列表委托 answer_question(与单库路径行为完全一致),仅补 kbs 键。
    Returns: {answer, cited_chunks, kb, kbs, intent, subgraph, chunks, sources}
      kb 为展示兼容字段(前端卡片标题用):{id: "", name: 库名拼接}。
    """
    def _stage(key: str, message: str, detail: Optional[Dict] = None) -> None:
        if on_stage is not None:
            try:
                # detail 非空才走 3 参(兼容既有 2 参 on_stage 实现)
                if detail is not None:
                    on_stage(key, message, detail)
                else:
                    on_stage(key, message)
            except Exception:
                pass  # 进度回调失败不拖垮检索

    if not kbs:
        raise ValueError("跨库检索至少需要一个知识库")
    # 去重(同名/同 ID 混传防御),保持传入顺序
    _seen = set()
    kbs = [kb for kb in kbs if not (kb["id"] in _seen or _seen.add(kb["id"]))]
    if len(kbs) == 1:
        result = answer_question(app_state, kbs[0], query, conv_id=conv_id,
                                top_k=top_k, on_stage=on_stage,
                                # 打字机增量透传(与筑基侧 9ad54365 同源):
                                # 委托路曾漏传,单库用户回答整段一次性刷出
                                # ——与多库主路同款行为。
                                on_delta=on_delta,
                                doc_filter=doc_filter)
        result["kbs"] = [{"id": kbs[0]["id"], "name": kbs[0].get("name") or ""}]
        return result

    # ── 意图解析一次(所有库共享) ──
    # 收录范围声明进意图解析(与筑基侧 0ddddaef 同源):范围外问题在
    # 检索前判 out_of_scope → 零检索干净拒答(意图 1 次 LLM 全链仅此一
    # 调,检索两轮/判定/补检/综合回答全跳)。无声明恒 False。
    kb_scopes = [
        f"{kb.get('name') or ''}：{(kb.get('description') or '').strip()}"
        for kb in kbs
        if (kb.get('description') or '').strip()
    ]
    # 实体词表候选(与筑基侧 9ad54365 同源):各库词典召回合并去重,与
    # 多库关系词表同款合并口径(单库列表已在 answer_question 内处理,
    # 不走这里)。候选先算再发阶段:阶段明细带上候选数,壳不空。
    candidates = _entity_lexicon_candidates(app_state, kbs, query)
    _stage(
        "kb_search.intent",
        "解析检索意图(实体/关键词/跳数)…",
        {"kbs": "、".join(kb.get("name") or "" for kb in kbs), "lexiconCandidates": len(candidates)},
    )
    intent = parse_query_intent(
        app_state, query, _merged_relation_types(kbs), conv_id=conv_id,
        kb_scopes=kb_scopes, entity_candidates=candidates)
    if intent.get("out_of_scope"):
        _stage("kb_search.out_of_scope", "问题超出知识库收录范围,建议人工确认")
        # 同单库短路:只回状态,话术归 pack 工具层(见 answer_question)
        return {
            "answer": "",
            "no_evidence": True,
            "cited_chunks": [],
            "kb": {"id": "", "name": "、".join(kb.get("name") or "" for kb in kbs)},
            "kbs": [{"id": kb["id"], "name": kb.get("name") or ""} for kb in kbs],
            "intent": intent,
            "subgraph": {"nodes": [], "edges": []},
            "chunks": [],
            "sources": {"entities": [], "chunks": []},
        }

    # ── 逐库检索(共享意图,图谱/向量各库独立;graph 阶段由
    # hybrid_retrieve 自带库名上报,不在此重复发) ──
    # 逐库并行(与筑基侧 9ad54365 同款提速):多库串行 ~N×单库是墙钟大头,
    # 并发后墙钟≈最慢单库。结果按索引回填,顺序与串行完全一致(合并/
    # 编号权威源不受影响);异常向上抛(与串行同语义,不静默吞)。下游
    # 存储(psycopg 池/EmbedCache/限速器/本地 ONNX)均线程安全,已核对。
    per_kb: List[Dict[str, Any]] = _retrieve_kbs_parallel(
        app_state, kbs, query,
        conv_id=conv_id, top_k=top_k, on_stage=_stage,
        intent=intent, doc_filter=doc_filter)

    # ── 合并 ──
    # chunks:跨库按相似度排序取全局 top_k;逐条标注库来源(kbName 进
    # linearize 的资料前缀与 sources,回答/前端都能看到出处库)
    merged_chunks: List[Dict[str, Any]] = []
    for kb, r in zip(kbs, per_kb):
        for c in r.get("chunks") or []:
            c["kbName"] = kb.get("name") or ""
            c["kbId"] = kb["id"]
            merged_chunks.append(c)
    k = top_k or int(_cfg(app_state, "vector_top_k", 5))
    merged_chunks.sort(key=lambda c: float(c.get("score") or 0.0), reverse=True)
    # D13 跨库内容去重:同一份资料导入多个库时,同内容(压空白后全文
    # 相等)会各占一个 top_k 名额——答案资料里同一段反复出现,挤掉
    # 别的候选。分数降序下同内容首个即高分者,保留它;被挤掉的库记
    # 进 dedupFrom(可观测:哪些库是同一份资料)。空文本不参与去重。
    _kept: Dict[str, Dict[str, Any]] = {}
    dedup_dropped = 0
    for c in merged_chunks:
        key = "".join(str(c.get("text") or "").split())
        if not key:
            _kept[f"\x00{len(_kept)}"] = c   # 空文本:不去重,占位保序
            continue
        if key in _kept:
            _kept[key].setdefault("dedupFrom", []).append(c.get("kbName") or "")
            dedup_dropped += 1
        else:
            _kept[key] = c
    if dedup_dropped:
        merged_chunks = list(_kept.values())   # dict 保序=首次出现序(分数序)
    merged_chunks = merged_chunks[:k]

    # subgraph:各库 concat(节点 id 带 kb 前缀不冲突;线性化的 id→name
    # 映射按 id 查,跨库同名实体各归各的库,不会串)
    subgraph = {
        "nodes": [n for r in per_kb for n in (r.get("subgraph") or {}).get("nodes") or []],
        "edges": [e for r in per_kb for e in (r.get("subgraph") or {}).get("edges") or []],
    }
    # diagnostics:逐库合并(按库名分组;answer 路径不外透,与单库口径一致)
    # dedupDropped:D13 跨库内容去重挤掉的重复条数(0=无重复)
    diagnostics = {"perKb": {kb.get("name"): r.get("diagnostics")
                             for kb, r in zip(kbs, per_kb)},
                   "dedupDropped": dedup_dropped}
    retrieved = {
        "intent": intent,
        "seeds": [s for r in per_kb for s in r.get("seeds") or []],
        "subgraph": subgraph,
        "chunks": merged_chunks,
        # 主题文档清单跨库收集(去重截断)
        "theme_docs": list(
            dict.fromkeys(
                d for r in per_kb for d in (r.get("theme_docs") or [])
            )
        )[:16],
        "diagnostics": diagnostics,
    }
    # D17 检索自主循环(与单库同款,判定用合并结果;多库补检走逐库
    # hybrid_retrieve 轻合并,不递归整个回答函数)
    if _cfg(app_state, "auto_retrieve_loop", True):
        retrieved = _requery_once(app_state, kbs, query, retrieved,
                                  conv_id, top_k, _stage, doc_filter)
        # 补检后同步本地变量:下游 rerank/reorder/sources/返回值全部读
        # merged_chunks——不同步会拿首轮旧清单覆盖补检成果(线上实测:
        # 补检捞回含答案的摘要/正文块后全被丢弃,多库查询答"查不到",
        # D17 自上线起补检在多库路径从未生效)。单库路径无此问题。
        merged_chunks = retrieved.get("chunks") or merged_chunks

    # P0#4 rerank:与单库同款——合并后、linearize 前重排;排序后顺序即
    # 编号权威源。开关默认关;失败降级原序不阻断
    if merged_chunks and _cfg(app_state, "rerank_enabled", False):
        _stage("kb_search.rerank", f"重排 {len(merged_chunks)} 个片段…")
        try:
            order = app_state.llm_client.rerank(
                query, [((c.get("childText") or c.get("text") or "")[:600])
                        for c in merged_chunks],
                conv_id=conv_id, stage="kg.rerank")
            merged_chunks = [merged_chunks[i] for i in order]
            retrieved["chunks"] = merged_chunks
        except Exception as e:
            logger.warning(f"rerank 失败,降级原召回序: {e}")
    # D15 奇偶重排(与单库同款,默认开):高分占头尾低分沉中段
    if merged_chunks and _cfg(app_state, "reorder_enabled", True):
        merged_chunks = _reorder_lost_in_middle(merged_chunks)
        retrieved["chunks"] = merged_chunks

    _stage(
        "kb_search.assemble",
        "整理三元组与文档片段…",
        {
            "intent": {
                k: (retrieved.get("intent") or {}).get(k)
                for k in ("entities", "keywords", "hop")
            },
            "seeds": [
                f"{s.get('name')}({s.get('type') or '?'})"
                for s in (retrieved.get("seeds") or [])[:10]
            ],
            "triples": len(linearize_context(retrieved)["triples"]),
            "chunks": len(retrieved.get("chunks") or []),
            "kbs": "、".join(kb.get("name") or "" for kb in kbs),
        },
    )
    # 跨文档综合(路线A):证据覆盖多份文档时放大预算+综合指令,
    # 单次调用吃全量证据零新增调用;单文档(<触发值)维持原口径零影响
    _syn_budget = _synthesis_budget(
        app_state, _evidence_doc_count(retrieved.get("chunks") or [])
    )
    ctx = linearize_context(retrieved, evidence_budget=_syn_budget)

    _stage(
        "kb_search.answer",
        f"综合回答(依据 {len(ctx['triples'])} 条三元组 / {len(ctx['chunk_texts'])} 个文档片段)…",
        {
            "triples": len(ctx["triples"]),
            "chunks": len(ctx["chunk_texts"]),
            "kbs": "、".join(kb.get("name") or "" for kb in kbs),
        },
    )
    prompt = _prompt_loader().render(
        "knowledge_graph", "answer",
        no_answer_text=_cfg(app_state, "no_answer_text", _NO_ANSWER_TEXT),
        kb_name="、".join(kb.get("name") or "" for kb in kbs),
        # 多库同款:各库声明拼接注入(空库描述不占位)
        kb_scope="；".join(
            scoped for scoped in ((kb.get("description") or "").strip() for kb in kbs) if scoped
        ),
        # 归一化检索意图(与单库同款)
        intent_query=_intent_query_note(retrieved),
        query=query,
        triples=ctx["triples"], node_details=ctx["node_details"],
        chunk_texts=ctx["chunk_texts"],
        theme_docs=ctx.get("theme_docs") or [],
        # 跨文档综合模式开关(证据覆盖多份文档时为 True):answer.j2 据此
        # 追加"按主题归纳/显式对比/结论先行"的综合指令
        synthesis_mode=_syn_budget is not None,
    )
    temperature = int(_cfg(app_state, "answer_temperature", 30)) / 100.0
    if not (merged_chunks or []):
        # 零证据终态:同单库口径,answer 留空由 pack 工具层定文案
        answer = ""
    else:
        answer = _answer_llm(app_state, prompt, temperature, conv_id, on_delta)

    # D29 块命中统计:被引用块([片段:N] 解析)hit_count+1——"哪些知识
    # 真被用"的治理数据。编号权威源=chunks 顺序;子块 id 去掉 #i 归到
    # 父块;失败静默(统计项不拖垮回答主链路)。与筑基侧 9ad54365 同源
    # 起转后台守护线程:纯统计旁路,不占回答墙钟;进程退出丢当轮统计
    # 可接受。
    def _bump_hits_multi():
        try:
            _cited = parse_cited_chunks(answer)
            _chunks_now = retrieved.get("chunks") or (merged_chunks or [])
            _ids = {(_chunks_now[n - 1].get("chunkId") or "").split("#", 1)[0]
                    for n in _cited if 0 < n <= len(_chunks_now)}
            if _ids:
                runtime.get_kg_store(app_state).bump_chunk_hits(sorted(_ids))
        except Exception as e:
            logger.warning(f"hit_count 统计失败(不阻断): {e}")

    threading.Thread(target=_bump_hits_multi, name="kg-hit-count", daemon=True).start()

    # 来源汇总:实体跨库合并去重(展示名);chunks 带库来源标注
    entities: List[str] = []
    _seen_names = set()
    for r in per_kb:
        for n in (r.get("subgraph") or {}).get("nodes") or []:
            if n["name"] not in _seen_names:
                _seen_names.add(n["name"])
                entities.append(n["name"])
    sources = {
        "entities": entities[:20],
        "chunks": [
            {
                "docId": c.get("docId"),
                "docName": c.get("docName"),
                "kbName": c.get("kbName"),
                "score": c.get("score"),
                "seq": c.get("seq"),
                "childSeq": c.get("childSeq"),
                "parentContext": c.get("parentContext"),
                "kbId": c.get("kbId"),
                "kbName": c.get("kbName"),
                "text": (c.get("text") or "").strip()[:_PARENT_CONTEXT_MAX_CHARS],
            }
            for c in merged_chunks
        ],
    }
    return {
        # 出域前剥行内引用标记:同单库口径
        "answer": strip_citation_marks(answer),
        # 统一状态标记:同单库口径
        "no_evidence": not bool(answer.strip()),
        "cited_chunks": parse_cited_chunks(answer),
        # 展示兼容(前端卡片标题):跨库时 id 置空、name 拼接
        "kb": {"id": "", "name": "、".join(kb.get("name") or "" for kb in kbs)},
        "kbs": [{"id": kb["id"], "name": kb.get("name") or ""} for kb in kbs],
        "intent": intent,
        "subgraph": subgraph,
        # 用户级 chunks 瘦身(与单库 answer_question 同口径)
        "chunks": [{k: v for k, v in c.items()
                    if k not in ("childText", "parentChars")}
                   for c in merged_chunks],
        "sources": sources,
    }

def _vector_backend() -> str:
    """观测 endpoint 前缀(向量检索统一 pg:search)。"""
    from sdk.vector_store import backend_display_name
    return backend_display_name()
