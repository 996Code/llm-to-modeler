# 源仓同步台账（筑基AI → llm-to-modeler）

> 每次从筑基AI（mind-atlas develop）同步智能问答改动，在此登记一行：同步了什么、源 hash、本仓落点、遗留什么。
> 日后排查「这个修复本仓有没有」先查这里，再查代码。

## 同步范围与路径映射

**同步什么**：智能问答域——knowledge_graph / metrology_assistant / web_search 检索链、engine 编排、llm 客户端、sdk 图存储、前端问答与链路 UI。

**不同步什么**：数据集（dataset/标准器数据集）、证书（cert/calibration/cnas/template）、开放接口（openapi）、合同审查等 studio 专属域；通用控制台组件按需单独判断。

| 筑基AI（源） | 本仓 |
|---|---|
| `njmind-atlas-studio-server/app/modules/assistant/foundation/domains/` | `backend/src/domains/` |
| `…/foundation/engine/` · `…/foundation/llm/` · `…/foundation/sdk/` | `backend/src/engine/` · `backend/src/llm/` · `backend/src/sdk/` |
| `njmind-atlas-studio-ui/src/features/assistant/console/` | `frontend/src/components/` · `frontend/src/admin/` · `frontend/src/stores/` |
| `…/studio-ui/src/shared/traceDetail.ts` | `frontend/src/shared/traceDetail.ts` |

**移植方式**：两仓代码基线有风格差异（源仓新式 typing、本仓旧式），按功能点移植，不整文件覆盖；带行为契约测试的随行为同步更新测试。

## 同步惯例

1. 源仓 `git fetch` 后按上次基线日期筛 `git log`，逐项到本仓代码核对落点现状（有些改动源仓自己会 revert）。
2. main 直接提交，不走分支；消息格式 `sync(xxx): 同步筑基侧——<内容>(源 <hash>)`。
3. 回归只跑改动对应范围；同步完在本文档台账登记。

## 两仓关系起点（历史补全结论）

经全历史（781 提交，自 2026-07-17 起）扫描核实，同步事件不可能早于 2026-11-14：

- **2026-09-04**：本仓自研 KG 插件骨架（a852ea7）。
- **2026-10-26**：本仓自研 计量客服 Demo（d777349，南京院竞标）。
- **2026-11-04**：**筑基AI 收编**——「智能问答从 llm-modeler 迁移融入筑基AI」（源仓 9477e60f，原生工作台/同进程挂载/宿主库存储）。此后两仓并行演进，studio 侧（assistant/foundation）与本仓同源分叉。
- **2026-11-14**：第一轮回灌同步（标准问答秒回/标题守卫/dedupe 等 4 项，见台账）。11-04~11-13 期间经关键词全扫（筑基/mindatlas/移植/同源/sync）确认无同步事件。

11-14 前的「对齐/移植」字样提交均为本仓自研迭代（对齐演示评分/线上 trace/文档），与源仓无关，不入台账。

## 台账（新在上）

