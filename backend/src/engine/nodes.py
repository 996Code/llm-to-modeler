"""LangGraph 节点函数 — StateGraph 的各个节点实现。

【本文件在链路中的位置】
一条用户消息从 HTTP 进来后的完整路径（★标注本文件的参与点）：

  POST /api/config/chat (api/config.py)
    │  组装 context_artifact（宿主下发的画布制品）+ 历史透传头
    ▼
  stream_graph (engine/stream.py)
    │  在工作线程内绑 thread-local（透传头/服务地址/实时推送）
    ▼
★classify_intent_node ─── 两级路由：
    │    一级 _route_pack：请求属于哪个领域（单 pack 直通/多 pack LLM 选）
    │    二级 pack router.route()：领域内选哪个工具（领域知识归 pack）
    ▼
  route_by_tool（条件边：tool_name 空 → END）
    ▼
★execute_tool_node ────── 调 tool.execute(state, ctx)
    │    工具可能 raise ClarificationRaised → 转 ToolResult.ask
    │    工具经 ctx.emit 实时推 SSE 进度（thread-local → stream → 前端）
    │    ask 非空 → 正常 return（挂起键随 tool_state 提交进图状态）
    ▼
  route_after_execute（条件边：pending_questions 非空 → clarify_gate）
    ▼
★clarify_gate_node ────── 唯一 interrupt 点（轻节点，零副作用）：
    │    interrupt(已提交的 pending_questions) 挂起等用户答复；
    │    resume 只重放本节点 → 拿到 answer 注入 tool_state.clarify_answers、
    │    清 pending_questions，返回触发工具重跑（守卫路径，零 LLM）
    ▼
★handle_result_node ───── ToolResult 三态（reply/artifact/ask）分流为 SSE 事件
    ▼
  route_after_result（条件边：needs_rerun → execute_tool 重试 / done → END）

设计原则:
  - 节点函数签名: (state: GraphState) -> dict(部分更新)
  - 工具内部 state 通过 tool_state 透传,Graph 不读内部结构（开闭原则）
  - 追问通过 LangGraph interrupt() 暂停 + Command(resume) 恢复（checkpointer 存档）
  - interrupt 只挂在 clarify_gate 轻节点:挂谁 resume 就从节点头重放谁——
    挂在 execute_tool 内会导致工具全管线重跑（多烧 LLM、产物漂移）
"""
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Optional

from langgraph.types import interrupt

from engine.graph_state import GraphState
from engine.state_keys import STATE_CONTEXT_ARTIFACT as CONTEXT_ARTIFACT
from sdk.tool import (ToolResult, ToolContext, AskSpec, AskQuestion, AskOption,
                      ClarificationRaised, PackInvokeError)
from sdk.registry import ToolRegistry

logger = logging.getLogger(__name__)

# ── 节点间共享的依赖(由 graph.py 在构建时注入) ──
# LangGraph 节点函数签名只能是 (state) -> dict,
# 外部依赖通过闭包或 module-level 变量注入。
import threading as _threading
# 实时推送通道（请求级，threading.local 绑定；None = 走列表兜底）
_realtime_emitter = _threading.local()


def set_realtime_emitter(fn):
    """为本线程绑定实时 SSE 推送函数（stream.py 在工作线程内调用）。

    fn 签名: fn(kind, payload, message) —— kind ∈ {"stage", "pipeline_definition"}
    传 None 解绑（请求结束/兜底路径）。
    """
    _realtime_emitter.fn = fn


def dispatch_emit(sse_events: list, *args, **kwargs) -> None:
    """工具进度事件的分发核心（execute_tool 的 emit 闭包委托到这里）。

    契约:项目内四种事件,按第一参数的类型标签分发——不按参数个数
    猜语义。工具侧两种传参风格并存(表单系位置参数 / KG 系 message=
    关键字),分发对两种风格等价:

        emit("stage", stage_name, message)      进度文案
        emit("stage", stage_name, message=...)
        emit("stage", stage_name)               message 默认空串
        emit("pipeline_definition", payload)    管线定义 {tool, steps}
        emit("answer_delta", text)              回答增量(打字机,2026-11-28)
        emit("conclusion_delta", payload)       结论卡增量(打字机,2026-12-03)

    通道:线程绑定了实时 emitter → 直推 StreamManager(前端即时看到);
    否则入 sse_events 列表(节点结束时 flush)。

    【事故记忆】曾按 len(args)>=3 判定"有无 message",kwargs 传的
    message 被静默丢弃——KG 检索进度文案在前端只剩步骤名。契约测试
    tests/engine/test_emit_contract.py 固化全部合法形态。
    """
    if not args:
        return
    kind = str(args[0])
    rt = getattr(_realtime_emitter, "fn", None)

    if kind == "pipeline_definition":
        payload = args[1] if len(args) > 1 else (kwargs.get("data") or {})
        if rt is not None:
            rt("pipeline_definition", payload, None)
        else:
            sse_events.append({"type": "pipeline_definition", "data": payload})
        return

    if kind == "answer_delta":
        # 回答增量(打字机):payload=文本增量。result 事件仍是权威数据,
        # 前端渲染以 result 为准
        text = str(args[1]) if len(args) > 1 else str(kwargs.get("text", ""))
        if rt is not None:
            rt("answer_delta", text, None)
        else:
            sse_events.append({"type": "answer_delta", "data": {"delta": text}})
        return

    if kind == "conclusion_delta":
        # 结论卡增量(与筑基侧 6c196a9e 同源,2026-12-03 强检结论流式):
        # payload=结构化字段事件 dict(decision/conclusion/evidence_item/
        # suggestion),与 answer_delta 同款契约——展示层尽力,最终 result
        # 仍是权威数据
        payload = args[1] if len(args) > 1 else (kwargs.get("data") or {})
        if rt is not None:
            rt("conclusion_delta", payload, None)
        else:
            sse_events.append({"type": "conclusion_delta", "data": payload})
        return

    if kind == "stage":
        stage = str(args[1]) if len(args) > 1 else ""
        message = str(args[2]) if len(args) > 2 else str(kwargs.get("message", ""))
    else:
        # 防御:未知事件类型按 stage 兜底(不崩,留 warning 可查)
        logger.warning(f"tool emit 未知事件类型「{kind}」,按 stage 处理")
        stage = kind
        message = str(args[1]) if len(args) > 1 else str(kwargs.get("message", ""))

    if rt is not None:
        rt("stage", stage, message)
    else:
        sse_events.append({"type": "stage", "stage": stage, "message": message})


_registry: Optional[ToolRegistry] = None
# pack → 二级路由（两级路由架构：引擎选领域、pack 选工具）
_pack_routers: dict = {}
_llm_client: Any = None
_asset_client: Any = None
_conversation: Any = None
_prompt_loader: Any = None
# pack → domain 声明（description/fallback，来自各 pack config.yaml）。
# 由 graph.py 构建时注入（main 启动装配 pack 时已加载过，这里复用同一份，
# 引擎不 import domains——零领域知识铁律，同时避免重复加载 manifest）。
_pack_configs: dict = {}

