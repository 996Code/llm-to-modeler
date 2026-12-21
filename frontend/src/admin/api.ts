// =============================================================================
// 管理端 API 层 —— /api/admin/* 的类型化客户端。
// -----------------------------------------------------------------------------
// 鉴权:自动携带统一认证 Bearer token，并兼容 X-Admin-Token 口令头。
// 401 时抛 UnauthorizedError,由 AdminApp 捕获后回到口令输入页。
// 未配置管理口令时为开放模式；其他错误保留后端 detail。
// =============================================================================
import axios from 'axios'

// ── 类型(与 backend/src/api/admin.py 的返回结构对齐) ──────────────

export interface AdminStats {
  /** 鉴权模式:open=开放直连(无口令) / token=口令守门 */
  authMode?: 'open' | 'token'
  conversations: number
  users: number
  events: number
  messages: number
  traceEvents: number
  firstAt: string | null
  lastAt: string | null
  calls: {
    total: number
    llm: number
    llmMs: number
    upstream: number
    upstreamMs: number
    avgDurationMs: number | null
    /** 按 call_type 全量计数(llm/upstream/graph/vector/插件自定义) */
    byType?: Record<string, { count: number; totalMs: number }>
  }
  packs?: { discovered: number; enabled: number }
}

export interface AdminConversation {
  id: string
  userId: string
  /** 最近一次路由到的插件名(无路由记录为空串=其他) */
  pack?: string
  contextKey: string
  title: string
  /** 展示标题:真实 title > 首条用户消息截断 > "新对话"(后端推导) */
  displayTitle?: string
  messageCount: number
  currentConfig: unknown
  createdAt: string
  updatedAt: string
}

export interface AdminConversationDetail extends AdminConversation {
  summary: string
  messages: { id: string; role: string; content: string; createdAt: string }[]
}

export interface Paged<T> {
  items: T[]
  total: number
  /** 会话列表端点回显分页参数;调用日志端点不回显(可选) */
  limit?: number
  offset?: number
}

export interface CallLogItem {
  id: string
  conv_id: string | null
  call_type: string
  endpoint: string
  pack_name: string | null
  request_data: unknown
  response_data: unknown
  status_code: number | null
  duration_ms: number | null
  error_message: string | null
  created_at: string
}

export interface AdminPack {
  name: string
  enabled: boolean
  /** 当前进程是否完整装配成功；enabled 仅代表期望/持久化状态 */
  loaded: boolean
  /** 装配或生命周期失败原因（空串表示无运行期错误） */
  runtimeError: string
  description: string
  fallback: string
  artifactType: string
  services: string[]
  tools: string[]
  /** 依赖检测结果:ok / missing_dependency / probe_failed */
  dependency?: DependencyStatus
  /** 是否声明了 settings.schema.yaml(有"设置"入口) */
  hasSettings?: boolean
  /** 自定义管理页组件 key(manifest admin.page;空 = 无自定义页) */
  adminPage?: string
  /** 自定义管理页标题(manifest admin.title)——亦作插件中文显示名 */
  adminTitle?: string
}

export interface DependencyStatus {
  status: 'ok' | 'missing_dependency' | 'probe_failed'
  missing?: string[]
  detail?: string
  dependencies?: Record<string, {
    status: string
    missing?: string[]
    detail?: string
    optional?: boolean
  }>
}

/** 时间线项:事件(user/assistant/trace/checkpoint/...)或调用(llm/upstream) */
export interface TraceItem {
  at: string
  type: 'event' | 'call'
  /** event 专有:事件 kind */
  kind?: string
  payload?: {
    stage?: string
    title?: string
    status?: string
    duration_ms?: number | null
    detail?: unknown
    content?: string
    role?: string
    [key: string]: unknown
  }
  /** call 专有 */
  callType?: string
  endpoint?: string
  stage?: string | null
  statusCode?: number | null
  durationMs?: number | null
  errorMessage?: string | null
  requestData?: unknown
  responseData?: unknown
}

/** 一"轮"对话 = 一条用户消息到下一条之前的全部链路活动 */
export interface TraceTurn {
  index: number
  userContent: string | null
  startedAt: string
  endedAt: string
  wallMs: number
  llmCount: number
  llmMs: number
  upstreamCount: number
  upstreamMs: number
  /** 链路总览物化字段(后端 _build_trace 聚合;无路由打点的轮为空) */
  pack?: string | null
  tool?: string | null
  fallback?: boolean | null
  status?: 'ok' | 'ask' | 'error' | null
  promptTokens?: number
  completionTokens?: number
  items: TraceItem[]
}

export interface ConversationTrace {
  conversation: AdminConversationDetail
  summary: {
    turns: number
    events: number
    traceEvents: number
    llmCalls: number
    llmMs: number
    upstreamCalls: number
    upstreamMs: number
    firstAt: string | null
    lastAt: string | null
  }
  turns: TraceTurn[]
}

