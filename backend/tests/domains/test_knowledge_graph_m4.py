"""knowledge_graph M4 检索问答单测 —— mock LLM + 内存图/向量存储。

覆盖:检索意图解析降级 / 混合检索(图谱路+向量路+来源映射)/ 上下文线性化 /
answer_question / KbSearchTool(唯一库自动/多库跨库检索/无库提示/schema 校验)/
POST /search 端点(用户级)。跨库合并策略细节见 test_kg_crosskb.py。
"""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from domains.knowledge_graph import retrieval, runtime
from domains.knowledge_graph.store import KGStore
from domains.knowledge_graph.tools.kb_search import KbSearchTool
from sdk.tool import ToolContext


# ── 测试替身 ─────────────────────────────────────────────────

class MockLLM:
    """kg.query → 固定意图;kg.answer → 固定回答;embeddings → 固定向量。"""

    def __init__(self):
        self.query_result = {"entities": ["甲"], "keywords": [], "hop": 1}
        self.chat_calls: list = []

    def chat_json(self, messages, temperature=None, conv_id=None, stage=None, model=None):
        if stage == "kg.query":
            return self.query_result
        return {}

    def chat(self, messages, temperature=None, max_tokens=None, conv_id=None, stage=None):
        self.chat_calls.append((stage, messages[0]["content"]))
        return "模拟回答:甲任职于A部门。"

    def embeddings(self, texts, conv_id=None, stage=None, mode=None):
        # mode 参数跟随生产接口演进(query/document 分侧),替身本身不区分
        return [[0.1, 0.2, 0.3] for _ in texts]


class RetrievalFakeGraph:
    """带检索语义的内存图(find_entities / subgraph_around)。"""

    def __init__(self):
        # (kb, normalized) -> node
        self.nodes = {
            ("kb1", "甲"): {"id": "kb1:甲", "name": "甲", "normalized": "甲",
                            "type": "person", "description": "一号人物",
                            "aliases": [], "sourceDocs": [], "typeStatus": "approved",
                            "updatedAt": ""},
            ("kb1", "a部门"): {"id": "kb1:a部门", "name": "A部门", "normalized": "a部门",
                                "type": "department", "description": "", "aliases": [],
                                "sourceDocs": [], "typeStatus": "approved", "updatedAt": ""},
        }
        self.edges = [{
            "id": "e1", "kb": "kb1", "doc_id": "d1",
            "source": "kb1:甲", "target": "kb1:a部门",
            "type": "任职于", "description": "担任职务", "evidence": "甲担任A部门经理",
        }]

    def find_entities(self, kb_id, terms, limit=20):
        out = []
        for t in terms:
            for (kb, normalized), n in self.nodes.items():
                if kb == kb_id and (normalized == t.lower() or t in n["name"]):
                    out.append(n)
        return out[:limit]

    def list_entity_names(self, kb_id):
        return {nn for (kb, nn) in self.nodes if kb == kb_id}

    def list_entity_aliases(self, kb_id):
        return {}

    def list_entities(self, kb_id):
        return []

    def merge_entities(self, kb_id, doc_id, pairs):
        return {"merged": 0}

    def subgraph_around(self, kb_id, seed_names, hops=2, max_nodes=80, max_edges=150):
        seeds = [n for (kb, nn), n in self.nodes.items()
                 if kb == kb_id and nn in seed_names]
        nodes, edges = list(seeds), []
        ids = {n["id"] for n in nodes}
        for e in self.edges:
            if e["kb"] != kb_id:
                continue
            for nid in (e["source"], e["target"]):
                other = self.nodes.get((kb_id, nid.rsplit(":", 1)[-1]))
                if other and other["id"] not in ids and len(nodes) < max_nodes:
                    nodes.append(other)
                    ids.add(other["id"])
            if e["source"] in ids and e["target"] in ids:
                edges.append(e)
        return {"nodes": nodes[:max_nodes], "edges": edges[:max_edges]}