# ── 意图置信度阈值 ──
# pack 路由自评置信度低于此时,引擎追问用户确认(防误路由)。
# 可通过 pack config 的 domain 声明注入: confidence_threshold_per_pack
# 需包一层 env 解析(引擎不 import domains),这里只提供全局默认。
# 设为 None = 关闭全局阈值(各 pack 自行决定是否追问)。
_CONFIDENCE_THRESHOLD: Optional[float] = 0.6


def configure(
    registry: ToolRegistry,
    llm_client: Any,
    asset_client: Any,
    conversation: Any = None,
    prompt_loader: Any = None,
    pack_routers: dict = None,
    pack_configs: dict = None,
):
    """注入共享依赖(由 graph.py 构建时调用一次)。"""
    global _registry, _llm_client, _asset_client, _conversation, _prompt_loader, _pack_routers, _pack_configs
    _registry = registry
    _pack_routers = pack_routers or {}
    _pack_configs = pack_configs or {}
    _llm_client = llm_client
    _asset_client = asset_client
    _conversation = conversation
    _prompt_loader = prompt_loader


# ── 节点函数 ──────────────────────────────────────────────


def classify_intent_node(state: GraphState) -> dict:
    """LLM 意图识别:从 registry 动态生成 prompt,选择最合适的工具。

    输出: tool_name, intent_reason, tool_state, sse_events
    """
    user_input = state.get("user_input", "")  # 当前用户输入，类比 Java 的 request 参数
    compressed_history = state.get("compressed_history", "")  # 压缩后的历史，省 token
    conversation_id = state.get("conversation_id", "")  # 会话 ID（LLM 调用日志按此关联会话）
    # 是否已有配置：决定可用的工具集（如"修改"类工具需要已有配置）
    intent_confidence = None  # pack 路由自评确信度;None=未声明(引擎不判定)

    # SSE 事件:告知前端正在识别意图
    # 类比 Java：服务端推送状态给前端，让 UI 显示 loading 文案
    sse_events = [{"type": "stage", "stage": "classify_intent", "message": "正在理解您的意图..."}]

    # ── 两级路由 ──────────────────────────────────────────
    # 一级（引擎，领域无关）：请求属于哪个领域（pack）？单 pack 直通（零 LLM 调用）。
    # 二级（pack，领域知识归 pack）：领域内选哪个工具（如"画布有内容+增量话术
    # =修改类"这类判断写在 pack 的 router 里，不再泄漏进引擎）。
    # conv_id/stage：让两级路由的 LLM 调用日志关联到会话并标注环节（管理端链路追踪）
    pack_name = _route_pack(user_input, compressed_history,
                            conv_id=conversation_id or None,
                            packs=state.get("packs"))
    # pack 归属绑定到 thread-local:后续工具执行期间的底层 LLM/上游/检索
    # 调用日志(save_call_log)据此填入 call_logs.pack_name,管理端按 pack 维度观测
    from sdk.call_context import bind_pack_name
    bind_pack_name(pack_name)

    # 构建 user message
    tool_name = ""  # 选中的工具名，空表示未选中
    intent_reason = f"pack={pack_name}"  # 理由带 pack 信息，日志可观测两级路由

    router = _pack_routers.get(pack_name)
    if router is not None:
        try:
            # 二级路由由 pack 提供领域规则；引擎只传消息/画布/历史与 LLM 客户端
            # conv_id(可选契约):pack 路由内部若调 LLM,用它关联调用日志到会话。
            # 按签名协商传入——旧 pack 的 route 可能没有这个参数,硬传会
            # TypeError 被兜底吞掉(真实事故:某 pack 的规则路由被兜到闲聊工具,
            # 闲聊工具谎称"已创建制品")。inspect 一次判断,无重试副作用。
            route_kwargs = {}
            if conversation_id and _route_accepts_conv_id(router):
                route_kwargs["conv_id"] = conversation_id
            # pack_params(可选契约):pack 路由读用户级开关(如 KG 的
            # web_search 联网开关)决定工具选择——照 conv_id 协商先例
            if state.get("pack_params") and _route_accepts_param(router, "pack_params"):
                route_kwargs["pack_params"] = state.get("pack_params")
            route_result = router.route(
                user_input,
                state.get(CONTEXT_ARTIFACT),  # 画布（含未保存草稿）——pack 判断"修改 vs 创建"的依据
                history=compressed_history,
                llm_client=_llm_client,
                **route_kwargs,
            )
            # route() 返回 (tool_name, confidence) 元组;兼容旧实现只返回
            # 字符串(部分 pack 未跟进协议升级,按 confidence=None 处理)
            if isinstance(route_result, tuple):
                name, intent_confidence = route_result
            else:
                name, intent_confidence = route_result, None
            # 名字校验（LLM 可能编造不存在的工具）；"需要画布但画布空"的
            # 防线在 pack 路由（前置铁律）与工具自身 validate_input，引擎不再重复
            if name and _registry.get(name) and _tool_in_pack(name, pack_name):
                tool_name = name
        except Exception as e:
            # pack 路由失败：记 warning 不崩，走兜底（与旧意图 LLM 失败同策略）
            logger.warning(f"pack[{pack_name}] router failed: {e}")

    # 显式插件范围内,兜底也必须属于已选插件。
    if not tool_name:
        tool_name = _get_fallback_tool_name(
            [pack_name] if state.get("packs") else None)
        intent_reason = "fallback"
        intent_confidence = None
        if tool_name:
            owner = _tool_owner(tool_name)
            if owner:
                pack_name = owner
                bind_pack_name(pack_name)
    if not tool_name:
        message = ("指定的插件当前不可用,请检查插件是否已启用"
                   if state.get("packs") and not pack_name
                   else "当前插件范围内没有匹配的处理工具,请换个说法或切换插件")
        sse_events.append({"type": "result", "data": {
            "error": True, "message": message, "summary": message}})

    # 路由观测日志：一次 INFO 看全"画布上下文到没到 + 选了什么工具"。
    # 背景：曾出现"画布明明已有制品却走了新建工具生成全新 key"的事故，
    # 排查要跨三端挖会话库——这行日志让定位缩短到一眼（artifact_bytes=0
    # = 宿主上下文没到后端，查嵌入链路；非 0 但选了新建工具 = 话术命中创建规则）。
    # 注意：引擎不解析 artifact 内部结构（字段数是领域语义，归 pack），
    # 只用序列化字节数做通用度量。
    _artifact = state.get(CONTEXT_ARTIFACT)
    _artifact_bytes = len(str(_artifact)) if _artifact else 0
    logger.info(
        f"route decide: tool={tool_name}, artifact_bytes={_artifact_bytes}, "
        f"reason={intent_reason}, input={user_input[:40]!r}"
    )

    # 链路追踪:两级路由决策入链(选中哪个 pack/工具、是否兜底)——
    # 管理端时间线上不用打开 LLM 调用详情就能看到路由结论
    _append_trace(state, {
        "stage": "intent_route",
        "title": "意图路由",
            "status": "ok" if tool_name else "error",
            "detail": {
                "pack": pack_name,
            "tool": tool_name,
            "reason": intent_reason,
            "fallback": intent_reason == "fallback",
        },
    })

    # ── 会话标题生成(意图识别时同一 LLM 轮生成, 全局统一) ──
    # 需求: 对话列表标题不再依赖"首条消息截断"或工具 title_for 兜底,
    # 而是在识别意图的当轮顺带让 LLM 取一个简短标题。与路由共用
    # conversation_id/stage 打点, 链路可追溯; 失败静默降级为空(前端
    # 仍可回退 displayTitle 推导, 不阻塞主流程)。
    # 降频守卫(2026-11): 已有非空标题的会话不再重复生成——标题是
    # 会话级产物,第 N 轮重生成是纯浪费的 LLM 调用。守卫读库失败
    # fail-open(退化为旧行为=每轮生成)。
    # 并行化(2026-11 第二批): 首轮标题与工具执行并行——提交到标题
    # 线程池,handle_result_node 收尾合并(_take_title_future)。工具
    # 执行通常 >10s,标题早已就绪,关键路径零等待;追问挂起等未消费
    # 的 future 由下次提交覆盖/进程退出回收,量级无害。
    conversation_title = ""
    if conversation_id and not _conversation_has_title(conversation_id):
        _submit_title_generation(user_input, conversation_id, pack_name)

    return {
        "tool_name": tool_name,
        "selected_pack": pack_name,
        "intent_reason": intent_reason,  # 选择理由（日志用）
        "intent_confidence": intent_confidence,
        "intent_confirmed": False,
        "conversation_title": conversation_title,  # 首轮标题(随 result 落库)
        # tool_state：透传给工具的内部状态，Graph 不读结构
        # 类比 Java：把 request-scoped 数据放进 ThreadLocal 传给下游 service
        "tool_state": {
            "user_input": user_input,
            "compressed_history": compressed_history,
            "source_artifact": state.get(CONTEXT_ARTIFACT),  # 已有配置（修改类工具需要）
            "conversation_id": state.get("conversation_id", ""),
            "forward_headers": state.get("forward_headers", {}),  # 透传鉴权头
            # 插件默认参数(宿主注入):{pack: {参数: 值}}——工具按所属 pack
            # 自取(如 kb_search 读 knowledge_graph.kb 做默认库);引擎不解析
            "pack_params": state.get("pack_params", {}),
            # 图片识别:stream.py 放进初始 tool_state 的图片在此透传。
            # 修复前的断链:classify 重建 tool_state 时丢掉该键,
            # 图片类工具收到"未提供图片"(LangGraph 重构遗留回归)。
            "image_base64": state.get("tool_state", {}).get("image_base64"),
        },
        "sse_events": sse_events,
    }