export interface PacksPayload {
  items: AdminPack[]
  stateFile: string
  source: string
  /** PACKS_ENABLED 配置时=true:部署上限生效——仅名单内插件可见可启停 */
  envAllowlist?: boolean
}

// ── 口令管理 ──────────────────────────────────────────────

const TOKEN_KEY = 'admin_token'

export function getAdminToken(): string {
  return localStorage.getItem(TOKEN_KEY) || ''
}

export function setAdminToken(token: string) {
  if (token) localStorage.setItem(TOKEN_KEY, token)
  else localStorage.removeItem(TOKEN_KEY)
}

// ── axios 实例 ────────────────────────────────────────────

export class UnauthorizedError extends Error {}

export const adminApi = axios.create({
  baseURL: (import.meta.env.BASE_URL || '/') + 'api/admin',
  headers: { 'Content-Type': 'application/json' },
})

adminApi.interceptors.request.use((config) => {
  const token = getAdminToken()
  if (token) config.headers['X-Admin-Token'] = token
  // 同时注入统一认证 token（auth.html 门禁页签发；后端优先认这个）
  const authToken = localStorage.getItem('auth_token')
  if (authToken) config.headers['Authorization'] = `Bearer ${authToken}`
  return config
})

adminApi.interceptors.response.use(
  (resp) => resp,
  (error) => {
    if (error?.response?.status === 401) {
      throw new UnauthorizedError('管理口令无效或已过期')
    }
    throw error
  },
)

// 任务中心实例:/api/tasks 不在 /api/admin 前缀下,但共用同一把口令与 401 语义
export const tasksApi = axios.create({
  baseURL: (import.meta.env.BASE_URL || '/') + 'api/tasks',
  headers: { 'Content-Type': 'application/json' },
})

tasksApi.interceptors.request.use((config) => {
  const token = getAdminToken()
  if (token) config.headers['X-Admin-Token'] = token
  const authToken = localStorage.getItem('auth_token')
  if (authToken) config.headers['Authorization'] = `Bearer ${authToken}`
  return config
})

tasksApi.interceptors.response.use(
  (resp) => resp,
  (error) => {
    if (error?.response?.status === 401) {
      throw new UnauthorizedError('管理口令无效或已过期')
    }
    throw error
  },
)

/** 从 axios 错误里取后端 detail(503 配置缺失等场景的可读提示)。 */
export function apiErrorMessage(error: unknown): string {
  const detail = (error as any)?.response?.data?.detail
  if (detail) return String(detail)
  return (error as Error)?.message || '请求失败'
}

// ── 接口封装 ──────────────────────────────────────────────

export async function fetchStats(): Promise<AdminStats> {
  const { data } = await adminApi.get<AdminStats>('/stats')
  return data
}

export async function fetchConversations(params: {
  limit: number
  offset: number
  userId?: string
  q?: string
  /** 插件多选过滤(逗号分隔;空串元素=其他) */
  packs?: string
}): Promise<Paged<AdminConversation>> {
  const { data } = await adminApi.get('/conversations', { params })
  return data
}

export async function fetchConversationTrace(id: string): Promise<ConversationTrace> {
  const { data } = await adminApi.get(`/conversations/${id}/trace`)
  return data
}

export async function deleteConversation(id: string): Promise<void> {
  await adminApi.delete(`/conversations/${id}`)
}

export async function fetchCallLogs(params: {
  limit: number
  offset: number
  convId?: string
  callType?: string
  packName?: string
}): Promise<Paged<CallLogItem>> {
  const { data } = await adminApi.get('/call-logs', { params })
  return data
}

export interface CallStageItem {
  stage: string
  callCount: number
  promptTokens: number
  completionTokens: number
}

export async function fetchCallStats(packName?: string): Promise<{ items: CallStageItem[]; totalTokens: number }> {
  const { data } = await adminApi.get('/call-stats', { params: packName ? { packName } : {} })
  return data
}

export interface AuditEventItem {
  id: string
  user_id: string
  conv_id: string | null
  pack_name: string | null
  resource_type: string
  resource_id: string | null
  action: string
  status: string
  detail: Record<string, unknown> | null
  ip_address: string | null
  duration_ms: number | null
  created_at: string
}

export async function fetchAuditLogs(params: {
  limit: number
  offset: number
  resourceType?: string
  action?: string
  userId?: string
  packName?: string
}): Promise<Paged<AuditEventItem>> {
  const { data } = await adminApi.get('/audit-logs', { params })
  return data
}

export async function fetchPacks(): Promise<PacksPayload> {
  const { data } = await adminApi.get('/packs')
  return data
}

export async function setPackEnabled(name: string, enabled: boolean): Promise<PacksPayload & { loaded?: string[] }> {
  const { data } = await adminApi.post(`/packs/${name}/${enabled ? 'enable' : 'disable'}`)
  return data
}

// ── 插件设置(声明式配置页) ─────────────────────────────────

export interface SettingsField {
  key: string
  type: 'string' | 'int' | 'bool' | 'enum' | 'secret'
  label: string
  env?: string
  default?: unknown
  required?: boolean
  help?: string
  placeholder?: string
  min?: number
  max?: number
  options?: string[]
}