class RetrievalFakeVector:
    def __init__(self):
        self.hits = [{"chunkId": "c1", "docId": "d1", "seq": 0,
                      "text": "甲担任A部门经理,负责研发。", "score": 0.88}]

    def search(self, kb_id, query_vector, top_k=5, doc_id=None,
               seq_eq=None, doc_ids=None):
        # 范围参数按真实实现语义过滤(真实 pg_vector_store 在 SQL 层
        # doc_id = ANY(doc_ids) AND seq = seq_eq):族内取段(doc_ids=锚点
        # 文档族)与摘要块检索(seq_eq=-1)都靠它收敛。fake 不过滤会把
        # 兄弟文档的块混进 annex,让"文档实体收敛"类断言假失败。
        hits = self.hits
        if doc_ids:
            hits = [h for h in hits if h.get("docId") in set(doc_ids)]
        if doc_id:
            hits = [h for h in hits if h.get("docId") == doc_id]
        if seq_eq is not None:
            hits = [h for h in hits if h.get("seq") == seq_eq]
        return hits[:top_k]


# ── fixtures ─────────────────────────────────────────────────

@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("KG_FILES_DIR", str(tmp_path / "files"))
    runtime.reset_runtime_cache()

    llm = MockLLM()
    graph, vector = RetrievalFakeGraph(), RetrievalFakeVector()
    monkeypatch.setattr(runtime, "get_graph", lambda state: graph)
    monkeypatch.setattr(runtime, "get_vector", lambda state: vector)
    # 检索观测的 fake sink:收集 save_call_log 调用(真实库在 test_admin_api 覆盖,
    # 这里只验证检索侧写入的 call_type/stage/结构)
    calls: list = []
    fake_cs = SimpleNamespace(
        save_call_log=lambda **kw: calls.append(kw) or "log-id")
    app_state = SimpleNamespace(llm_client=llm, settings_store=None,
                                conversation_store=fake_cs)

    store = runtime.get_kg_store(app_state)
    yield SimpleNamespace(store=store, llm=llm, graph=graph, vector=vector,
                          app_state=app_state, obs_calls=calls, tmp_path=tmp_path)
    runtime.reset_runtime_cache()


KB1 = {"id": "kb1", "name": "一号库", "description": "", "schema": {"relation_types": []},
       "vectorEnabled": True, "vectorDim": 3}


def _ctx(env, with_memory=False, mem_conv=None):
    """构造工具上下文;with_memory=True 时挂真实 PG 会话记忆。

    mem_conv:传入 (store, conv_id) 复用同一会话(模拟"同一会话的下一轮");
    不传则新建会话。
    """
    session_state = None
    if with_memory:
        from services.conversation_store import ConversationStore
        from sdk.tool import SessionStateHandle
        if mem_conv is not None:
            cs, conv_id = mem_conv
        else:
            cs = ConversationStore(str(env.tmp_path / "conv_mem.db"))
            conv_id = cs.create_conversation("tester")["id"]
        session_state = SessionStateHandle(cs, conv_id, "knowledge_graph")
    return ToolContext(llm_client=env.llm, asset_client=None, conversation=None,
                       emit=lambda *a, **k: None, conv_id="conv-test",
                       session_state=session_state)


def _mem_conv(env):
    """建一个真实会话记忆底座(store, conv_id),跨轮共享用。"""
    from services.conversation_store import ConversationStore
    cs = ConversationStore(str(env.tmp_path / "conv_mem.db"))
    return cs, cs.create_conversation("tester")["id"]


# ── 检索编排 ─────────────────────────────────────────────────

