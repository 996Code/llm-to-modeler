// 链路/调用明细的共享格式化 —— 把 call_logs 的原始 request/response
// 数据翻译成带标签的人读明细(LLM 指令与输出/图谱命中/向量匹配片段),
// 聊天窗"本轮链路"弹窗、管理端"会话链路追踪"、"调用日志"抽屉三处共用。
// 按线上真实 trace 数据形状编写(见 traceDetail.test.ts 样例);未知形状
// 走通用扁平化兜底,原始 JSON 始终保留可钻取。
export interface TraceCallLike {
  callType?: string
  stage?: string | null
  requestData?: Record<string, any> | null
  responseData?: Record<string, any> | null
  [k: string]: unknown
}

export interface DetailSection {
  title?: string
  rows?: [string, string][]   // 标签-值 行
  list?: string[]             // 列表项
  text?: string               // 文本块
}

// PDF 抽取的符号字体字形常落在 Unicode 私有区(浏览器显示为问号/豆腐块)。
// 最常见的是 Adobe Symbol 字体编码(F0xx):抽取器把 Ω/±/μ 等映射到
// U+F020..U+F0FF——按官方 Symbol 编码表还原;其余私有区给 □ 占位。
// (实测事故:CNAS 规程 PDF 片段"在 0.5\uF057电阻"实为"0.5Ω 电阻")
const SYMBOL_FONT_MAP: Record<string, string> = {
  '\uF020': ' ', '\uF021': '!', '\uF022': '\u2200', '\uF023': '#',
  '\uF024': '\u2203', '\uF025': '%', '\uF026': '&', '\uF027': '\u220B',
  '\uF028': '(', '\uF029': ')', '\uF02A': '\u2217', '\uF02B': '+',
  '\uF02C': ',', '\uF02D': '\u2212', '\uF02E': '.', '\uF02F': '/',
  '\uF030': '0', '\uF031': '1', '\uF032': '2', '\uF033': '3', '\uF034': '4',
  '\uF035': '5', '\uF036': '6', '\uF037': '7', '\uF038': '8', '\uF039': '9',
  '\uF03A': ':', '\uF03B': ';', '\uF03C': '<', '\uF03D': '=', '\uF03E': '>', '\uF03F': '?',
  '\uF040': '\u2245',
  '\uF041': '\u0391', '\uF042': '\u0392', '\uF043': '\u03A7', '\uF044': '\u0394',
  '\uF045': '\u0395', '\uF046': '\u03A6', '\uF047': '\u0393', '\uF048': '\u0397',
  '\uF049': '\u0399', '\uF04A': '\u03D1', '\uF04B': '\u039A', '\uF04C': '\u039B',
  '\uF04D': '\u039C', '\uF04E': '\u039D', '\uF04F': '\u039F', '\uF050': '\u03A0',
  '\uF051': '\u0398', '\uF052': '\u03A1', '\uF053': '\u03A3', '\uF054': '\u03A4',
  '\uF055': '\u03A5', '\uF056': '\u03C2', '\uF057': '\u03A9', '\uF058': '\u039E',
  '\uF059': '\u03A8', '\uF05A': '\u0396',
  '\uF05B': '[', '\uF05C': '\u2234', '\uF05D': ']', '\uF05E': '\u22A5', '\uF05F': '_',
  '\uF061': '\u03B1', '\uF062': '\u03B2', '\uF063': '\u03C7', '\uF064': '\u03B4',
  '\uF065': '\u03B5', '\uF066': '\u03C6', '\uF067': '\u03B3', '\uF068': '\u03B7',
  '\uF069': '\u03B9', '\uF06A': '\u03D5', '\uF06B': '\u03BA', '\uF06C': '\u03BB',
  '\uF06D': '\u03BC', '\uF06E': '\u03BD', '\uF06F': '\u03BF', '\uF070': '\u03C0',
  '\uF071': '\u03B8', '\uF072': '\u03C1', '\uF073': '\u03C3', '\uF074': '\u03C4',
  '\uF075': '\u03C5', '\uF076': '\u03D6', '\uF077': '\u03C9', '\uF078': '\u03BE',
  '\uF079': '\u03C8', '\uF07A': '\u03B6',
  '\uF07B': '{', '\uF07C': '|', '\uF07D': '}', '\uF07E': '\u223C',
  '\uF0A1': '\u03D2', '\uF0A2': '\u2032', '\uF0A3': '\u2264', '\uF0A4': '\u2044',
  '\uF0A5': '\u221E', '\uF0A6': '\u0192', '\uF0A7': '\u2663', '\uF0A8': '\u2666',
  '\uF0A9': '\u2665', '\uF0AA': '\u2660', '\uF0AB': '\u2194', '\uF0AC': '\u2190',
  '\uF0AD': '\u2191', '\uF0AE': '\u2192', '\uF0AF': '\u2193',
  '\uF0B0': '\u00B0', '\uF0B1': '\u00B1', '\uF0B2': '\u2033', '\uF0B3': '\u2265',
  '\uF0B4': '\u00D7', '\uF0B5': '\u2217', '\uF0B6': '\u221D', '\uF0B7': '\u2202',
  '\uF0B8': '\u2022', '\uF0B9': '\u00F7', '\uF0BA': '\u2260', '\uF0BB': '\u2261',
  '\uF0BC': '\u2248', '\uF0BD': '\u2026',
  '\uF0C5': '\u2229', '\uF0C6': '\u222A', '\uF0C7': '\u222B',
  '\uF0D6': '\u221A', '\uF0DA': '\u2207', '\uF0DB': '\u00AE',
}