export interface SettingsSchema {
  version?: number
  groups: { key: string; title: string; fields: SettingsField[] }[]
}

export interface PackSettingsPayload {
  name: string
  schema: SettingsSchema
  /** secret 字段为掩码哨兵 "__SET__"(已配置但不回显) */
  values: Record<string, unknown>
  dependency?: DependencyStatus
}

export async function fetchPackSettings(name: string): Promise<PackSettingsPayload> {
  const { data } = await adminApi.get(`/packs/${name}/settings`)
  return data
}

/** 保存插件配置(部分更新:只提交要改的键;secret 留空 = 保持不变)。 */
export async function savePackSettings(
  name: string,
  values: Record<string, unknown>,
): Promise<PackSettingsPayload> {
  const { data } = await adminApi.put(`/packs/${name}/settings`, { values })
  return data
}

/** 重新检测插件依赖(清探针缓存 → 全量评估;满足且启用中则热加载)。 */
export async function recheckPack(name: string): Promise<{
  name: string
  dependency: DependencyStatus
  reloaded: boolean
  loaded?: string[]
}> {
  const { data } = await adminApi.post(`/packs/${name}/recheck`)
  return data
}

// ── 任务中心 ─────────────────────────────────────────────

export type TaskStatus =
  | 'pending' | 'running' | 'retry_scheduled' | 'resumed'
  | 'succeeded' | 'failed' | 'cancelled' | 'interrupted'

export interface TaskItem {
  id: string
  taskType: string
  packName: string
  title: string
  status: TaskStatus
  progress: number
  progressMessage: string
  queueKey: string
  payload: unknown
  result: unknown
  error: string
  createdAt: string
  startedAt: string | null
  finishedAt: string | null
}

export interface TaskLogItem {
  id: number
  taskId: string
  level: 'info' | 'warn' | 'error'
  message: string
  data: unknown
  createdAt: string
}

export interface TaskTypeItem {
  type: string
  packName: string
}

export async function fetchTasks(params: {
  limit: number
  offset: number
  status?: string
  type?: string
  pack?: string
  /** 标题模糊搜索(后端 LIKE 含匹配) */
  title?: string
  /** 只看最近 N 天(0/缺省=不限) */
  days?: number
}): Promise<Paged<TaskItem>> {
  const { data } = await tasksApi.get('', { params })
  return data
}

export async function fetchTaskTypes(): Promise<{ items: TaskTypeItem[] }> {
  const { data } = await tasksApi.get('/types')
  return data
}

export async function fetchTask(taskId: string): Promise<TaskItem> {
  const { data } = await tasksApi.get(`/${taskId}`)
  return data
}

export async function fetchTaskLogs(taskId: string, after = 0): Promise<{ items: TaskLogItem[]; lastId: number }> {
  const { data } = await tasksApi.get(`/${taskId}/logs`, { params: { after } })
  return data
}

export async function cancelTask(taskId: string): Promise<TaskItem> {
  const { data } = await tasksApi.post(`/${taskId}/cancel`)
  return data
}

/** 批量取消:逐个走同一取消语义(已终态幂等跳过)。 */
export async function batchCancelTasks(ids: string[]): Promise<Array<{ id: string; ok: boolean; status?: string; error?: string }>> {
  const { data } = await tasksApi.post('/batch-cancel', { ids })
  return data.items
}

/**
 * 任务实时事件流(SSE 消费器;与主应用 streamSSE 同一套解析逻辑,
 * 这里独立实现是因为管理端需要带 X-Admin-Token 头)。
 *
 * 返回 abort 函数;断流不抛错——调用方可用日志轮询降级补齐。
 */
export function streamTaskEvents(
  taskId: string,
  handlers: {
    onSnapshot?: (d: { task: TaskItem; logs: TaskLogItem[] }) => void
    onProgress?: (d: { taskId: string; progress: number; message: string }) => void
    onLog?: (d: TaskLogItem) => void
    onStatus?: (d: { taskId: string; status: TaskStatus; error?: string }) => void
    onEnd?: () => void
  },
): () => void {
  const controller = new AbortController()
  const base = import.meta.env.BASE_URL || '/'
  fetch(`${base}api/tasks/${taskId}/events`, {
    headers: { 'X-Admin-Token': getAdminToken() || '', 'Authorization': `Bearer ${localStorage.getItem('auth_token') || ''}` },
    signal: controller.signal,
  })
    .then(async (resp) => {
      if (!resp.ok || !resp.body) throw new Error(`HTTP ${resp.status}`)
      const reader = resp.body.getReader()
      const decoder = new TextDecoder()
      let buf = ''
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        buf += decoder.decode(value, { stream: true })
        let idx: number
        while ((idx = buf.indexOf('\n\n')) >= 0) {
          const frame = buf.slice(0, idx)
          buf = buf.slice(idx + 2)
          let event = 'message'
          const dataLines: string[] = []
          for (const line of frame.split('\n')) {
            if (line.startsWith('event: ')) event = line.slice(7).trim()
            else if (line.startsWith('data: ')) dataLines.push(line.slice(6))
          }
          if (!dataLines.length) continue
          try {
            const data = JSON.parse(dataLines.join('\n'))
            if (event === 'snapshot') handlers.onSnapshot?.(data)
            else if (event === 'progress') handlers.onProgress?.(data)
            else if (event === 'log') handlers.onLog?.(data)
            else if (event === 'status') handlers.onStatus?.(data)
          } catch { /* 忽略无法解析的帧(如心跳注释) */ }
        }
      }
    })
    .catch(() => { /* 断流:调用方用轮询兜底 */ })
    .finally(() => handlers.onEnd?.())
  return () => controller.abort()
}

