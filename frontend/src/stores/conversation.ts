// =============================================================================
// 模块说明：全局会话状态 Store（Pinia）
// -----------------------------------------------------------------------------
// 类比 Java：相当于一个 @Service + @Singleton 的全局状态 Bean，
// 在整个应用中只有一份实例，所有组件共享读写同一份状态。
//
// Pinia 用法说明（setup 写法）：
//   defineStore('名字', () => { ... setup 函数 ... })
//   setup 函数里用 ref/reactive 声明状态、computed 声明派生值、function 声明动作，
//   最后 return 出去，外部组件即可访问。
// =============================================================================

// defineStore：定义一个 store（类比 Spring 定义一个 Bean）
import { defineStore } from 'pinia'
// ref：声明响应式基本值（类比 Java 的 ObservableValue / SimpleObjectProperty）
//       —— 修改 .value 会自动通知所有依赖它的视图刷新
// computed：声明懒计算的派生值（类似 Java getter，但带缓存；依赖不变时不重算）
import { ref, computed } from 'vue'
// 仅导入类型（编译期检查，运行时不打包）
import type { ClarificationOption, ClarificationQuestion, Conversation, FormConfig, Message, StreamingConclusionState } from '../types'
// 统一消费普通发送、追问恢复与继续生成返回的结果契约
import { applyConversationResult } from './conversationResult'
import * as api from '../services/api'
// HostPort：嵌入模式读取宿主上下文（最新配置 + 服务地址表），注入每次 chat 请求
import { getHostPort, CONTEXT_KEY_ARTIFACT, isLightEmbed } from '../composables/hostPort'
import { classifyError } from '../utils/errorDiag'

/**
 * 嵌入模式下组装发给后端的附加上下文（每次发消息前调用）。
 * 返回三态：
 *   - undefined：非嵌入模式（无宿主），请求不带 context/services；
 *   - null：嵌入模式但拉取宿主上下文失败（链路异常）——调用方必须拦截并报错，
 *     不能静默降级（否则 AI 基于空配置回答，用户只会看到"我没拿到表单"的误导）；
 *   - 对象：成功，context.artifact 为宿主最新画布。
 */
// 导出供协议链路测试（hostPort.test.ts）直接驱动；运行时仅本 store 使用
export async function refreshEmbedContext() {
  const port = getHostPort()
  if (!port.connected) return undefined

  // embed 模式的 URL 参数通道:?packs=knowledge_graph → 单插件直通。
  const urlQuery = new URLSearchParams(window.location.search)

  // 轻嵌入(isLightEmbed):跳过宿主握手(无宿主时 getContext 要 10s
  // 超时×2=20s,每条消息都卡),直接走轻嵌入路径
  if (isLightEmbed()) {
    // URL packs 声明:?packs=knowledge_graph → 单插件直通(嵌入测试页
    // 指定只跑知识库插件,欢迎页标题/示例跟随该插件的 display)
    const urlPacks = urlQuery.get('packs')?.trim()
    return {
      context: { [CONTEXT_KEY_ARTIFACT]: null, revision: null, contextKey: localStorage.getItem('embedded_context_key') || undefined },
      services: undefined,
      packs: urlPacks ? urlPacks.split(',').map(p => p.trim()).filter(Boolean) : undefined,
    }
  }

  // 拉宿主最新画布;失败先重试一次(瞬时抖动),仍失败则判链路异常
  let hostCtx = await port.getContext()
  if (!hostCtx) {
    await new Promise((r) => setTimeout(r, 300))
    hostCtx = await port.getContext()
  }
  if (!hostCtx) return null // 链路异常:让调用方拦截
  const contextKey = localStorage.getItem('embedded_context_key') || undefined
  const services = (port as any).hostServices as Record<string, string> | undefined
  // 宿主 INIT 声明的插件链路集（packs）原样沿用到 chat 请求——与 INIT
  // 同名同义：单插件宿主（表单/列表/流程设计器）后端直通（零 LLM）；
  // 多插件声明后端在子集内路由（候选收窄）
  const packs = port.packs
  return {
    context: {
      [CONTEXT_KEY_ARTIFACT]: hostCtx.artifact ?? undefined,
      revision: hostCtx.revision ?? null,
      contextKey,
    },
    services: services || undefined,
    packs: packs ?? undefined,
    pack_params: hostCtx.packParams ?? undefined,
  }
}