def check_confidence_node(state: GraphState) -> dict:
    """置信度门槛:路由自评低于阈值时挂起追问,让用户确认意图。

    引擎只透传 confidence、只做数值比较,不判断"多低算不确信"——
    阈值是配置(全局默认 0.6,pack 可经 domain 声明覆盖)。追问走
    现有 interrupt 机制:挂起 → 前端显示问题 → 用户选择 → resume
    后按用户决定覆盖 tool_name(或保持原选)。

    设计约束:
      - confidence=None(旧路由/pack 未声明)→ 直接放行,不引入误判;
      - fallback 兜底(LLM 失败)→ confidence 通常为 None,同样放行;
      - 追问只挂起一次:resume 后 state 里已有 confirmed 标记,不再重复。
    """
    # 已确认过(恢复路径) → 直接放行
    if state.get("intent_confirmed"):
        return {"sse_events": []}

    confidence = state.get("intent_confidence")
    tool_name = state.get("tool_name", "")
    # 无置信度(旧路由/兜底)/阈值关闭/无工具名 → 放行
    if confidence is None or _CONFIDENCE_THRESHOLD is None or not tool_name:
        return {"sse_events": []}
    # 达到阈值 → 放行
    if confidence >= _CONFIDENCE_THRESHOLD:
        return {"sse_events": []}

    # 低置信度 → 追问确认
    sse_events = [{
        "type": "stage",
        "stage": "check_confidence",
        "message": "对您的意图不是很有把握, 请确认...",
    }]
    user_input = state.get("user_input", "")
    candidate = _registry.get(tool_name) if _registry else None
    direction = getattr(candidate, "description", "") or tool_name
    interrupt_value = {
        "questions": [{
            "question": f"您希望按「{direction}」处理这个问题吗？",
            "header": "意图确认",
            "options": [
                {"label": "就按这个意思", "description": f"继续执行 {tool_name}"},
                {"label": "让我换个说法", "description": "我会重新理解您的需求"},
            ],
        }],
        "summary": "对意图把握不足, 请确认",
    }
    answer = interrupt(interrupt_value)
    # resume 后:前端 answerClarification(q, opt) 回传 {header: label}
    # (见 ChatPanel.vue:710-711: store.sendMessage(opt.label, undefined, { [q.header]: opt.label }))
    # 检查答案并判定用户选择
    choice = ""
    if isinstance(answer, dict):
        # answer 结构: {意图确认: "就按这个意思"} 或 {意图确认: "让我换个说法"}
        choice = str(answer.get("意图确认") or answer.get("text") or "")
    elif isinstance(answer, str):
        choice = answer
    if choice != "就按这个意思":
        # 用户要重述:清空 tool_name,让 classify 重新识别(需要 rerun 路由)
        return {
            "tool_name": "",
            "intent_confirmed": True,
            "intent_confidence": None,
            "sse_events": sse_events,
        }
    # 用户明确确认:保持原工具,执行节点仍校验插件范围。
    return {
        "intent_confirmed": True,
        "sse_events": sse_events,
    }