| 日期 | 本仓提交 | 源提交 | 内容 |
|---|---|---|---|
| 2026-12-22 | 7332528 | dde9b62e3+623eb4f94+799befacd+1ce5d3a2e+73251ee4c+707d84d40+5bfbd835e(展示层半边)+1d77a7b7d(列名映射半边)+36cab45ab(台账补记) | **补同步（深检轮）**：按用户要求做代码评审+链路走查+沙盘模拟+同步面复检，方法升级为**函数级**（AST 归一比对上游 HEAD vs 本仓，blame 定位每个差异函数的上游来源提交，×台账哈希交叉）——上一轮只核了常州分支 12-04 之后的独有提交，分叉点**之前的公共历史段**（11-14~12-04）没被系统核过，本轮全历史重扫抓出 9 处漏同步/半边同步并全部修复：①**dde9b62e3 上传期解析预检删除**（P1）——`upload_documents` 在事件循环线程上同步跑 `parse_to_text`，沙盘实测 1500 页 PDF 上传 4.81s 期间并发请求最大延迟 **4.77s**（窗口外基线 0.03s，全站零响应）；按上游口径删除预检（解析职责归导入任务：同库串行+kg-extract 线程池+任务级失败兜底），修复后上传端点 0.12s、窗口内最大延迟 0.03s；测试 `test_upload_large_file_skips_parse_preview` 升级为 `test_upload_never_parses_on_request_thread`（三形态：普通 md/坏 PDF/65MB 全部零调用+坏文件照收由导入任务报错）。②**623eb4f94 无答案统一状态**（P1，证据红线）——检索层此前零召回仍调回答 LLM，沙盘实测空库+宽泛声明下模型**凭自身知识编出**「应依据 JJG 52—2013…检定规程执行」流式输出 1285 字冒充知识库回答；按上游口径：`answer_question`/`answer_question_multi` 零证据（chunks 空）不调 LLM、answer=""，范围外路回 `no_evidence: True` 状态位而非硬编码话术，话术收口三处消费端（kb_search 工具层/api.search 端点读 KG settings `no_answer_text`；metrology 兜底走自己的 `no_evidence_notice`——metrology 侧 `_fallback_answer` 早在按新契约读 `no_evidence`，属"消费端新契约、生产端没改"的半边同步）；测试按上游口径改写 7 条断言+新增 `test_zero_chunks_skips_answer_llm`（多库）与 `test_single_zero_chunks_skips_answer_llm`（单库，沙盘事故回归）；修复后沙盘：`no_evidence: true`、answer_delta 0 个（零 LLM 调用）、拒答话术从工具层出。③**be51bf962 后半段：hybrid_retrieve 块序**——上游 12-12 把「文档范围放开重查」与「图谱命中零片段全文兜底」两块挪到族内取段之后（回填/族内取段可能补上 chunks，避免白白放开范围重查），本仓落点还在向量主路之后，按上游终态挪齐。④**be51bf962 前半段补漏：find_entities 上位词通道只接了 1、2 级**——上游四级匹配（精确/前缀/包含/反向包含）每级都带 `extra.hypernyms`，本仓 3、4 级没有；沙盘实测上位词「压力仪表」：词"压力仪"/"压力仪表检定规程"均 0 命中；修复=各级同谓词 SQL 片段下沉（`_HYPER_EXACT/PREFIX/CONTAINS/REVERSE_SQL` 模块级常量，反向级带上位词≥4 字护栏），沙盘四级全中、无关词仍空；新增 `test_find_entities_hypernym_channel_on_all_four_layers`（含 lexicon 同款+护栏反例）。⑤**选择器提示词散装追加整理**——历次同步把判定规则追加在句尾，「判定规则」标签出现两次、省略问法缺"standalone 写成完整问句"指令、锚定行缺"如某个编号"反例、规则语序与上游终态不同；按筑基侧终态整体口径重排（意图优先→判 other 守卫→纯编号→省略问法→继承优先）；沙盘脚本 9/9 规则断言过。⑥**1ce5d3a2e domain 触发词**——`config.yaml` 的 `domain.description` 换触发词版（价目/证书/资质/进度典型问法），本机全量路由实测 3/3 未复现"被抢去知识库"（如实记录：按上游补齐声明，不夸大为已复现故障）。⑦**799befacd 空话术硬化**——`_unsupported_notice` 空能力表不再套"当前可咨询{labels}"句式（此前渲染成病句）；⑧**73251ee4c+707d84d40 前端链路观测**——`traceDetail.ts` 补 `sanitizeGlyphs`（PDF Symbol 字体私有区字形还原，事故原话"0.5\uF057电阻"→0.5Ω）与 `EMBED_STAGES` 全集 5 个向量化 stage 特判（此前只认 kg.query_embed，其余渲染成空明细）；`labels.ts` 补 4 个向量化 stage 中文标签；⑨**5bfbd835e 展示层半边**——上一轮只同步了"生成端禁编号"，本轮补齐 `metrology presentation.ts` 展示层：证据列表不再拼 `[片段:N]`、legacy 答案剥行内引用标记（用户裁决"引用编号展示收敛"的另一半）；连带 `1d77a7b7d` 列名映射半边（表格卡列头走 `labels` 映射）与空表格"未找到符合条件的数据"提示卡；settings.schema 分组对齐上游（metrology refusal 组聚合 out_of_scope_refusal+no_evidence_notice；kg 删空 connection 组）。**台账补记**：36cab45ab（本体类型宽容归一+锚定空白宽容，修复关系入库率趋零）早在 fix/kg-ontology-type-normalize 分支（73f4ace）实现，main 已具备——分支未合并不代表缺失，函数级比对证实内容在位，仅台账漏登记。**同步方法沉淀**：台账"批/同源"行覆盖的 21 个上游提交单列清单辅助判定；两路评审 agent 因模型配额上限失败（12-24 重置），评审改自审完成（移植断裂符号扫描=未发现；conversation store 两路发送的异常清理分支逐分支核=完整）；链路走查 agent 的断点清单逐条核实，其中"自动续跑后前端进度条卡住（isFinal 漏 resumed）""decision 结论徽标全链不显示"等经与上游 HEAD 比对确认为**继承问题**（上游同样如此），归入待办不混入同步缺口。**遗留待用户裁决（上游产品口径，未跟进）**：KgGraphCard 去掉"知识库·N实体/N关系/N片段引用"统计栏（9c442af00，产品要求）、结果卡去掉兜底"已完成"标签（a8508cc8b）、conversation store 上游通道差异（宿主协议互斥合并等，本仓 activeRequest+selectionEpoch 版本更严不跟进）。**验证**：受影响 pytest 域 **100+28+100 用例**（scope_shortcut/card_result/metrology_kb_fallback/m2=100，pg_graph_store=28）全过；前端 vitest **217 passed**（jsdom ERR_REQUIRE_ESM 2 errors 既有环境项）+ `vue-tsc` 0 错；沙盘三场景前后对照（4.77s→0.03s / 编造 1285 字→零 LLM+状态位 / 选择器 9/9）；e2e 功能 API 回归 **56/56**；Playwright 浏览器实测 **24/24**。工具入库：`backend/tools/sandbox_sync_20261222.py`（沙盘场景脚本：upload-block/no-evidence/route-price/hypernym/selector） |
| 2026-12-22 | d2090be | 293860aa5 | **补同步：场景判定路证据截断与 KG 回答路同源（600 腰斩事故修复）**。上一轮（34fe954）同步了 KG 回答路的证据预算分配，判定路这半边漏了——两路各自维护一套策略，历史修复未扩散。事故原委：强检目录整表块 2735 字，「压力表」行在 1136 位，metrology `_linearize_chunks` 旧 600 口径把它截掉 → 强检判定 uncertain；外部文件库常规 1200 字块同受累。改动：`_linearize_chunks` 改用同源分配 `allocate_evidence_caps`（单块 5000/总预算 24000，预算耗尽退 600 保底，分配与 chunks 顺序解耦——顺序是引用编号权威源不能动），600 魔数移除；移植上游 `test_metrology_evidence_budget` 三契约（长块尾部可见性/两路同源/预算耗尽条目保留）。**本仓差异**：`retrieval.allocate_evidence_caps` 已在 34fe954 随跨文档综合带入（多两个参数 `total_budget`/`per_chunk`），本轮只补判定路消费端，故上游 `retrieval.py` 侧无改动。**同时入库本轮全量功能测试三件套**：`backend/tools/e2e_sync_20261221.py`（功能 API 回归 56 项，覆盖 A 检索/B 召回/C 图谱/D 对话/E 解析/F 溯源六组）、`backend/tools/make_pdf_fixture.py`（手写最小多页 PDF——本仓 venv 只有 pypdf 可读、无 reportlab 可写，中文走 Type0 预定义 CMap；重复行剥离是 ≥4 页机制，`.md` 上传触发不了）、`tools/gui_test_20261221.mjs`（Playwright 浏览器实测 24 项，驱动系统 Chrome，只走可见控件不注入脚本）。**验证**：受影响范围 pytest **157 passed**（0:28:44，含新增 3 条证据预算契约）；功能 API 回归 **56/56 通过**（第 8 轮，前 7 轮暴露并修掉：导入轮询窗口按真耗时放宽到 15 分钟、`importStatus` 终态判据写错 `done`、E1e 误用单页 md 当多页水印夹具、E3 英文正文抽不出实体致连边无对象）；浏览器实测 **24/24 通过**；判定路实测「压力表用于贸易结算时,不属于目录注明的强制检定范围」并带 `[片段:2]` 依据引用（修复前为 uncertain） |
| 2026-12-21 | 34fe954 | be51bf962+97fd84c0d+0a07c6148+f76b4cb7a+627f26a75+947be6fc7+b3d85d4a8+3b9b0aa21+4dffc28ca+faca04538+4ebceb007+b9466ddc1+72a988213+370e4bfd9+64ed05d38+0da80fdef+9a30c27e7+060500133+32a73e2c2+fc545cab7+71e61473c+aed03fe02+d7dee961b+6ed1dc389+4c15f80a0 | **参照系换成 proj/changzhouyuan**（用户中途纠正：参考分支不是 develop 而是常州分支）。常州分支 46 个独有提交里，问答域 29 项全部移植，30 个文件改动（+1750/-187）。八组：①**数据层**——反爬字模假码检测(`/Gxx` 密度>10% 判不可信交 OCR 重识别，untrusted 页识别≥20 字即替换)、OCR 短文字层阈值 10→50（水印戳扫描件只导入水印）、全册重复行剥离（行级频次判据，同行≥max(4,1/3 页数)页且≤40 字）；②**解析层**——rapidocr 页内并行（串行渲染 + 线程池推理 + 渲染闸限在飞位图 + **引擎实例池借还**：共享单例会话内线程池排队实测 0.59× 负加速，改每 worker 独立 session 才真并行）、VL 分层升级（质量门：产出过短/不可信页/CJK 占比过低 → 按页升级多模态转录，更长才采纳，失败降级 rapidocr，fail-open）；③**召回层**——hypernym 上位词全链（extract.j2 抽上位类属词 → tasks 批内合并+glossary 带上位 → graph_store 写侧落 extra.hypernyms + find_entities/词表召回加上位词匹配通道 → retrieval 家族映射判定材料）、**字面直配种子兜底**（名字≥3 字且真出现在查询文本里）、**同族下位补种**（意图序保序，确定性）、锚点重排①③④②（族枢纽优先 + 排除 organization）；④**检索层**——双查询（原句 + 归一化 search_query）、向量层 doc_ids/seq_eq 范围检索 + **HNSW 过滤后置陷阱修复**（事务内 `SET LOCAL hnsw.iterative_scan='strict_order'`，实测 0/6→6/6）、族内取段（锚点文档集 scoped 向量，annex≤8）、主题文档清单 theme_docs、**全文补充车道**（向量 top<0.70 时补跑 2-gram 全文，gram 覆盖率≥0.5 挡表行碎片，封顶 4 条，annex+0.75 标记分豁免截断）、**跨文档综合**（阶梯证据预算 <4 份 24k / 4~7 份 80k / ≥8 份 150k，单次调用零新增，answer.j2 synthesis_mode 综合指令）；⑤**回答层**——answer.j2 规则 4 改相关性阶梯（同族/相关不完整/真正无关）、规则 5 禁"库内暂无"开场、规则 6b 同类指标多方法区分、6c 综合匹配评估主线、6d 条件分档类问题诚实守卫、out_of_scope 干净拒答卡（拒答话术可配置 refusal 组）；⑥**对话层**——KG 主题回填 `_kg_topic`（回答后提主题+实体，供追问改写解析省略主语）、主题意图优先守卫（业务意图问句不得因主题存在判 other 走知识库）、继承优先于按新对象名匹配其他能力、**抽槽参照物优先级**（场景槽位/flow 槽位优先于 `_context`）、**进行中 flow 锚定行**（`_select_capability` 接 flow 参数，flow 场景+槽位进选择 prompt 并给指代取值优先级规则——长会话各场景槽位并存时改写器不再锚到历史场景旧对象）、**零槽沿用例外**（必填槽的背景值来自上轮结果回填的 `_context` 客观事实时允许沿用；用户输入的单号类条件不进 `_context`，安全边照旧）、**结果回填值级兜底**（列名不认得的英文契约/任意 MCP 命名：查询槽值出现在结果首行即回填 `_context`）、结论模板支持否定/假设条件追问（question 透传）；⑦**提示词通用化**——conclude_mandatory/conclude_variant/conclude_variants 全面去计量域语言（角色改"依据法规/目录进行合规判定的业务专家"，术语跟随目录原文）、结论模板改 settings `prompts` 组维护（DB 覆盖 > 文件默认，`render_override` 双路径渲染）、**提示词示例抽象化**（真实标准号示例改抽象占位主题记作 T）；⑧**杂项**——文件名实体连边类型"相关"→专名「文件名称」、文件名实体孤点修复（`list_entities` 漏映射 source_docs → 1540 个 document 节点全部零边）、图谱浏览节点详情面板显示上位词、**出域剥离行内引用标记**（`strip_citation_marks`，正文不展示 [片段:N]/[实体:X]，结构化 cited_chunks 不受影响）、settings 补 9 个新键（ocr_vl_escalation_enabled / ocr_workers / fulltext_supplement_enabled / fulltext_supplement_min_score / synthesis_enabled / synthesis_trigger_docs / synthesis_budget_mid / synthesis_budget_max / no_answer_text）。**本仓适配差异**：①`graph_store` 按本仓 TEXT[] 数组 + `extra` JSONB（源仓 jsonb_array_elements_text 走 refs 表）——上位词落 `extra.hypernyms`，SQL 列表别名须写 `h.value`（写成 `h(value)` 会被 PG 解析成函数调用 → "function h(text) does not exist"，本轮实测踩到并修）；②`llm/client.py` 端点池轮询（aed03fe02）**不同步**——本仓单端点架构无 primary/fallback 链，且用户 2026-12-03 已裁决"备用供应商已删除，LLM 出问题直接抛异常"；③`extraction_model` 抽取模型覆盖键**不同步**——本仓 LLM 客户端无 `model_override` 入参；④admin 空 org 平台视角放行（0823a5f3d）**不适用**——本仓 metrology 无 `_visible_kbs`/kg_acl 机构收窄链；⑤7d76d5e11（DocManager 删 2s 刷新）**已具备**——本仓 `pollTasks` 本就只轮询本页任务；⑥`_remember_instrument`（3b9b0aa21）**不移植**——上游 379f795ca 已自行 revert（与 `_remember_result_context` 写入路径重复），本仓不引入平行写入者，_context 的刷新语义交回唯一写入者。**源仓潜伏 bug 按本仓测试实证修正**：①`test_doc_parser_pdf_garbage.py` 两条用例的前提在阈值 10→50 后已不成立（`test_dense_text_page_never_candidate` 用 26 字文字层断言"不进 OCR"、水印告警用例用 5 页全同文本触发全册重复行剥离）——按新口径改写用例并补一条"短文字层+整页大图 → OCR 候选"的对应用例；②`RetrievalFakeVector` 补 doc_ids/seq_eq 范围过滤仿真（源仓 be51bf962 同步过 kg_fulltext 的 fake，漏了 m4 的 fake，致"文档实体收敛"类断言假失败）；③`test_kg_auto_requery.py` 的 `linearize_context` 桩函数补 `**kw` 吞参（跨文档综合给 `linearize_context` 加了 `evidence_budget` 关键字参数，桩函数仍是单参签名 → TypeError，源仓自己的测试文件同样漏改）。**验证**：全量 backend pytest **2513 passed / 10 failed / 7 skipped**（1:47:11）——10 败中 9 败为**基线环境性**：`test_deploy_config.py` 8 败=本机无 `python3`（deploy.sh 硬依赖 `command -v python3`，Windows 环境既有失败，2026-12-03 那轮同样记录）；`test_mcp_concurrency.py::test_timeout_order_does_not_block_other_mcp_requests` 1 败=**基线既有**（stash 掉本次全部改动后单跑仍败：断言 `elapsed < 1.2/2` 实测 0.86s，Windows 调度抖动，与本次改动无关）。受影响范围复跑 **243 passed / 7 skipped**（7 skip=doc_parser OCR 无中文字体）；metrology 两份 **140 passed**（含本轮新增 5 条上游契约用例）；全量 vitest **216 passed**（2 个 `ERR_REQUIRE_ESM` 为 jsdom 依赖的既有环境问题，改动前后一致）；`vue-tsc --noEmit` 与 eslint 干净 |
| 2026-12-03 | fa00880 | f1c0e15f+e21e88f7+0ddddaef+9ad54365+dfe0e9d3+f6216b27+6c196a9e+25925e04 | 七项批量同步：问答提速四件套（判定收窄/意图合并/answer 流式）／图谱零命中三层修复+范围外拦截补遗／uuid 改名 3564 个（脚本+实际执行）／结论卡真流式（conclusion_delta）／链路追踪充实（phases/异步徽标）／单文件整块模式。适配差异：chat_stream 按本仓单端点架构（无主备链）；graph_store 按本仓 TEXT[] 数组（非 jsonb）；标题并发跳过（本仓已有自落库版）；chromeless 修复不适用；**两处源仓潜伏 bug 按本仓测试实证修正**——① fullChunk 的 `_vec_override` 赋值提升到续跑/解析分岔前（源仓放在解析分支内，断点续跑+向量开启会 UnboundLocalError）；② metrology 四份测试的 FakeCtx 补 `trace` 方法（源仓 dfe0e9d3 只更新了 test_metrology_assistant.py，flows/generic_core/config_api 三份源仓自己也缺、测试是红的，本仓补齐）。验证：全量 pytest 2507 过（8 败=deploy_config 基线既有 python3 环境性） |
| 2026-11-27 | f6296cd | — | kg 跨库补检 chunks 注入 kbId/kbName（下载按钮修复） |
| 2026-11-27 | 3c30ae5 | 源仓裁决 | 移除业务查询二跳详情，focus 全链路下线 |
| 2026-11-27 | 37cea40 → 594a9f3 | cba8d714 → 8ae9f8c8 | 价目卡不出示条目编号列——同步后源仓回退，本仓跟随回退，两抵 |
| 2026-11-21 | 8f082bc（sync/mindatlas-20261120） | 11-19/20 批 | 阶段拆步落库＋演示装置彻底下线＋prompt 外置 |
| 2026-11-20 | baa6a8d | 11-19/20 批 | 五项修复：证据预算 P0 单一事实源／无答案可配（answer.j2 参数化）／裸编号直判＋实体替换省略／强检免追问／evidence 提示词禁编号字样 |
| 2026-11-17 | 46b3251 | 49da0068 | 对话链六连修——缺参/聚焦/话题切换/超纲输入/实体保真/拼接去重 |
| 2026-11-17 | 1b63be3 | a27393ab | 拒答分型＋库收录范围声明进回答 prompt |
| 2026-11-17 | 4068d49 | d36ea428 | 对话链五连修＋粘滞定案＋边界收尾 |
| 2026-11-16 | d369ef7 | 同源 | 追问指代改写（standalone）＋标识符查无不兜底＋结果器具名回填 |
| 2026-11-16 | 31ead07 | 同源 | 固定问答短路提升到路由之前＋SSE 开流后异常转 error 事件 |
| 2026-11-14 | d3e802b | 同源 | task dedupe 检查落 DB 层——跨实例全局去重 |
| 2026-11-14 | f6e7fe8 | 58ec3f6e | 标题守卫写侧补全＋缓存防毒化/键空间隔离 |
| 2026-11-14 | 3476624 | 8388925b | 标准问答——触发问法零模型秒回 |
| 2026-11-14 | 2a3079d | 同源问题 | 中断恢复重提保留 force 语义 |

