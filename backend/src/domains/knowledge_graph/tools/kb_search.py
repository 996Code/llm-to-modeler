"""KbSearchTool - 前台对话工具:知识库检索问答(GraphRAG)。

【路由】
  引擎一级路由按 manifest domain.description 选中 knowledge_graph 域,
  二级路由(DefaultPackRouter 中性框架)按 name/when 选中本工具。

【多库语义】(N3 跨库)
  state 带 kb 参数(如"在产品手册库里查")→ 单库检索(按名解析);
  未指定且只有一库 → 自动选中;未指定且多库 → **跨全部库检索**
  (answer_question_multi,不再追问让 LLM 选单库——用户要跨库)。
  会话记忆仍只绑定单库(用户显式指定过才绑定),绑定在则单库沿用。

【产物】
  artifact_type="data":{subgraph, sources} —— 前端通用数据卡展示,
  子图结构完整返回(图谱可视化页同构);跨库时附 kbs 列表。
"""
import logging
import time
from typing import Any, Optional

from sdk.tool import Tool, ToolContext, ToolResult

logger = logging.getLogger(__name__)


def _trace_invalidate(ctx) -> None:
    """记忆失效就地入链:追问/无库返回路径上也要能看到"绑定被清理了"。"""
    ctx.trace("kb_search.resolve_kb", "会话记忆的知识库绑定已失效,清理",
              "warn", detail={"memoryEvent": "invalidate"})


# ── 进度条步骤定义(前端 pipeline 前缀匹配推进) ──────────────
# 顺序即时间顺序:fulltext 是图谱零命中的兜底(与 subgraph 互斥),
# requery=证据核查/补检在检索后、重排前;证据充分或开关关闭时该步
# 静默跳过(前端按 assemble 前缀直接跳进,与 rerank 同款无副作用)。
_PIPELINE_STEPS = [
    {"key": "kb_search.resolve", "label": "解析问题与知识库"},
    {"key": "kb_search.intent", "label": "解析检索意图"},
    {"key": "kb_search.graph", "label": "图谱实体匹配"},
    {"key": "kb_search.subgraph", "label": "扩展关联子图"},
    {"key": "kb_search.fulltext", "label": "全文兜底检索"},
    {"key": "kb_search.vector", "label": "向量检索文档"},
    {"key": "kb_search.requery", "label": "证据核查补检"},
    {"key": "kb_search.rerank", "label": "重排检索片段"},
    {"key": "kb_search.assemble", "label": "整理检索依据"},
    {"key": "kb_search.answer", "label": "综合回答"},
]


def make_monotonic_stage(emit_fn, ctx=None):
    """把 stage 上屏事件钳成"单行道":按 _PIPELINE_STEPS 顺序单调推进。

    跨库检索逐库循环、证据补检轮会重发 graph→subgraph→vector→intent 等
    回退 stage,前端进度条(线性步骤+前缀匹配)跟着来回倒跳;不在步骤表
    的键更会让进度条整条清零(10-20 线上"执行链路不断跳"根因)。回退/
    未知键不上屏——进度语义归工具层管,检索层保持如实打点。

    emit_fn: 实际推送函数 (key, message)。
    ctx: 可选 ToolContext——传入时每个上屏阶段补一条 kind=trace 事件
    (与 metrology_assistant 闸门同款,与筑基侧 dfe0e9d3 同源),detail
    携带检索层真实数据(种子词/命中实体/三元组数),管理端链路视图
    不再只有空壳。
    """
    order = {s["key"]: i for i, s in enumerate(_PIPELINE_STEPS)}
    shown = [0]
    last = [time.time()]
    # 多库并行后 worker 线程并发调用本闸门(2026-12-01 审查 P1 同款):
    # shown/last 无锁竞态会让进度行乱序——整体串行化(锁内微秒级)
    import threading as _threading

    _gate_lock = _threading.Lock()

    def _on_stage(key: str, message: str, detail: Optional[dict] = None) -> None:
        with _gate_lock:
            _on_stage_locked(key, message, detail)

    def _on_stage_locked(key: str, message: str, detail: Optional[dict] = None) -> None:
        idx = order.get(key)
        if idx is None or idx < shown[0]:
            return
        shown[0] = idx
        emit_fn(key, message)
        trace = getattr(ctx, "trace", None) if ctx is not None else None
        if callable(trace):
            try:
                now = time.time()
                trace(
                    key,
                    message,
                    "ok",
                    duration_ms=int((now - last[0]) * 1000),
                    detail=dict(detail or {}),
                )
                last[0] = now
            except Exception:  # noqa: BLE001
                pass  # 追踪写入失败不影响主流程(fail-open 同律)

    return _on_stage


