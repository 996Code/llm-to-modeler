"""检索前范围外拦截(query.j2 声明判定;与筑基侧 0ddddaef 同源,2026-11-17)。

库收录范围声明(kb.description)进意图解析——问题主题明显落在所有声明
之外时 out_of_scope=True,回答层在检索前直接干净拒答:零检索/零补检/
零综合回答(拒答 16s→~5s)。判定保守:无声明恒 False;模型拿不准恒
False——两条 fail-open 保证"假范围外"不伤真实问题。
"""

from types import SimpleNamespace

from domains.knowledge_graph import retrieval


class _IntentLLM:
    """kg.query 桩:返回预设意图 JSON 并记录 kb_scopes 是否传入。

    chat 供走正常回答链的用例(无声明不拦截);缺省抛错——
    拦截用例若走到综合回答即测试失败。
    """

    def __init__(self, payload, chat_reply=None):
        self._payload = payload
        self._chat_reply = chat_reply
        self.seen_scopes = None
        self.chat_calls = 0

    def chat_json(self, messages=None, temperature=None, stage=None, conv_id=None, **kw):
        import json

        content = (messages or [{}])[0].get("content", "")
        self.seen_scopes = "## 知识库收录范围声明" in content
        return json.loads(json.dumps(self._payload))

    def chat(self, *a, **kw):
        if self._chat_reply is None:  # pragma: no cover - 拒答路径不应走到综合回答
            raise AssertionError("范围外拦截后不应再调综合回答 LLM")
        self.chat_calls += 1
        return self._chat_reply


KB = {
    "id": "kb-1",
    "name": "强检目录",
    "description": "收录强制检定计量器具目录,仅回答强检目录归属类问题",
    "schema": {"relation_types": []},
    "vectorEnabled": False,
}


def _app(llm):
    return SimpleNamespace(llm_client=llm)


def test_multi_out_of_scope_skips_retrieval(monkeypatch):
    """范围外:意图判 out_of_scope → 不进逐库检索,直接干净拒答(零引用)。"""
    called = {"retrieval": 0}

    def _no_retrieval(*a, **kw):
        called["retrieval"] += 1
        raise AssertionError("范围外问题不应发起逐库检索")

    monkeypatch.setattr(retrieval, "parse_query_intent", lambda *a, **kw: {
        "entities": [], "keywords": [], "hop": 1, "out_of_scope": True})
    monkeypatch.setattr(retrieval, "hybrid_retrieve", _no_retrieval)
    monkeypatch.setattr(retrieval, "_cfg", lambda *a, **kw: False)
    kbs = [
        {**KB, "id": "kbA", "name": "甲库"},
        {**KB, "id": "kbB", "name": "乙库"},
    ]
    result = retrieval.answer_question_multi(_app(None), kbs, "怎么申请营业执照")
    assert called["retrieval"] == 0
    # 检索层只回状态(2026-11-19 职责收口):answer 空 + no_evidence 标记,
    # 对外文案由 pack 工具层决定
    assert result["answer"] == ""
    assert result["no_evidence"] is True
    assert result["cited_chunks"] == []
    assert result["chunks"] == []
    assert result["subgraph"] == {"nodes": [], "edges": []}
    assert result["intent"]["out_of_scope"] is True
    assert [k["id"] for k in result["kbs"]] == ["kbA", "kbB"]


def test_multi_in_scope_runs_normal_flow(monkeypatch):
    """范围内(out_of_scope=False)→ 正常走逐库检索,行为不变。"""
    monkeypatch.setattr(retrieval, "parse_query_intent", lambda *a, **kw: {
        "entities": ["压力表"], "keywords": [], "hop": 1, "out_of_scope": False})
    monkeypatch.setattr(retrieval, "hybrid_retrieve", lambda *a, **kw: {
        "intent": kw.get("intent"),
        "seeds": [],
        "subgraph": {"nodes": [], "edges": []},
        "chunks": [],
    })
    monkeypatch.setattr(retrieval, "_cfg", lambda *a, **kw: False)
    llm = SimpleNamespace(chat=lambda *a, **kw: "知识库中未找到相关内容")
    result = retrieval.answer_question_multi(_app(llm), [dict(KB)], "压力表需要强制检定吗")
    assert "压力表" in result["intent"]["entities"]
    assert result["cited_chunks"] == []  # 空库无证据,拒答话术由 LLM 生成