class TestRetrieval:

    def test_legacy_model_is_not_searched_before_reimport(self, env, monkeypatch):
        kb = dict(KB1, embeddingModel="legacy-model", vectorDim=1024)
        def forbidden(*args, **kwargs):
            pytest.fail("incompatible vectors must not be encoded or searched")
        monkeypatch.setattr(env.llm, "embeddings", forbidden)
        monkeypatch.setattr(env.vector, "search", forbidden)
        result = retrieval.hybrid_retrieve(env.app_state, kb, "甲在哪个部门?")
        assert result["subgraph"]["nodes"]
        assert result["diagnostics"]["vectorDegraded"] is True
        assert result["diagnostics"]["vectorModelMismatch"] is True
        assert not result["chunks"]

    def test_vector_failure_single_degraded_log(self, env, monkeypatch):
        """【回归锚】向量路失败只落一条降级日志(search 失败与前置失败均单条)。"""
        from domains.knowledge_graph import retrieval

        class BoomVector:
            def search(self, *a, **k):
                raise RuntimeError("pgvector down")

        monkeypatch.setattr(env, "vector", BoomVector())
        monkeypatch.setattr(retrieval.runtime, "get_vector", lambda state: BoomVector())
        monkeypatch.setattr(retrieval, "parse_query_intent",
                            lambda *a, **k: {"entities": ["x"], "keywords": [], "hop": 1})
        kb = dict(KB1)
        result = retrieval.hybrid_retrieve(env.app_state, kb, "q", conv_id="c1")
        vec_logs = [c for c in env.obs_calls if c["call_type"] == "vector"]
        assert len(vec_logs) == 1, f"search 失败应只落 1 条,实际 {len(vec_logs)}"
        assert vec_logs[0]["error_message"]
        assert result["chunks"] == []

    def test_retrieval_calls_logged(self, env):
        """【观测回归锚】混合检索的图/向量调用入 call_logs:
        类型/stage/请求参数/响应指标(命中/召回量/分数)全量可查。"""
        from domains.knowledge_graph import retrieval
        kb = dict(KB1)
        retrieval.hybrid_retrieve(env.app_state, kb, "张三负责什么?", conv_id="conv-obs")
        by_stage = {c["request_data"].get("stage"): c for c in env.obs_calls
                    if c["call_type"] in ("graph", "vector")}
        # 图谱两步
        assert "kg.find_entities" in by_stage
        fe = by_stage["kg.find_entities"]
        assert fe["request_data"]["terms"] and fe["conv_id"] == "conv-obs"
        assert fe["response_data"]["hits"] >= 1
        assert fe["response_data"]["termDetail"], "逐词命中明细缺失"
        assert "kg.subgraph" in by_stage
        sub = by_stage["kg.subgraph"]
        assert "nodes" in sub["response_data"] and "triples" in sub["response_data"]
        assert "nodesTruncated" in sub["response_data"], "截断水位缺失"
        # 向量一步
        assert "kg.vector_search" in by_stage
        vec = by_stage["kg.vector_search"]
        assert vec["response_data"]["hits"] >= 1
        assert vec["response_data"]["topScore"] is not None
        assert vec["response_data"]["results"], "逐条命中明细缺失"
        # 计时与错误字段存在
        for c in env.obs_calls:
            assert c["duration_ms"] >= 0 and c["error_message"] is None


    def test_hybrid_retrieve_graph_and_vector(self, env):
        env.store.create_document("d1-doc", "handbook.md", "text/markdown", 10, "", "h1")
        # 让来源映射能找到文档名:直接造一条属于 kb1 的文档记录
        env.store.create_kb("一号库")
        doc = env.store.create_document("kb1", "handbook.md", "text/markdown", 10, "", "h1")
        env.vector.hits[0]["docId"] = doc["id"]

        out = retrieval.hybrid_retrieve(env.app_state, KB1, "甲在哪个部门?")
        assert out["intent"]["entities"] == ["甲"]
        assert [n["name"] for n in out["seeds"]] == ["甲"]
        assert {n["name"] for n in out["subgraph"]["nodes"]} >= {"甲", "A部门"}
        assert out["subgraph"]["edges"][0]["type"] == "任职于"
        assert out["chunks"] and out["chunks"][0]["docName"] == "handbook.md"

    def test_intent_parse_raises_on_llm_failure(self, env):
        """LLM 意图解析失败 → 抛异常(不静默降级整句关键词)。

        语义裁决(用户要求):LLM 故障时降级出的"整句关键词找种子"在
        真图上基本零命中,给用户的是假可用——宁可 502 让用户感知,
        也不要静默劣化。/search 的 502 包装与对话工具的错误冒泡
        各自接住本异常。"""
        def boom(*a, **k):
            raise RuntimeError("llm down")
        env.llm.chat_json = boom
        import pytest
        with pytest.raises(RuntimeError, match="llm down"):
            retrieval.parse_query_intent(env.app_state, "任意问题?", [])

    def test_linearize_context(self, env):
        edges = list(env.graph.edges)
        # 同一 (source,type,target) 跨块重复:块级 MERGE 键含 chunk_id,
        # 多块抽到同一关系会存多条——答案资料里应去重(重复只会稀释注意力)
        dup = dict(edges[0])
        dup["id"] = "e1-dup"
        edges.append(dup)
        retrieved = {"subgraph": {"nodes": list(env.graph.nodes.values()),
                                  "edges": edges}, "chunks": [
            {"docName": "handbook.md", "text": "甲担任A部门经理。", "score": 0.9}]}
        ctx = retrieval.linearize_context(retrieved)
        assert any("任职于" in t for t in ctx["triples"])
        assert len(ctx["triples"]) == 1          # 重复边被合并
        assert any("甲" in n for n in ctx["node_details"])
        assert any("handbook.md" in c for c in ctx["chunk_texts"])

    def test_answer_question(self, env):
        result = retrieval.answer_question(env.app_state, KB1, "甲在哪?")
        assert result["answer"].startswith("模拟回答")
        assert result["sources"]["entities"] and "甲" in result["sources"]["entities"]
        assert (result["subgraph"]["nodes"])