class KbSearchTool(Tool):
    """知识库检索问答。"""

    name = "kb_search"
    description = "在知识库(知识图谱)中检索事实并回答:实体属性、关系链、制度条款、文档内容"
    when = ("用户想基于已导入的知识库/文档回答事实性问题,如'张伟向谁汇报'"
            "'XX 和 YY 是什么关系''知识库里告警怎么升级'")
    # 同插件共享会话记忆域:未来的图谱浏览等工具同样能读"本会话绑定的库"
    state_scope = "knowledge_graph"

    def __init__(self, app_state: Any = None):
        # app_state 由 create_registry(app_state) 装配时注入(平台组件入口)
        self._app_state = app_state

    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "user_input": {"type": "string", "description": "用户消息(检索问题)"},
                "kb": {"type": "string",
                       "description": "知识库名(可选;指定则单库检索,不指定跨全部库)"},
            },
            "required": ["user_input"],
        }

    def validate_input(self, state: dict) -> Optional[str]:
        if not (state.get("user_input") or state.get("query") or "").strip():
            return "缺少检索问题(user_input)"
        return None

    def preflight(self, state: dict, ctx: ToolContext) -> Optional[ToolResult]:
        """执行前提:插件存储可达(依赖检测在加载期已保证;这里防运行期掉线)。"""
        from domains.web_search import service as web_service
        if web_service.requested(state) and web_service.available(self._app_state):
            return None
        if not self._app_state:
            return ToolResult(error_for_llm="知识库插件未正确装配(app_state 未注入)")
        from domains.knowledge_graph import runtime
        try:
            runtime.get_kg_store(self._app_state).list_kbs()
        except Exception as e:
            return ToolResult(error_for_llm=f"知识库存储暂不可用: {e}")
        return None

    def execute(self, state: dict, ctx: ToolContext) -> ToolResult:
        from domains.knowledge_graph import retrieval, runtime

        query = (state.get("user_input") or state.get("query") or "").strip()
        from domains.web_search import service as web_service
        if web_service.requested(state) and web_service.available(self._app_state):
            return web_service.answer(self._app_state, state, ctx, owner="web_search")
        store = runtime.get_kg_store(self._app_state)
        mem = getattr(ctx, "session_state", None)

        # ── pipeline 进度定义(前端分步进度条) ──
        # 与 CompositeTool.pipeline_definition 同一事件契约:工具开始时下发
        # 步骤集,后续每个 stage 事件经单调闸门后按 key 前缀推进进度条
        ctx.emit("pipeline_definition", {"tool": self.name, "steps": _PIPELINE_STEPS})
        # 注意 message 必须位置传参:nodes.py 的 emit 按位置参数个数分发,
        # kwargs 里的 message 会被丢弃(表单工具同款约定)
        _emit_stage = make_monotonic_stage(
            lambda key, message: ctx.emit("stage", key, message), ctx=ctx)
        _emit_stage("kb_search.resolve", "正在解析问题与选定知识库…")

        # ── 知识库解析 ──
        # 优先级:本轮显式指定 > 会话记忆 > 宿主默认 > 唯一库自动 > 跨全部库。
        # 会话记忆(ctx.session_state,scope=knowledge_graph):只绑定单库——
        # 用户显式指定过才写入,跨轮沿用;绑定的库被删除则清掉记忆回到跨库。
        # 宿主默认与显式指定分开处理:显式指定错库 = 用户当下错误,报错;
        # 宿主默认失效(配置过期/库被删) = 静默降级继续解析流,不打断用户。
        # N3 跨库:未绑定单库且多库时不再追问选库——直接把全部库(排除
        # folder 目录节点,目录不存文档不可检索)交给 answer_question_multi。
        kb = None
        kb_source = ""             # 选库来源(链路观测)
        mem_event = ""             # 记忆变更事件(链路观测):bind/switch/invalidate
        explicit_hint = (state.get("kb") or "").strip()
        host_hint = str(
            (state.get("pack_params") or {}).get("knowledge_graph", {}).get("kb") or ""
        ).strip()
        # 会话记忆候选(显式没解析到才启用)
        mem_kb_name = str(mem.get("kb") or "").strip() if mem else ""

        if explicit_hint:
            kb = store.get_kb_by_name(explicit_hint)
            kb_source = "explicit"
            if not kb:
                return ToolResult(error_for_llm=f"知识库「{explicit_hint}」不存在")
            kbs = [kb]
        else:
            # folder 是纯分组节点:不存文档/无向量,跨库检索目标里排除
            kbs = [k for k in store.list_kbs() if k.get("kind") != "folder"]
            if mem_kb_name:
                # 会话记忆:绑定的库还在就直接沿用
                kb = next((k for k in kbs if k["name"] == mem_kb_name), None)
                if kb is not None:
                    kb_source = "memory"
                elif mem:
                    # 绑定的库已删除,清记忆回到跨库检索
                    mem.pop("kb")
                    mem_event = "invalidate"
            if kb is None and host_hint:
                # 宿主默认兜底(记忆优先于它;指向的库失效则继续往下走)
                kb = next((k for k in kbs if k["name"] == host_hint), None)
                if kb is not None:
                    kb_source = "pack_params"
            if kb is None and len(kbs) == 1:
                kb = kbs[0]
                kb_source = "single-auto"
            if not kbs:
                if mem_event:
                    _trace_invalidate(ctx)
                return ToolResult(
                    reply="当前还没有任何知识库。请先在「知识图谱」管理页创建知识库并导入文档。",
                    summary="无可用知识库")

        # 选定即写回会话记忆(仅单库绑定:显式指定/记忆沿用/宿主默认/
        # 唯一库自动;跨库路径不绑定——记忆只承载"用户明确指定的那个库";
        # fail-open)
        if kb is not None and mem is not None and mem.get("kb") != kb["name"]:
            mem.set("kb", kb["name"])
            mem_event = mem_event or ("switch" if mem_kb_name else "bind")

        # 选库决策入链(链路观测):来源 + 记忆变更——"为什么单库/为什么跨库"
        # 在管理端链路视图一眼可答
        if kb is not None:
            ctx.trace("kb_search.resolve_kb", f"选定知识库「{kb['name']}」", "ok", detail={
                "kb": kb["name"], "source": kb_source,
                **({"memoryEvent": mem_event} if mem_event else {}),
            })
        else:
            if mem_event:
                _trace_invalidate(ctx)
            ctx.trace("kb_search.resolve_kb", f"跨库检索 {len(kbs)} 个知识库", "ok", detail={
                "kbs": [k["name"] for k in kbs], "source": "all-cross"})

        # Library annotations have no document provenance. Skip the shortcut
        # for an explicit document scope; unscoped requests keep their behavior.
        doc_filter_raw = (state.get("pack_params") or {}).get(
            "knowledge_graph", {}).get("doc_filter")
        scoped = isinstance(doc_filter_raw, dict) and bool(doc_filter_raw)

        # ── D32 标注短路(前置层,检索之前) ──
        # 知识库"老答错同一个问题"的治本件:「问题→标准答案」高阈值
        # 向量命中直接作答,不走检索——错过的知识补课一次终身正确。
        # 单库:查该库标注;跨库:逐库试(命中即返回)。短路层故障
        # 降级常规检索(match_annotation 内消化)
        try:
            from domains.knowledge_graph import annotations as kg_annotations
            shortcut = None
            if not scoped:
                shortcut = kg_annotations.try_shortcut(
                    self._app_state, [kb] if kb is not None else kbs, query)
            if shortcut:
                hit, hit_kb = shortcut['hit'], shortcut['kb']
            else:
                hit, hit_kb = None, None
            if hit and hit_kb:
                match_type = hit.get("matchType") or "semantic"
                ctx.trace("kb_search.annotation",
                          "标准问答命中(语义相似短路)"
                          if match_type == "semantic"
                          else "标准问答命中(触发问法短路)",
                          "ok", detail={
                              "kb": hit_kb["name"],
                              "question": hit["question"][:60],
                              "score": hit["score"],
                              "matchType": match_type,
                          })
                return ToolResult(
                    summary=hit["answer"],
                    artifact={
                        "pack": "knowledge_graph",
                        "resultDisplay": "card",
                        "answer": hit["answer"],
                        "type": "kg_search_result",
                        "kb": {"id": hit_kb["id"], "name": hit_kb["name"]},
                        "annotationHit": True,
                        "annotationQuestion": hit["question"],
                        "annotationScore": hit["score"],
                        # exact=触发问法精确命中(零模型调用)/semantic=语义相似
                        "matchType": match_type,
                        "subgraph": {"nodes": [], "edges": []},
                        "sources": {"entities": [], "chunks": []},
                    },
                    artifact_type="data",
                )
        except Exception as e:
            logger.warning(f"标注短路层异常(降级常规检索): {e}")

        # ── D7 文档元数据过滤(嵌入模式:宿主传 doc_filter 才生效) ──
        # pack_params.knowledge_graph.doc_filter = {"部门":"销售"} 扁平键值
        # → doc 白名单集合(None=不过滤;空集=无文档匹配→两路零召回)
        doc_filter = None
        if scoped:
            doc_filter = set()
            for k in ([kb] if kb is not None else kbs):
                ids = store.filter_doc_ids_by_metadata(k["id"], doc_filter_raw)
                doc_filter |= (ids if ids is not None else set())

        # ── 混合检索 + 回答 ──
        # on_stage 把 retrieval 内部各阶段(意图/图谱/子图/全文兜底/向量/
        # 补检/组装/回答)经单调闸门转成 SSE stage 事件——检索层如实打点,
        # 上屏口径(进度条单行道)由这里的闸门保证
        def _on_stage(key: str, message: str, detail: Optional[dict] = None) -> None:
            _emit_stage(key, message, detail)

        # 回答增量(打字机):kg.answer 流式 delta → SSE answer_delta 事件,
        # 前端渐进渲染,最终 result 事件带完整答案整体替换
        def _on_delta(text: str) -> None:
            ctx.emit("answer_delta", text)

        try:
            if kb is not None:
                ctx.trace("kb_search.retrieve", f"检索 {kb['name']}", "info")
                result = retrieval.answer_question(
                    self._app_state, kb, query, conv_id=ctx.conv_id,
                    on_stage=_on_stage, on_delta=_on_delta, doc_filter=doc_filter)
            else:
                ctx.trace("kb_search.retrieve", f"跨库检索 {len(kbs)} 个知识库", "info")
                result = retrieval.answer_question_multi(
                    self._app_state, kbs, query, conv_id=ctx.conv_id,
                    on_stage=_on_stage, on_delta=_on_delta, doc_filter=doc_filter)
        except Exception as e:
            logger.exception("kb_search 检索失败")
            return ToolResult(error_for_llm=f"知识库检索失败: {e}")

        sub = result.get("subgraph") or {}
        # 完整答案随制品持久化;summary 保留给历史与 LLM 上下文。
        answer = result.get("answer")
        # 无答案话术归工具层(与筑基侧 623eb4f94 职责收口同源):检索层只回
        # answer="" +no_evidence 状态,本 pack 对外文案读 KG settings
        # (no_answer_text,默认原内置句)——组件不说人话,入口层统一口径
        if not (isinstance(answer, str) and answer.strip()):
            answer = retrieval._cfg(
                self._app_state, "no_answer_text", retrieval._NO_ANSWER_TEXT)
            result["answer"] = answer
        artifact = {
            "type": "kg_search_result",
            "kb": result["kb"],
            "subgraph": sub,
            "sources": result.get("sources") or {},
            # 被引用片段编号(编号权威源=sources.chunks 顺序)——前端
            # KgGraphCard 据此区分"已引用/已召回未引用",徽标点击跳转同源
            "cited_chunks": result.get("cited_chunks") or [],
        }
        if isinstance(answer, str) and answer.strip():
            artifact.update(pack="knowledge_graph", resultDisplay="card", answer=answer)
        # 跨库检索附库清单(前端可标注来源库;kb.name 为拼接展示名)
        if result.get("kbs"):
            artifact["kbs"] = result["kbs"]
        return ToolResult(
            artifact=artifact,
            artifact_type="data",
            summary=result.get("answer") or "(模型未返回回答)",
            formatted=self.format_result(artifact),
        )

    def format_result(self, artifact: dict) -> dict:
        """SSE data 制品卡摘要字段(键与 config.yaml data_labels 对齐)。"""
        sub = (artifact or {}).get("subgraph") or {}
        sources = (artifact or {}).get("sources") or {}
        kb = (artifact or {}).get("kb") or {}
        return {
            "kb": kb.get("name") or "",
            "entityCount": len(sub.get("nodes") or []),
            "relationCount": len(sub.get("edges") or []),
            "chunkCount": len(sources.get("chunks") or []),
        }

    def mcp_description(self, app_state) -> str:
        """对外 MCP 描述:拼上当前知识库清单(外部 AI 一次 list_tools 即知
        有哪些库可选)。store 不可用时返回 None → 调用方回退默认描述(fail-open)。"""
        from domains.knowledge_graph import runtime
        try:
            names = [k["name"] for k in runtime.get_kg_store(app_state).list_kbs()
                     if k.get("kind") != "folder"]
        except Exception:
            return None
        libs = "、".join(names) if names else "(暂无知识库)"
        return f"{self.description}\n\n可选知识库: {libs}"

    def summarize_artifact(self, artifact: dict) -> str:
        kb = (artifact or {}).get("kb") or {}
        sub = artifact.get("subgraph") or {}
        return f"检索知识库「{kb.get('name', '')}」命中 {len(sub.get('nodes') or [])} 实体"