## 在途待同步（2026-12-03 梳理，基线 = 2026-11-27 的 594a9f3）

~~逐项到本仓代码核对过，均未落地。~~ **2026-12-03 全部完成移植**（见下方台账 2026-12-03 行）；执行顺序因依赖关系调整为 ①→②→③(+0ddddaef 补遗)→⑤→④→⑥：

1. **f1c0e15f（11-28）问答提速四件套**：sufficiency.j2 判定收窄／补检意图合并／chat_stream+answer_delta 答案流式（单端点适配）／标题并发（本仓已有更完善实现——线程内自落库+1s 窗口，跳过）。
2. **e21e88f7（12-01）uuid 文档节点幂等改名**：graph_store 补 search_entity_lexicon＋find_entities 第 4 级反向包含（本仓 TEXT[] 数组适配）；改名脚本落 backend/scripts/。**本仓库实际执行 3564/3564 全成、复扫零残留**（918 新建+并入 + 2646 并入既有 document，零碰撞）。
3. **9ad54365（12-01）图谱零命中通用修复**＋**0ddddaef（11-17）检索前范围外拦截**（漏同步补遗）：词典召回动态词表／反向包含／救援路／多库并行（_retrieve_kbs_parallel，保序）／out_of_scope 干净拒答。
4. **6c196a9e（12-03）结论卡真流式**：chat_stream 加 response_format（去参降级重试）＋JSON_ONLY_SYSTEM 常量／conclusion_delta 字段级 SSE＋_ConclusionStreamSplitter（逃逸安全增量提取）／前端 StreamingConclusionCard。
5. **dfe0e9d3（12-01）链路追踪充实**＋**f6216b27（12-01）UI**：phases 阶段分解／异步徽标（conversation_title）／缓存命中标注＋向量化文本预览／三参 stage 闸门（kb_search+metrology 均加锁防并行竞态）。chromeless 打字机修复不适用（本仓无极简外壳）。
6. **25925e04（12-03）单文件整块模式**：chunk_params_for_document 顶上限（贯穿主路/对账/补偿/向量子切）＋POST /kbs/{kb}/documents/{doc}/full-chunk 端点＋DocManager 行图标开关。