def _pack_error_result(error: Exception, is_retry: bool = False) -> ToolResult:
    """PackInvokeError → ToolResult(D6 信封的引擎侧映射,文案按类型标注)。

    - permanent: 标注"永久性"——用户知道重试无意义,直接换问法/修数据
    - credential: 给出"请检查插件配置/密钥"指引——密钥错不是用户提问
      的错,笼统"执行失败"只会让人反复重问
    - retryable(重试再失败): 标注已自动重试过,持续故障应稍后再试
    - 普通异常: 调用方走兜底分支,不进本函数(向后兼容不变)
    """
    if isinstance(error, PackInvokeError):
        if error.error_type == PackInvokeError.CREDENTIAL:
            return ToolResult(
                error_for_llm=f"{error.message}(请检查插件配置/密钥是否正确)",
                summary=f"凭据/配置错误: {error.message}",
            )
        if error.error_type == PackInvokeError.PERMANENT:
            return ToolResult(
                error_for_llm=f"{error.message}[永久性错误,重试无意义]",
                summary=f"永久性错误: {error.message}",
            )
        # retryable 且重试再失败
        return ToolResult(
            error_for_llm=(f"{error.message}[已自动重试一次仍失败, "
                           f"上游可能持续故障,请稍后再试]"),
            summary=f"重试后仍失败: {error.message}",
        )
    # 重试路径抛的普通异常:按旧兜底语义包装(带重试标注便于排查)
    if is_retry:
        return ToolResult(
            error_for_llm=str(error),
            summary=f"工具执行失败(重试后): {error}",
        )
    return ToolResult(
        error_for_llm=str(error),
        summary=f"工具执行失败: {error}",
    )


def _clarify_to_result(ce: ClarificationRaised) -> ToolResult:
    """旧协议追问异常 → v4 ToolResult.ask(首执行与 retryable 重试共用)。

    question 为 JSON 字符串(含 question/options/header)时按结构化
    透传(pack 自建点选卡);纯文本维持开放问题+自由输入。
    """
    import json as _json
    questions = []
    for q in ce.questions:
        parsed = None
        if isinstance(q, str) and q.startswith("{"):
            try:
                cand = _json.loads(q)
                if isinstance(cand, dict) and "question" in cand \
                        and isinstance(cand.get("options"), list):
                    parsed = cand
            except ValueError:
                pass
        if parsed:
            questions.append(AskQuestion(
                question=parsed["question"],
                header=parsed.get("header") or "补充信息",
                options=[AskOption(label=o.get("label", ""),
                                   description=o.get("description", ""))
                         for o in parsed["options"] if isinstance(o, dict)],
            ))
        else:
            questions.append(AskQuestion(
                question=q if isinstance(q, str) else str(q),
                header="补充信息",
                options=[AskOption(label="自行输入", description="")],
            ))
    return ToolResult(ask=AskSpec(questions=questions), summary="需要补充信息")


