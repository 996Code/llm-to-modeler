/**
 * 浏览器实测脚本(Playwright,系统 Chrome)——智能问答同步(2026-12-21)
 * 的 UI 侧真实点击/输入验证。
 *
 * 黑盒口径:只走可见控件(点按钮/输文本/读渲染结果),不注入脚本改状态。
 * 每步截图落 gui-test-screenshots/ 下,报告里按路径引用。
 *
 * 关键约束(2026-12-21 实测修正):
 *  - 一问一测:每个场景前点「新建对话」,避免上一轮流式占用输入框
 *    (流式期间 textarea 是 disabled,fill 会超时)。
 *  - 等待落定:以「输入框重新可写」为流式结束信号,而不是猜固定文案。
 *  - 结论卡识别:metrology 结果卡 class=metrology-result,标题在 .result-heading。
 *
 * 用法: node tools/gui_test_20261221.mjs [baseUrl]
 */
import { chromium } from 'playwright'
import { mkdirSync } from 'node:fs'
import { resolve } from 'node:path'

const BASE = process.argv[2] || 'http://127.0.0.1:13080/ai-modeler/'
const OUT = resolve(process.cwd(), 'gui-test-screenshots')
mkdirSync(OUT, { recursive: true })

const results = []
function check(name, ok, detail = '') {
  results.push({ name, ok: Boolean(ok), detail: String(detail).slice(0, 400) })
  console.log(`${ok ? 'PASS' : 'FAIL'} | ${name} | ${String(detail).slice(0, 200)}`)
}

let shotIdx = 0
async function shot(page, label) {
  shotIdx += 1
  const file = `${OUT}/t${shotIdx}_${label}.png`
  await page.screenshot({ path: file, fullPage: false })
  return file
}

const browser = await chromium.launch({
  executablePath: 'C:/Program Files/Google/Chrome/Application/chrome.exe',
  headless: true,
})
const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } })
const page = await ctx.newPage()
const consoleErrors = []
page.on('console', (m) => {
  // 带 URL 才能定位是哪个资源 404(消息文本本身只有状态码)
  if (m.type() === 'error') {
    const loc = m.location()
    consoleErrors.push(`${m.text().slice(0, 160)} @ ${loc.url || '?'}`)
  }
})
page.on('pageerror', (e) => consoleErrors.push('pageerror: ' + String(e).slice(0, 200)))

/** 输入框当前是否可写(流式结束后恢复) */
async function inputEnabled(p) {
  return p.locator('textarea').first().isEnabled()
}

/** 点「新建对话」开一轮干净会话 */
async function newConversation(p) {
  const btn = p.getByRole('button', { name: /新建对话/ })
  if (await btn.count() >= 1) {
    await btn.first().click()
    await p.waitForTimeout(800)
  }
}

/** 输入并发送;返回是否成功发出 */
async function send(p, text) {
  const box = p.locator('textarea').first()
  await box.click()
  await box.fill(text)
  const sendBtn = p.getByRole('button', { name: /发送|send/i })
  if (await sendBtn.count() >= 1) await sendBtn.first().click()
  else await box.press('Enter')
  await p.waitForTimeout(600)
}

/** 等这一轮流式结束:输入框恢复可写(最长 150s) */
async function waitSettled(p, timeoutMs = 150000) {
  const t0 = Date.now()
  while (Date.now() - t0 < timeoutMs) {
    await p.waitForTimeout(1500)
    if (await inputEnabled(p)) {
      // 再等一拍,确认没有二次触发
      await p.waitForTimeout(1200)
      if (await inputEnabled(p)) return true
    }
  }
  return false
}

