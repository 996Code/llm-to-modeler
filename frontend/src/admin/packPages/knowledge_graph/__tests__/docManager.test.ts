// 文档列表筛选/分页契约(源码结构断言,真实行为由浏览器验收)
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'

describe('知识库文档列表 筛选与分页', () => {
  const source = readFileSync(new URL('../DocManager.vue', import.meta.url), 'utf8')

  it('表格带 y 限高(表体自身出滚动条)与受控分页', () => {
    expect(source).toContain('scroll="{ x: 1300, y: tableScrollY }"')
    expect(source).toContain(':pagination="docPagination"')
    expect(source).toContain('@change="onTableChange"')
    expect(source).toContain('tableScrollY = computed')
  })

  it('支持文档名称模糊搜索并与状态筛选叠加', () => {
    expect(source).toMatch(/nameFilter.*placeholder="按文档名称搜索"/s)
    expect(source).toContain("d.filename || '').toLowerCase().includes(nameKeyword")
    expect(source).toContain('watch([statusFilter, nameKeyword]')
  })

  it('筛选变化回第 1 页并清空勾选', () => {
    expect(source).toMatch(/watch\(\[statusFilter, nameKeyword\][\s\S]*?docPage\.value = 1/)
  })

  it('isFinal 终态集覆盖后端 FINAL_STATUSES(自动续跑落回 resumed 后进度条必须能收)', () => {
    // 后端把 resumed 也算终态(任务自动续跑后的落点);前端漏认则该文档的
    // 进度条一直转、轮询不收。两处终态定义跨层对齐,任一侧增删状态即红
    const backend = readFileSync(
      new URL('../../../../../../backend/src/services/task_store.py', import.meta.url), 'utf8')
    const backendBlock = backend.match(/FINAL_STATUSES\s*=\s*\{([^}]*)\}/)?.[1] ?? ''
    const backendStatuses = [...backendBlock.matchAll(/["']([a-z_]+)["']/g)].map((m) => m[1])
    expect(backendStatuses.length).toBeGreaterThan(0)

    const frontendBlock = source.match(/const isFinal = [^\n]*?=>\s*\[([^\]]*)\]/)?.[1] ?? ''
    const frontendStatuses = new Set([...frontendBlock.matchAll(/["']([a-z_]+)["']/g)].map((m) => m[1]))
    for (const status of backendStatuses) {
      expect(frontendStatuses, `前端 isFinal 漏终态 ${status}`).toContain(status)
    }
  })
})