def execute_tool_node(state: GraphState) -> dict:
    """执行选中的工具。

    核心逻辑:
    1. 从 registry 取工具,构建 ToolContext
    2. 执行 tool.execute()
    3. 如果 ToolResult.ask 非空 → **正常 return**(不在本节点挂起):
       - tool_state(含工具写入的挂起态键,如 _permission_pending_artifact)
         随返回提交进图状态——resume 后重跑的工具能走守卫路径(零 LLM)
       - interrupt payload 存入 pending_questions,由 clarify_gate 节点挂起
       - tool_result=None 语义:告诉下游路由"未产出终态结果"
    """
    tool_name = state.get("tool_name", "")  # 上游 classify_intent 选中的工具
    tool_state = state.get("tool_state", {})  # 工具内部状态

    tool = _registry.get(tool_name)  # 从注册表取工具实例
    if tool is None:
        # 工具不存在：构造一个 error 结果返回，不让流程崩
        # 类比 Java：抛业务异常但包装成统一响应体
        return {
            "tool_result": ToolResult(
                error_for_llm=f"工具 {tool_name} 不存在",
                summary="工具选择失败",
            ).model_dump(),
            "sse_events": [],
        }

    declared = state.get("packs") or []
    owner = _tool_owner(tool_name) if _pack_routers else ""
    selected = state.get("selected_pack")
    if ((declared and (owner not in declared or owner not in _pack_routers))
            or (selected and owner != selected)):
        return {
            "tool_result": ToolResult(
                error_for_llm="所选工具不属于当前允许的插件范围,请重新提问",
                summary="插件范围校验失败").model_dump(),
            "sse_events": [],
        }
    if owner:
        from sdk.call_context import bind_pack_name
        bind_pack_name(owner)

    # 构建 SSE emit 回调
    # 两条通道（互斥，避免重复推送）：
    #   实时通道：本请求的 StreamManager 直推（sm.stage 线程安全）——工具每 emit
            #             一步前端立刻看到，不用等节点跑完（大型制品增量修改 100s 期间进度
    #             全靠它，之前憋到节点结束才吐是"卡在上个阶段"的根因）；
    #   列表通道：append 进 sse_events，随节点 chunk 由 _process_chunk 推送——
    #             不经 stream_graph 的调用方（脚本直跑图等）的兜底。
    # 绑定用 threading.local：graph 在工作线程跑节点，stream.py 在同一线程注入，
    # 并发请求互不串线。
    sse_events = []

    def emit(*args, **kwargs):
        """工具进度推送 → dispatch_emit(模块级,契约与测试见彼处注释)。"""
        dispatch_emit(sse_events, *args, **kwargs)

    # 构建 ToolContext
    # 类比 Java：构造方法上下文对象，把所有依赖打包传给工具
    # 会话级记忆句柄:工具跨轮记住用户选择(如选过的知识库)。scope 由
    # 工具声明(默认工具名,同插件可共享);无会话/存储缺失时 None,
    # 工具判空走无记忆路径(引擎不读记忆内容,零领域知识)
    _mem_handle = None
    _conv_id = tool_state.get("conversation_id")
    if _conversation is not None and _conv_id:
        from sdk.tool import SessionStateHandle
        _mem_handle = SessionStateHandle(
            _conversation, _conv_id, getattr(tool, "state_scope", "") or tool_name)
    ctx = ToolContext(
        llm_client=_llm_client,  # LLM 客户端（工具内部可能要调 LLM）
        asset_client=_asset_client,  # 资产客户端（读写上游配置）
        conversation=_conversation,  # 会话存储（日志）
        emit=emit,  # SSE 回调（进度推送）
        forward_headers=tool_state.get("forward_headers", {}),  # 透传鉴权头
        conv_id=tool_state.get("conversation_id"),  # 会话 ID
        registry=_registry,  # 工具注册表（工具可能要调其他工具）
        session_state=_mem_handle,  # 会话记忆句柄(可选)
        user_id=state.get("user_id") or "anonymous",  # 用户身份(插件业务归属)
    )
    # object.__setattr__：绕过 Pydantic 的 frozen 限制，临时挂 prompt_loader
    # 类比 Java：反射注入非构造字段
    object.__setattr__(ctx, "prompt_loader", _prompt_loader)

    # ── 追问恢复:把 clarify_answers 注入 tool_state ──
    # 如果 state 里有 clarify_answers，说明这是 interrupt 恢复后的重跑
    clarify_answers = state.get("clarify_answers", {})
    if clarify_answers:
        tool_state["clarify_answers"] = clarify_answers  # 注入回答供工具消费

    # ── 前置校验(抽象层 preflight 钩子,流程链路的标准环节) ──
    # 业务工具在钩子里写自己的执行前提校验(如上游服务地址可解析、画布就绪)。
    # 引擎只负责调用并透传结论(零领域知识);非 None = 拦截,fail-fast——
    # 错误直达用户,不进 execute、不烧 LLM/上游调用。
    _tool_start = time.time()  # 工具执行计时(链路追踪的耗时指标)
    try:
        preflight_result = tool.preflight(tool_state, ctx)
    except Exception as e:
        # 钩子自身异常不拦执行(校验器故障 ≠ 业务不可用),交给后续环节兜底
        logger.warning(f"tool {tool_name} preflight raised: {e}")
        preflight_result = None
    if preflight_result is not None:
        _append_trace(state, {
            "stage": "preflight",
            "title": f"前置校验 {tool_name}",
            "status": "error",
            "detail": {"summary": preflight_result.summary},
        })
        logger.warning(f"tool {tool_name} blocked by preflight: {preflight_result.summary}")
        return {
            "tool_result": preflight_result.model_dump(),
            "sse_events": sse_events,
        }

    # ── 执行工具 ──
    try:
        # 执行工具主逻辑，类比 Java toolService.execute(state, ctx)
        result = tool.execute(tool_state, ctx)
    except ClarificationRaised as ce:
        result = _clarify_to_result(ce)
    except PackInvokeError as pie:
        # D6 错误契约信封:工具按错误性质声明,引擎按类分流。
        # 必须先于 Exception 捕获——否则三类语义全被兜底 except 抹平成
        # 笼统"工具执行失败"(密钥错和网络抖动对用户不可区分的根因)。
        if pie.error_type == PackInvokeError.RETRYABLE:
            # 瞬时故障(网络抖动/超时):同参数重执行一次。只重试一次——
            # 持续故障该回流给用户,引擎不做指数退避长循环(那是任务框架
            # 的职责,见 task_manager._maybe_auto_retry 的分层)。
            # retryable 的契约=工具声明重执行安全(幂等或无副作用)
            try:
                result = tool.execute(tool_state, ctx)
            except ClarificationRaised as ce:
                # 重试转为追问:不是失败,同外层追问通道转换(不能落进
                # 下面的兜底 except 被吞成"工具执行失败")
                result = _clarify_to_result(ce)
            except Exception as retry_e:
                # 重试再失败按普通错误回流(含仍是 PackInvokeError 的情形:
                # 二次瞬时失败说明上游真不稳,不再无限重试)
                logger.exception(f"Tool {tool_name} retry failed")
                result = _pack_error_result(retry_e, is_retry=True)
        else:
            # permanent:恒定失败,重试无意义;credential:凭据/配置问题,
            # 用户侧有动作(检查插件配置/密钥)——两者都直接终止回流,
            # 文案按类型标注(见 _pack_error_result)
            result = _pack_error_result(pie)
    except Exception as e:
        # 工具执行抛异常：包装成 error 结果，不让流程崩
        # 普通异常(非 PackInvokeError)行为与 D6 之前完全一致(向后兼容)
        logger.exception(f"Tool {tool_name} execution failed")
        result = ToolResult(
            error_for_llm=str(e),
            summary=f"工具执行失败: {e}",
        )

    # 链路追踪:工具执行耗时与结论入链。状态三态:
    #   ok=正常完成 / ask=挂起追问(中断不是失败,resume 重跑会再写一条) /
    #   error=执行异常
    # detail 带结论概要:ask 时是问题列表(管理端不用翻 LLM 调用就能看到
    # 工具在问什么),ok 时是 summary(工具产出的一句话结论)。
    _trace_status = (
        "error" if result.error_for_llm
        else ("ask" if result.ask is not None else "ok")
    )
    _trace_detail: Dict[str, Any] = {"tool": tool_name}
    if _trace_status == "ask":
        _trace_detail["questions"] = [
            q.question for q in (result.ask.questions or [])
        ]
    elif _trace_status == "ok":
        if result.summary:
            _trace_detail["summary"] = result.summary[:200]
        if result.artifact is not None:
            _trace_detail["artifactType"] = result.artifact_type
    else:
        _trace_detail["error"] = (result.error_for_llm or "")[:200]
    # 阶段分解(与筑基侧 dfe0e9d3 同源):工具桥接器(ctx._phase_timings)
    # 累计的各阶段墙钟按 key 聚合求和,大节点一眼看到"时间去哪了"——
    # 同 key 多次发射(如逐库 fulltext)求和;缺前缀展示,phaseMs 总和
    # ≈工具墙钟
    _phase_timings = getattr(ctx, "_phase_timings", None)
    if _phase_timings:
        _agg: Dict[str, int] = {}
        for _pk, _pms in _phase_timings:
            _agg[_pk.split(".", 1)[-1]] = _agg.get(_pk.split(".", 1)[-1], 0) + int(_pms)
        _trace_detail["phases"] = " · ".join(f"{k} {v / 1000:.1f}s" for k, v in _agg.items())
        # 尾段:answer 流式生成发生在最后一次阶段切换之后,台账天然不覆盖
        # ——总墙钟减台账和即尾段(流式+收尾),超过 0.5s 才标
        _total_ms = int((time.time() - _tool_start) * 1000)
        _tail_ms = _total_ms - sum(_agg.values())
        if _tail_ms > 500:
            _trace_detail["phases"] += f" · 尾段(流式回答等) {_tail_ms / 1000:.1f}s"
    _append_trace(state, {
        "stage": "tool_execute",
        "title": f"执行工具 {tool_name}",
        "status": _trace_status,
        "duration_ms": int((time.time() - _tool_start) * 1000),
        "detail": _trace_detail,
    })

    # ── 处理追问:正常 return,交给 clarify_gate 节点挂起 ──
    if result.ask is not None:
        # ask 非空：工具需要向用户追问更多信息
        # 构建 interrupt payload(发给前端的数据;存入 pending_questions,
        # 由 clarify_gate 节点据此 interrupt——本节点绝不挂起)
        # model_dump()：Pydantic 对象转 dict，类比 Jackson 序列化
        questions_data = [q.model_dump(exclude_none=True) for q in result.ask.questions]
        # 拼人类可读的追问文案，供前端展示
        questions_text = "我需要确认一些信息：\n" + "\n".join(
            f"{i+1}. {q.question}" for i, q in enumerate(result.ask.questions)
        )

        # ★ 关键修复(I2):此处必须 return 而非 interrupt()
        # 旧拓扑在节点内 interrupt 挂起,本节点的返回永不提交——tool_state
        # 里工具写入的挂起态键(如 _permission_pending_artifact)不进
        # checkpoint;用户答复后 LangGraph 从节点头重放 execute_tool,
        # 工具全管线重跑(多烧 parse+generate 两次 LLM,产物可能漂移),
        # 重放到 interrupt 拿到答案后还要在节点内二次执行工具。
        # 正常 return 后:挂起键随图状态提交,resume 只重放轻节点
        # clarify_gate(零副作用零成本),重跑的工具直接走守卫路径。
        return {
            "tool_state": tool_state,  # 含挂起态键——resume 守卫的依据
            "tool_result": None,  # None 语义:无终态结果,触发后续重跑路由
            "pending_questions": {  # interrupt payload,clarify_gate 据此挂起
                "questions": questions_data,  # 结构化问题（前端渲染追问界面用）
                "summary": questions_text,  # 文本摘要（前端直接展示用）
            },
            "clarify_answers": {},  # 清空（防上轮残留被误注入）
            "sse_events": sse_events,
        }

    # 正常完成:返回工具结果
    return {
        "tool_result": result.model_dump(),  # 序列化工具结果供 handle_result 消费
        "sse_events": sse_events,
    }