def test_multi_no_scope_decl_never_shortcuts(monkeypatch):
    """库无声明 → kb_scopes 空 → 真实 parse 门控恒 False,模型说 True 也不会误拦。

    (用真实 parse_query_intent + LLM 桩端到端验证门控,不桩 parse——
    桩了就测不到"无声明恒 False"这条防误拦红线。)
    """
    llm = _IntentLLM(
        {"entities": [], "keywords": [], "hop": 1, "out_of_scope": True},
        chat_reply="知识库中未找到相关内容",
    )
    monkeypatch.setattr(retrieval, "hybrid_retrieve", lambda *a, **kw: {
        "intent": None, "seeds": [],
        "subgraph": {"nodes": [], "edges": []},
        # 有证据才走综合回答链(2026-11-19 起零证据为确定性终态,不调 LLM)
        "chunks": [{"chunkId": "c1", "docName": "d.md", "text": "内容", "score": 0.5}]})
    monkeypatch.setattr(retrieval, "_cfg", lambda *a, **kw: False)
    result = retrieval.answer_question_multi(
        _app(llm), [{**KB, "description": ""}], "怎么申请营业执照")
    assert llm.seen_scopes is False, "无声明不应向意图 prompt 注入范围段"
    assert llm.chat_calls == 1, "无声明不拦截,走了正常综合回答链(单库委托链)"
    assert result["answer"] == "知识库中未找到相关内容"


def test_single_out_of_scope_hoists_intent(monkeypatch):
    """单库同款:意图解析提到检索前并带声明;范围外零检索。"""
    seen = {}

    def spy(app_state, query, rts, conv_id=None, kb_scopes=None, entity_candidates=None):
        seen["scopes"] = kb_scopes
        seen["rts"] = rts
        return {"entities": [], "keywords": [], "hop": 1, "out_of_scope": True}

    monkeypatch.setattr(retrieval, "parse_query_intent", spy)

    def _no_retrieval(*a, **kw):
        raise AssertionError("范围外问题不应发起检索")

    monkeypatch.setattr(retrieval, "hybrid_retrieve", _no_retrieval)
    monkeypatch.setattr(retrieval, "_cfg", lambda *a, **kw: False)
    result = retrieval.answer_question(_app(None), dict(KB), "怎么申请营业执照")
    assert seen["scopes"] == ["强检目录：收录强制检定计量器具目录,仅回答强检目录归属类问题"]
    assert seen["rts"] == []  # 单库 relation_types 来自本库 schema
    # 检索层只回状态(2026-11-19 职责收口):answer 空 + no_evidence 标记,
    # 对外文案由 pack 工具层决定
    assert result["answer"] == ""
    assert result["no_evidence"] is True
    assert result["kb"] == {"id": "kb-1", "name": "强检目录"}
    assert result["cited_chunks"] == []


def test_zero_chunks_skips_answer_llm(monkeypatch):
    """零证据终态(2026-11-19 职责收口):无任何命中时不进综合回答——
    不烧 LLM、不越权组织话术,answer 空 + no_evidence 状态由 pack
    工具层定文案。"""
    llm = _IntentLLM(
        {"entities": [], "keywords": [], "hop": 1, "out_of_scope": False},
        chat_reply="不该被调用",
    )
    monkeypatch.setattr(retrieval, "hybrid_retrieve", lambda *a, **kw: {
        "intent": None, "seeds": [],
        "subgraph": {"nodes": [], "edges": []}, "chunks": []})
    result = retrieval.answer_question_multi(
        _app(llm), [{**KB, "description": ""}], "零命中问题"
    )
    assert llm.chat_calls == 0, "零证据不得调用综合回答 LLM"
    assert result["answer"] == ""
    assert result["no_evidence"] is True


def test_single_zero_chunks_skips_answer_llm(monkeypatch):
    """单库同款:零证据不调综合回答(沙盘实测空库曾让模型凭自身知识
    编出具体规程号——证据红线)。"""
    llm = _IntentLLM(
        {"entities": [], "keywords": [], "hop": 1, "out_of_scope": False},
        chat_reply="不该被调用",
    )
    monkeypatch.setattr(retrieval, "hybrid_retrieve", lambda *a, **kw: {
        "intent": None, "seeds": [],
        "subgraph": {"nodes": [], "edges": []}, "chunks": []})
    result = retrieval.answer_question(
        _app(llm), {**KB, "description": ""}, "零命中问题")
    assert llm.chat_calls == 0, "零证据不得调用综合回答 LLM"
    assert result["answer"] == ""
    assert result["no_evidence"] is True