export function sanitizeGlyphs(s: string): string {
  let out = ''
  for (const c of s) {
    const cp = c.codePointAt(0)!
    if (cp >= 0xe000 && cp <= 0xf8ff) out += SYMBOL_FONT_MAP[c] ?? '\u25A1'
    else out += c
  }
  return out
}

const clip = (s: unknown, n = 500): string => {
  const t = sanitizeGlyphs(String(s ?? '')).trim()
  return t.length > n ? `${t.slice(0, n)}…` : t
}
const pct = (v: unknown): string => `${Math.round(Number(v) * 100)}%`

// LLM 调用:指令摘要 + 模型 + 输出文本 + token
function fmtLlm(item: TraceCallLike): DetailSection[] {
  const req = item.requestData || {} as any
  const resp = item.responseData || {} as any
  const out: DetailSection[] = []
  const msgs: any[] = Array.isArray(req.messages) ? req.messages : []
  const lastUser = [...msgs].reverse().find(m => m && m.role === 'user')
  const rows: [string, string][] = []
  if (req.model) rows.push(['模型', String(req.model)])
  if (lastUser) rows.push(['指令摘要', clip(lastUser.content, 300)])
  if (rows.length) out.push({ rows })
  const content = clip(resp.content, 1000)
  if (content) out.push({ title: '输出', text: content })
  const usage = resp.usage || {}
  const toks: [string, string][] = []
  if (usage.prompt_tokens != null) toks.push(['输入 token', String(usage.prompt_tokens)])
  if (usage.completion_tokens != null) toks.push(['输出 token', String(usage.completion_tokens)])
  if (toks.length) out.push({ rows: toks })
  return out
}

// 图谱:实体查找(kg.find_entities)
function fmtFindEntities(item: TraceCallLike): DetailSection[] {
  const req = item.requestData || {} as any
  const resp = item.responseData || {} as any
  const out: DetailSection[] = []
  const rows: [string, string][] = []
  if (Array.isArray(req.terms) && req.terms.length) rows.push(['检索词', req.terms.join('、')])
  if (resp.hits != null) rows.push(['命中', `${resp.hits} 个实体`])
  if (rows.length) out.push({ rows })
  const detail: any[] = Array.isArray(resp.termDetail) ? resp.termDetail : []
  if (detail.length) {
    out.push({ title: '命中明细', list: detail.slice(0, 20).map((t) =>
      `${t.term} → ${t.matched ?? '（未命中）'}${t.type ? `（${t.type}）` : ''}`) })
  }
  return out
}

// 图谱:子图扩展(kg.subgraph)
function fmtSubgraph(item: TraceCallLike): DetailSection[] {
  const req = item.requestData || {} as any
  const resp = item.responseData || {} as any
  const out: DetailSection[] = []
  const rows: [string, string][] = []
  if (Array.isArray(req.seeds) && req.seeds.length) rows.push(['种子实体', req.seeds.join('、')])
  if (resp.nodes != null) {
    rows.push(['子图', `${resp.nodes} 节点 · ${resp.edges ?? '?'} 关系`
      + ((resp.nodesTruncated || resp.edgesTruncated) ? '（已截断）' : '')])
  }
  if (rows.length) out.push({ rows })
  const triples: string[] = Array.isArray(resp.triples) ? resp.triples : []
  if (triples.length) out.push({ title: '关系', list: triples.slice(0, 20) })
  return out
}