// ── 知识图谱插件(/api/packs/knowledge_graph;管理端口令 + 用户级 search) ──

export interface KgEntityTypeDef {
  key: string; label: string; description: string; examples?: string[]; color?: string
}
export interface KgRelationTypeDef {
  key: string; label: string; description: string; domain?: string[]; range?: string[]; color?: string
}
export interface KgSchema {
  schema_mode?: 'strict' | 'semi_open'
  entity_types?: KgEntityTypeDef[]
  relation_types?: KgRelationTypeDef[]
  pending_types?: { kind: 'entity' | 'relation'; key: string; label: string }[]
  pending_schema_induction?: {
    entity_types: KgEntityTypeDef[]; relation_types: KgRelationTypeDef[]
    induced_at?: string; sample_count?: number
  }
}
export interface KgKnowledgeBase {
  id: string; name: string; description: string
  schema: KgSchema | null; schemaTemplate: string
  embeddingModel: string; vectorDim: number | null; vectorEnabled: boolean
  status: string; createdAt: string; updatedAt: string
  docCount?: number; entityTotal?: number; relationTotal?: number
  graph?: { entities: number; relations: number }
  /** 层级树(10-15):kb=知识库 | folder=纯分组目录;parentId 指向目录(顶层 null) */
  kind?: 'kb' | 'folder'
  parentId?: string | null
  /** D33 建库向导:库级分段参数(键与插件设置同名;null=未配置回退插件设置) */
  chunkParams?: KgChunkParams | null
}
/** D33:库级分段参数(建库向导配置/设置页重配;范围与后端校验一致) */
export interface KgChunkParams {
  chunk_target_chars?: number
  chunk_overlap_chars?: number
  chunk_max_chars?: number
  chunk_structural_max_chars?: number
  vector_subchunk_chars?: number
}
/** 层级树节点:folder 带 children 递归;kb 叶子带文档/实体/关系计数 */
export interface KgTreeNode extends KgKnowledgeBase {
  kind: 'kb' | 'folder'
  parentId: string | null
  children?: KgTreeNode[]
}
export interface KgDocument {
  id: string; kbId: string; filename: string; mimeType: string
  sizeBytes: number; contentHash: string
  importStatus: 'uploaded' | 'importing' | 'succeeded' | 'partial' | 'failed'
  chunkCount: number; entityCount: number; relationCount: number
  error: string; createdAt: string; updatedAt: string
  /** D7 文档元数据(检索过滤维度;空对象=未打标);fullChunk=整块模式开关(2026-12-03) */
  docMetadata?: Record<string, string | string[] | boolean>
}
export interface KgGraphNode {
  id: string; name: string; normalized?: string; type: string
  description: string; aliases: string[]; sourceDocs: string[]
  typeStatus?: string
  /** 上位词(上位类属):族内检索的锚点,节点详情面板展示 */
  hypernyms?: string[]
}
export interface KgGraphEdge {
  id: string; source: string; target: string; type: string
  description: string; evidence: string; docId: string
  /** 聚合边:被多少个块独立抽出(跨章支持度,关系强度信号) */
  supportChunks?: number
  /** 跨块的全部证据原文(聚合保留,截前 5 条) */
  evidences?: string[]
}
export interface KgGraphData { nodes: KgGraphNode[]; edges: KgGraphEdge[] }

export interface KgTemplate {
  key: string; title: string; description: string
  entityCount: number; relationCount: number
}

export interface KgSearchResult {
  answer: string
  kb: { id: string; name: string }
  subgraph: KgGraphData
  chunks: { chunkId: string; docName?: string; score?: number; seq?: number; text: string }[]
  sources: { entities: string[]; chunks: { docName?: string; score?: number; seq?: number; childSeq?: number; parentContext?: boolean; text?: string }[] }
}

// pack API axios 实例(与 admin 同一把口令;search 用户级也经它,缺省 anonymous)
export const kgApi = axios.create({
  baseURL: (import.meta.env.BASE_URL || '/') + 'api/packs/knowledge_graph',
  headers: { 'Content-Type': 'application/json' },
})
kgApi.interceptors.request.use((config) => {
  const token = getAdminToken()
  if (token) config.headers['X-Admin-Token'] = token
  const authToken = localStorage.getItem('auth_token')
  if (authToken) config.headers['Authorization'] = `Bearer ${authToken}`
  return config
})
kgApi.interceptors.response.use(
  (resp) => resp,
  (error) => {
    if (error?.response?.status === 401) throw new UnauthorizedError('管理口令无效或已过期')
    throw error
  },
)