## 不同步清单（裁决留档）

| 源提交 | 内容 | 裁决 |
|---|---|---|
| e32bf014（11-30） | 移除输入框角「本对话已用 N tokens」 | **不同步**（2026-12-03 用户裁决）。本仓 ChatInput 角标是有意的成本感知特性，保留 |
| 6353810e / fdad7b92 等 | dataset 术语定稿、标准器数据集 v4 | 本仓无 dataset 域，不适用 |
| e20b5a35（12-02） | trace_id 三通路透传 | 证书集成侧（cert_llm_io_trace），非问答 |
| aed03fe02（12-13） | 端点池同模型轮询负载均衡（primary/fallback 链按调用次数轮转起始位） | **不同步**（2026-12-21）。本仓 LLM 为单端点架构（`resolve_active()` 只返回 primary，用户 2026-12-03 已裁决"备用供应商已删除，LLM 出问题直接抛异常"），无 primary/fallback 链可轮。同一提交里的 OCR/VL 两个设置键**已同步**（ocr_vl_escalation_enabled / ocr_workers） |
| 2a3fc6ec2（12-07） | 智能问答模型选择改供应商级绑定（端点池整池生效） | **不同步**（2026-12-21）。依赖上游 studio_models 端点池展开机制，本仓无对应目录；模型选择仍走平台"模型供应商"页单端点 |
| 0823a5f3d（12-11） | metrology 知识库可见性对 admin 空 org 放行平台视角 | **不适用**（2026-12-21）。本仓 metrology 无 `_visible_kbs` / kg_acl 机构收窄链，`list_kbs()` 即全量语义，无该 bug 面 |
| 9477e60f5 起的 studio_models / studio_model_selection / 专属 UI（DocManager、KgGraphCard、GraphView 之外） | studio 侧资产管理与页面 | **不同步**（2026-12-21）。本仓无 studio 侧资产模型（数据源/标准器/证书），仅同步了通用图谱浏览的 hypernyms 展示行（fc545cab7） |
| 3f3e1435d（11-13）/ 25dc7628c（11-24） | 智能问答多租户机构隔离（X-Org-Code 盖章、记录/知识库按机构过滤）／展示配置按机构覆盖（pack_settings 加 org_code 维度） | **不同步**（2026-12-21）。本仓无机构维度：全库 grep `org_code` / `X-Org-Code` 零命中，`pack_settings` 主键仍是 `pack_name` 单列。机构隔离是宿主平台（Portal/嵌入）能力，不是问答域自身职责——等平台引入机构维度时再一并接 |
| 155bfe78b（11-04）/ b1fb2be29（12-11） | 模型选择悬空引用降级到 chat 槽位 + warning（studio_models 端点身份哈希机制） | **不适用**（2026-12-21）。本仓模型选择走平台"模型供应商"页（`resolve_active()` 直接读 primary 的 base_url/model），无端点身份哈希，无悬空引用面 |
| f91fd4a7b（11-14） | graph_store 清理超时豁免（`SET LOCAL statement_timeout='600s'`） | **已同步**（2026-12-21）。本仓 `delete_document` 同样有大批量重导清理超时风险，按上游口径在事务内加豁免 |
| 71e61473c（11-20） | 正文剥离行内引用标记 `strip_citation_marks` | **已同步**（2026-12-21 补同步，2026-12-03 那轮只同步了拒答话术那半）。同提交的"标注图片 URL 去扩展名"不适用（本仓无标注图片功能） |
| 3b9b0aa21（12-13） | 判定/回答器具回填 `_context.instrument`（`_remember_instrument`） | **不移植**（2026-12-21）。上游 379f795ca 已自行 revert（"与 `_remember_result_context` 写入路径重复"，_context 刷新语义交回唯一写入者）。本仓按上游终态处理：不引入平行写入者，改由零槽沿用例外 + 抽槽参照物优先级（b3d85d4a8）解决对象锚定 |
| d36ea428 / 1d77a7b7d（11-17 / 11-18） | 选择器进行中 flow 锚定行（flow 场景+槽位进 prompt + 指代取值优先级）／零槽沿用例外（必填槽值来自 `_context` 客观事实时允许沿用）／结果回填值级兜底（查询槽值出现在结果首行即回填） | **已同步**（2026-12-21 补同步）。这三项在 develop 与 changzhouyuan 两分支都有，但本仓 11-17 那轮同步（4068d49）只移植了五连修的一部分，漏掉 flow 锚定行与 1d77a7b7d 的两项；本轮按上游终态补齐并加 5 条行为契约用例（flow 锚定进 prompt / 无 flow 不出现锚定行 / 零槽沿用例外 / 无 _context 不沿用 / 值级回填） |