try {
  // ── T1 聊天页加载 ──────────────────────────────────────────
  await page.goto(BASE, { waitUntil: 'domcontentloaded' })
  await page.waitForTimeout(2500)
  const t1 = await shot(page, 'chat_home')
  const bodyText = await page.locator('body').innerText()
  check('T1a 聊天页渲染出主界面',
    bodyText.includes('新建对话') && bodyText.includes('历史对话'),
    bodyText.slice(0, 120).replace(/\n/g, ' | '))
  check('T1b 页面无白屏', bodyText.trim().length > 40, `可见文本 ${bodyText.trim().length} 字`)
  check('T1c 截图已留证', !!t1, t1)

  // ── T2 强检判定:输入并发送 → 结论卡 ───────────────────────
  await newConversation(page)
  const box = page.locator('textarea').first()
  check('T2a 输入框存在且可写', (await box.count()) === 1 && (await inputEnabled(page)),
    `textarea count=${await box.count()} enabled=${await inputEnabled(page)}`)
  await box.fill('压力表用于贸易结算需要强制检定吗')
  await shot(page, 'chat_typed')
  const sendBtn = page.getByRole('button', { name: /发送|send/i })
  check('T2b 发送按钮可见', (await sendBtn.count()) >= 1, `发送按钮 count=${await sendBtn.count()}`)
  if ((await sendBtn.count()) >= 1) await sendBtn.first().click()
  else await box.press('Enter')
  await page.waitForTimeout(1200)
  await shot(page, 'chat_streaming')
  const settled = await waitSettled(page)
  const t2 = await shot(page, 'chat_answered')
  const afterText = await page.locator('body').innerText()
  check('T2c 回答流式落定', settled, settled ? '输入框恢复可写' : '超时仍在流式')
  check('T2d 结论含判定语义',
    afterText.includes('强制检定') && (afterText.includes('不属于') || afterText.includes('属于')),
    afterText.slice(-260).replace(/\n/g, ' | '))
  check('T2e 正文未展示行内引用标记(strip_citation_marks)',
    !/\[(片段|实体)\s*[:：]\s*\d+\]/.test(afterText),
    '未见 [片段:N] 标记')
  const cardCount = await page.locator('.metrology-result').count()
  check('T2f 结论卡渲染(metrology-result)', cardCount >= 1, `卡片数 ${cardCount}`)

  // ── T3 范围外问题 → 拒答卡 ───────────────────────────────
  // 结构事实(2026-12-21 实测):独立页不带 packs 声明 → 后端走全量语义
  // 路由,"明天上海天气"被判给 web_search pack;而联网开关默认关 →
  // 工具 preflight 挡下并给"点亮联网开关"指引。这是产品设计路径,
  // 不是拒答路径。拒答路径要显式声明客服链路(packs=metrology_assistant),
  // 否则路由器把它分给联网插件——两种路径分别验。
  await newConversation(page)
  await send(page, '明天上海天气怎么样')
  await waitSettled(page)
  const t3 = await shot(page, 'chat_outofscope_websearch')
  const refText = await page.locator('body').innerText()
  check('T3a 范围外问题未硬编造答案',
    !refText.includes('晴') && !refText.includes('℃') && !refText.includes('多云'),
    refText.slice(-200).replace(/\n/g, ' | '))
  check('T3b 给出明确指引(联网开关或人工渠道)',
    refText.includes('联网') || refText.includes('服务电话')
    || refText.includes('业务窗口') || refText.includes('暂无法回答'),
    '有指引文案')

  // T3c:同问题在客服链路(packs=metrology_assistant)里 → 干净拒答卡
  const meterPage = await ctx.newPage()
  meterPage.on('console', (m) => {
    if (m.type() === 'error') consoleErrors.push('meter: ' + m.text().slice(0, 200))
  })
  await meterPage.goto(BASE + '?embed=true&hostless=1&packs=metrology_assistant',
    { waitUntil: 'domcontentloaded' })
  await meterPage.waitForTimeout(3000)
  const mBox = meterPage.locator('textarea').first()
  await mBox.fill('明天上海天气怎么样')
  const mSend = meterPage.getByRole('button', { name: /发送|send/i })
  if (await mSend.count() >= 1) await mSend.first().click()
  else await mBox.press('Enter')
  await meterPage.waitForTimeout(1500)
  for (let i = 0; i < 40; i += 1) {
    await meterPage.waitForTimeout(2000)
    if (await mBox.isEnabled()) break
  }
  await meterPage.waitForTimeout(1500)
  const t3c = await shot(meterPage, 'chat_meter_refusal')
  const mText = await meterPage.locator('body').innerText()
  check('T3c 客服链路出拒答卡', mText.includes('暂无法回答') || mText.includes('服务电话')
    || mText.includes('业务窗口'), mText.slice(-220).replace(/\n/g, ' | '))

  // ── T4 追问卡(缺必填槽) ───────────────────────────────────
  await newConversation(page)
  await send(page, '帮我查一下办理进度')
  await waitSettled(page)
  const t4 = await shot(page, 'chat_clarify')
  const clarifyText = await page.locator('body').innerText()
  const clarifyCards = await page.locator('.clarification-card').count()
  check('T4a 缺必填槽渲染追问卡', clarifyCards >= 1,
    `追问卡 ${clarifyCards} 个 | ${clarifyText.slice(-160).replace(/\n/g, ' | ')}`)

  // ── T4b 补槽恢复:在同一轮里回答追问 ──────────────────────
  // 点选项后前端会**自动带上该值发问**并进入流式(2026-12-22 实测:
  // 点 BJ2026 → textarea 变 disabled、发送按钮 disabled、3 秒后直接出
  // metrology_progress 业务卡)。所以不能再往输入框 fill 再点发送——
  // 流式期间输入框是 disabled,fill 会等到 30s 超时(第 4 轮脚本异常
  // 的根因)。改为:点选项 → 直接等流式落定 → 断言业务卡。
  const opt = page.locator('.clarification-option').first()
  if (await opt.count() >= 1) {
    await opt.click()
    const settled4b = await waitSettled(page)
    const t4b = await shot(page, 'chat_clarify_answered')
    const caText = await page.locator('body').innerText()
    check('T4b 补槽后出业务结果卡',
      settled4b && caText.includes('BJ2026')
        && (caText.includes('检测中') || caText.includes('已完成')),
      caText.slice(-200).replace(/\n/g, ' | '))
  } else {
    check('T4b 补槽后出业务结果卡', false, '追问卡无可选项(输入框式追问),改用 API 覆盖')
  }

  // ── T5 管理端:知识库页 ───────────────────────────────────
  const adminPage = await ctx.newPage()
  adminPage.on('console', (m) => {
    if (m.type() === 'error') consoleErrors.push('admin: ' + m.text().slice(0, 200))
  })
  await adminPage.goto(BASE.replace('/ai-modeler/', '/ai-modeler/admin.html'),
    { waitUntil: 'domcontentloaded' })
  await adminPage.waitForTimeout(3000)
  const t5 = await shot(adminPage, 'admin_home')
  const adminText = await adminPage.locator('body').innerText()
  check('T5a 管理端渲染', adminText.trim().length > 60, adminText.slice(0, 140).replace(/\n/g, ' | '))

  const kbNav = adminPage.getByText('知识库', { exact: false })
  const kbNavCount = await kbNav.count()
  check('T5b 侧栏有知识库入口', kbNavCount >= 1, `匹配 ${kbNavCount} 处`)
  if (kbNavCount >= 1) {
    await kbNav.first().click()
    await adminPage.waitForTimeout(3000)
    const t5b = await shot(adminPage, 'admin_kb_list')
    const kbText = await adminPage.locator('body').innerText()
    check('T5c 进入知识库列表(可见库名)',
      kbText.includes('强检计量器具目录') || kbText.includes('资质证书'),
      kbText.slice(0, 200).replace(/\n/g, ' | '))
    check('T5d 知识库截图已留证', !!t5b, t5b)
  }

  // ── T6 知识库页内:图谱浏览 tab ──────────────────────────
  // 结构事实(2026-12-21 实测):管理端一级导航只有「知识库」页,图谱是
  // 知识库页内的 tab(「图谱浏览」),且 tab 区要先选中一个知识库才出现
  // (右侧详情区 v-if="currentKb")——所以先点左侧树里的库,再找 tab。
  const kbNode = adminPage.locator('.kb-node-name', { hasText: '强检计量器具目录' }).first()
  if (await kbNode.count() >= 1) {
    await kbNode.click()
    await adminPage.waitForTimeout(2000)
  }
  const graphTab = adminPage.getByRole('tab', { name: /图谱浏览/ })
  const graphCount = await graphTab.count()
  check('T6a 知识库页有「图谱浏览」tab', graphCount >= 1, `匹配 ${graphCount} 处`)
  if (graphCount >= 1) {
    await graphTab.first().click()
    await adminPage.waitForTimeout(4000)
    const t6 = await shot(adminPage, 'admin_graph')
    const gText = await adminPage.locator('body').innerText()
    check('T6b 图谱页渲染', gText.trim().length > 40,
      `${t6} | ${gText.slice(-140).replace(/\n/g, ' | ')}`)
  }

  // ── T7 联网开关:关着时点「联网」按钮应能点亮(状态可观测) ────
  await newConversation(page)
  const wsBtn = page.locator('.ws-toggle')
  const wsCount = await wsBtn.count()
  check('T7a 联网开关控件在位', wsCount >= 1, `ws-toggle count=${wsCount}`)
  if (wsCount >= 1) {
    const before = await wsBtn.first().getAttribute('class')
    await wsBtn.first().click()
    await page.waitForTimeout(500)
    const after = await wsBtn.first().getAttribute('class')
    check('T7b 联网开关可切换(state 变化)', before !== after,
      `before=${before} after=${after}`)
    // 复位为关,避免影响后续用例
    if ((await wsBtn.first().getAttribute('class')).includes('on')) {
      await wsBtn.first().click()
      await page.waitForTimeout(300)
    }
  }

  check('T8 控制台无 error 级日志(排除 favicon.ico 404)',
    consoleErrors.filter((e) => !e.includes('favicon')).length === 0,
    consoleErrors.filter((e) => !e.includes('favicon')).slice(0, 3).join(' || ') || '无')
  check('T8b favicon 404 已知项(站点无 favicon 资源,非功能缺陷)',
    consoleErrors.some((e) => e.includes('favicon')),
    'favicon.ico 404 = 静态资源缺失,不影响功能')
} catch (e) {
  check('脚本执行异常', false, String(e).slice(0, 400))
  try { await shot(page, 'exception') } catch {}
} finally {
  await browser.close()
}

const passed = results.filter((r) => r.ok).length
console.log(`\n${passed}/${results.length} 通过`)
const fails = results.filter((r) => !r.ok)
if (fails.length) {
  console.log('\n失败明细:')
  for (const f of fails) console.log(`  - ${f.name}: ${f.detail}`)
}
process.exit(fails.length ? 1 : 0)