// 向量检索(kg.vector_search)
function fmtVector(item: TraceCallLike): DetailSection[] {
  const req = item.requestData || {} as any
  const resp = item.responseData || {} as any
  const out: DetailSection[] = []
  const rows: [string, string][] = []
  if (req.query) rows.push(['检索词', clip(req.query, 300)])
  if (resp.hits != null) {
    rows.push(['命中', `${resp.hits} 段`])
    if (resp.topScore != null) rows.push(['相似度', `最高 ${pct(resp.topScore)} · 平均 ${pct(resp.meanScore)}`])
  }
  if (rows.length) out.push({ rows })
  const results: any[] = Array.isArray(resp.results) ? resp.results : []
  if (results.length) {
    // 全量命中带块序号,文本放宽——排障要看的是"召回了哪块、内容对不对",
    // 截 5 条×80 字会误判成"检索结果不全"(后端落库文本上限 400)
    out.push({ title: `匹配片段(${results.length} 段)`, list: results.slice(0, 20).map((r) =>
      `${pct(r.score)} · ${r.doc}${r.seq != null ? ` #${r.seq}` : ''}：${clip(r.text, 200)}`) })
  }
  return out
}

// 通用兜底:标量入行(空值过滤),数组/对象计数量;无可展示内容返回 []
function fmtGeneric(item: TraceCallLike): DetailSection[] {
  const out: DetailSection[] = []
  for (const [name, data] of [['请求', item.requestData], ['响应', item.responseData]] as const) {
    if (!data || typeof data !== 'object') continue
    const rows = scalarRows(data as Record<string, unknown>)
    if (rows.length) out.push({ title: name, rows: rows.slice(0, 8) })
  }
  return out
}

// 标量键值对 → 行(跳过 null/空串/内部字段,数组计数量);空值不产生行
function scalarRows(data: Record<string, unknown>, maxLen = 120): [string, string][] {
  const rows: [string, string][] = []
  for (const [k, v] of Object.entries(data)) {
    if (v == null || v === '' || k === 'stage' || k === 'kbId') continue
    if (typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean') {
      const text = clip(v, maxLen)
      if (text) rows.push([k, text])
    } else if (Array.isArray(v)) {
      rows.push([k, `${v.length} 项`])
    }
  }
  return rows
}

// 向量化调用:日志型是 llm,语义是"文本→向量"(输入 N 条 M 字 → 输出 N 条 D 维)。
// stage 全集 = llm_client.embeddings 的调用点(kg.query_embed 检索向量化 /
// kg.annotation_query 标注查询 / kg.annotation_embed 标注写入 / kg.embed 文档
// 向量化 / kg.embed_probe 维度探测);漏一个就会按 LLM 格式化渲染成空明细
// (与筑基侧 73251ee4c 同源)
const EMBED_STAGES = new Set([
  'kg.query_embed',
  'kg.annotation_query',
  'kg.annotation_embed',
  'kg.embed',
  'kg.embed_probe',
])

function fmtQueryEmbed(item: TraceCallLike): DetailSection[] {
  const req = item.requestData || {} as any
  const resp = item.responseData || {} as any
  const rows: [string, string][] = []
  // 文本预览(与筑基侧 f6216b27 同源):链路行可读——"向量化了什么"一眼可见
  if (req.text) rows.push(['文本', clip(req.text, 120)])
  // 有啥字段拼啥段,缺的跳过——缓存命中路径曾缺 chars/dim,渲染出
  // "输入 ? 条 · ? 字"被当成乱码(后端已补齐字段,此处兜底不再输出问号)
  const inParts: string[] = []
  if (req.count != null) inParts.push(`${req.count} 条`)
  if (req.chars != null) inParts.push(`${req.chars} 字`)
  if (req.backend) inParts.push(req.backend === 'local' ? '本地模型' : String(req.backend))
  if (req.cache_hit) inParts.push('缓存命中')
  if (inParts.length) rows.push(['输入', inParts.join(' · ')])
  const outParts: string[] = []
  if (resp.count != null) outParts.push(`${resp.count} 条`)
  if (resp.dim != null) outParts.push(`${resp.dim} 维向量`)
  if (outParts.length) rows.push(['输出', outParts.join(' · ')])
  return rows.length ? [{ rows }] : []
}

// 事件类条目(无 request/response):payload.detail 有对象才展开为行
function fmtEventDetail(item: TraceCallLike): DetailSection[] {
  const detail = (item as any).payload?.detail
  if (!detail || typeof detail !== 'object' || Array.isArray(detail)) return []
  const rows = scalarRows(detail as Record<string, unknown>, 160)
  return rows.length ? [{ rows }] : []
}

// 入口:按 stage/callType 分派格式化器
export function formatDetail(item: TraceCallLike): DetailSection[] {
  const stage = String(item.stage || '')
  if (!item.callType) return fmtEventDetail(item)   // 事件类:detail 有货才显示
  // stage 特判优先于 llm:向量化虽记在 llm 型日志,按 fmtQueryEmbed 展示
  if (EMBED_STAGES.has(stage)) return fmtQueryEmbed(item)
  if (item.callType === 'llm') return fmtLlm(item)
  if (stage === 'kg.find_entities') return fmtFindEntities(item)
  if (stage === 'kg.subgraph') return fmtSubgraph(item)
  if (stage === 'kg.vector_search') return fmtVector(item)
  return fmtGeneric(item)
}