// ── 智能问数插件(/api/packs/chatbi;管理端数据源/语义层 + 用户级 M4) ──
// 双 token 与 kgApi 同模式: X-Admin-Token(管理口令) + Authorization Bearer
// (auth.html 门禁签发;后端全局中间件优先校验 Bearer——此前页面自写 fetch
// 只带 X-Admin-Token 被 401 拦截, 数据源列表"空且无网络请求"假象)
export const chatbiApi = axios.create({
  baseURL: (import.meta.env.BASE_URL || '/') + 'api/packs/chatbi',
  headers: { 'Content-Type': 'application/json' },
})
chatbiApi.interceptors.request.use((config) => {
  const token = getAdminToken()
  if (token) config.headers['X-Admin-Token'] = token
  const authToken = localStorage.getItem('auth_token')
  if (authToken) config.headers['Authorization'] = `Bearer ${authToken}`
  return config
})
chatbiApi.interceptors.response.use(
  (resp) => resp,
  (error) => {
    if (error?.response?.status === 401) throw new UnauthorizedError('管理口令无效或已过期')
    throw error
  },
)

export async function fetchKgKbs(): Promise<KgKnowledgeBase[]> {
  const { data } = await kgApi.get('/kbs')
  return data.items
}
/** 层级树(10-15):顶层列表,folder 节点带 children 递归;排序 folder 先于 kb */
export async function fetchKgKbTree(): Promise<KgTreeNode[]> {
  const { data } = await kgApi.get('/kbs/tree')
  return data.items
}
export async function fetchKgTemplates(): Promise<KgTemplate[]> {
  const { data } = await kgApi.get('/kbs/templates')
  return data.items
}
export async function createKgKb(payload: {
  name: string; description?: string; template?: string; parent_id?: string | null
  chunk_params?: KgChunkParams
}): Promise<KgKnowledgeBase> {
  const { data } = await kgApi.post('/kbs', payload)
  return data
}
/** 新建文件夹(纯分组目录,不存文档);parentId 缺省顶层 */
export async function createKgFolder(
  name: string, parentId?: string | null,
): Promise<KgTreeNode> {
  const { data } = await kgApi.post('/kbs',
    { name, kind: 'folder', parent_id: parentId ?? null })
  return data
}
/** 移动节点:换父目录/提顶层;环/非目录父 → 后端 422 */
export async function moveKbNode(
  id: string, parentId: string | null,
): Promise<KgTreeNode> {
  const { data } = await kgApi.put(`/kbs/${id}/move`, { parent_id: parentId })
  return data
}
export async function updateKgKb(id: string, payload: { name?: string; description?: string; schema?: KgSchema; chunk_params?: KgChunkParams }): Promise<KgKnowledgeBase> {
  const { data } = await kgApi.put(`/kbs/${id}`, payload)
  return data
}
/** D7 文档元数据:检索过滤维度({"部门":"销售"}扁平键值;doc_filter 匹配)。 */
export async function setKgDocMetadata(
  kbId: string, docId: string, metadata: Record<string, string | string[]>,
): Promise<{ id: string; docMetadata: Record<string, unknown> }> {
  const { data } = await kgApi.put(
    `/kbs/${kbId}/documents/${docId}/metadata`, { metadata })
  return data
}

/** D32 标注回复:问题→标准答案(相似≥0.90 命中直接返回不走检索)。
 * triggers=触发问法(固定问答):原样问出即确定命中,零模型调用;
 * 未命中仍走语义相似(并集,triggers 只增加命中面)。 */
