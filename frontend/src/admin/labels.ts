// 管理端共享标签:调用类型与环节中文名。
// 单一事实源——CallLogsTab(调用日志)与 ConversationTrace(会话链路)共用;
// 新插件的环节名加在这里(第二个带 stage 的插件出现后,可迁到各 pack 目录
// 由注册表合并,与 packPages/registry.ts 同模式)。
// 键名与后端 sdk/observability.py 的 CALL_TYPE_* 常量对齐(分层治理
// P0-2)——新增调用类型时两处同步改,漏一处即"观测键名没同步"前科。

/** 调用类型元数据:标签 + 颜色(graph/vector/fulltext 是知识图谱检索三路) */
export const CALL_TYPE_META: Record<string, { label: string; color: string }> = {
  llm: { label: 'LLM', color: 'purple' },
  upstream: { label: '上游', color: 'cyan' },
  graph: { label: '图谱', color: 'geekblue' },
  vector: { label: '向量', color: 'green' },
  fulltext: { label: '全文', color: 'orange' },
  mcp: { label: 'MCP', color: 'volcano' },
}

/** 调用类型在链路时间线的样式类(轨道色 + 标签底色) */
export const CALL_TYPE_CLS: Record<string, string> = {
  llm: 'tg-llm',
  upstream: 'tg-up',
  graph: 'tg-graph',
  vector: 'tg-vector',
  fulltext: 'tg-fulltext',
  mcp: 'tg-mcp',
}

/** 工具名 → 中文名(插件列表工具清单悬浮展示;未映射按原名) */
export const TOOL_LABELS: Record<string, string> = {
  kb_search: '知识库检索',
  web_search: '联网搜索',
  ask_data: '智能问数',
  switch_chart: '图表切换',
  query_stats: '查询统计',
}

/** stage → 中文环节名(管理端链路/调用日志据此区分调用环节) */
export const STAGE_LABELS: Record<string, string> = {
  route_pack: '意图路由·选领域',
  route_tool: '意图路由·选工具',
  compress_history: '历史压缩',
  'create_form.parse': '表单解析',
  'create_form.generate': '表单生成',
  'get_form.parse': '表单码解析',
  'image_form.analyze': '图片识别',
  'image_form.generate': '图片转配置',
  'clone_form.parse': '克隆解析',
  'chat.reply': '闲聊回复',
  // 知识图谱检索链路(LLM 三步 + 图/向量库两路)
  'kg.query': 'LLM·检索意图解析',
  'kg.query_embed': 'LLM·查询向量化',
  // 向量化 stage 全集(与筑基侧 73251ee4c 同源):漏标的 stage 会以原始
  // 英文串裸露在链路树里
  'kg.annotation_query': 'LLM·标注查询向量化',
  'kg.annotation_embed': 'LLM·标注向量化',
  'kg.embed': 'LLM·文档向量化',
  'kg.embed_probe': 'LLM·维度探测',
  'kg.answer': 'LLM·组织回答',
  'conversation_title': 'LLM·会话标题生成(后台)',
  'kg.find_entities': '图谱·种子实体匹配',
  'kg.subgraph': '图谱·子图召回',
  'kg.vector_search': '向量·相似检索',
  'kg.fulltext_fallback': '全文·零命中兜底',
  // 联网搜索(SearXNG→google)
  'web_search.search': '联网·搜索',
  'web_search.answer': '联网·LLM 综合回答',
  'web_search.synthesize': '联网·LLM 归纳回答',
  'kg.web_answer': 'LLM·联网归纳回答',
  'web_search.assemble': '联网·整理结果',
  // 智能问数(chatbi)链路(检索两阶段 + 8 步管线的 LLM 环节)
  'chatbi.embed': '向量·问题向量化',
  'chatbi.vector_search': '向量·语义检索',
  'chatbi.retrieve.refine': 'LLM·检索精筛',
  'chatbi.think': 'LLM·预思考',
  'chatbi.generate_sql': 'LLM·SQL 生成',
  'chatbi.heal': 'LLM·SQL 自愈',
  'chatbi.chart': 'LLM·图表生成',
  'chatbi.semantic.enrich': 'LLM·语义富化',
  'chatbi.semantic.metrics': 'LLM·指标推断',
  'chatbi.semantic.questions': 'LLM·示例问题',
  'chatbi.graph.infer_relationships': 'LLM·关系推断',
  'chatbi.memory.extract': 'LLM·记忆提炼',
}

export function stageLabel(stage: string | null | undefined, fallback?: string): string {
  if (stage && STAGE_LABELS[stage]) return STAGE_LABELS[stage]
  return stage || fallback || '调用'
}
