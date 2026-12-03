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
