"""
LLM 客户端模块。

同步的 OpenAI 兼容客户端。所有方法都是同步的（SYNC），
因为 LangGraph 节点函数是同步的，直接调用不走 async。

核心设计（Java 视角）：
  - 同步客户端：类比 Java 的 OkHttp 同步调用（client.newCall(request).execute()）
  - OpenAI 兼容：支持 OpenAI / Qwen / 本地 LM Studio 等所有兼容 OpenAI API 的服务
  - reasoning_content 回退：Qwen3 推理模型把输出放在 reasoning_content 字段而非 content

Qwen3 推理模型处理：
  Qwen3 等推理模型会先"思考"（reasoning），思考内容放在 reasoning_content 字段。
  当 content 为空且 finish_reason='length'（输出被截断）时，
  实际输出在 reasoning_content 里，需要回退读取。

LLM 调用日志：
  每次 LLM 调用自动持久化到 PG 的 call_logs 表（call_type='llm'），
  含请求参数、响应摘要、耗时、状态码，方便调试和监控。
  类比 Java 的 AOP 日志切面，但是手动埋点。
"""

import json
import logging

from sdk.observability import CALL_TYPE_LLM
import os
import re
import time
from typing import Any, Dict, List, Optional

# 会话上下文:日志层读线程绑定的 conv_id 兜底(call_context 无任何依赖,无循环)
from sdk.call_context import current_conversation_id, current_pack_name

import httpx
from openai import OpenAI
from pydantic import BaseModel


_RE_MOBILE = __import__("re").compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")
_RE_IDCARD = __import__("re").compile(r"(?<![0-9Xx])(\d{17}[0-9Xx])(?![0-9Xx])")
_RE_USCC = __import__("re").compile(
    r"(?<![0-9A-Z])([0-9A-HJ-NPQRTUWXY]{2}\d{6}[0-9A-HJ-NPQRTUWXY]{10})(?![0-9A-Z])")


def _mask(text: str, keep_head: int = 3, keep_tail: int = 2) -> str:
    if len(text) <= keep_head + keep_tail:
        return "*" * len(text)
    return (text[:keep_head] + "*" * (len(text) - keep_head - keep_tail)
            + text[-keep_tail:])


def _idcard_checksum_ok(idcard: str) -> bool:
    """GB 11643 校验位验证——18 位数字串很多是单号,只脱真身份证。"""
    if len(idcard) != 18:
        return False
    try:
        body = [int(c) for c in idcard[:17]]
    except ValueError:
        return False
    weights = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]
    check = "10X98765432"[sum(w * n for w, n in zip(weights, body)) % 11]
    return check == idcard[-1].upper()


def redact_pii(text: str) -> str:
    """高置信 PII 脱敏(手机/身份证[校验位验证]/统一社会信用代码)。

    设计 7.3:脱敏先于 call_logs 记录;LLM_LOG_PII_REDACT=0 可关(调试
    用,默认开)。姓名等无法高置信识别的类别不做正则硬脱(误伤正文
    比漏脱更伤),由业务审核后按清单补充。
    """
    if not text:
        return text

    def _mob(m):
        return _mask(m.group(1))

    def _idc(m):
        t = m.group(1)
        return _mask(t) if _idcard_checksum_ok(t) else t

    def _uscc(m):
        t = m.group(1)
        # 保守判别:至少 2 个大写字母才按信用代码脱——纯数字+尾缀 X 的
        # 单号不误伤(GB 32100 校验位算法未实现,宁漏勿误;业务审核后
        # 可换成精确校验)
        import re as _re
        return _mask(t) if len(_re.findall(r"[A-Z]", t)) >= 2 else t
    text = _RE_MOBILE.sub(_mob, text)
    text = _RE_IDCARD.sub(_idc, text)
    text = _RE_USCC.sub(_uscc, text)
    return text


def _redact_for_log(text: str) -> str:
    """落库前统一口径:开关开 → redact_pii。"""
    import os as _os
    if _os.getenv("LLM_LOG_PII_REDACT", "1").strip().lower() in (
            "0", "false", "no", "off"):
        return text
    return redact_pii(text)


def _sanitize_messages_for_log(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """messages 落库前的统一处理:图片占位 + PII 脱敏(先于 call_logs)。"""
    out = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, str):
            out.append({**m, "content": _redact_for_log(c)})
        elif isinstance(c, list):
            # 多模态:图片转占位符,文本段脱敏
            parts = []
            for part in c:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    url = ((part.get("image_url") or {}).get("url") or "")
                    parts.append({"type": "image_url", "image_url": {
                        "url": f"<image data omitted: {len(url)} chars>"}})
                elif isinstance(part, dict) and isinstance(part.get("text"), str):
                    parts.append({**part, "text": _redact_for_log(part["text"])})
                else:
                    parts.append(part)
            out.append({**m, "content": parts})
        else:
            out.append(m)
    return out


logger = logging.getLogger(__name__)

# 全局限速器(RPM/TPM 令牌桶 + 429 退避):所有 LLM 调用唯一出口处收敛
from llm.rate_limit import (  # noqa: E402
    estimate_tokens, get_rate_limiter, is_rate_limit_error,
)
# 平台嵌入缓存键(P1#8 T2:embeddings 出站前查,命中零出站)
from llm.embed_cache import EmbedCache, embed_cache_key  # noqa: E402


# ── chat 结果缓存 stage 白名单(2026-11 降频) ─────────────────────────
# 只缓存 temperature=0 的确定性小任务:同 prompt 必得同结论,缓存零风险。
# 大生成(conclude/answer/generate_sql/compress 等)不入列——同问题在
# 不同上下文应产出新答案,缓存会错层。LLM_CACHE_ENABLED=0 整体禁用
# (逃生门,默认开)。
_CHAT_CACHE_STAGES = frozenset({
    "route_pack", "route_tool", "conversation_title",
    "assistant.select", "assistant.extract",
    "kg.query", "kg.sufficiency",
    "chatbi.retrieve.refine", "chatbi.think", "chatbi.chart",
    "web_search.query",  # 搜索词规划(temp=0 确定性,复访零调用)
})

# json_object 模式的强制 JSON system 指令(chat_json 追加;流式结构化
# 输出如强检结论卡打字机同款复用,保证两条路模型行为一致)。原内联于
# chat_json,提常量供流式路共享——两处文案必须同步,抽常量防漂移。
# (与筑基侧 6c196a9e 同源)
JSON_ONLY_SYSTEM = (
    "重要：你必须只输出有效的 JSON，不要输出任何其他内容。"
    "不要输出思考过程、解释或 markdown 代码块。直接输出 JSON。"
)


def _stage_cacheable(stage: Optional[str]) -> bool:
    """该 stage 的 chat 结果是否可缓存(白名单 + 全局开关)。"""
    if os.getenv("LLM_CACHE_ENABLED", "1").strip().lower() in (
            "0", "false", "no", "off"):
        return False
    return stage in _CHAT_CACHE_STAGES


class LLMConfig(BaseModel):
    """LLM 调用配置;端点由供应商 DB 解析,也可显式注入配置。

    关键配置项：
        base_url: LLM API 地址（OpenAI/Qwen/本地 LM Studio）
        model: 模型名（如 qwen3-32b）
        temperature: 采样温度（0.1 = 偏确定性，意图识别/生成配置用低温度）
        max_tokens: 最大输出 token 数（200000 给推理模型足够的思考空间）
        timeout: 请求超时秒数（本地模型可能很慢，300 秒兜底）
    """
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    temperature: float = 0.1
    max_tokens: int = 200000  # 推理模型需要大的 token 空间
    timeout: int = 300       # 本地模型推理慢，超时给足


