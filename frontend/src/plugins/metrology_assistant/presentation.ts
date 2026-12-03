export interface MetrologyView {
  kind: 'knowledge' | 'progress' | 'notice' | 'instrument' | 'table' | 'websearch'
  title: string
  answer?: string
  /** websearch 卡:原始制品(结果列表/角标),ResultCard 透传给 WebSearchResultCard */
  webArtifact?: Record<string, any>
  decision?: string
  status?: string
  fields?: { label: string; value: string }[]
  records?: { label: string; value: string }[][]
  columns?: string[]
  rows?: string[][]
  rowTotal?: number
}

const INSTRUMENT_KEYS = ['name', 'model', 'measureRange', 'accuracy', 'feeYuan',
  'mandatoryL1', 'mandatoryL2', 'periodMonths', 'regulation']

/** decision 枚举 → 中文标签(knowledge 结论卡与流式卡共用;与筑基侧
 *  6c196a9e 同源,流式卡从模块级取,未到 value 时不显示徽标)。 */
export const DECISION_LABELS: Record<string, string> = {
  mandatory: '属于强制检定', not_mandatory: '不属于强制检定',
  answered: '已答复', supported: '具备资质', not_supported: '不在承接范围',
  uncertain: '无法确定',
}

function instrumentFields(record: any, labels: Record<string, string>) {
  return INSTRUMENT_KEYS.map((key) => {
    const value = record?.[key]
    if (value === null || value === undefined || value === '') return null
    const text = key === 'periodMonths' ? `${value} 个月`
      : key === 'feeYuan' ? `${value} 元` : String(value)
    return { label: labels[key] || key, value: text }
  }).filter((f): f is { label: string; value: string } => f !== null)
}

export function metrologyPresentation(msg: any, labels: Record<string, string> = {}): MetrologyView | null {
  if (msg?.role !== 'assistant' || msg.kind === 'error-diag' || msg.needsClarification) return null
  const art = msg.dataResult
  if (!art) return null
  if (art.type === 'metrology_progress' && art.orderNo && art.status) {
    const keys = ['orderNo', 'instrument', 'status', 'progress', 'currentStep', 'eta', 'reportNo', 'finishedAt', 'validUntil', 'queriedAt']
    return { kind: 'progress', title: '检测进度', status: art.status,
      fields: keys.filter(key => art[key] !== undefined && art[key] !== null && art[key] !== '')
        .map(key => ({ label: labels[key] || key, value: String(art[key]) })) }
  }
  if (art.type === 'metrology_notice' && typeof art.message === 'string' && art.message.trim()) {
    return { kind: 'notice', title: art.title || '业务提示', status: art.status, answer: art.message }
  }
  // 通用表格卡(能力导入的缺省卡): columns/rows 直出,超 20 行折叠提示
  if (art.type === 'metrology_table' && Array.isArray(art.columns) && art.columns.length) {
    const rows = (Array.isArray(art.rows) ? art.rows : []).slice(0, 20)
      .map((row: any[]) => (Array.isArray(row) ? row : [row]).map((cell: any) =>
        cell === null || cell === undefined ? '' : String(cell)))
    const total = typeof art.rowTotal === 'number' ? art.rowTotal : rows.length
    return { kind: 'table', title: '查询结果', columns: art.columns.map(String), rows, rowTotal: total }
  }
  if (art.type === 'metrology_instrument' && Array.isArray(art.instruments)) {
    // 同名多行(不同量程不同价)逐条成卡,不丢行;无可用字段则回落文字摘要
    const records = art.instruments
      .map((record: any) => instrumentFields(record, labels))
      .filter((fields: { label: string; value: string }[]) => fields.length)
    return records.length ? { kind: 'instrument', title: '器具价目信息', records } : null
  }
  // 联网搜索直连产物(借类型模式,照 kg_search_result 先例):
  // 客服 other 分支直连 web_search pack 底层产出的总结卡
  if (art.type === 'web_search_result' && art.pack === 'metrology_assistant'
      && typeof art.answer === 'string' && art.answer.trim()
      && Array.isArray(art.results)) {
    return { kind: 'websearch', title: '联网搜索', webArtifact: art }
  }
  // pack 协议前的历史制品无 pack 字段,但有 scenario 标识同样放行
  if (art.type !== 'kg_search_result'
      || (art.pack !== 'metrology_assistant' && !art.scenario)) return null
  const answer = art.answer
  if (answer && typeof answer === 'object' && typeof answer.conclusion === 'string' && Array.isArray(answer.evidence)) {
    const evidence = answer.evidence.map((item: any) => {
      const refs = Array.isArray(item.chunk_refs) ? item.chunk_refs.filter((n: any) => Number.isInteger(n) && n > 0 && n <= (art.sources?.chunks?.length || 0)) : []
      return `${item.text || ''} ${refs.map((n: number) => `[片段:${n}]`).join(' ')}`.trim()
    }).filter(Boolean)
    return { kind: 'knowledge', title: art.scenario || '知识问答',
      decision: DECISION_LABELS[answer.decision] || answer.decision,
      answer: [answer.conclusion, evidence.length ? `**依据**\n\n${evidence.map((text: string) => `- ${text}`).join('\n')}` : (answer.evidence_gap ? `**依据缺口**\n\n${answer.evidence_gap}` : ''),
        answer.suggestion ? `**建议**\n\n${answer.suggestion}` : ''].filter(Boolean).join('\n\n') }
  }
  const legacy = typeof answer === 'string' && answer.trim() ? answer : msg.content
  return typeof legacy === 'string' && legacy.trim() ? { kind: 'knowledge', title: art.scenario || '知识问答', answer: legacy } : null
}