export interface KgAnnotation {
  id: string
  kbId: string
  question: string
  answer: string
  triggers?: string[]
  enabled: boolean
  source: string
  createdAt?: string
  updatedAt?: string
}
export async function fetchKgAnnotations(kbId: string): Promise<KgAnnotation[]> {
  const { data } = await kgApi.get(`/kbs/${kbId}/annotations`)
  return data.items
}
export async function saveKgAnnotation(
  kbId: string, annotationId: string | null, question: string, answer: string,
  triggers?: string[],
): Promise<KgAnnotation> {
  const body = triggers === undefined ? { question, answer } : { question, answer, triggers }
  const { data } = annotationId
    ? await kgApi.put(`/kbs/${kbId}/annotations/${annotationId}`, body)
    : await kgApi.post(`/kbs/${kbId}/annotations`, body)
  return data
}
export async function setKgAnnotationEnabled(
  kbId: string, annotationId: string, enabled: boolean,
): Promise<unknown> {
  return kgApi.put(`/kbs/${kbId}/annotations/${annotationId}`, { enabled })
}
export async function deleteKgAnnotation(kbId: string, annotationId: string): Promise<unknown> {
  return kgApi.delete(`/kbs/${kbId}/annotations/${annotationId}`)
}
/** D33 建库向导:分段实时预览——与导入同一条切块代码路径,预览=导入。 */
export interface KgChunkPreviewItem {
  seq: number; charCount: number; preview: string; subChunks: number
}
export interface KgChunkPreviewResult {
  filename: string; textChars: number
  chunks: KgChunkPreviewItem[]
  stats: { chunkCount: number; subChunkTotal: number; minChars: number; maxChars: number; avgChars: number }
}
export async function kgChunkPreview(
  file: File, params: Required<KgChunkParams>,
): Promise<KgChunkPreviewResult> {
  const form = new FormData()
  form.append('file', file)
  form.append('target', String(params.chunk_target_chars))
  form.append('overlap', String(params.chunk_overlap_chars))
  form.append('max_chars', String(params.chunk_max_chars))
  form.append('structural_max', String(params.chunk_structural_max_chars))
  form.append('vector_sub', String(params.vector_subchunk_chars))
  const { data } = await kgApi.post('/kbs/chunk-preview', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
  })
  return data
}
export async function deleteKgKb(id: string): Promise<{ success: boolean; cleanupErrors: string[] }> {
  const { data } = await kgApi.delete(`/kbs/${id}`)
  return data
}
export async function fetchKgDocuments(kbId: string): Promise<KgDocument[]> {
  const { data } = await kgApi.get(`/kbs/${kbId}/documents`)
  return data.items
}
export async function uploadKgDocuments(
  kbId: string, files: File[],
  onProgress?: (percent: number) => void,
): Promise<{ filename: string; ok: boolean; reason?: string; document?: KgDocument }[]> {
  const form = new FormData()
  files.forEach((f) => form.append('files', f))
  const { data } = await kgApi.post(`/kbs/${kbId}/documents`, form, {
    headers: { 'Content-Type': 'multipart/form-data' },
    // 大文件上传进度(axios/XHR 原生支持;不给回调时零开销)
    onUploadProgress: onProgress ? (e) => {
      if (e.total) onProgress(Math.min(99, Math.round((e.loaded / e.total) * 100)))
    } : undefined,
  })
  return data.items
}
export async function deleteKgDocument(kbId: string, docId: string): Promise<{ success: boolean }> {
  const { data } = await kgApi.delete(`/kbs/${kbId}/documents/${docId}`)
  return data
}
/** 下载已上传的原始文件(浏览器另存为原文件名)。 */
export async function downloadKgDocument(kbId: string, doc: { id: string; filename: string }): Promise<void> {
  const resp = await kgApi.get(`/kbs/${kbId}/documents/${doc.id}/download`, { responseType: 'blob' })
  const url = URL.createObjectURL(resp.data)
  const a = document.createElement('a')
  a.href = url
  a.download = doc.filename
  a.click()
  URL.revokeObjectURL(url)
}
/** D30 批量删除(部分失败不回滚,逐条结果如实返回)。 */
export async function batchDeleteKgDocuments(kbId: string, docIds: string[]): Promise<{
  deleted: number; failed: number; results: { docId: string; ok: boolean; error?: string }[]
}> {
  const { data } = await kgApi.post(`/kbs/${kbId}/documents/batch-delete`, { doc_ids: docIds })
  return data
}
/** D30 使用检查:块命中按文档聚合(D29 数据的治理视图)。 */
export async function fetchKgUsage(kbId: string): Promise<{
  items: { docId: string; filename: string; chunkCount: number;
           hitTotal: number; hitChunks: number; topHit: number; error?: string }[]
}> {
  const { data } = await kgApi.get(`/kbs/${kbId}/usage`)
  return data
}
export async function importKgDocument(kbId: string, docId: string, force = false): Promise<TaskItem> {
  const { data } = await kgApi.post(`/kbs/${kbId}/documents/${docId}/import`, { force })
  return data
}

/** 单文件整块模式开关(与筑基侧 25925e04 同源,2026-12-03):
 *  metadata.fullChunk 标记 + 强制重新解析。开启后短表格类文档(强检
 *  目录整表等)按分段上限解析成单父块+单子块,检索原样整块返回(不回
 *  带父窗);关闭恢复常规分段。默认关闭。 */
export async function toggleKgDocumentFullChunk(
  kbId: string,
  docId: string,
  enabled: boolean,
): Promise<{ ok: boolean; docId: string; fullChunk: boolean }> {
  const { data } = await kgApi.post(`/kbs/${kbId}/documents/${docId}/full-chunk`, { enabled })
  return data
}