class LLMClient:
    """同步的 OpenAI 兼容 LLM 客户端。

    所有方法同步（非 async），因为 LangGraph 节点是同步函数。
    如果在 async 上下文调用，需要用 asyncio.to_thread 包装。

    使用方式：
        client = LLMClient(config)
        # 纯文本对话
        reply = client.chat(messages)
        # JSON 格式对话（意图识别/字段解析等需要结构化输出的场景）
        result = client.chat_json(messages)
    """

    async def probe(self) -> tuple[str, str]:
        """LLM 供应商连通性探活(P1-4: 探测逻辑归 client 单一实现)。

        Returns: (status, detail)。status ∈ ok/fail/unconfigured。
        探测对象 =「模型供应商」页当前生效的主端点(DB 唯一事实源,
        未配置即报 unconfigured 引导去配置);GET {base}/models
        (3s 超时)——插件健康面板/依赖检测复用,不再各自手拼 HTTP。
        """
        endpoint_cfg = self._resolve_endpoint()
        if endpoint_cfg is None:
            return ("unconfigured",
                    "供应商页未配置主端点——请在管理端「插件管理 → "
                    "模型供应商」维护")
        cfg = endpoint_cfg[0]
        base = (getattr(cfg, "base_url", "") or "").strip()
        api_key = getattr(cfg, "api_key", "") or ""
        model = (getattr(cfg, "model", "") or "").strip()
        detail = f"model={model}"
        if not base:
            return "unconfigured", "供应商页主端点缺 base_url"
        try:
            import httpx
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            async with httpx.AsyncClient(timeout=3.0) as ac:
                r = await ac.get(f"{base.rstrip('/')}/models", headers=headers)
            status = "ok" if r.status_code < 400 else "fail"
            return status, f"{detail} · /models HTTP {r.status_code}"
        except Exception as e:
            return "fail", f"{detail} · 探针失败: {str(e)[:120]}"

    @property
    def chat_model(self) -> str:
        """当前生效的主对话模型;未配置返回空,不创建 SDK 或发起网络请求。"""
        endpoint_cfg = self._resolve_endpoint()
        return endpoint_cfg[0].model if endpoint_cfg else ""

    @property
    def embed_model(self) -> str:
        """实际嵌入模型名,供向量索引指纹与一致性校验使用。"""
        from sdk.embedding import embed_model as _embed_model
        return _embed_model()

    @staticmethod
    def _thinking_off_kwargs(model: str) -> Dict[str, Any]:
        """qwen3 系模型默认关思考模式(dashscope extra_body)。

        根因实证(2026-10-17 99.22):qwen3.8-max 开思考时,KG 抽取类
        结构化任务实测 224s(avg)/889s(max)——思考几分钟,产物仍是
        同一份实体 JSON;非流式下 LLM_TIMEOUT 是总时长上限,300s 掐
        死长生成(SDK 重试 2 次=901s,call_logs 实锤),任务层零容错
        全量超时,导入卡死。关思考后同款请求 6.0s 完成、输出完好。

        口径:定死对 qwen3 前缀模型关思考(与 dim 定死同裁决风格,
        不加 env 开关);非 qwen3 模型不传该参数——extra_body 是
        dashscope 方言,发给其他提供商会 400。
        """
        name = (model or "").lower()
        if "qwen3" in name:
            return {"extra_body": {"enable_thinking": False}}
        return {}

    def __init__(self, config: Optional[LLMConfig] = None, conversation_store=None):
        """初始化 LLM 客户端。

        Args:
            config: 显式配置;为 None 时只加载温度/超时等非端点参数
            conversation_store: 会话存储，用于持久化 LLM 调用日志
        """
        if config is None:
            config = LLMConfig(
                temperature=float(os.getenv("LLM_TEMPERATURE", "0.1")),
                max_tokens=int(os.getenv("LLM_MAX_TOKENS", "200000")),
                timeout=int(os.getenv("LLM_TIMEOUT", "300")),
            )

        self.config = config  # 保存配置实例，后续方法读 model/temperature 等
        self._conversation_store = conversation_store  # 可选的日志存储，None 时跳过日志

        # 完整 prompt 入库开关(LLM_LOG_FULL,默认开):管理端全链路追溯的核心。
        # 开=call_logs 记录完整 messages(图片转占位符)与完整响应;
        # 关=退回旧行为(仅条数/字符量 + 响应截断 500 字,隐私/体积优先)。
        self._log_full = os.getenv("LLM_LOG_FULL", "1").strip().lower() not in (
            "0", "false", "no", "off",
        )

        # 平台嵌入缓存(LRU+TTL 24h,P1#8):embeddings 出站前查——
        # 重复文本零出站(检索链路同 query 反复编码是主收益场景)。
        # 容量 EMBED_CACHE_MAX 可调(默认 4096 条;单条约数 KB 向量,
        # 上限内存占用 ~几十 MB 量级,TTL 到期惰性淘汰)
        self._embed_cache = EmbedCache(
            max_entries=int(os.getenv("EMBED_CACHE_MAX", "4096")))

        # chat 结果缓存(P1#8 T3):独立实例,与嵌入缓存互不挤占,
        # 参数同款(LRU 上限同源 EMBED_CACHE_MAX,TTL 24h)。
        # 默认关(chat 混用途缓存错层风险,LLM_CACHE_ENABLED 显式开启)
        self._chat_cache = EmbedCache(
            max_entries=int(os.getenv("EMBED_CACHE_MAX", "4096")))

        # 显式端点保留 self.client 契约;默认实例不构造空端点 SDK。
        # DB 端点在真正调用时经 _client_for 按需创建并复用连接池。
        self.client = None
        self._endpoint_clients: Dict[Any, Any] = {}
        if config.base_url.strip():
            self.client = self._client_for(config)

        logger.info(
            "LLM client: explicit_endpoint=%s, max_tokens=%s",
            bool(config.base_url), config.max_tokens)

    # ── 主备切换(C8)────────────────────────────────────────────

    @staticmethod
    def _ep_key(cfg: "LLMConfig") -> tuple:
        # getattr 兜底:测试替身常以 SimpleNamespace 模拟配置,未必带全字段
        return (cfg.base_url, cfg.api_key or "", getattr(cfg, "timeout", None))

    def _client_for(self, cfg: "LLMConfig"):
        """按端点配置取缓存的 OpenAI 客户端(没有则同款参数现建)。

        显式端点复用构造器的 self.client(含保活参数与测试
        替身);缓存字典惰性初始化(测试常用 __new__ 造裸对象)。
        """
        default = getattr(self, "client", None)
        base_cfg = getattr(self, "config", None)
        if (default is not None and base_cfg is not None
                and self._ep_key(cfg) == self._ep_key(base_cfg)):
            return default
        cache = getattr(self, "_endpoint_clients", None)
        if cache is None:
            cache = {}
            self._endpoint_clients = cache
        key = self._ep_key(cfg)
        client = cache.get(key)
        if client is not None:
            return client
        import httpx as _httpx
        client = OpenAI(
            base_url=cfg.base_url,
            api_key=cfg.api_key or "placeholder-key",
            timeout=getattr(cfg, "timeout", 300),
            max_retries=int(os.getenv("LLM_MAX_RETRIES", "2")),
            http_client=_httpx.Client(
                timeout=getattr(cfg, "timeout", 300),
                limits=_httpx.Limits(
                    max_connections=20, max_keepalive_connections=4,
                    keepalive_expiry=30.0),
                transport=_httpx.HTTPTransport(retries=1),
            ),
        )
        cache[key] = client
        return client

    @staticmethod
    def _cfg_with(base: "LLMConfig", **updates) -> "LLMConfig":
        """端点配置派生:pydantic 走 model_copy;测试替身(普通类,
        如 __new__ 构造的裸客户端)退化为 SimpleNamespace 重建——
        链解析对配置对象不做 pydantic 假设。"""
        if hasattr(base, "model_copy"):
            return base.model_copy(update=updates)
        from types import SimpleNamespace
        fields = {k: getattr(base, k, None) for k in (
            "base_url", "api_key", "model", "temperature",
            "max_tokens", "timeout")}
        fields.update(updates)
        return SimpleNamespace(**fields)  # type: ignore[return-value]

    def _resolve_endpoint(self):
        """当前生效端点(DB「模型供应商」唯一来源,单端点无备用)。

        返回 (LLMConfig, price_in, price_out) 或 None(未配置——调用方
        前置闸报错引导去配置页)。刻意不回退 .env:供应商页是唯一维护
        入口,env 只管温度/超时等非端点参数(两套事实源并存=「先 env
        后 DB」的排查复杂度,用户明确裁决去掉)。备用供应商已按用户
        裁决删除:LLM 出问题直接抛异常,不做端点切换。
        """
        try:
            from services.llm_providers import resolve_active
            active = resolve_active()
        except Exception:  # noqa: BLE001
            active = {}
        provider = active.get("primary")
        if not provider:
            return None
        for field in ("base_url", "model"):
            if not (provider.get(field) or "").strip():
                raise RuntimeError(
                    f"LLM 供应商 primary 缺少 {field}:"
                    "请在管理端「插件管理 → 模型供应商」补全配置")
        return (self._cfg_with(self.config,
            base_url=(provider.get("base_url") or "").strip(),
            api_key=provider.get("api_key") or "",
            model=(provider.get("model") or "").strip(),
        ), provider.get("price_in"), provider.get("price_out"))

    # 网关 max_tokens 上限自描述(如 dashscope: Range of max_tokens
    # should be [1, 131072])——400 时解析上限截参重试,不硬编码网关差异
    _MAX_TOKENS_RANGE_RE = re.compile(
        r"max_tokens[^\[]{0,40}\[\s*(\d+)\s*,\s*(\d+)\s*\]")

    def _retry_with_clamped_max_tokens(self, client, error: Exception,
                                       create_kwargs: dict):
        """400 且错误文案带 max_tokens 合法区间:截到上限同端点重试一次。

        成功返回 (response, 新 kwargs);不适用/重试仍失败返回 None
        (沿用原 400 走既有失败处理——参数类错误直接上抛)。
        背景:构造器默认 max_tokens=200000 给足推理模型,但网关各异
        (996code/qwen3.7 上限 131072),首个真实调用才发现——线上
        dry-run 500 实证(3.110)。
        """
        try:
            m = self._MAX_TOKENS_RANGE_RE.search(str(error))
            if not m:
                return None
            upper = int(m.group(2))
            current = int(create_kwargs.get("max_tokens") or 0)
            if upper <= 0 or upper >= current:
                return None
            kwargs2 = {**create_kwargs, "max_tokens": upper}
            response = client.chat.completions.create(**kwargs2)
            logger.warning(
                "max_tokens=%d 超网关上限(合法区间 [%s, %d]),已截到 %d "
                "重试成功——后续同端点调用沿用截断值仅本次生效",
                current, m.group(1), upper, upper)
            return response, kwargs2
        except Exception:  # noqa: BLE001
            return None

    def _completion(self, create_kwargs: dict, conv_id, stage, fail_payload):
        """chat.completions.create(单端点;失败留痕后原样上抛)。

        成功返回 (response, provider_meta);provider_meta 含 role/成本,
        供调用方并入调用日志。备用供应商已删除(用户裁决:LLM 出问题
        直接抛异常)——本方法不再有端点切换,只保留未配置前置闸、
        max_tokens 上限自适应与失败留痕。
        """
        endpoint_cfg = self._resolve_endpoint()
        # 未配置前置闸(唯一出站口,chat/chat_json 全覆盖):DB 供应商页
        # 没配主端点 = None——给用户可行动的报错(去哪配),不让
        # OpenAI SDK 的 "Connection error" / "api_key client" 之类
        # 晦涩错误漏到对话层
        if endpoint_cfg is None or not (getattr(endpoint_cfg[0], "base_url", "") or "").strip():
            raise RuntimeError(
                "LLM 供应商未配置:请在管理端「插件管理 → 模型供应商」"
                "维护主端点(base_url/api_key/model)并保存,保存即热生效;"
                "配置完成前的对话与抽取请求无法处理。")
        cfg, price_in, price_out = endpoint_cfg
        for field in ("base_url", "model"):
            if not (getattr(cfg, field, "") or "").strip():
                raise RuntimeError(
                    f"LLM 供应商 primary 缺少 {field}:"
                    "请在管理端「插件管理 → 模型供应商」补全配置")
        client = self._client_for(cfg)
        endpoint = f"{cfg.base_url}/chat/completions"
        # 模型未显式传参时按端点解析(供应商页配置)
        create_kwargs = {**create_kwargs,
                         "model": create_kwargs.get("model") or cfg.model}
        # qwen3 关思考随最终模型判定(调用方基于显式传参的预注入与此处
        # 幂等——同值覆盖无害)
        create_kwargs.update(self._thinking_off_kwargs(
            create_kwargs.get("model")))
        try:
            response = client.chat.completions.create(**create_kwargs)
        except Exception as e:  # noqa: BLE001
            # 网关 max_tokens 上限自适应:400 带合法区间时截参重试一次
            clamped = self._retry_with_clamped_max_tokens(
                client, e, create_kwargs)
            if clamped is not None:
                response, create_kwargs = clamped
            else:
                if is_rate_limit_error(e):
                    get_rate_limiter().on_rate_limited()
                # 失败留痕(role+实际模型标注)后原样上抛——无备用可切
                self._log_call(
                    endpoint=endpoint,
                    request_data={**(fail_payload() if callable(fail_payload) else {}),
                                  "provider": "primary",
                                  "model": create_kwargs.get("model")},
                    response_data=None,
                    status_code=429 if is_rate_limit_error(e) else 500,
                    duration_ms=0,
                    error_message=str(e),
                    conv_id=conv_id, stage=stage)
                try:
                    e._llm_logged = True  # 已在上方留痕,外层 except 勿重复记
                except AttributeError:
                    pass
                raise
        usage = response.usage.model_dump() if response.usage else None
        cost_yuan = None
        if usage and (price_in or price_out):
            cost_yuan = round(
                (usage.get("prompt_tokens", 0) * (price_in or 0)
                 + usage.get("completion_tokens", 0) * (price_out or 0))
                / 1000.0, 6)
        # 实际发出的模型(显式传参或角色解析)入 meta——成功日志据此
        # 记录真实模型(request_data 快照在解析前构造,可能仍是 None)
        meta = {"provider": "primary",
                "model": create_kwargs.get("model")}
        if cost_yuan is not None:
            meta["costYuan"] = cost_yuan
        return response, {"endpoint": endpoint, "role": "primary", "meta": meta}

    def close(self):
        """关闭底层客户端（OpenAI SDK + rerank httpx，释放连接池与 socket）。

        由应用生命周期调用（main.lifespan 关闭段），与 upstream.close() /
        checkpointer 连接关闭同一收口思路——SDK 客户端不显式关闭时，
        连接池里的 socket 要等 GC 才释放。关闭失败只记 warning，
        不阻断其余组件的清理（@PreDestroy 链式调用不应互相影响）。
        """
        clients = list(getattr(self, "_endpoint_clients", {}).values())
        default = getattr(self, "client", None)
        if default is not None:
            clients.append(default)
        closed = set()
        for client in clients:
            if id(client) in closed:
                continue
            closed.add(id(client))
            try:
                client.close()
            except Exception as e:
                logger.warning(f"Failed to close LLM client: {e}")
        rerank_client = getattr(self, "_rerank_client", None)
        if rerank_client is not None:
            try:
                rerank_client.close()
            except Exception as e:
                logger.warning(f"Failed to close rerank client: {e}")

    def _log_call(
        self,
        endpoint: str,
        request_data: Optional[Dict] = None,
        response_data: Optional[Dict] = None,
        status_code: Optional[int] = None,
        duration_ms: Optional[int] = None,
        error_message: Optional[str] = None,
        conv_id: Optional[str] = None,
        stage: Optional[str] = None,
    ):
        """持久化 LLM 调用日志到数据库 call_logs 表。

        类比 Java 的 AOP 日志切面——每次 LLM 调用自动记录，
        含请求/响应/耗时/状态码，方便调试和性能监控。
        日志保存失败不影响主流程（只 warning 不抛异常）。

        stage 是调用环节标签（route_pack/route_tool/generate 等），
        合并进 request_data 落库——管理端链路追踪据此区分"这次 LLM
        调用是在做意图路由还是配置生成"，无需改 call_logs 表结构。
        """
        if not self._conversation_store:
            return
        if not conv_id:
            # 线程绑定的会话上下文兜底(stream.py 在 graph 工作线程绑定):
            # 调用方忘传 conv_id 时日志仍能关联会话,链路不断
            conv_id = current_conversation_id()
        try:
            if stage:
                request_data = {**(request_data or {}), "stage": stage}
            self._conversation_store.save_call_log(
                call_type=CALL_TYPE_LLM,
                endpoint=endpoint,
                request_data=request_data,
                response_data=response_data,
                status_code=status_code,
                duration_ms=duration_ms,
                error_message=error_message,
                conv_id=conv_id,
                pack_name=current_pack_name(),
            )
        except Exception as e:
            logger.warning(f"Failed to save LLM call log: {e}")

    def chat(
        self,
        messages: List[Dict[str, Any]],
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        conv_id: Optional[str] = None,
        stage: Optional[str] = None,
        model: Optional[str] = None,
    ) -> str:
        """发送对话请求，返回纯文本响应（同步）。

        核心逻辑：
        1. 调 OpenAI 兼容 API 的 chat/completions
        2. 处理 Qwen3 推理模型：content 为空时回退读 reasoning_content
        3. 自动记录调用日志（请求/响应/耗时）

        Qwen3 reasoning_content 回退机制：
        推理模型会先思考（reasoning），思考内容放 reasoning_content。
        当 content 为空（finish_reason='length' 输出被截断）时，
        实际输出在 reasoning_content，需要回退读取。

        Args:
            messages: 消息列表 [{role, content}, ...]
            temperature: 采样温度，None 用配置默认值（0.1）
            max_tokens: 最大输出 token，None 用配置默认值（200000）
            conv_id: 会话 ID（用于日志关联）
            model: 模型名覆盖，None 用配置默认值。批量任务(如知识图谱
                抽取)可用更快/更便宜的模型，对话链路不受影响

        Returns:
            LLM 响应文本
        """
        start_time = time.time()  # 计时起点，用于算 duration_ms
        endpoint = f"{self.config.base_url}/chat/completions"
        # chat 结果缓存(2026-11 降频改造):按 stage 白名单启用——只缓存
        # temperature=0 的确定性小任务(路由/抽取/判定类),大生成
        # (conclude/answer/generate_sql 等)永不缓存(同问题不同上下文
        # 应产出新答案)。LLM_CACHE_ENABLED=0 可整体禁用(逃生门)。
        # 命中条件仍是全同参数(messages 逐项 role/content + model 覆盖 +
        # temperature + max_tokens),查在限速 acquire 之前:命中零出站,
        # 不占 RPM/TPM 配额。多模态 content(list)的 sig 构造可能失败——
        # 失败跳过缓存,不阻断主链路(裁决:缓存是增强项,主链路永远直通)。
        cache_key = None
        if _stage_cacheable(stage) and messages:
            try:
                sig = json.dumps([[m.get("role"), m.get("content")]
                                  for m in messages], ensure_ascii=False)
                endpoint_cfg = self._resolve_endpoint()
                # DB 热切/停用立即影响缓存,不以构造期 config.model 代替。
                provider_key = json.dumps([
                    endpoint_cfg[0].base_url, endpoint_cfg[0].api_key,
                    endpoint_cfg[0].model]
                    if endpoint_cfg else [], ensure_ascii=False)
                cache_key = embed_cache_key(
                    provider_key,
                    "chat|model{}|t{}|m{}".format(
                        model or "",
                        self.config.temperature if temperature is None
                        else temperature,
                        # max_tokens 入键:截断口径不同的回复不得互相复用
                        # (显式传参优先,缺省取配置——与 chat() 出站一致)
                        self.config.max_tokens if max_tokens is None
                        else max_tokens),
                    [sig])
            except (TypeError, ValueError):
                # content 含不可序列化对象:放弃本次缓存,走原链路
                cache_key = None
            if cache_key is not None:
                hit = self._chat_cache.get(cache_key)
                if hit is not None:
                    # 命中:零出站零等待——duration=0,单独记 cache 日志
                    # (未命中路径仍走下方原观测,duration 真实)
                    self._log_call(
                        endpoint="chat:cache",
                        request_data={
                            "stage": stage, "cache_hit": True,
                            "count": len(messages)},
                        response_data={}, status_code=None, duration_ms=0,
                        conv_id=conv_id)
                    return hit
        # 全局限速:RPM/TPM 配额等待(未配置限额时零开销直通)。
        # 多模态 content(list)不计入估算——只按文本部分粗估已够防撞限额
        _est = estimate_tokens("".join(
            m.get("content") if isinstance(m.get("content"), str) else ""
            for m in messages)) + 200
        _rate_wait = get_rate_limiter().acquire(_est)
        # 单次调用级模型覆盖(None = 配置默认)
        # 未显式指定时留 None:由 _completion 按端点解析模型
        # (供应商页配置,缺模型直接报错)
        use_model = model or None
        # 构造请求参数快照（用于日志）：参数为 None 时回落到配置默认值
        # 类比 Java：Optional.ofNullable(temperature).orElse(config.temperature)
        request_data = {
            "model": use_model,
            "messages": messages,
            "temperature": self.config.temperature if temperature is None else temperature,
            "max_tokens": self.config.max_tokens if max_tokens is None else max_tokens,
        }

        try:
            # 调 OpenAI 兼容 API(DB 供应商配置唯一来源,单端点直调)
            def _fail_payload():
                return {
                    "messages_count": len(messages),
                    "messages_chars": sum(len(m.get("content") or "") for m in messages),
                    **{k: v for k, v in request_data.items() if k != "messages"},
                    **({"messages": _sanitize_messages_for_log(messages)} if self._log_full else {}),
                }
            response, _pv = self._completion(
                {
                    "model": use_model,
                    "messages": messages,
                    "temperature": self.config.temperature if temperature is None else temperature,
                    "max_tokens": self.config.max_tokens if max_tokens is None else max_tokens,
                    **self._thinking_off_kwargs(use_model),
                },
                conv_id=conv_id, stage=stage, fail_payload=_fail_payload,
            )

            # choices[0]：取第一个候选回复（n=1 时只有一个），类比 Java response.getChoices().get(0)
            choice = response.choices[0]
            message = choice.message  # 消息对象，含 content / reasoning_content 等字段

            content = message.content  # 正常输出在这里

            # Fallback for reasoning models (Qwen3): when content is empty
            # and finish_reason is 'length', the output is in reasoning_content
            # 中文说明：Qwen3 推理模型把思考过程放 reasoning_content，content 可能为空
            if not content:
                # getattr 安全取属性：若 message 无 reasoning_content 字段则返回 None
                # 类比 Java 反射 field.get() + null 判断
                rc = getattr(message, "reasoning_content", None)
                if rc:
                    # 命中回退：content 空 + reasoning_content 有值，
                    # 通常是 finish_reason='length'（token 用完，思考没收住）
                    logger.warning(
                        f"content empty (finish_reason={choice.finish_reason}), "
                        f"using reasoning_content fallback"
                    )
                    content = rc

            result = content or ""  # 兜底空串，避免 None 传给调用方

            # 成功即清 429 退避闸门;带真实 usage 时顺带校准 TPM 估算系数
            # (换模型后系数自动收敛,TPM 无需手动留余量)
            get_rate_limiter().on_success(
                usage=response.usage.model_dump() if response.usage else None,
                est_tokens=_est)
            # 记录成功日志
            duration_ms = int((time.time() - start_time) * 1000)
            response_data = {
                # 完整入库开关:开=完整内容(全链路追溯);关=截断 500 字(旧默认)
                "content": _redact_for_log(result) if self._log_full else _redact_for_log(result[:500]),
                "finish_reason": choice.finish_reason,  # stop=正常结束, length=截断
                # model_dump() 是 Pydantic 转 dict，类比 Jackson 序列化对象为 Map
                "usage": response.usage.model_dump() if response.usage else None,  # token 用量
                # 限速等待耗时(观测:调用慢是限流排队还是模型本身)
                **({"rateLimitWaitMs": int(_rate_wait * 1000)} if _rate_wait > 0.5 else {}),
            }
            # prompt 总字符数（体积指标）：慢调用排查一眼定位是不是大 prompt
            messages_chars = sum(
                len(m.get("content") or "") for m in messages
            )
            self._log_call(
                endpoint=_pv["endpoint"],
                # LLM_LOG_FULL=1(默认):完整 messages 入库(图片转占位符)——
                # 管理端链路视图可直接回放当时的 prompt;关闭时只记数量/体积。
                # meta 放最后:model/provider 等以实际发送为准(request_data
                # 快照里的 model 在端点解析前构造,未显式指定时是 None)
                request_data={
                    "messages_count": len(messages),
                    "messages_chars": messages_chars,
                    **{k: v for k, v in request_data.items() if k != "messages"},
                    **({"messages": _sanitize_messages_for_log(messages)} if self._log_full else {}),
                    **_pv["meta"],
                },
                response_data=response_data,
                status_code=200,
                duration_ms=duration_ms,
                conv_id=conv_id,
                stage=stage,
            )

            # 成功才回填 chat 缓存(异常/失败路径不缓存坏值);
            # 未开启或 sig 构造失败时 cache_key=None,这里天然跳过
            if cache_key is not None:
                self._chat_cache.put(cache_key, result)

            return result

        except Exception as e:
            if is_rate_limit_error(e) and not getattr(e, "_llm_logged", False):
                # 429 限流:登记全局退避窗口(后续所有 LLM 调用统一等待),
                # 错误标记 rate_limit 供上层区分(不算业务失败,不烧熔断)。
                # 主备链 helper 已登记过的不重复(窗口不叠加)
                get_rate_limiter().on_rate_limited()
            # 记录失败日志(完整模式下带上 prompt——失败排查最需要的就是当时发了什么);
            # 主备切换 helper 已逐次留痕的失败(provider 标注)不在此重复记
            if not getattr(e, "_llm_logged", False):
                duration_ms = int((time.time() - start_time) * 1000)
                self._log_call(
                    endpoint=endpoint,
                    request_data={
                        "messages_count": len(messages),
                        "messages_chars": sum(len(m.get("content") or "") for m in messages),
                        **{k: v for k, v in request_data.items() if k != "messages"},
                        **({"messages": _sanitize_messages_for_log(messages)} if self._log_full else {}),
                    },
                    status_code=429 if is_rate_limit_error(e) else 500,
                    duration_ms=duration_ms,
                    error_message=str(e),
                    conv_id=conv_id,
                    stage=stage,
                )
            logger.error(f"LLM chat failed: {e}")
            raise  # 重新抛出，让上层决定降级策略（不在此吞异常）

    def chat_stream(
        self,
        messages: List[Dict[str, Any]],
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        conv_id: Optional[str] = None,
        stage: Optional[str] = None,
        model: Optional[str] = None,
        response_format: Optional[Dict[str, Any]] = None,
    ):
        """流式对话请求：生成器逐段 yield 文本增量（打字机效果）。

        与 chat() 同款限速/调用日志（单端点直调，本仓无备用链），差异：
        - 不走 chat 缓存——流式调用方是生成类大输出（kg.answer 本就
          永不在缓存白名单），缓存语义不成立；
        - usage 取流末 chunk（stream_options.include_usage；网关不支持
          时 usage=None，日志如实记 None）；
        - 流中途失败不上抛重试（已 yield 的增量无法撤回）——直接上抛，
          调用方（retrieval._answer_llm）降级回同步 chat()（同步路自带
          钳制/429 处理）。

        Qwen3 推理模型：thinking_off 参数与 chat() 同款注入；若极端
        情况下 content 全空而 reasoning_content 有值（finish=length
        思考没收住），增量已无法重放——yield 空、由调用方降级同步重取。

        - response_format（与筑基侧 6c196a9e 同源,2026-12-03）：可传
          {"type": "json_object"} 流式请求结构化输出（强检结论卡打字机
          用）。create 阶段网关报 response_format/json_object 不支持时，
          同端点去参重试一次——与 stream_options 去参重试同款思路；
          纯文本流产出仍能靠调用方末尾的 JSON 提取兜底。
        """
        start_time = time.time()
        temp = self.config.temperature if temperature is None else temperature
        tokens = self.config.max_tokens if max_tokens is None else max_tokens
        _est = estimate_tokens("".join(
            m.get("content") if isinstance(m.get("content"), str) else ""
            for m in messages)) + 200
        _rate_wait = get_rate_limiter().acquire(_est)
        use_model = model or None
        messages_chars = sum(len(m.get("content") or "") for m in messages)

        endpoint_cfg = self._resolve_endpoint()
        # 未配置前置闸(_completion 同款文案):给用户可行动的报错
        if endpoint_cfg is None or not (getattr(endpoint_cfg[0], "base_url", "") or "").strip():
            raise RuntimeError(
                "LLM 供应商未配置:请在管理端「插件管理 → 模型供应商」"
                "维护主端点(base_url/api_key/model)并保存,保存即热生效;"
                "配置完成前的对话与抽取请求无法处理。")
        cfg, price_in, price_out = endpoint_cfg
        for field in ("base_url", "model"):
            if not (getattr(cfg, field, "") or "").strip():
                raise RuntimeError(
                    f"LLM 供应商 primary 缺少 {field}:"
                    "请在管理端「插件管理 → 模型供应商」补全配置")
        client = self._client_for(cfg)
        endpoint = f"{cfg.base_url}/chat/completions"
        # 模型未显式传参时按端点解析(供应商页配置),qwen3 关思考同款注入
        create_kwargs: Dict[str, Any] = {
            "model": use_model or cfg.model,
            "messages": messages,
            "temperature": temp,
            "max_tokens": tokens,
        }
        if response_format is not None:
            create_kwargs["response_format"] = response_format
        create_kwargs.update(self._thinking_off_kwargs(create_kwargs.get("model")))

        stream = None
        try:
            stream = client.chat.completions.create(
                stream=True, stream_options={"include_usage": True}, **create_kwargs)
        except Exception as e:  # noqa: BLE001
            # max_tokens 超网关上限:同步路(_retry_with_clamped_max_tokens)
            # 同款钳制——400 文案带合法区间时截到上限重试流式一次
            # (流式版不直接复用该 helper:它固定非流式 create)
            m = self._MAX_TOKENS_RANGE_RE.search(str(e))
            if m:
                upper = int(m.group(2))
                current = int(create_kwargs.get("max_tokens") or 0)
                if 0 < upper < current:
                    try:
                        kw2 = {**create_kwargs, "max_tokens": upper}
                        stream = client.chat.completions.create(
                            stream=True, stream_options={"include_usage": True}, **kw2)
                        create_kwargs = kw2
                        logger.warning(
                            "chat_stream max_tokens=%d 超网关上限(合法区间 [%s, %d]),已截到 %d",
                            current, m.group(1), upper, upper)
                    except Exception as e2:  # noqa: BLE001
                        e = e2
            if stream is None:
                # stream_options 不被网关接受时去参重试一次(部分网关)
                if "stream_options" in str(e) or "include_usage" in str(e):
                    try:
                        stream = client.chat.completions.create(stream=True, **create_kwargs)
                    except Exception as e2:  # noqa: BLE001
                        e = e2
            if stream is None:
                # response_format 不被网关接受时去参重试一次(与筑基侧
                # 6c196a9e 同源,强检结论卡流式 JSON 用):纯文本流产出靠
                # 调用方末尾 JSON 提取兜底,请求本身不能失败
                if response_format is not None and (
                    "response_format" in str(e)
                    or "json_object" in str(e)
                    or "json_schema" in str(e)
                ):
                    try:
                        kw_no_rf = {k: v for k, v in create_kwargs.items()
                                    if k != "response_format"}
                        stream = client.chat.completions.create(
                            stream=True, stream_options={"include_usage": True}, **kw_no_rf)
                        create_kwargs = kw_no_rf
                        logger.warning(
                            "chat_stream response_format 被网关拒绝,已去参纯文本流重试: %s", e)
                    except Exception as e2:  # noqa: BLE001
                        e = e2
            if stream is None:
                if is_rate_limit_error(e):
                    get_rate_limiter().on_rate_limited()
                # 失败留痕(role+实际模型标注)后原样上抛——无备用可切
                self._log_call(
                    endpoint=endpoint,
                    request_data={
                        "messages_count": len(messages),
                        "messages_chars": messages_chars,
                        **{k: v for k, v in create_kwargs.items() if k != "messages"},
                        "provider": "primary",
                        "stream": True,
                        **({"messages": _sanitize_messages_for_log(messages)} if self._log_full else {}),
                    },
                    response_data=None,
                    status_code=429 if is_rate_limit_error(e) else 500,
                    duration_ms=0,
                    error_message=str(e),
                    conv_id=conv_id, stage=stage)
                logger.error(f"LLM chat_stream failed: {e}")
                raise

        parts: List[str] = []
        reasoning_parts: List[str] = []
        usage = None
        finish_reason = None
        try:
            for chunk in stream:
                if getattr(chunk, "usage", None):
                    usage = chunk.usage
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                ch = choices[0]
                if getattr(ch, "finish_reason", None):
                    finish_reason = ch.finish_reason
                delta = getattr(ch, "delta", None)
                if delta is None:
                    continue
                piece = getattr(delta, "content", None)
                if piece:
                    parts.append(piece)
                    yield piece
                rpiece = getattr(delta, "reasoning_content", None)
                if rpiece:
                    reasoning_parts.append(rpiece)
        except Exception as e:  # noqa: BLE001
            duration_ms = int((time.time() - start_time) * 1000)
            self._log_call(
                endpoint=endpoint,
                request_data={
                    "messages_count": len(messages),
                    "messages_chars": messages_chars,
                    **{k: v for k, v in create_kwargs.items() if k != "messages"},
                    "provider": "primary",
                    "stream": True,
                    **({"messages": _sanitize_messages_for_log(messages)} if self._log_full else {}),
                },
                response_data={"content": _redact_for_log("".join(parts))[:500], "usage": None},
                status_code=500,
                duration_ms=duration_ms,
                error_message=f"流中途失败(已产出{len(parts)}段): {e}",
                conv_id=conv_id,
                stage=stage,
            )
            raise
        # 流正常结束:content 空且 reasoning 有值(极端 finish=length)时,
        # 增量无法重放 reasoning——记日志由调用方降级同步重取
        result = "".join(parts)
        if not result and reasoning_parts:
            logger.warning(
                "chat_stream content 空(reasoning %d 字),调用方应降级同步",
                len("".join(reasoning_parts)))
        # 成功即清 429 退避闸门;带真实 usage 时顺带校准 TPM 估算系数
        get_rate_limiter().on_success(
            usage=usage.model_dump() if usage else None, est_tokens=_est)
        # 成本与真实模型入日志 meta(_completion 同款口径)
        usage_dict = usage.model_dump() if usage else None
        cost_yuan = None
        if usage_dict and (price_in or price_out):
            cost_yuan = round(
                (usage_dict.get("prompt_tokens", 0) * (price_in or 0)
                 + usage_dict.get("completion_tokens", 0) * (price_out or 0))
                / 1000.0, 6)
        meta = {"provider": "primary", "model": create_kwargs.get("model")}
        if cost_yuan is not None:
            meta["costYuan"] = cost_yuan
        duration_ms = int((time.time() - start_time) * 1000)
        self._log_call(
            endpoint=endpoint,
            request_data={
                "messages_count": len(messages),
                "messages_chars": messages_chars,
                **{k: v for k, v in create_kwargs.items() if k != "messages"},
                "stream": True,
                **({"messages": _sanitize_messages_for_log(messages)} if self._log_full else {}),
                **meta,
            },
            response_data={
                "content": _redact_for_log(result) if self._log_full else _redact_for_log(result[:500]),
                "finish_reason": finish_reason,
                "usage": usage_dict,
                "streamed": True,
                **({"rateLimitWaitMs": int(_rate_wait * 1000)} if _rate_wait > 0.5 else {}),
            },
            status_code=200,
            duration_ms=duration_ms,
            conv_id=conv_id,
            stage=stage,
        )

    def chat_json(
        self,
        messages: List[Dict[str, Any]],
        temperature: Optional[float] = None,
        conv_id: Optional[str] = None,
        stage: Optional[str] = None,
        model: Optional[str] = None,
    ) -> Dict[str, Any]:
        """发送对话请求并解析 JSON 响应。

        两级降级策略（适配不支持 structured output 的模型）：
        1. 优先用 json_object response_format 模式（模型原生支持 JSON 输出）
        2. 失败则降级为纯文本 + 手动 JSON 提取（_parse_json_from_text）

        多模态支持：消息含图片时跳过 json_object 模式（该模式不支持图片），
        用纯文本模式 + JSON 提取。

        使用场景：意图识别（要工具名）、字段解析（要字段列表）等需要结构化输出的场景。

        Args:
            messages: 消息列表（支持多模态 content）
            temperature: 采样温度
            conv_id: 会话 ID
            model: 模型名覆盖，None 用配置默认值(降级纯文本路径同样透传)

        Returns:
            解析后的 JSON 字典
        """
        temp = self.config.temperature if temperature is None else temperature

        # Detect multimodal content (skip json_object mode if images present)
        # 中文说明：检测是否有多模态消息（content 是 list 通常意味着含图片）
        # any() 短路求值，类比 Java stream().anyMatch()
        has_images = any(
            isinstance(m.get("content"), list) for m in messages
        )

        # Add explicit JSON instruction
        # 复制一份 messages 再追加，避免污染调用方传入的 list（类比 Java 防御性拷贝）
        guided_messages = list(messages)
        if not has_images:
            # 纯文本场景才追加 system 指令：强制模型只输出 JSON
            # 这条指令对"不守规矩"的模型很关键，否则它可能输出"好的，这是结果：{...}"
            guided_messages.append({"role": "system", "content": JSON_ONLY_SYSTEM})

        # chat 缓存(2026-11 降频):chat_json 是小任务主力出口(路由/抽取/
        # 判定全走这里),白名单 stage 在出站前查缓存——命中零出站零等待。
        # 键构造与 chat() 同源(guided_messages+model+temperature+max_tokens
        # 全同才命中;guided 追加的 JSON 指令对同 prompt 恒定,不影响命中),
        # 但 mode 段用 chatjson| 与 chat 键空间隔离——两路返回类型不同
        # (str vs dict),混用键空间会把 str 喂给 chat_json 的调用方。
        # 命中记 chat:cache 日志(与 chat() 口径一致)。
        _cache_key_json = None
        if _stage_cacheable(stage) and messages:
            try:
                sig = json.dumps([[m.get("role"), m.get("content")]
                                  for m in guided_messages], ensure_ascii=False)
                endpoint_cfg = self._resolve_endpoint()
                provider_key = json.dumps([
                    endpoint_cfg[0].base_url, endpoint_cfg[0].api_key,
                    endpoint_cfg[0].model]
                    if endpoint_cfg else [], ensure_ascii=False)
                _ck = embed_cache_key(
                    provider_key,
                    "chatjson|model{}|t{}|m{}".format(
                        model or "", temp, self.config.max_tokens),
                    [sig])
                _hit = self._chat_cache.get(_ck)
                if _hit is not None:
                    self._log_call(
                        endpoint="chat:cache",
                        request_data={
                            "stage": stage, "cache_hit": True,
                            "count": len(guided_messages)},
                        response_data={}, status_code=None, duration_ms=0,
                        conv_id=conv_id)
                    # dict 按引用外借会被调用方写操作毒化缓存——命中返回浅拷贝
                    return {**_hit}
                _cache_key_json = _ck
            except (TypeError, ValueError):
                _cache_key_json = None

        # Try json_object mode first (only for text-only messages)
        start_time = time.time()
        endpoint = f"{self.config.base_url}/chat/completions"
        # 全局限速:json_object 直连路径与 self.chat 同样出站,必须同样取配额
        # (曾漏:该路径绕过 chat 的 acquire,导致 chat_json 类调用不限速)
        _est = estimate_tokens("".join(
            m.get("content") if isinstance(m.get("content"), str) else ""
            for m in guided_messages)) + 200
        _rate_wait = get_rate_limiter().acquire(_est)
        # 单次调用级模型覆盖(None = 配置默认)
        # 未显式指定时留 None:由 _completion 按端点解析模型
        # (供应商页配置,缺模型直接报错)
        use_model = model or None
        request_data = {
            "model": use_model,
            "messages": guided_messages,
            "temperature": temp,
            "max_tokens": self.config.max_tokens,
            # 多模态时 response_format 置 None：OpenAI 的 json_object 模式不支持图片
            "response_format": "json_object" if not has_images else None,
        }

        try:
            # 动态构造 create 参数：多模态时不带 response_format
            # 类比 Java Builder 模式按条件加参数
            create_kwargs = {
                "model": use_model,
                "messages": guided_messages,
                "temperature": temp,
                "max_tokens": self.config.max_tokens,
            }
            if not has_images:
                # response_format={"type": "json_object"} 让模型强制输出合法 JSON
                create_kwargs["response_format"] = {"type": "json_object"}
            # qwen3 系默认关思考:抽取类长任务思考几分钟产物仍是同一份
            # JSON,却把非流式总时长顶爆超时(线上导入卡死根因)
            create_kwargs.update(self._thinking_off_kwargs(use_model))

            def _fail_payload():
                return {
                    "messages_count": len(guided_messages),
                    "messages_chars": sum(len(m.get("content") or "") for m in guided_messages),
                    **{k: v for k, v in request_data.items() if k != "messages"},
                    **({"messages": _sanitize_messages_for_log(guided_messages)} if self._log_full else {}),
                }
            response, _pv = self._completion(
                create_kwargs, conv_id=conv_id, stage=stage,
                fail_payload=_fail_payload)
            result = self._extract_json(response)  # 提取并解析 JSON，可能抛异常
            # 成功清退避闸门;usage 校准(chat_json 的估算含追加的 JSON
            # 指令与 est 一致,校准口径统一)
            get_rate_limiter().on_success(
                usage=response.usage.model_dump() if response.usage else None,
                est_tokens=_est)

            # 记录成功日志
            duration_ms = int((time.time() - start_time) * 1000)
            response_data = {
                # 完整入库开关:开=完整解析结果(全链路追溯);关=截断 500 字
                "content": _redact_for_log(str(result)) if self._log_full else _redact_for_log(str(result)[:500]),
                "finish_reason": response.choices[0].finish_reason,
                "usage": response.usage.model_dump() if response.usage else None,
            }
            self._log_call(
                endpoint=_pv["endpoint"],
                request_data={
                    "messages_count": len(guided_messages),
                    "messages_chars": sum(len(m.get("content") or "") for m in guided_messages),
                    **{k: v for k, v in request_data.items() if k != "messages"},
                    **({"messages": _sanitize_messages_for_log(guided_messages)} if self._log_full else {}),
                    # meta 最后:实际发送的 model/provider 覆盖解析前快照
                    **_pv["meta"],
                },
                response_data=response_data,
                status_code=200,
                duration_ms=duration_ms,
                conv_id=conv_id,
                stage=stage,
            )

            # 白名单 stage 成功回填缓存(异常路径不缓存坏值);存浅拷贝——
            # result 的引用即将交给调用方,其写操作不得反写进缓存
            # (毒化后同键命中把脏值带给所有调用方)
            if _cache_key_json is not None:
                self._chat_cache.put(_cache_key_json, {**result})

            return result
        except Exception as _e:
            # 429 限流要登记退避(全局闸门);其他异常(json_object 不支持/
            # 解析失败)是预期内降级,静默走纯文本路径
            if is_rate_limit_error(_e):
                if not getattr(_e, "_llm_logged", False):
                    get_rate_limiter().on_rate_limited()
                raise  # 限流不降级——纯文本路径同样会撞限,直接上抛让上层等退避
            # 直连失败落一条 warn 观测(不计入正式调用日志的成功流;排查
            # "为什么每次 chat_json 都两倍请求"的第一现场),然后降级
            logger.warning(
                f"chat_json json_object path failed, falling back to plain text "
                f"(model={use_model}, stage={stage}): {_e}")
            # 防重复计费:降级路径走 self.chat 会再 acquire 一次配额——
            # 直连这次已扣的 RPM/TPM 令牌按同量返还,两次出站只占一次配额
            get_rate_limiter().refund(_est)
            # 注意这里不再静默:降级是预期内的正常路径,但每次双倍请求
            # 对限速下的长文档导入是实打实的吞吐损失,必须可见

        # Fall back to plain text + extraction
        # 中文说明：第二级降级——纯文本模式 + 手动 JSON 提取
        # 适用于不支持 response_format 的模型（如老版本 Qwen、本地 LM Studio）
        logger.info("json_object mode not supported, using plain text")
        raw = self.chat(guided_messages, temperature=temp, conv_id=conv_id,
                        stage=stage, model=model)  # 复用 chat 走 Qwen3 回退;模型覆盖同样透传
        return self._parse_json_from_text(raw)  # 三级容错解析

    # ── Embeddings(知识图谱插件的向量检索用;通用能力,任何 pack 可用) ──

    def embeddings(
        self,
        texts: List[str],
        conv_id: Optional[str] = None,
        stage: Optional[str] = None,
        mode: str = "document",
    ) -> List[List[float]]:
        """固定本地 bge-m3 编码;document/query 独立缓存并保留观测。

        非 document/query 的 mode 抛 ValueError,本地模型失败原样上抛。
        """
        if mode not in ("document", "query"):
            raise ValueError(f"未知 embeddings mode: {mode}")
        from sdk.embedding import embed_cache_label
        texts = [str(t) for t in texts]
        key_model = embed_cache_label()
        cache_key = embed_cache_key(key_model, mode, texts)
        hit = self._embed_cache.get(cache_key)
        if hit is not None:
            # 命中:零出站零推理——duration=0,单独记一条 cache 日志
            # (未命中路径仍走各后端原观测,duration 真实)
            self._log_call(
                endpoint="embeddings:cache",
                request_data={
                    "stage": stage or "embeddings", "count": len(texts),
                    "chars": sum(len(t) for t in texts),
                    "mode": mode, "cache_hit": True,
                    # 文本预览(与筑基侧 dfe0e9d3 同源):链路行可读——
                    # "向量化了什么"一眼可见
                    "text": _redact_for_log(texts[0][:80]) if texts else ""},
                response_data={"count": len(hit),
                               "dim": len(hit[0]) if hit else 0},
                status_code=None, duration_ms=0, conv_id=conv_id)
            return hit
        result = self._embeddings_local(
            texts, conv_id=conv_id, stage=stage, query=(mode == "query"))
        # 只有成功返回才回填(异常路径不缓存坏值)
        self._embed_cache.put(cache_key, result)
        return result

    def _embeddings_local(
        self,
        texts: List[str],
        conv_id: Optional[str] = None,
        stage: Optional[str] = None,
        query: bool = False,
    ) -> List[List[float]]:
        """本地 onnx 推理,耗时/条数与编码 mode 进入调用日志。

        query=True 走 encode_queries,两侧均直接编码原文。
        """
        from llm.local_embeddings import get_local_embedder
        texts = [str(t) for t in texts]
        mode = "query" if query else "document"
        embedder = get_local_embedder()
        start = time.monotonic()
        try:
            vectors = (embedder.encode_queries(texts) if query
                       else embedder.encode(texts))
            duration_ms = int((time.monotonic() - start) * 1000)
            self._log_call(
                endpoint="embeddings:local/bge-m3",
                request_data={
                    "stage": stage or "embeddings", "count": len(texts),
                    "chars": sum(len(t) for t in texts),
                    "backend": "local", "mode": mode,
                    # 文本预览(与筑基侧 dfe0e9d3 同源):链路行可读——
                    # "向量化了什么"一眼可见
                    "text": _redact_for_log(texts[0][:80]) if texts else "",
                },
                response_data={"count": len(vectors), "dim": len(vectors[0]) if vectors else 0},
                status_code=None,
                duration_ms=duration_ms,
                conv_id=conv_id,
            )
            return vectors
        except Exception as e:
            self._log_call(
                endpoint="embeddings:local/bge-m3",
                request_data={"stage": stage or "embeddings", "count": len(texts),
                              "chars": sum(len(t) for t in texts),
                              "backend": "local", "mode": mode},
                response_data={},
                status_code=500,
                duration_ms=int((time.monotonic() - start) * 1000),
                error_message=str(e),
                conv_id=conv_id,
            )
            raise

    # ── rerank(外部 API,Cohere/Jina 协议) ─────────────────────

    _rerank_client: Optional["httpx.Client"] = None

    def rerank(
        self,
        query: str,
        texts: List[str],
        conv_id: Optional[str] = None,
        stage: Optional[str] = None,
    ) -> List[int]:
        """重排序:query 与 texts 的相关度排序(只接外部 API,不绑本地模型)。

        协议参照 Cohere/Jina(/rerank 非 OpenAI 官方端点,不走 self.client):
        POST {base_url}/rerank {model, query, documents, top_n}
        → {"results": [{"index", "relevance_score"}, ...] 按分数降序}

        配置(env,按调用读取):
            RERANK_BASE_URL / RERANK_MODEL / RERANK_API_KEY
            RERANK_TIMEOUT(默认 3——排序增强不值得长等,超时即降级)
        未配置抛 RuntimeError;失败抛原异常。降级决策归调用方
        (rerank 是排序质量项不是数据正确性项,蓝图 P0#4)。

        Returns:
            按相关度降序的原文索引列表(如 [2,0,1] = texts[2] 最相关)。
        """
        base = os.getenv("RERANK_BASE_URL", "").strip().rstrip("/")
        model = os.getenv("RERANK_MODEL", "").strip()
        timeout = float(os.getenv("RERANK_TIMEOUT", "3"))
        api_key = os.getenv("RERANK_API_KEY", "").strip()
        texts = [str(t) for t in texts]
        start = time.monotonic()
        error: Optional[str] = None
        indices: List[int] = []
        results: List[Dict[str, Any]] = []   # try 前初始化:finally 观测读它
        # env 检查在 try 内抛:降级路径(开关开但平台未配置)也落 call_logs
        # 留痕,管理端能看到"为何每次都降级"而不是只有服务端 warning
        try:
            if not base or not model:
                raise RuntimeError(
                    "RERANK_BASE_URL/RERANK_MODEL 未配置,重排不可用")
            if self._rerank_client is None:
                self._rerank_client = httpx.Client(timeout=timeout)
            resp = self._rerank_client.post(
                f"{base}/rerank",
                json={"model": model, "query": query,
                      "documents": texts, "top_n": len(texts)},
                headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
            )
            # 手动状态码检查(等价 raise_for_status;非 2xx 时 resp.text 入错误消息)
            if resp.status_code != 200:
                raise RuntimeError(
                    f"rerank HTTP {resp.status_code}: {str(resp.text)[:200]}")
            results = (json.loads(resp.text) or {}).get("results") or []
            indices = [int(r["index"]) for r in results]
            if sorted(indices) != list(range(len(texts))):
                raise ValueError(
                    f"rerank results 与文档数不符: {len(indices)} 项,"
                    f"索引集 {sorted(indices)} != 0..{len(texts) - 1}")
            return indices
        except Exception as e:
            error = str(e)
            raise
        finally:
            # 观测与 embeddings 同款:入 call_logs(不记文档全文,只记条数/分数)
            scores = [float(r.get("relevance_score") or 0.0)
                      for r in results if isinstance(r, dict)]
            self._log_call(
                endpoint=f"rerank:{model}",
                request_data={"stage": stage or "rerank",
                              "query": query[:200], "count": len(texts)},
                response_data={
                    "order": indices[:20],
                    "topScore": round(max(scores), 4) if scores else None,
                },
                status_code=None if not error else 500,
                duration_ms=int((time.monotonic() - start) * 1000),
                error_message=error,
                conv_id=conv_id,
            )

    # ── JSON 提取辅助方法 ────────────────────────────────

    def _extract_json(self, response) -> Dict[str, Any]:
        """从 LLM 响应对象提取并解析 JSON。

        处理 Qwen3 推理模型：content 为空时回退读 reasoning_content。
        最终都走 _parse_json_from_text 做容错解析。
        """
        choice = response.choices[0]
        message = choice.message

        content = message.content  # 正常输出字段

        # Reasoning model fallback
        # 中文说明：Qwen3 推理模型 content 可能为空，回退读 reasoning_content
        if not content:
            rc = getattr(message, "reasoning_content", None)
            if rc:
                content = rc

        if not content:
            # 两个字段都空：模型完全没输出，无法解析，抛错触发上层降级
            raise ValueError("LLM returned empty content")

        return self._parse_json_from_text(content)  # 交给三级容错解析器

    def _parse_json_from_text(self, text: str) -> Dict[str, Any]:
        """从任意文本中提取 JSON 对象（三级容错）。

        LLM 输出的 JSON 可能不干净，三级策略逐级降级：
        1. 直接 json.loads（最理想：纯 JSON 文本）
        2. 提取 markdown 代码块 ```json ... ``` 里的内容
        3. 找第一个 { 到最后一个 } 的子串（处理 JSON 前后有文字的情况）

        三级都失败抛 ValueError。
        """
        text = text.strip()  # 去首尾空白，避免首尾换行影响解析

        # Direct parse
        # 第一级：最理想情况，整段就是合法 JSON，直接 loads
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass  # 失败则继续下一级，类比 Java 的 try-catch 链式降级

        # Markdown code block
        # 第二级：模型可能把 JSON 包在 ```json ... ``` 代码块里
        # re.search + re.DOTALL：让 . 匹配换行，跨多行匹配代码块内容
        # 分组 (.*?) 非贪婪匹配最内层内容
        code_match = re.search(r"```(?:json)?\s*\n?(.*?)\n?```", text, re.DOTALL)
        if code_match:
            try:
                return json.loads(code_match.group(1).strip())  # group(1) 取第一个分组
            except json.JSONDecodeError:
                pass  # 代码块内容仍非法，继续下一级

        # First { to last }
        # 第三级：兜底——取第一个 { 到最后一个 } 的子串
        # 适用场景：JSON 前后有"好的，结果如下："或后面有解释文字
        first = text.find("{")  # 首个左花括号位置，找不到返回 -1
        last = text.rfind("}")  # 最后一个右花括号位置
        # 双重校验：找到 + 顺序正确（last > first），避免单字符或乱序误判
        if first != -1 and last != -1 and last > first:
            try:
                return json.loads(text[first:last + 1])  # 切片含 last，故 +1
            except json.JSONDecodeError:
                pass

        # Python repr form
        # 第四级：部分网关/模型的 json_object 模式失效时，content 会输出
        # Python repr（单引号 dict、True/False/None 字面量）而非 JSON。
        # ast.literal_eval 安全解析 Python 字面量（不执行代码），
        # 再 json 序列化往返一次保证纯 JSON 兼容形态。
        # 实证：2026-09-30 996code 网关三个模型均输出 repr（call_logs 佐证）。
        candidate = text[first:last + 1] if (first != -1 and last != -1 and last > first) else text
        try:
            import ast
            parsed = ast.literal_eval(candidate)
            if isinstance(parsed, (dict, list)):
                return json.loads(json.dumps(parsed, ensure_ascii=False))
        except (ValueError, SyntaxError, TypeError):
            # TypeError: repr 含 b'x'/1j 等 literal_eval 可解析但 json.dumps
            # 不可序列化的值（实证 3.12）——按解析失败降级，不逃逸外层
            pass

        # 四级全失败：彻底无法解析，抛错让上层决定（可能要重试或降级）
        raise ValueError(
            f"Could not extract JSON from LLM response: {text[:200]}..."
        )
