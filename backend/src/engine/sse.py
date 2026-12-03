"""
SSE 流式推送模块。

本模块定义了 SSE（Server-Sent Events）的事件格式和线程安全管理器。

核心概念（Java 视角）：
  - SSE：单向 HTTP 长连接，服务器持续推送事件。类比 Spring MVC 的 SseEmitter。
  - StreamManager：线程安全的事件队列。LangGraph 的 graph.stream 在工作线程跑，
    但 SSE 的 async generator 在事件循环线程跑，两者通过 call_soon_threadsafe 桥接。
    类比 Java 的 BlockingQueue + 跨线程通信。

事件流转链路：
  graph.stream (工作线程)
    → nodes.py 的 emit() 收集到 sse_events 列表
    → stream.py 的 stream_graph 消费 sse_events
    → StreamManager.stage() / emit_result() 推入 asyncio.Queue
    → StreamManager.stream() (async generator) 逐个 yield 给客户端

所有 SSE 流由 engine/stream.py::stream_graph() 统一消费。
"""

import asyncio
import json
import logging
from typing import Any, AsyncGenerator, Dict, Optional

logger = logging.getLogger(__name__)

# 流结束哨兵对象——用 object() 保证不会和任何真实事件冲突
# 类比 Java 的特殊返回值标记（如 null 表示结束），但用哨兵更安全
_STREAM_END = object()


class SSEEvent:
    """单个 SSE 事件封装。

    SSE 标准格式（每条事件用两个换行分隔）：
        event: <事件类型>
        data: <JSON 数据>

    类比 Java 的 SSE 事件对象，但 Python 用 dataclass 式的简单封装。
    """

    def __init__(self, event: str, data: Dict[str, Any], seq: int = None):
        """初始化 SSE 事件。

        Args:
            event: 事件类型（stage/result/error/done/pipeline_definition/needsClarification）
            data: 事件数据字典，会被 JSON 序列化
            seq: 事件序号(可选)——非 None 时输出 SSE 标准 `id:` 行,
                 客户端断线重连可带 Last-Event-ID 头补齐错过的事件
        """
        self.seq = seq
        self.event = event
        self.data = data

    def to_sse(self) -> str:
        """格式化为 SSE 标准字符串。

        输出格式：`event: xxx\\ndata: {...}\\n\\n`（末尾两个换行是 SSE 规范要求的分隔符）。
        ensure_ascii=False 保留中文（否则会被转义成 \\uXXXX）。
        default=str 兜底处理不可 JSON 序列化的对象（如 datetime → str）。
        """
        if self.event == "__heartbeat__":
            # 心跳输出为 SSE 注释行（冒号开头，规范要求客户端忽略）——
            # 只为制造字节流动，不产生事件
            return ": ping\n\n"
        data_str = json.dumps(self.data, ensure_ascii=False, default=str)
        id_line = f"id: {self.seq}\n" if self.seq is not None else ""
        return f"event: {self.event}\n{id_line}data: {data_str}\n\n"