/** 文档块明细(导入状态可视 + 定向重试依据)。 */
export interface KgChunkItem {
  id: string
  seq: number
  status: 'done' | 'failed' | 'pending'
  charCount: number
  preview: string
}
export interface KgChunksPayload {
  items: KgChunkItem[]
  summary: { total: number; done: number; failed: number; pending: number }
}
export async function fetchKgChunks(kbId: string, docId: string): Promise<KgChunksPayload> {
  const { data } = await kgApi.get(`/kbs/${kbId}/documents/${docId}/chunks`)
  return data
}
/** 定向重抽:只补指定块(非 done 生效)。 */
export async function retryKgChunks(kbId: string, docId: string, chunkIds: string[]): Promise<TaskItem> {
  const { data } = await kgApi.post(`/kbs/${kbId}/documents/${docId}/import`, { chunk_ids: chunkIds })
  return data
}

/** D27 块编辑:单块全文(编辑器数据源;列表接口只给 80 字预览)。 */
export interface KgChunkFull {
  id: string; seq: number; text: string; charCount: number
  status: 'done' | 'failed' | 'pending'
}
export async function fetchKgChunkText(kbId: string, docId: string, chunkId: string): Promise<KgChunkFull> {
  const { data } = await kgApi.get(`/kbs/${kbId}/documents/${docId}/chunks/${chunkId}`)
  return data
}
/** D27 块编辑:改文本 → 仅重嵌该块向量(图谱不动,需重导同步)。 */
export async function updateKgChunk(
  kbId: string, docId: string, chunkId: string, text: string,
): Promise<{ chunk: KgChunkFull; vectorUpdated: boolean; warning: string | null }> {
  const { data } = await kgApi.put(`/kbs/${kbId}/documents/${docId}/chunks/${chunkId}`, { text })
  return data
}

/** 单块的抽取产出(实体/关系,块级溯源)。 */
export interface KgChunkExtraction {
  entities: { name: string; type?: string; description?: string }[]
  relations: { source: string; target: string; type: string; description?: string; evidence?: string }[]
}
export async function fetchKgChunkExtraction(kbId: string, docId: string, chunkId: string): Promise<KgChunkExtraction> {
  const { data } = await kgApi.get(`/kbs/${kbId}/documents/${docId}/chunks/${chunkId}/extraction`)
  return data
}
export async function importKgAll(kbId: string, force = false): Promise<{ tasks: TaskItem[]; skipped: { docId: string; reason: string }[] }> {
  const { data } = await kgApi.post(`/kbs/${kbId}/import`, { force })
  return data
}
export async function induceKgSchema(kbId: string, sampleChunks = 8): Promise<TaskItem> {
  const { data } = await kgApi.post(`/kbs/${kbId}/schema/induce`, { sample_chunks: sampleChunks })
  return data
}

export async function fetchKgGraph(kbId: string, params: { q?: string; types?: string }): Promise<KgGraphData> {
  const { data } = await kgApi.get(`/kbs/${kbId}/graph`, { params })
  return data
}
export async function expandKgNode(kbId: string, nodeId: string): Promise<KgGraphData> {
  const { data } = await kgApi.get(`/kbs/${kbId}/graph/expand`, { params: { node_id: nodeId } })
  return data
}

/** P0#2 检索测试页:retrieve-test 逐词命中/截断水位/向量降级(管理端诊断数据)。 */
export interface KgTermDetail { term: string; matched: string | null; type: string | null }
export interface KgRetrieveDiagnostics {
  termDetail: KgTermDetail[]
  nodesTruncated: boolean | null
  edgesTruncated: boolean | null
  maxNodes: number | null
  maxEdges: number | null
  vectorDegraded: boolean
  /** 图谱零命中时全文兜底命中的片段数(P2#12 第三路;0=未触发) */
  fulltextHits?: number
  /** 父子回带成功回带父块上下文的片段数(0=向量路无回带:全文兜底命中/零召回/降级,均为正常态非故障) */
  parentContextHits?: number
  /** 文档实体收敛:命中 document 实体点名的文档 ID 集(未点名不出现) */
  docScopeFromEntity?: string[]
  /** 收敛后指定文档内零召回,已放开全库重查 */
  docScopeRelaxed?: boolean
}
export interface KgRetrieveTestResult {
  kb: { id: string; name: string }
  intent: { entities: string[]; keywords: string[]; hop: number } | null
  seeds: { id?: string; name: string; type?: string | null }[]
  subgraph: { nodes: { id: string; name: string; type?: string | null }[]
              edges: { source: string; target: string; type: string }[] }
  chunks: { docId?: string; docName?: string; seq?: number; childSeq?: number
            score?: number; text?: string; source?: string
            parentContext?: boolean; parentChars?: number }[]
  diagnostics: KgRetrieveDiagnostics
}
export async function kgRetrieveTest(
  kbId: string, query: string, topK?: number,
): Promise<KgRetrieveTestResult> {
  const { data } = await kgApi.post(`/kbs/${kbId}/retrieve-test`,
                                    { query, top_k: topK })
  return data
}

// ── 联网搜索(管理端"联网调研"页;SearXNG→google,结果带来源链接) ──