// 定义并导出名为 'conversation' 的 store 工厂。
// 注意：use 开头 + 返回组合式对象的写法称为 "Setup Store"（Pinia 推荐写法）。
export const useConversationStore = defineStore('conversation', () => {
  // ---------------- 响应式状态（State）----------------
  // 每一个 ref() 就是一个独立可变、可被追踪的状态单元。
  const conversations = ref<Conversation[]>([])        // 历史会话列表
  const currentConversation = ref<Conversation | null>(null)  // 当前选中的会话
  const messages = ref<Message[]>([])                  // 当前会话的消息列表
  const currentConfig = ref<FormConfig | null>(null)    // 当前最新生成的表单配置
  // diff 基线：AI 产出与之对比，渲染红删绿增变更视图（GitLab 风格）。
  // 语义 = 「画布上/上一版的配置」：嵌入模式取宿主 GET_CONTEXT 的 artifact、
  // 应用成功后取应用版；独立模式兜底为上一份 AI 产出。
  const baselineConfig = ref<FormConfig | null>(null)

  /** 设置 diff 基线（深拷贝断开引用，避免后续修改互相污染）。 */
  function setBaseline(cfg: FormConfig) {
    baselineConfig.value = JSON.parse(JSON.stringify(cfg))
  }
  const loading = ref(false)                            // 是否正在加载（列表/详情）
  // 联网搜索开关(用户裁决):对话窗口可切换;开=pack_params 下发
  // web_search.enabled(web_search 独立 pack 名字空间)。
  // localStorage 持久化(跨刷新沿用用户偏好),嵌入/独立两种模式共用。
  const webSearchEnabled = ref(localStorage.getItem('web_search_enabled') === '1')
  function setWebSearch(on: boolean) {
    webSearchEnabled.value = on
    localStorage.setItem('web_search_enabled', on ? '1' : '0')
  }
  const streaming = ref(false)                          // 是否正在流式生成中（SSE 进行中）
  const stageMessage = ref('')                          // 当前阶段的提示文案（如"正在生成..."）
  const currentStage = ref('')                          // 当前阶段标识（如 "generate"）
  const pipelineSteps = ref<any[]>([])                  // 动态 pipeline 步骤定义（由后端推送）
  // 回答增量缓冲(打字机):kg.answer 流式 delta 累积,渐进渲染;
  // result 到达后清空(权威答案随 result 落 messages,渲染以它为准)
  const streamingAnswer = ref('')

  // 结论卡增量缓冲(与筑基侧 6c196a9e 同源,2026-12-03 强检/检测耗时/
  // 资质结论流式):conclusion_delta 字段级事件合并到这里,ChatPanel 渲染
  // 流式结论卡;result 到达后清空(权威结论卡随 result 落 messages,渲染
  // 以它为准)
  const streamingConclusion = ref<StreamingConclusionState | null>(null)

  /** 按 field 合并一条 conclusion_delta 事件(展示层尽力,result 为准)。 */
  function applyConclusionDelta(data: Record<string, any>) {
    if (!data?.field) return
    if (!streamingConclusion.value) {
      streamingConclusion.value = { conclusion: '', evidence: [], suggestion: '' }
    }
    const s = streamingConclusion.value
    if (data.field === 'decision' && typeof data.value === 'string') {
      s.decision = data.value
    } else if (data.field === 'conclusion' && typeof data.delta === 'string') {
      s.conclusion += data.delta
    } else if (data.field === 'suggestion' && typeof data.delta === 'string') {
      s.suggestion += data.delta
    } else if (data.field === 'evidence_item' && data.item && typeof data.item === 'object') {
      const idx = typeof data.index === 'number' ? data.index : s.evidence.length
      s.evidence[idx] = { text: String(data.item.text ?? ''), chunk_refs: data.item.chunk_refs }
    }
  }

  function clearStreamingConclusion() {
    streamingConclusion.value = null
  }

  // ---------------- 派生状态（Computed / getter）----------------

  // 最后一条消息是否是追问（用于输入框提示文案切换）
  // computed 类似 Java 的懒 getter：依赖（messages/streaming）变化时才重算
  const pendingClarification = computed(() => {
    // 流式进行中不显示追问态
    if (streaming.value) return false
    const last = messages.value[messages.value.length - 1]
    // 最后一条是 assistant 且带 needsClarification 标记 → 处于追问态
    return last?.role === 'assistant' && last?.needsClarification === true
  })

  // 是否为嵌入模式：URL 带 embed=true，或当前窗口被 iframe 嵌入（有父窗口）
  const isEmbedded = computed(() => {
    const params = new URLSearchParams(window.location.search)
    return params.get('embed') === 'true' || window.parent !== window
  })

  // 当前配置的格式化信息(从最近一条带 formattedData 的消息提取)
  // 这是一个私有 computed（下划线前缀表示内部使用，未在 return 中暴露）
  const _latestFormattedData = computed(() => {
    // 从后往前找第一条带 formattedData 的消息（最新的那条）
    for (let i = messages.value.length - 1; i >= 0; i--) {
      const msg = messages.value[i]
      if (msg.formattedData) return msg.formattedData
    }
    return null
  })

  // 最近一条数据制品消息(右侧面板"数据"视图用:chatbi 图表/SQL/表格等)
  const latestDataMessage = computed(() => {
    for (let i = messages.value.length - 1; i >= 0; i--) {
      const msg = messages.value[i]
      if (msg.dataResult) return msg
    }
    return null
  })

  // 暴露的派生值：字段数、表单名（供 JSON 面板等展示）
  const currentConfigFieldCount = computed(() => _latestFormattedData.value?.fieldCount)
  const currentConfigName = computed(() => _latestFormattedData.value?.formName || _latestFormattedData.value?.title)

  // 链路错误横幅（嵌入模式握手/上下文失败时置位，EmbeddedLayout 顶部展示）
  const hostLinkError = ref('')

  // ---------------- 动作（Actions，类比 Service 方法）----------------

  // 会话选择代际:每次切换/新建/删除自增;selectConversation 捕获进入时
  // 的代际,晚到的旧加载按代丢弃。此前的守卫拿"当前 id 是否等于目标 id"
  // 判断,从已载入的会话切到另一个会话时必被误杀(真实事故:第二次载入
  // 历史提示成功但页面不变——第一次能成只因当时 currentConversation
  // 还是 null)。
  let selectionEpoch = 0
  let activeRequest: symbol | null = null

  function clearActiveRequest() {
    activeRequest = null
    streaming.value = false
    stageMessage.value = ''
    currentStage.value = ''
  }

  /**
   * 加载历史会话列表。
   * try/finally 保证无论成功失败都把 loading 置回 false。
   */
  async function loadConversations() {
    loading.value = true
    try {
      conversations.value = await api.listConversations()
    } finally {
      loading.value = false
    }
  }

  /**
   * 选中某个会话：拉取详情并切换当前会话上下文。
   * @param id 会话 ID
   */
  async function selectConversation(id: string) {
    const epoch = ++selectionEpoch
    clearActiveRequest()
    pipelineSteps.value = []
    loading.value = true
    try {
      const conv = await api.getConversation(id)
      // 竞态守卫:加载期间用户又切了会话/新建/删除(代际已变)——本次
      // 晚到的响应作废,以最新选择为准
      if (epoch !== selectionEpoch) return
      currentConversation.value = conv
      // 历史消息里的 dataArtifact(数据型制品快照,如 KG 检索子图)映射到
      // dataResult——前端渲染分支复用 SSE 实时路径的同一条(图谱卡/数据卡)
      messages.value = (conv.messages || []).map((m: any) => {
        const art = m.dataResult ?? m.dataArtifact
        return {
          ...m,
          dataResult: art ?? undefined,
          // chatbi 制品恢复: formattedData 不落库, 从 dataArtifact 同构合成
          // (与 tool.format_result 钩子同构) —— 否则刷新后图表卡/指标标签消失。
          // M4 字段(sql/datasource_id/chart_config)一并合成——历史消息的
          // "加到看板"按钮依赖它们兜底定位, 刷新页面后不再消失。
          formattedData: art?.chart_option
            ? {
                chart: art.chart_option,
                metricHits: art.metric_hits || [],
                rowcount: art.rowcount,
                datasourceName: art.datasource_name,
                truncated: art.truncated,
                chartDegraded: art.chart_degraded,
                persistWarnings: art.persist_warnings || [],
                sql: art.sql,
                datasourceId: art.datasource_id,
                tables: art.tables,
                chartConfig: art.chart_config,
                savedQueryId: art.saved_query_id,
              }
            : undefined,
        }
      })
      currentConfig.value = conv.currentConfig || null
      baselineConfig.value = null  // 切会话：diff 基线随下一轮交互重建
    } finally {
      loading.value = false
    }
  }

  /**
   * 开始新会话:只重置本地上下文,不调后端(懒创建)。
   * 会话在首条消息发出时由后端创建并经 result 事件回传 id——
   * 避免"点一下新建就落库一条 0 消息空会话"(管理端列表曾被这类
   * 空会话刷屏)。侧边栏也不刷新:未入库的会话本就不该出现在列表里。
   */
  function startNewConversation() {
    selectionEpoch++  // 作废在途的历史载入
    clearActiveRequest()
    pipelineSteps.value = []
    currentConversation.value = null
    messages.value = []
    currentConfig.value = null
    baselineConfig.value = null
  }

  /**
   * 删除会话；若删的正是当前会话，则清空当前上下文。
   * @param id 会话 ID
   */
  async function removeConversation(id: string) {
    await api.deleteConversation(id)
    if (currentConversation.value?.id === id) {
      selectionEpoch++  // 清空当前选择,作废在途的历史载入
      clearActiveRequest()
      pipelineSteps.value = []
      currentConversation.value = null
      messages.value = []
      currentConfig.value = null
    }
    await loadConversations()
  }

  /**
   * 统一发送消息——后端自动识别意图（create/modify/general/image）。
   * 前端不再区分 generate/modify，统一调 /api/chat。
   *
   * @param text         用户输入文本
   * @param imageBase64  可选图片 base64（用于图片识别场景）
   * @param structuredAnswers 追问卡片点选项的结构化回答 {header: label}——
   *                     与打字回传的 {text} 是同一 answers 契约;后端工具
   *                     按 header(问题分类)取结构化答案,兼容自由文本
   */
  async function sendMessage(text: string, imageBase64?: string, structuredAnswers?: Record<string, string>) {
    // 空消息或正在流式生成中，直接忽略
    if ((!text.trim() && !imageBase64) || streaming.value) return

    // 追问态必须在锁定 streaming 前读取，锁定后 computed 会隐藏追问态。
    const wasClarifying = pendingClarification.value
    const pendingQuestionId = messages.value.at(-1)?.clarificationQuestions
      ?.find(q => typeof q.question_id === 'string')?.question_id
    const clarifyAnswers = structuredAnswers !== undefined
      ? { ...structuredAnswers, text }
      : wasClarifying
        ? { ...(typeof pendingQuestionId === 'string' ? { __question_id: pendingQuestionId } : {}), text }
        : undefined

    const request = Symbol()
    activeRequest = request
    const originEpoch = selectionEpoch
    let convId = currentConversation.value?.id
    const isStale = () => activeRequest !== request || selectionEpoch !== originEpoch
      || currentConversation.value?.id !== convId
    streaming.value = true
    stageMessage.value = '正在理解您的意图...'
    currentStage.value = ''
    pipelineSteps.value = []
    streamingAnswer.value = ''  // 重置打字机缓冲
    clearStreamingConclusion()  // 重置结论卡流式缓冲

    try {
      // 独立模式首问由 result 回传 id；嵌入模式预创建以绑定 contextKey。
      if (!convId && isEmbedded.value) {
        const contextKey = localStorage.getItem('embedded_context_key') || undefined
        const conv = await api.createConversation('', contextKey)
        if (isStale()) return
        convId = conv.id
        currentConversation.value = conv
        await loadConversations()
        if (isStale()) return
      }

      // 宿主上下文和本地配置只能在当前请求仍拥有窗口时使用。
      const embedCtx = isEmbedded.value ? await refreshEmbedContext() : undefined
      if (isStale()) return
      const localCtx = (!isEmbedded.value && currentConfig.value)
        ? { context: { [CONTEXT_KEY_ARTIFACT]: currentConfig.value } }
        : undefined
      if (embedCtx && embedCtx.context && embedCtx.context[CONTEXT_KEY_ARTIFACT]) {
        setBaseline(embedCtx.context[CONTEXT_KEY_ARTIFACT] as FormConfig)
      }
      if (embedCtx === null) {
        hostLinkError.value = '宿主上下文获取失败：嵌入链路异常，消息未发送。请刷新页面后重试'
        messages.value.push({
          role: 'assistant',
          content: `⚠️ ${hostLinkError.value}`,
        })
        return
      }

      messages.value.push({ role: 'user', content: text })

      // 调用 chat，注册各类 SSE 事件回调（回调内根据事件更新状态/UI）
      // 嵌入模式：附加上下文（宿主最新配置 + 服务地址表），后端据此覆盖会话旧配置
      await api.chat(text, convId || null, {
        // 阶段更新回调
        onStage: (stage, msg) => {
          if (isStale()) return
          stageMessage.value = msg
          currentStage.value = stage
        },
        // 后端下发 pipeline 定义回调
        onPipelineDefinition: (tool, steps) => {
          if (isStale()) return
          // 接收后端发送的 pipeline 定义
          pipelineSteps.value = steps
        },
        // 回答增量(打字机):累积渲染;result 到达后清空(以 result 为准)
        onAnswerDelta: (delta) => {
          if (isStale() || !delta) return
          streamingAnswer.value += delta
        },
        // 结论卡增量(与筑基侧 6c196a9e 同源,强检/检测耗时/资质流式):
        // 字段级事件合并;result 到达后清空(权威结论卡随 result 落 messages)
        onConclusionDelta: (data) => {
          if (isStale()) return
          applyConclusionDelta(data)
        },
          // 统一消费结果契约：普通发送与恢复路径共用同一套分流和字段映射
          onResult: (result) => {
            // 懒创建采纳:首条消息不带 id 发出的会话在此拿到后端回传的新 id,
            // 采纳后后续轮次/刷新/恢复都基于它(见 startNewConversation 注释)。
            if (isStale()) return
            if (result.conversationId && !currentConversation.value) {
              convId = result.conversationId
              currentConversation.value = { id: result.conversationId } as Conversation
              loadConversations()
            }
            const resultState = {
              messages: messages.value,
              currentConfig: currentConfig.value,
              baselineConfig: baselineConfig.value,
            }
            applyConversationResult(result, resultState)
            currentConfig.value = resultState.currentConfig
            baselineConfig.value = resultState.baselineConfig
            stageMessage.value = ''
            currentStage.value = ''
            streamingAnswer.value = ''  // 权威答案已随 result 落地
            clearStreamingConclusion()  // 权威结论卡已随 result 落地
            loadConversations()
          },
        // 出错回调：插入诊断卡消息(P2#15——失败可定位环节+可查链路+可重试,
        // 不再是一行裸文本;分类从错误文本关键词推断,兜底"未知环节")
        onError: (err) => {
          if (isStale()) return
          messages.value.push({
            role: 'assistant',
            content: `错误: ${err}`,
            kind: 'error-diag',
            errorCategory: classifyError(err),
          })
          stageMessage.value = ''
          currentStage.value = ''
          streamingAnswer.value = ''
          clearStreamingConclusion()
        },
        // 流结束回调
        onDone: () => {
          if (isStale()) return
          stageMessage.value = ''
          currentStage.value = ''
          streamingAnswer.value = ''
          clearStreamingConclusion()
        },
      }, clarifyAnswers, imageBase64, (() => {
        // 联网搜索开关并入 pack_params.web_search(嵌入模式与宿主参数
        // 合并,独立模式自建——两种模式同一通路,后端零分支)
        const base = (embedCtx ?? localCtx) as Record<string, any> | null | undefined
        const hostParams = (base?.pack_params ?? {}) as Record<string, any>
        return {
          ...base,
          pack_params: {
            ...hostParams,
            // 联网搜索独立 pack 名字空间(web_search.enabled);客服直连
            // 与 web_search pack 工具的 preflight 都读这一键
            web_search: {
              ...(hostParams.web_search ?? {}),
              enabled: webSearchEnabled.value,
            },
          },
        }
      })())
    } catch (e: any) {  // e: any —— 捕获任意异常并当作 any 处理（才能访问 .message）
      if (isStale()) return
      messages.value.push({
        role: 'assistant',
        content: `请求失败: ${e.message}`,
        kind: 'error-diag',
        errorCategory: classifyError(e.message || ''),
      })
      streamingAnswer.value = ''
      clearStreamingConclusion()
    } finally {
      if (activeRequest === request) clearActiveRequest()
    }
  }

  async function answerClarification(question: ClarificationQuestion, option: ClarificationOption) {
    const answers: Record<string, string> = { [question.header]: option.label }
    if (typeof question.question_id === 'string') answers.__question_id = question.question_id
    await sendMessage(option.label, undefined, answers)
  }

  // D10 历史加载续答:挂起轮断点续跑(该轮 user 已落库,只补 assistant)。
  // 复用 sendMessage 的 SSE 渲染管线(阶段/结果/错误/结束四回调同款),
  // 区别:不 push 用户消息、不带追问答案。
  async function resumePendingAnswer() {
    const convId = currentConversation.value?.id
    if (!convId || streaming.value) return
    const request = Symbol()
    activeRequest = request
    streaming.value = true
    stageMessage.value = '正在继续生成被打断的回答...'
    currentStage.value = ''
    pipelineSteps.value = []
    const originConvId = convId
    const originEpoch = selectionEpoch
    const isStale = () => activeRequest !== request || selectionEpoch !== originEpoch
      || currentConversation.value?.id !== originConvId
    try {
      await api.chatResume(convId, {
        onStage: (stage, msg) => {
          if (isStale()) return
          stageMessage.value = msg
          currentStage.value = stage
        },
        onPipelineDefinition: (tool, steps) => {
          if (isStale()) return
          pipelineSteps.value = steps
        },
        // 打字机:续答路此前漏注册 onAnswerDelta(历史缺口,普通发送有而
        // 续答没有,表现为恢复流期间正文不渐进;与筑基侧 6c196a9e 同源)
        // ——与本轮新增的结论卡增量一起补齐,两路与 sendMessage 同款
        // 合并/清空语义
        onAnswerDelta: (delta) => {
          if (isStale() || !delta) return
          streamingAnswer.value += delta
        },
        onConclusionDelta: (data) => {
          if (isStale()) return
          applyConclusionDelta(data)
        },
        onResult: (result) => {
          if (isStale()) return
          const resultState = {
            messages: messages.value,
            currentConfig: currentConfig.value,
            baselineConfig: baselineConfig.value,
          }
          applyConversationResult(result, resultState)
          currentConfig.value = resultState.currentConfig
          baselineConfig.value = resultState.baselineConfig
          stageMessage.value = ''
          currentStage.value = ''
          streamingAnswer.value = ''
          clearStreamingConclusion()
          // 续答完成:清挂起标记(会话末尾不再悬空)
          if (currentConversation.value) {
            currentConversation.value.pendingResume = false
          }
          loadConversations()
        },
        onError: (err) => {
          if (isStale()) return
          messages.value.push({
            role: 'assistant',
            content: `续答失败: ${err}`,
            kind: 'error-diag',
            errorCategory: classifyError(err || ''),
          })
          stageMessage.value = ''
          currentStage.value = ''
          streamingAnswer.value = ''
          clearStreamingConclusion()
        },
        onDone: () => {
          if (isStale()) return
          stageMessage.value = ''
          currentStage.value = ''
          streamingAnswer.value = ''
          clearStreamingConclusion()
        },
      })
    } catch (e: any) {
      if (isStale()) return
      messages.value.push({
        role: 'assistant',
        content: `续答请求失败: ${e.message}`,
        kind: 'error-diag',
        errorCategory: classifyError(e.message || ''),
      })
    } finally {
      if (activeRequest === request) clearActiveRequest()
    }
  }

// P2#15 失败诊断:错误文本 → 失败环节分类(给用户"哪坏了"的第一答案)
  // 返回对外暴露的状态/派生值/动作。
  // 注意：return 后这些 ref/computed 就成为 store 的公共 API，
  // 组件里用 store.xxx 即可访问（Pinia 会自动解包 ref，无需写 .value）。
  return {
    conversations,
    currentConversation,
    messages,
    currentConfig,
    baselineConfig,
    setBaseline,
    loading,
    streaming,
    webSearchEnabled,
    setWebSearch,
    stageMessage,
    currentStage,
    hostLinkError,
    pipelineSteps,
    streamingAnswer,
    streamingConclusion,
    pendingClarification,
    isEmbedded,
    currentConfigFieldCount,
    currentConfigName,
    latestDataMessage,
    loadConversations,
    selectConversation,
    resumePendingAnswer,
    startNewConversation,
    removeConversation,
    sendMessage,
    answerClarification,
  }
})