def clarify_gate_node(state: GraphState) -> dict:
    """追问门:整条图**唯一**的 interrupt 挂起点(轻节点,零副作用)。

    为什么必须是独立节点(而非挂在 execute_tool 内):
    LangGraph 的 resume 语义是"从被挂起的节点头重放"——挂谁就重放谁。
    挂在 execute_tool 内 = resume 时工具全管线重跑(多烧 LLM、产物漂移);
    独立成轻节点后,resume 只重放本节点(interrupt 前无任何副作用,
    重放零成本),拿到答案注入 tool_state,由路由触发 execute_tool 重跑
    ——重跑的工具能看到已提交的挂起态键,守卫生效零 LLM。

    输入: pending_questions(execute_tool 提交的 interrupt payload)
    动作: interrupt(payload) 挂起 → resume 后 answer 注入 tool_state
    输出: tool_result=None + 清 pending_questions(route_after_result 重跑)
    """
    pending = state.get("pending_questions") or {}
    tool_state = state.get("tool_state", {})

    # ★ LangGraph interrupt:挂起执行,等待 Command(resume=answers)
    # 这是整个追问机制的核心：interrupt() 会抛 PauseSignal 挂起当前执行
    # 框架把 payload 序列化保存，stream.py 查 get_state 把 questions 推给前端
    # 用户回答后，调用 Command(resume=answer)，框架恢复执行
    # resume 后,answer 就是用户在前端输入的回答(重放本节点时返回)
    answer = interrupt(pending)

    # ── resume 后到这里 ──
    # 把用户的回答注入 tool_state,准备重跑工具
    logger.info(f"Resumed with answer: {answer}")
    # answer 可能是 dict（结构化回答）或字符串，统一成 dict 结构
    tool_state["clarify_answers"] = answer if isinstance(answer, dict) else {"text": str(answer)}
    # 上轮中断标记的清理归工具侧:CompositeTool.run_pipeline 开头自清
    # _need_clarify(SDK 契约),私有键由插件自行消费——引擎只透传
    # tool_state,不认识插件的内部键

    # 清空 pending_questions 与 tool_result,触发重跑
    # 返回 None 的 tool_result 会被 route_after_result 识别为"需要重跑"
    return {
        "tool_state": tool_state,
        "tool_result": None,  # 关键：None 触发 rerun 路由
        "pending_questions": {},  # 清空待问问题（已问过）
        "clarify_answers": {},  # 清空（已注入 tool_state，避免重复）
        "sse_events": [],
    }


def handle_result_node(state: GraphState) -> dict:
    """处理工具结果:根据 ToolResult 三态分流。

    三态:
    - error_for_llm: 错误回流
    - reply: 闲聊回复
    - ask: 追问(已在 execute_tool 转成 pending_questions,由 clarify_gate 挂起;
      走到本节点时 tool_result 为 None,直接空事件放行)
    - artifact: 制品结果(config/data)
    - 都没有: 未知结果

    输出 sse_events 供 stream.py 消费。
    """
    tool_result_data = state.get("tool_result")
    if tool_result_data is None:
        # tool_result 为 None：说明是追问挂起(pending_questions 交给
        # clarify_gate)或追问恢复后待重跑,本节点不产出终态事件
        # 返回空事件，让路由把流程带回 execute_tool 重跑
        return {"sse_events": []}

    # 从 dict 重建 ToolResult(方便读取字段)
    # model_validate 是 Pydantic 从 dict 反序列化，类比 Jackson readValue / @ModelAttribute
    result = ToolResult.model_validate(tool_result_data)

    sse_events = []

    # 根据 ToolResult 三态分流，类比 Java 的 if-else 状态机
    if result.error_for_llm:
        # 状态一：错误 —— 工具执行出错，推错误事件给前端
        sse_events.append({
            "type": "result",
            "data": {"error": True, "message": result.error_for_llm, "summary": result.summary},
        })

    elif result.reply:
        # 状态二：闲聊回复 —— 闲聊工具的直接文本回复
        sse_events.append({
            "type": "result",
            "data": {"intent": "general", "reply": result.reply, "summary": result.summary},
        })

    elif result.artifact:
        # 状态三：制品结果 —— 生成了制品配置或数据
        artifact_type = getattr(result, 'artifact_type', 'config')  # config 或 data
        config = result.artifact  # 制品内容（配置 JSON 或查询数据）
        formatted = result.formatted  # 前端展示字段(显式通道,format_result 钩子产出)
        # 校验无错误才算 valid：影响前端是否显示"保存"按钮
        # (显式 ToolResult 字段,从 extra 魔法键升格——引擎不再伸手进领域扩展区)
        is_valid = (result.valid is not False and
                    not (result.validation_errors or []))
        # 会话标题:意图识别轮的 LLM 生成优先(全局统一入口)——
        # 2026-11 起标题与工具执行并行(_take_title_future 收尾合并,
        # 通常工具执行 >10s 时标题早已就绪,用户零额外等待),
        # 其次 formatted.title(工具声明),再次 title_for 钩子
        intent_title = state.get("conversation_title", "") or _take_title_future(
            state.get("conversation_id", ""))
        title = intent_title or formatted.get("title") or ""
        if not title and artifact_type != "data":
            tool = _registry.get(state.get("tool_name", "")) if _registry else None
            title = tool.title_for(config) if tool else ""

        if artifact_type == "data":
            # 数据型制品（如查询结果表格）
            payload = {
                "artifactType": "data",
                "data": config,
                "summary": result.summary,
            }
            # D4 工具输出类型:suppress_output 透传给持久化层——LLM 可见
            # 历史换短指针(大 JSON 不烧上下文),制品/消息存储保持完整;
            # link 是给用户/LLM 的完整数据入口(如"查看完整统计")
            if result.suppress_output:
                payload["suppressOutput"] = True
                if result.link:
                    payload["link"] = result.link
            payload.update(formatted)  # 合并格式化字段
            if title:
                payload["title"] = title
            sse_events.append({"type": "result", "data": payload})
        else:
            # 配置型制品 —— 需要带校验错误给前端
            # 归一化 validationErrors:统一为 [{message: str}] 格式
            raw_errors = result.validation_errors or []
            # 列表推导：字符串包装成对象，统一结构便于前端渲染
            normalized_errors = [
                {"message": e} if isinstance(e, str) else e
                for e in raw_errors
            ]
            payload = {
                "config": config,  # 制品配置 JSON
                "valid": is_valid,  # 是否通过校验
                "validationErrors": normalized_errors,  # 校验错误列表
                "summary": result.summary,
                **({"title": title} if title else {}),
            }
            # 空 title 不覆盖钩子兜底(工具声明 "" 视为未声明)
            payload.update({k: v for k, v in formatted.items()
                            if k != "title" or v})
            sse_events.append({"type": "result", "data": payload})

    else:
        # 状态四：都没有 —— 未知结果，兜底报错
        sse_events.append({
            "type": "error",
            "data": {"error": "未能生成结果"},
        })

    return {"sse_events": sse_events}