class StreamManager:
    """线程安全的 SSE 事件队列管理器。

    解决的核心问题：LangGraph 的 graph.stream() 在工作线程（通过 asyncio.to_thread）执行，
    而 FastAPI 的 SSE 响应（async generator）在事件循环线程执行。
    两个线程不能直接操作同一个 asyncio.Queue（非线程安全），
    必须通过 loop.call_soon_threadsafe() 把操作投递回事件循环线程。

    类比 Java：BlockingQueue 是线程安全的，但 Python 的 asyncio.Queue 不是。
    所以需要 call_soon_threadsafe 做跨线程投递。

    使用方式：
        # 事件循环线程创建
        manager = StreamManager(asyncio.get_event_loop())

        # 工作线程推送事件（线程安全）
        manager.stage("generate", "正在生成配置...")

        # 事件循环线程消费（async generator）
        async for chunk in manager.stream():
            yield chunk
    """

    def __init__(self, loop: asyncio.AbstractEventLoop):
        import itertools
        self._event_seq_gen = itertools.count()  # 原子自增(GIL 下线程安全)
        """初始化流管理器。

        Args:
            loop: 当前事件循环。工作线程通过它把事件投递回事件循环线程。
        """
        self._loop = loop
        self._queue: asyncio.Queue = asyncio.Queue()

    def _next_seq(self) -> int:
        """事件序号(itertools.count: next() 单字节码, GIL 下原子, 跨线程安全)。"""
        return next(self._event_seq_gen)

    def heartbeat(self):
        """推送 SSE 心跳（`: ping` 注释行，线程安全）。

        用途：LLM 长生成期间（可能 100s+ 无阶段事件）保持连接有字节流动——
        既防中间代理空闲断连，也让前端「空闲看门狗」能区分
        「活着但在生成」与「连接已死」（后者连续无字节 → 主动断开解锁）。
        注释行以冒号开头，SSE 规范要求客户端忽略，不影响事件解析。
        """
        self._loop.call_soon_threadsafe(
            self._queue.put_nowait, SSEEvent("__heartbeat__", {})
        )

    def answer_delta(self, text: str):
        """推送回答增量事件(线程安全,可从工作线程调用)。

        kg.answer 流式生成期间的打字机通道:每段增量一条事件,前端渐进
        渲染;最终 result 事件带完整答案整体替换——delta 只管展示快,
        权威数据仍走 result(前端渲染以 result 为准)。
        """
        self._loop.call_soon_threadsafe(
            self._queue.put_nowait, SSEEvent("answer_delta", {"delta": text}, seq=self._next_seq())
        )

    def conclusion_delta(self, payload: Dict[str, Any]):
        """推送结论卡增量事件(线程安全,可从工作线程调用)。

        强检/检测耗时/资质结论卡流式生成期间的打字机通道(与筑基侧
        6c196a9e 同源,2026-12-03):payload 是结构化字段事件 dict——
          {"field":"decision","value":...}          枚举字段完成(只发一次)
          {"field":"conclusion","delta":...}        结论文本增量
          {"field":"evidence_item","index":n,"item":{...}}  依据条目完成
          {"field":"suggestion","delta":...}        建议文本增量
        与 answer_delta 同款契约:delta 只管展示快,权威数据仍走 result
        (最终卡片以校验通过的结果整体替换)。
        """
        self._loop.call_soon_threadsafe(
            self._queue.put_nowait, SSEEvent("conclusion_delta", payload, seq=self._next_seq())
        )

    def stage(self, stage: str, message: str, **extra):
        """推送阶段进度事件（线程安全，可从工作线程调用）。

        这是传给工具执行的进度回调。工具每完成一步就调这个方法，
        前端实时显示管线进度（如"正在获取参考资料..."）。

        类比 Java 的进度监听器回调，但通过队列异步推送。

        Args:
            stage: 阶段标识（如 step_a/list_assets/step_b 等,由工具自定义）
            message: 给用户看的进度文案
            **extra: 额外数据（如 pipeline_step 序号）
        """
        data = {"stage": stage, "message": message, **extra}
        # ★ call_soon_threadsafe：把 put_nowait 操作投递到事件循环线程执行
        # 工作线程不能直接操作 asyncio.Queue（非线程安全），必须通过这个桥接
        self._loop.call_soon_threadsafe(
            self._queue.put_nowait, SSEEvent("stage", data, seq=self._next_seq())
        )

    def pipeline_definition(self, tool_name: str, steps: list):
        """推送管线定义事件（线程安全）。

        在 CompositeTool 执行第一步前发送，告诉前端这个工具有哪些步骤，
        前端可以渲染完整的进度条骨架（而不是一步步出现）。

        类比 Java 的 Workflow 定义，但动态推送给前端。

        Args:
            tool_name: 工具名（如 tool_a）
            steps: 步骤名列表（如 ["step_a", "step_b"]）
        """
        data = {"tool": tool_name, "steps": steps}
        self._loop.call_soon_threadsafe(
            self._queue.put_nowait, SSEEvent("pipeline_definition", data, seq=self._next_seq())
        )

    async def emit_result(self, data: Dict[str, Any]):
        """推送最终结果事件（只能在事件循环线程调用）。

        工具执行完成后，结果通过这个方法推送。data 格式取决于制品类型：
        - config 制品：{config, valid, validationErrors, summary, ...formatted}
        - data 制品：{artifactType: "data", data, summary, ...formatted}
        - 闲聊回复：{intent: "general", reply, summary}

        Args:
            data: 结果数据
        """
        await self._queue.put(SSEEvent("result", data, seq=self._next_seq()))

    async def emit_error(self, message: str, **extra):
        """推送错误事件（只能在事件循环线程调用）。

        Args:
            message: 错误信息（会给用户看到）
            **extra: 额外错误上下文
        """
        await self._queue.put(SSEEvent("error", {"error": message, **extra}, seq=self._next_seq()))

    async def emit_done(self):
        """推送完成事件并结束流。

        先发 done 事件告诉前端流程结束，再推入哨兵对象终止 stream() 循环。
        顺序很重要：必须先发 done 再发哨兵，否则前端收不到 done。
        """
        await self._queue.put(SSEEvent("done", {"status": "done"}, seq=self._next_seq()))
        await self._queue.put(_STREAM_END)  # 哨兵终止 stream 循环

    async def stream(self) -> AsyncGenerator[str, None]:
        """SSE 事件流 async generator。

        FastAPI 的 StreamingResponse 消费这个 generator，逐个 yield SSE 字符串。

        30 秒超时机制：如果 30 秒内没有事件，发一个 keepalive 注释（`: keepalive\\n\\n`）
        保持连接不被代理/浏览器断开。SSE 注释以 `:` 开头，客户端会忽略。

        遇到哨兵 _STREAM_END 时终止流。

        Yields:
            SSE 格式字符串
        """
        while True:
            try:
                # 30 秒超时——LLM 调用可能很慢，用 keepalive 保活
                item = await asyncio.wait_for(self._queue.get(), timeout=30.0)
            except asyncio.TimeoutError:
                # 超时发 keepalive 注释，保持连接（SSE 注释以 : 开头，客户端忽略）
                yield ": keepalive\n\n"
                continue
            if item is _STREAM_END:
                # 收到哨兵，流结束
                break
            yield item.to_sse()