export interface KgWebSearchResultItem { title: string; url: string; content: string }
export interface KgWebSearchResult {
  query: string
  results: KgWebSearchResultItem[]
  cached: boolean
  /** LLM 综合回答(总结式;失败时后端降级为带来源的列表文本) */
  answer: string
  /** 落库成功时的调研记录 id(失败时缺席,改带 logError) */
  logId?: string
  /** 落库失败提示(结果仍可查看;成功时缺席) */
  logError?: string
}
export interface KgWebSearchLog {
  id: string
  query: string
  results: KgWebSearchResultItem[]
  resultCount: number
  cached: boolean
  operator: string
  createdAt: string
  /** 落库时保存的总结回答(旧记录可能为空串,回看时只展示来源卡) */
  answer: string
}
// 联网搜索已独立成 pack:端点前缀 /api/packs/web_search(鉴权头与 kgApi 同源,
// 用同一 axios 实例仅改路径前缀)
// 联网搜索独立 pack 的 API 实例(baseURL=api/packs/web_search;token 拦截器与 kgApi 同款)
export const wsApi = axios.create({
  baseURL: (import.meta.env.BASE_URL || '/') + 'api/packs/web_search',
  headers: { 'Content-Type': 'application/json' },
})
wsApi.interceptors.request.use((config) => {
  const token = getAdminToken()
  if (token) config.headers['X-Admin-Token'] = token
  const authToken = localStorage.getItem('auth_token')
  if (authToken) config.headers['Authorization'] = `Bearer ${authToken}`
  return config
})
export async function kgWebSearch(
  query: string, topK?: number,
): Promise<KgWebSearchResult> {
  const { data } = await wsApi.post('/web-search', { query, top_k: topK })
  return data
}
export async function kgWebSearchLogs(limit?: number): Promise<KgWebSearchLog[]> {
  const { data } = await wsApi.get('/web-search/logs', { params: { limit } })
  return data
}
export async function kgWebSearchLogsClear(): Promise<void> {
  await wsApi.delete('/web-search/logs')
}

// ── MCP 服务管理(注册外部 MCP server + 对外接入 key) ─────────

/** 外部 MCP server 注册行(与 GET /api/admin/mcp/servers 契约对齐)。 */
export interface McpTool {
  name: string
  description: string
}

export interface McpServer {
  id: string
  name: string
  /** 插件引用标识(小写字母/数字/-/_) */
  code: string
  url: string
  /** 服务级说明(说清该系统提供什么业务;能力路由分组标题) */
  description?: string
  headers: Record<string, string>
  timeout: number
  read_timeout: number
  status: 'connected' | 'pending'
  enabled: boolean
  tools_snapshot: McpTool[]
  created_at: string
  updated_at?: string
}

/** 新增/编辑提交体(编辑不改 code)。 */
export interface McpServerBody {
  name: string
  code?: string
  url: string
  description?: string
  headers: Record<string, string>
  timeout: number
  read_timeout: number
}

export async function listMcpServers(): Promise<McpServer[]> {
  const { data } = await adminApi.get('/mcp/servers')
  return data
}

/** 注册(注册即探测;失败 pending 不阻塞,如实返回)。 */
export async function createMcpServer(body: McpServerBody): Promise<McpServer> {
  const { data } = await adminApi.post('/mcp/servers', body)
  return data
}

/** 改配置(改完重探测)。 */
export async function updateMcpServer(id: string, body: Omit<McpServerBody, 'code'>): Promise<McpServer> {
  const { data } = await adminApi.put(`/mcp/servers/${id}`, body)
  return data
}

export async function deleteMcpServer(id: string): Promise<void> {
  await adminApi.delete(`/mcp/servers/${id}`)
}

/** 启用/停用外部 server(停用后插件调用即报"已停用")。 */
export async function toggleMcpServer(id: string, on: boolean): Promise<McpServer> {
  const { data } = await adminApi.post(`/mcp/servers/${id}/${on ? 'enable' : 'disable'}`)
  return data
}

/** 手动重探测(回写 status + tools_snapshot)。 */
export async function refreshMcpServer(id: string): Promise<McpServer> {
  const { data } = await adminApi.post(`/mcp/servers/${id}/refresh`)
  return data
}

/** 对外接入 key(admin 门控回显明文;订阅系统模式:系统生成+可刷新)。 */
export async function fetchMcpKeyStatus(): Promise<{ configured: boolean; apiKey: string }> {
  const { data } = await adminApi.get('/settings/mcp')
  return data
}

/** 生成/轮换 MCP API Key(旧 key 约 5 秒内失效)。 */
export async function refreshMcpKey(): Promise<{ configured: boolean; apiKey: string }> {
  const { data } = await adminApi.post('/settings/mcp/refresh-key')
  return data
}

// ── 小工具 ────────────────────────────────────────────────

/** ISO 时间戳 → 本地可读时间(列表展示用)。 */
export function fmtTime(iso: string | null | undefined): string {
  if (!iso) return '-'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

/** 会话/日志 ID 截断展示(全量太长,前 8 位足够人眼区分)。 */
export function shortId(id: string | null | undefined): string {
  if (!id) return '-'
  return id.length > 8 ? `${id.slice(0, 8)}…` : id
}

