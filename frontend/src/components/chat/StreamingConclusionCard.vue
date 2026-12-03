<template>
  <!-- 结论卡流式中间态(与筑基侧 6c196a9e 同源,2026-12-03 强检/检测耗时/
       资质结论打字机):conclusion_delta 字段级事件合并进
       store.streamingConclusion 后由 ChatPanel 在 pipeline-card 区渲染
       本卡;result 到达后流式卡消失、权威结论卡(ResultCard)随消息渲染。
       视觉与 metrology 结论卡同风格,尾部光标跟随最后到达的段落
       (建议最后流完,光标自然移到建议段)。 -->
  <div class="streaming-conclusion">
    <header class="sc-heading">
      <strong>业务结论</strong>
      <span class="sc-hint"><span class="sc-pulse" /> 生成中…</span>
    </header>
    <div
      v-if="state.conclusion"
      class="sc-text"
      :class="{ 'sc-caret': !state.suggestion }"
      v-html="renderMarkdown(state.conclusion)"
    />
    <template v-if="state.evidence.length">
      <p class="sc-section">依据</p>
      <ul class="sc-evidence">
        <li
          v-for="(item, i) in state.evidence"
          :key="i"
          v-html="renderMarkdown(item.text)"
        />
      </ul>
    </template>
    <template v-if="state.suggestion">
      <p class="sc-section">建议</p>
      <div class="sc-text sc-caret" v-html="renderMarkdown(state.suggestion)" />
    </template>
  </div>
</template>

<script setup lang="ts">
import type { StreamingConclusionState } from '../../types'

defineProps<{
  state: StreamingConclusionState
  renderMarkdown: (text: string) => string
}>()
</script>

<style scoped>
/* 自带卡片壳:与 pipeline-header(普通模式,坐进 .pipeline-card 内)同一
   容器观感——白底/细边/圆角,880 宽居中。v-html 的 markdown 排版必须用
   :deep 规则显式收口,否则浏览器默认 <p>/<ul> 边距会把段落间隙撑乱 */
.streaming-conclusion {
  max-width: 880px;
  margin: 0 auto 24px;
  padding: 14px 18px;
  background: var(--bg-container, #fff);
  border: 1px solid var(--border-color-lighter, #e5e6eb);
  border-radius: var(--radius-lg, 10px);
  font-size: 13px;
  line-height: 1.8;
  overflow-wrap: anywhere;
}
.sc-heading {
  display: flex; align-items: center; gap: 10px; margin-bottom: 10px;
}
.sc-heading strong { font-size: 14px; font-weight: 600; }
.sc-hint { display: inline-flex; align-items: center; gap: 5px; font-size: 12px; color: #8c939e; }
.sc-pulse {
  width: 7px; height: 7px; border-radius: 50%; background: var(--color-primary, #3370ff);
  animation: sc-pulse 1s ease-in-out infinite;
}
@keyframes sc-pulse { 0%, 100% { opacity: 0.25; } 50% { opacity: 1; } }
.sc-text { margin: 0 0 10px; color: var(--text-primary, #253046); }
.sc-text :deep(p) { margin: 0 0 6px; }
.sc-text :deep(p:last-child) { margin-bottom: 0; }
.sc-section { margin: 10px 0 6px; font-size: 13px; font-weight: 600; color: #5a6572; }
.sc-evidence { margin: 0; padding-left: 20px; }
.sc-evidence :deep(li) { margin: 0 0 6px; color: var(--text-primary, #253046); }
.sc-evidence :deep(li:last-child) { margin-bottom: 0; }
.sc-evidence :deep(p) { margin: 0; }
.sc-caret::after {
  content: '▍'; margin-left: 2px; color: var(--color-primary, #3370ff);
  animation: sc-blink 0.9s steps(1) infinite;
}
@keyframes sc-blink { 50% { opacity: 0; } }
</style>
