"""单文件整块模式(与筑基侧 25925e04 同源,2026-12-03 管理端文档行开关)。

覆盖:
- chunk_params_for_document 纯函数:默认随库配置(向量子块覆盖 None);
  fullChunk=true 时分段参数顶到上限(8000/16000/50000/4000)并向量
  子块覆盖 4000——短表格类文档(强检目录整表等)解析为单父块+单子块,
  检索侧无 # 子块的块原样整块返回(不回带父窗、不参与同父去重)
- 开关端点 POST /kbs/{kb}/documents/{doc}/full-chunk:metadata 写入/
  清除 + 强制重解析任务提交;文档不存在 404;任务框架未初始化 503
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from domains.knowledge_graph import runtime
from domains.knowledge_graph.api import router as kg_router
from domains.knowledge_graph.tasks import (
    _CHUNK_PARAM_CEILINGS,
    chunk_params_for_document,
)

# 复用 m4 fake 环境(真实 sqlite store 落 tmp_path)
from tests.domains.test_knowledge_graph_m4 import (  # noqa: F401
    env,
)


class _FakeTaskManager:
    """捕获 submit 调用的任务管理器替身(端点只验提交契约,不跑任务)。"""

    def __init__(self):
        self.submitted = []

    def submit(self, kind, *, payload, title, pack_name, queue_key, dedupe_key,
               max_auto_retry):
        self.submitted.append({"kind": kind, "payload": payload, "dedupe_key": dedupe_key})
        return {"id": "task-fake-1", "payload": payload}


@pytest.fixture()
def client(env, monkeypatch):
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    app = FastAPI()
    app.include_router(kg_router, prefix="/api/packs/knowledge_graph")
    app.state.llm_client = env.llm
    app.state.settings_store = None
    app.state.task_manager = _FakeTaskManager()
    monkeypatch.setattr(runtime, "get_kg_store", lambda state: env.store)
    return TestClient(app), env, app.state.task_manager


def _make_doc(env, name="整块测试库"):
    kb = env.store.create_kb(name)
    doc = env.store.create_document(kb["id"], "整表.md", "text/markdown", 687, "x.md", "hash-1")
    return kb, doc


class TestChunkParamsForDocument:
    def test_default_follows_kb_config(self, env):
        kb = env.store.create_kb("默认库")
        doc = env.store.create_document(kb["id"], "a.md", "text/markdown", 10, "a.md", "h")
        params, override = chunk_params_for_document(None, kb, doc)
        assert override is None
        assert params["vector_subchunk_chars"] == 500  # 出厂默认,未被覆盖

    def test_full_chunk_overrides_to_ceilings(self, env):
        kb = env.store.create_kb("整块库")
        doc = env.store.create_document(kb["id"], "b.md", "text/markdown", 10, "b.md", "h")
        store = env.store
        store.set_doc_metadata(doc["id"], kb["id"], {"fullChunk": True})
        doc = store.get_document(doc["id"])
        params, override = chunk_params_for_document(None, kb, doc)
        assert override == _CHUNK_PARAM_CEILINGS["vector_subchunk_chars"] == 4000
        assert params["chunk_target_chars"] == _CHUNK_PARAM_CEILINGS["chunk_target_chars"]
        assert params["chunk_max_chars"] == _CHUNK_PARAM_CEILINGS["chunk_max_chars"]
        assert params["chunk_structural_max_chars"] == _CHUNK_PARAM_CEILINGS["chunk_structural_max_chars"]

    def test_flag_false_or_absent_stays_off(self, env):
        kb = env.store.create_kb("关闭库")
        doc = env.store.create_document(kb["id"], "c.md", "text/markdown", 10, "c.md", "h")
        store = env.store
        store.set_doc_metadata(doc["id"], kb["id"], {"fullChunk": False, "其他": "保留"})
        doc = store.get_document(doc["id"])
        _, override = chunk_params_for_document(None, kb, doc)
        assert override is None


class TestFullChunkEndpoint:
    def test_enable_sets_flag_and_submits_forced_reimport(self, client):
        client_obj, env, manager = client
        kb, doc = _make_doc(env)
        resp = client_obj.post(
            f"/api/packs/knowledge_graph/kbs/{kb['id']}/documents/{doc['id']}/full-chunk",
            json={"enabled": True},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True and body["fullChunk"] is True
        assert env.store.get_document(doc["id"])["docMetadata"]["fullChunk"] is True
        assert len(manager.submitted) == 1
        sub = manager.submitted[0]
        assert sub["kind"] == "kg.import_document"
        assert sub["payload"]["force"] is True
        assert sub["payload"]["doc_id"] == doc["id"]

    def test_disable_clears_flag_and_reimports(self, client):
        client_obj, env, manager = client
        kb, doc = _make_doc(env)
        env.store.set_doc_metadata(doc["id"], kb["id"], {"fullChunk": True})
        resp = client_obj.post(
            f"/api/packs/knowledge_graph/kbs/{kb['id']}/documents/{doc['id']}/full-chunk",
            json={"enabled": False},
        )
        assert resp.status_code == 200
        assert resp.json()["fullChunk"] is False
        assert "fullChunk" not in env.store.get_document(doc["id"])["docMetadata"]
        assert manager.submitted[0]["payload"]["force"] is True

    def test_missing_doc_returns_404(self, client):
        client_obj, env, _manager = client
        kb = env.store.create_kb("404库")
        resp = client_obj.post(
            f"/api/packs/knowledge_graph/kbs/{kb['id']}/documents/no-such-doc/full-chunk",
            json={"enabled": True},
        )
        assert resp.status_code == 404

    def test_missing_task_manager_returns_503(self, env, monkeypatch):
        monkeypatch.delenv("ADMIN_TOKEN", raising=False)
        app = FastAPI()
        app.include_router(kg_router, prefix="/api/packs/knowledge_graph")
        app.state.llm_client = env.llm
        app.state.settings_store = None
        app.state.task_manager = None  # 任务框架未初始化
        monkeypatch.setattr(runtime, "get_kg_store", lambda state: env.store)
        client_obj = TestClient(app)
        kb, doc = _make_doc(env)
        resp = client_obj.post(
            f"/api/packs/knowledge_graph/kbs/{kb['id']}/documents/{doc['id']}/full-chunk",
            json={"enabled": True},
        )
        assert resp.status_code == 503