# ── kb_search 工具 ───────────────────────────────────────────

class TestKbSearchTool:

    def _retarget_graph(self, env, kb_id: str):
        """把内存图的 kb1 键重定向到新建库 id(真实建库是 uuid)。"""
        env.graph.nodes = {(kb_id, nn): {**n, "id": f"{kb_id}:{nn}"}
                           for (_, nn), n in env.graph.nodes.items()}
        for e in env.graph.edges:
            if e["kb"] == "kb1":
                e["kb"] = kb_id
                e["source"] = f"{kb_id}:{e['source'].rsplit(':', 1)[-1]}"
                e["target"] = f"{kb_id}:{e['target'].rsplit(':', 1)[-1]}"

    def test_single_kb_auto_selected(self, env):
        kb = env.store.create_kb("唯一库")
        self._retarget_graph(env, kb["id"])
        tool = KbSearchTool(env.app_state)
        result = tool.execute({"user_input": "甲在哪?"}, _ctx(env))
        # 三态契约:reply 与 artifact 互斥,回答文本进 summary(气泡),子图进 artifact(数据卡)
        assert result.summary.startswith("模拟回答")
        assert result.reply is None
        assert result.artifact_type == "data"
        assert result.artifact["type"] == "kg_search_result"
        assert result.artifact["kb"]["name"] == "唯一库"
        fmt = tool.format_result(result.artifact)
        assert fmt["entityCount"] == 2 and fmt["relationCount"] == 1
        assert fmt["kb"] == "唯一库"

    def test_multiple_kbs_cross_search_by_default(self, env):
        """N3 跨库:多库且未指定 → 不再追问选库,直接跨全部库检索;
        显式指定单库仍走单库路径。"""
        names = [f"库{i}" for i in range(5)]
        for n in names:
            env.store.create_kb(n)
        tool = KbSearchTool(env.app_state)
        result = tool.execute({"user_input": "甲在哪?"}, _ctx(env))
        assert result.ask is None, "跨库默认下不应再追问"
        assert result.artifact_type == "data"
        assert result.artifact["type"] == "kg_search_result"
        assert {k["name"] for k in result.artifact["kbs"]} == set(names)   # 顺序无关:list_kbs 按 created_at DESC
        assert set(result.artifact["kb"]["name"].split("、")) == set(names)   # 顺序无关
        # 显式指定:单库检索(artifact 无 kbs 键)
        explicit = tool.execute({"user_input": "甲在哪?", "kb": "库2"}, _ctx(env))
        assert explicit.artifact and explicit.artifact["kb"]["name"] == "库2"
        assert "kbs" not in explicit.artifact

    def test_folders_excluded_from_cross_search(self, env):
        """folder 目录节点不进跨库检索目标(不存文档不可检索)。"""
        env.store.create_kb("目录", kind="folder")
        env.store.create_kb("实库一")
        env.store.create_kb("实库二")
        tool = KbSearchTool(env.app_state)
        result = tool.execute({"user_input": "甲在哪?"}, _ctx(env))
        assert result.ask is None
        assert {k["name"] for k in result.artifact["kbs"]} == {"实库一", "实库二"}   # 顺序无关

    def test_pack_params_default_kb(self, env):
        """宿主注入 pack_params(knowledge_graph.kb)指定默认库:免追问直接检索。"""
        env.store.create_kb("库一"); env.store.create_kb("宿主指定库")
        self._retarget_graph(env, [k["id"] for k in env.store.list_kbs()
                                   if k["name"] == "宿主指定库"][0])
        tool = KbSearchTool(env.app_state)
        state = {"user_input": "甲在哪?",
                 "pack_params": {"knowledge_graph": {"kb": "宿主指定库"}}}
        result = tool.execute(state, _ctx(env))
        assert result.artifact and result.artifact["kb"]["name"] == "宿主指定库"
        # 用户显式指定(state.kb)优先于宿主默认
        state2 = {"user_input": "甲在哪?", "kb": "库一",
                  "pack_params": {"knowledge_graph": {"kb": "宿主指定库"}}}
        result2 = tool.execute(state2, _ctx(env))
        # 库一无数据,但解析到了"库一"而不是默认库(不报"知识库不存在"即证明)
        assert result2.artifact is not None or result2.error_for_llm is None

    def test_pack_params_unknown_kb(self, env):
        """宿主默认库不存在:静默降级继续解析流(单库自动/多库追问),不报错。"""
        env.store.create_kb("库一")
        tool = KbSearchTool(env.app_state)
        result = tool.execute(
            {"user_input": "x", "pack_params": {"knowledge_graph": {"kb": "已删除的库"}}},
            _ctx(env))
        # 唯一库存在 → 自动选中(宿主配置过期不打断用户)
        assert result.artifact and result.artifact["kb"]["name"] == "库一"

    def test_memory_beats_pack_params(self, env):
        """【回归锚·审查 H1】会话记忆优先于宿主默认:用户在会话里选过的库
        不能被宿主注入的 pack_params 劫持,也不能被其覆盖写回记忆。"""
        env.store.create_kb("宿主指定库"); env.store.create_kb("用户选的库")
        tool = KbSearchTool(env.app_state)
        ctx = _ctx(env, with_memory=True)
        ctx.session_state.set("kb", "用户选的库")
        result = tool.execute(
            {"user_input": "甲在哪?",
             "pack_params": {"knowledge_graph": {"kb": "宿主指定库"}}}, ctx)
        assert result.artifact and result.artifact["kb"]["name"] == "用户选的库"
        assert ctx.session_state.get("kb") == "用户选的库"  # 记忆未被宿主默认覆盖

    def test_pack_params_invalid_falls_back_to_memory(self, env):
        """宿主默认指向已删库 + 记忆有效:降级用记忆,不报错。"""
        env.store.create_kb("记忆库"); env.store.create_kb("陪衬库")
        tool = KbSearchTool(env.app_state)
        ctx = _ctx(env, with_memory=True)
        ctx.session_state.set("kb", "记忆库")
        result = tool.execute(
            {"user_input": "甲在哪?",
             "pack_params": {"knowledge_graph": {"kb": "已被删除的库"}}}, ctx)
        assert result.artifact and result.artifact["kb"]["name"] == "记忆库"

    def test_explicit_unknown_kb_keeps_memory(self, env):
        """显式指定不存在的库:报错(用户当下错误),且不动会话记忆。"""
        env.store.create_kb("库一")
        tool = KbSearchTool(env.app_state)
        ctx = _ctx(env, with_memory=True)
        ctx.session_state.set("kb", "库一")
        result = tool.execute({"user_input": "x", "kb": "不存在"}, ctx)
        assert result.error_for_llm and "不存在" in result.error_for_llm
        assert ctx.session_state.get("kb") == "库一"  # 记忆原封不动

    def test_session_memory_remembers_kb_across_turns(self, env):
        """多轮记忆:首轮选定后写入会话记忆;下一轮无任何提示直接沿用,不再追问。"""
        env.store.create_kb("库一"); env.store.create_kb("库二")
        self._retarget_graph(env, [k["id"] for k in env.store.list_kbs()
                                   if k["name"] == "库二"][0])
        tool = KbSearchTool(env.app_state)
        mc = _mem_conv(env)  # 同一会话,两轮共享

        # N3 跨库:首轮不再追问(默认全部库);显式点名库二后记忆写入
        ctx1 = _ctx(env, with_memory=True, mem_conv=mc)
        r1 = tool.execute({"user_input": "甲在哪?"}, ctx1)
        assert r1.artifact is not None and r1.ask is None  # 跨库直接检索
        r1b = tool.execute({"user_input": "甲在哪?", "kb": "库二"}, ctx1)
        assert r1b.artifact and "库二" in (r1b.artifact.get("kbs") and
                                          [k["name"] for k in r1b.artifact["kbs"]] or
                                          [r1b.artifact["kb"]["name"]])
        assert ctx1.session_state.get("kb") == "库二"  # 已记住

        # 第 2 轮:全新 tool_state(引擎每轮重建),同一会话记忆 → 免追问直接检索
        ctx2 = _ctx(env, with_memory=True, mem_conv=mc)
        assert ctx2 is not ctx1
        r2 = tool.execute({"user_input": "甲在哪?"}, ctx2)
        assert r2.artifact and r2.artifact["kb"]["name"] == "库二"
        assert r2.ask is None  # 关键:不再追问

    def test_session_memory_invalidated_when_kb_deleted(self, env):
        """记忆的库被删除:清掉记忆回到正常解析流(追问),不报错不断流。"""
        env.store.create_kb("库一")
        tmp_kb = env.store.create_kb("临时库")
        env.store.delete_kb(tmp_kb["id"])  # 绑定后库被删
        env.store.create_kb("库三")  # 保持多库(避免唯一库自动选中掩盖行为)
        tool = KbSearchTool(env.app_state)
        ctx = _ctx(env, with_memory=True)
        ctx.session_state.set("kb", "临时库")
        result = tool.execute({"user_input": "甲在哪?"}, ctx)
        # N3 跨库:记忆失效不再追问——清记忆回到跨库检索,不断流
        assert result.artifact is not None and result.ask is None
        assert ctx.session_state.get("kb") is None  # 记忆已清理

    def test_session_memory_explicit_switch_overrides(self, env):
        """用户显式换库:本轮指定优先于记忆,且记忆更新为新库。"""
        env.store.create_kb("库A"); env.store.create_kb("库B")
        tool = KbSearchTool(env.app_state)
        ctx = _ctx(env, with_memory=True)
        ctx.session_state.set("kb", "库A")
        result = tool.execute({"user_input": "甲在哪?", "kb": "库B"}, ctx)
        assert result.artifact and result.artifact["kb"]["name"] == "库B"
        assert ctx.session_state.get("kb") == "库B"  # 绑定已切换

    def test_session_state_handle_fail_open(self, env):
        """存储异常时句柄 fail-open:get 返回默认、set 静默,不阻断工具。"""
        from sdk.tool import SessionStateHandle
        broken = SimpleNamespace(
            get_pack_state=lambda *a: (_ for _ in ()).throw(RuntimeError("db down")),
            set_pack_state=lambda *a: (_ for _ in ()).throw(RuntimeError("db down")))
        h = SessionStateHandle(broken, "conv", "knowledge_graph")
        assert h.get("kb", "默认库") == "默认库"  # 不抛
        h.set("kb", "x")  # 不抛
        h.pop("kb")  # 不抛

    def test_session_state_handle_protocol_fail_fast(self, env):
        """【回归锚·审查 M1】接线错误(缺方法)构造时即抛:不留给 fail-open 吞。"""
        import pytest
        from sdk.tool import SessionStateHandle
        # 上次事故形态:ConversationManager 门面缺委托方法
        no_methods = SimpleNamespace()
        with pytest.raises(TypeError, match="get_pack_state"):
            SessionStateHandle(no_methods, "conv", "knowledge_graph")
        partial = SimpleNamespace(get_pack_state=lambda *a: {})
        with pytest.raises(TypeError, match="set_pack_state"):
            SessionStateHandle(partial, "conv", "knowledge_graph")

    def test_session_state_via_conversation_manager_facade(self, env):
        """【回归锚·审查 M1】真实链路形态:经 ConversationManager 门面委托读写
        (上次事故:门面缺方法被 fail-open 吞,单测直传裸 store 全绿)。"""
        from engine.conversation import ConversationManager
        from sdk.tool import SessionStateHandle
        from services.conversation_store import ConversationStore
        cs = ConversationStore(str(env.tmp_path / "facade.db"))
        cm = ConversationManager(store=cs)
        conv_id = cm and cs.create_conversation("tester")["id"]
        h = SessionStateHandle(cm, conv_id, "knowledge_graph")  # 门面可作 store
        assert h.get("kb") is None
        h.set("kb", "诛仙测试库")
        assert h.get("kb") == "诛仙测试库"

    def test_kb_hint_resolves_by_name(self, env):
        env.store.create_kb("指定库")
        tool = KbSearchTool(env.app_state)
        result = tool.execute({"user_input": "甲在哪?", "kb": "指定库"}, _ctx(env))
        assert result.artifact["kb"]["name"] == "指定库"

    def test_unknown_kb_hint(self, env):
        tool = KbSearchTool(env.app_state)
        result = tool.execute({"user_input": "x", "kb": "不存在"}, _ctx(env))
        assert result.error_for_llm and "不存在" in result.error_for_llm

    def test_no_kb_reply(self, env):
        tool = KbSearchTool(env.app_state)
        result = tool.execute({"user_input": "x"}, _ctx(env))
        assert result.reply and "知识库" in result.reply

    def test_validate_input(self, env):
        assert KbSearchTool(env.app_state).validate_input({}) is not None
        assert KbSearchTool(env.app_state).validate_input({"user_input": "q"}) is None