# ── 条件边函数 ──────────────────────────────────────────────


def route_by_tool(state: GraphState) -> str:
    """classify_intent 之后:根据 tool_name 路由。

    所有工具都走 execute_tool 节点(包括闲聊工具),
    因为 execute_tool 内部会统一处理 ToolResult 三态。
    """
    tool_name = state.get("tool_name", "")
    if tool_name:
        # 有工具名：路由到 execute_tool 节点执行
        return "tool"
    # 无工具名：直接结束（极端兜底情况）
    return "end"


def route_after_execute(state: GraphState) -> str:
    """execute_tool 之后:有待问问题 → clarify_gate 挂起;否则收尾。

    pending_questions 非空说明工具请求了追问——interrupt 必须发生在
    独立的 clarify_gate 节点(挂谁 resume 就重放谁),不能留在 execute_tool。
    """
    if state.get("pending_questions"):
        return "clarify"
    return "result"


def route_after_result(state: GraphState) -> str:
    """handle_result 之后:如果 tool_result 为空说明需要重跑(追问恢复)。"""
    tool_result = state.get("tool_result")
    if tool_result is None and state.get("tool_name"):
        # tool_result 为 None + 有 tool_name：说明是 clarify_gate 注入答案后
        # 的重跑请求（首次挂起走 route_after_execute → clarify_gate,
        # 不经本路由）——回到 execute_tool 消费答案
        # 类比 Java：状态机检测到 retry 信号，回到执行节点
        return "rerun"
    return "done"


# ── 辅助函数 ──────────────────────────────────────────────


def _append_trace(state: GraphState, payload: Dict[str, Any]) -> None:
    """写一条链路追踪事件(events 表 kind=trace;管理端链路视图消费)。

    引擎自动打点(意图路由/工具执行)与 pack 的 ctx.trace() 走同一存储,
    汇成同一条时间线。Fail-Open:无会话上下文跳过,写失败只记日志——
    追踪永远不影响节点主流程。
    """
    conv_id = state.get("conversation_id")
    if not _conversation or not conv_id:
        return
    try:
        _conversation.append(conv_id, "trace", payload)
    except Exception as e:
        logger.warning(f"trace write failed ({payload.get('stage')}): {e}")


def _conversation_has_title(conversation_id: str) -> bool:
    """会话是否已有非空标题(标题生成降频守卫)。

    读库失败按"无标题"处理(fail-open):守卫失效最多退化为旧行为
    =每轮重新生成标题,不影响主流程。
    """
    if _conversation is None:
        return False
    try:
        return bool(_conversation.get_title(conversation_id))
    except Exception:
        return False


# ── 标题并行化(2026-11 第二批降频) ──────────────────────────────
# 单工作线程串行化生成(标题低频);_TITLE_FUTURES 按 conv_id 存在途
# future,handle_result_node 收尾 _take_title_future 合并。同会话重复
# 提交(上轮追问挂起未消费)直接覆盖——旧 future 结果丢弃即可。
_TITLE_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="conv-title")
_TITLE_FUTURES: dict = {}


def _submit_title_generation(user_input: str, conversation_id: str,
                             pack_name: str = "") -> None:
    """提交后台标题生成(fail-open:提交失败=无标题,前端回退推导)。

    生成完直接落库(set_title_if_empty):持久化不再依赖结果收尾的
    _take_title_future 窗口——快轮工具(标准问答秒回/缓存命中)先于
    标题 LLM 完成时,收尾 2s 等待超时会把 future 丢弃,标题永不落库,
    次轮守卫读到空标题又生成一次(实测:标题调用 2670ms > 窗口 2000ms,
    每轮一次浪费)。线程内自落库后,丢弃的 future 也不再丢标题;
    _take_title_future 退化为"当轮响应顺带带出标题"的增强项。
    """
    if not _llm_client or not user_input.strip():
        return

    def _bg():
        # 线程级 pack 归属:标题线程没有图工作线程的 bind,显式补上,
        # call_logs.pack_name 口径与串行版一致
        try:
            from sdk.call_context import bind_pack_name
            bind_pack_name(pack_name)
        except Exception:
            pass
        title = _generate_conversation_title(user_input, conversation_id)
        if title and _conversation is not None:
            try:
                _conversation.set_title_if_empty(conversation_id, title)
            except Exception as e:
                logger.warning(f"title background persist failed: {e}")
        return title

    try:
        _TITLE_FUTURES[conversation_id] = _TITLE_EXECUTOR.submit(_bg)
    except Exception as e:
        logger.warning(f"title generation submit failed: {e}")
        _TITLE_FUTURES.pop(conversation_id, None)


def _take_title_future(conversation_id: str, timeout: float = 1.0) -> str:
    """收尾合并:取后台标题结果(就绪即零等待;超时/缺失返回空串)。

    取后即清(同一标题只消费一次);future 抛错按空处理(fail-open)。
    超时不再丢标题——后台线程已自行 set_title_if_empty 落库,这里只
    影响当轮响应是否顺带带出标题。窗口 2s→1s:快轮工具(标准问答
    秒回)不该为标题再等满 2s,本地小模型标题多在 1s 内就绪。
    """
    if not conversation_id:
        return ""
    future = _TITLE_FUTURES.pop(conversation_id, None)
    if future is None:
        return ""
    try:
        return (future.result(timeout=timeout) or "").strip()[:40]
    except Exception:
        return ""


def _generate_conversation_title(user_input: str, conversation_id: str) -> str:
    """为会话取一个简短标题(意图识别当轮顺带调用 LLM)。

    全局统一:标题在"识别意图"这一轮生成(所有调用 LLM 的入口同源),
    不再依赖工具 title_for 兜底或首条消息截断。失败/空输入降级返回空串,
    由 displayTitle 推导兜底——标题生成绝不阻塞主流程(Fail-Open)。
    """
    if not _llm_client or not user_input.strip():
        return ""
    try:
        parsed = _llm_client.chat_json([
            {"role": "system", "content":
                "你是会话标题生成器。把用户消息压缩成一个不超过 16 字的会话标题。"
                '只输出 JSON: {"title": "标题"}。不要解释。'},
            {"role": "user", "content": user_input},
        ], conv_id=conversation_id, stage="conversation_title", temperature=0.0)
        title = (parsed.get("title") or "").strip() if isinstance(parsed, dict) else ""
        return title[:40]
    except Exception as e:
        logger.warning(f"conversation title generation failed: {e}")
        return ""


def _route_accepts_conv_id(router: Any) -> bool:
    """检查 pack 路由的 route() 是否声明了 conv_id 参数(可选契约协商)。

    支持 **kwargs 的路由视为接受。不做缓存:inspect 是微秒级,且每条消息
    只判一次(相比 LLM 调用可忽略);用 id() 做缓存键反而有对象回收后
    地址复用串值的隐患。
    """
    return _route_accepts_param(router, "conv_id")


def _route_accepts_param(router: Any, name: str) -> bool:
    """route() 是否声明了某可选参数(conv_id/pack_params 同一协商)。"""
    try:
        import inspect
        params = inspect.signature(router.route).parameters
        return (name in params) or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        return False


def _route_pack(user_input: str, history: str = "", conv_id: str = None,
                packs: list = None) -> str:
    """一级路由（领域无关）：请求属于哪个领域（pack）。

    - packs 子集声明（与嵌入 INIT 下发的 packs 同名同义——窗口初始化声明
      什么插件链路，后续 chat 消息就只在什么链路里走）：
      * 声明集（过滤掉未装配项后）只剩 1 个 → 直通（零 LLM）。
        单域窗口（表单/列表/流程设计器各自只装一个 pack）与弹窗强契约
        场景（脚本弹框必须 100% 命中工具）由此 100% 命中。
      * 声明集多个 → LLM 仅在子集内路由（候选收窄，误路由面变小）。
      * 未声明 → 全量 LLM 语义路由；声明集全部不可用 → 返回空,不扩大范围。
      引擎零领域知识：不写死 pack 名、不嗅探消息内容。
    - 单 pack 部署：直通（零 LLM）。

    domain 声明来自 pack 的 config.yaml，由 configure(pack_configs=...) 注入
    （main 启动装配时加载，与 pack_routers 同源——引擎不 import domains）。
    """
    # 声明集与已装配 pack 取交集（拼错/未启用的声明过滤掉；重复项去重
    # —— ['a','a'] 去重后是单成员，应直通而非误走 LLM 多候选路径）
    subset = [p for p in dict.fromkeys(packs or []) if p in _pack_routers]
    if packs and not subset:
        logger.warning("route: declared packs unavailable, refusing global routing")
        return ""
    if subset:
        if len(subset) == 1:
            logger.info(f"route: packs subset (single) -> pack '{subset[0]}'")
            return subset[0]
        if len(subset) < len(set(packs or [])):
            dropped = [p for p in dict.fromkeys(packs or [])
                       if p not in _pack_routers]
            logger.warning(
                f"route: declared packs not assembled, filtered: {dropped}")
    # 未声明有效子集 → 全量候选（subset 为空时 entries 不过滤）

    if len(_pack_routers) <= 1:
        only = next(iter(_pack_routers), "")
        if not _pack_routers:
            # 空装配（测试/异常初始化）：全部走 fallback 工具链，但必须留痕——
            # 静默退化成"永远 chat"会让人误以为路由坏了
            logger.warning("route: no pack_routers configured, falling to fallback tool")
        logger.debug(f"route: single pack '{only}' passthrough")
        return only

    # domain 声明视图：pack → {description, fallback}
    pack_domains = {
        name: (cfg.get("domain") or {}) for name, cfg in _pack_configs.items()
    }
    # 漏传 pack_configs（多 pack 却无 domain 声明）：候选域为空 → LLM 无从选择，
    # 恒落第一个 pack。行为可用但配置有误，warning 留痕
    if not pack_domains:
        logger.warning(
            "route: multi-pack but pack_configs empty "
            "(configure(pack_configs=...) missing?), routing degrades to first pack"
        )
    entries = [
        f"- {name}: {(d.get('description') or '(无描述)')}"
        + (" [fallback]" if d.get("fallback") else "")
        for name, d in pack_domains.items()
        if name in _pack_routers and (not subset or name in subset)
    ]
    fallback = next((n for n, d in pack_domains.items()
                     if d.get("fallback") and n in _pack_routers
                     and (not subset or n in subset)),
                    "")

    # entries 拼接放表达式外：f-string 表达式内含反斜杠是 PEP 701（3.12+）特性，
    # 3.11 及以下会 SyntaxError 且报错位置隐蔽——保持 3.11 兼容
    entries_text = "\n".join(entries)
    prompt = (
        "你是领域路由器。判断用户消息属于哪个领域，只返回 JSON。\n\n"
        f"候选领域:\n{entries_text}\n\n"
        "规则：不确定或不属于任何领域时，选标注 [fallback] 的领域。\n"
        '输出格式: {"pack": "领域名"}'
    )
    parts = []
    if history:
        parts.extend(["## 对话历史", history, ""])
    parts.extend(["## 用户消息", user_input, "", "请输出 JSON。"])
    try:
        parsed = _llm_client.chat_json([
            {"role": "system", "content": prompt},
            {"role": "user", "content": "\n".join(parts)},
        ], conv_id=conv_id, stage="route_pack")
        name = parsed.get("pack") if isinstance(parsed, dict) else None
        # 子集声明时 LLM 只能选子集内的（候选 prompt 已过滤，此处兜底校验）
        if name in _pack_routers and (not subset or name in subset):
            logger.info(f"route: '{user_input[:30]}' -> pack '{name}'")
            return name
    except Exception as e:
        logger.warning(f"pack routing LLM failed: {e}")
    logger.info(f"route: fallback -> pack '{fallback}'")
    return fallback





def _tool_owner(name: str) -> str:
    owner = _registry.pack_for(name)
    if isinstance(owner, str) and owner:
        return owner
    # 兼容尚未登记归属的旧装配方,仅使用其明确的局部工具表。
    for pack, router in _pack_routers.items():
        registry = getattr(router, "_registry", None)
        if registry is not None and any(t.name == name for t in registry.all()):
            return pack
    return ""


def _tool_in_pack(name: str, pack: str) -> bool:
    return bool(pack) and _tool_owner(name) == pack


def _get_fallback_tool_name(packs: Optional[list] = None) -> str:
    """只使用插件明确声明的兜底,不依赖工具注册顺序。"""
    for pack, cfg in (_pack_configs or {}).items():
        if pack not in _pack_routers or (packs is not None and pack not in packs):
            continue
        domain = cfg.get("domain") or {}
        name = domain.get("fallback_tool")
        if name and _registry.get(name) and _tool_in_pack(name, pack):
            return name
    return ""