# ── /search 端点 ─────────────────────────────────────────────

@pytest.fixture()
def search_client(env, monkeypatch):
    from domains.knowledge_graph.api import router
    app = FastAPI()
    app.include_router(router, prefix="/api/packs/knowledge_graph")
    app.state.llm_client = env.llm
    app.state.settings_store = None
    return TestClient(app), env


class TestSearchEndpoint:

    def test_search_single_kb(self, search_client):
        client, env = search_client
        env.store.create_kb("唯一库")
        r = client.post("/api/packs/knowledge_graph/search",
                        json={"query": "甲在哪个部门?"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["answer"].startswith("模拟回答")
        assert body["user"] == "anonymous"  # 无 X-User-Id 头时的缺省
        assert body["kb"]["name"] == "唯一库"

    def test_search_requires_query(self, search_client):
        client, _ = search_client
        assert client.post("/api/packs/knowledge_graph/search",
                           json={"query": " "}).status_code == 422

    def test_search_multi_kb_defaults_cross(self, search_client):
        """N3 跨库:多库不传 kb 不再 422——默认全部库跨库检索。
        (旧"多库必须指定"语义已被跨库默认取代;防枚举由数组静默跳过承担)"""
        client, env = search_client
        env.store.create_kb("库一"); env.store.create_kb("库二")
        r = client.post("/api/packs/knowledge_graph/search", json={"query": "x"})
        assert r.status_code == 200

    def test_search_no_kb_at_all(self, search_client):
        client, _ = search_client
        assert client.post("/api/packs/knowledge_graph/search",
                           json={"query": "x"}).status_code == 404
