#!/usr/bin/env node
/**
 * 选片对比.mjs —— 调排序之前，先给自己一把尺子。
 *
 *   node 选片对比.mjs             最近 7 天
 *   node 选片对比.mjs --days 30   最近 30 天
 *   node 选片对比.mjs --json      机器可读
 *
 * 为什么要它（2026-12-01 审计 P1-②）：
 *   「换个排序/换组关键词有没有变好」以前只能靠感觉。审计要求先能量化，
 *   而且明确点了三个数：**评分、唯一视频数、每条视频的成本**。
 *   所以这个脚本就报这三个，外加按天拆开看趋势。
 *
 * 口径说明（别混）：
 *   · 唯一视频数 = delivered.jsonl 里的行数（BV 是主键，天然不重复）
 *   · 评分       = ratings.jsonl 里这个窗口内的打分（含纯文字评价，score 为 null）
 *   · 每条成本   = 账单脚本的 costYuan ÷ 唯一视频数
 *     ⚠️ 账单脚本自己的 `perPickYuan` 用的是「日报 ### 行」当分母，跟台账口径不同；
 *        这里统一用台账口径，免得两个数打架。
 */
import { spawnSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'

const HERE = path.dirname(path.resolve(process.argv[1] || '.'))
const LOCAL_CFG = (() => { try { return JSON.parse(fs.readFileSync(path.join(HERE, 'local.json'), 'utf8')) } catch { return {} } })()
const HOME_DIR = process.env.USERPROFILE || process.env.HOME || ''
const DUTY = process.env.BILI_SCORING_HOME || LOCAL_CFG.dutyHome || path.join(HOME_DIR, '.dsh', 'bili-duty')

const argv = process.argv.slice(2)
const has = (k) => argv.includes(k)
const pickArg = (k) => { const i = argv.indexOf(k); return i >= 0 ? argv[i + 1] : null }

const DAYS = Math.max(1, Number(pickArg('--days') || 7) || 7)
const AS_JSON = has('--json')

const BJ_OFFSET = 8 * 3600 * 1000
const bjDate = (ms) => new Date(ms + BJ_OFFSET).toISOString().slice(0, 10)

function readJsonl(file) {
  try {
    return fs.readFileSync(file, 'utf8').split('\n').map((s) => s.trim()).filter(Boolean)
      .map((s) => { try { return JSON.parse(s) } catch { return null } }).filter(Boolean)
  } catch { return [] }
}

// ── 窗口 ────────────────────────────────────────────────────────────────
const today = new Date()
const dayKeys = []
for (let i = DAYS - 1; i >= 0; i--) dayKeys.push(bjDate(today.getTime() - i * 86400000))
const inWindow = new Set(dayKeys)

// ── 投递：唯一视频数（BV 主键）───────────────────────────────────────────
const delivered = readJsonl(path.join(DUTY, 'delivered.jsonl'))
const perDay = new Map(dayKeys.map((d) => [d, 0]))
const seenBv = new Set()
for (const r of delivered) {
  const d = String(r.date || '')
  if (!inWindow.has(d)) continue
  if (seenBv.has(r.bv)) continue          // 台账本身不该有重复，这里再兜一层
  seenBv.add(r.bv)
  perDay.set(d, (perDay.get(d) || 0) + 1)
}
const uniqueDelivered = seenBv.size

// ── 评分 ────────────────────────────────────────────────────────────────
const ratings = readJsonl(path.join(DUTY, 'ratings.jsonl')).filter((r) => inWindow.has(String(r.date || '')))
const scored = ratings.filter((r) => typeof r.score === 'number' && r.score !== null)
const texts = ratings.filter((r) => r.score === null)
const avg = scored.length ? scored.reduce((a, r) => a + r.score, 0) / scored.length : null
const supers = scored.filter((r) => r.score === 11).length
const terribles = scored.filter((r) => r.score === -1).length

// ── 成本：问账单脚本要 ──────────────────────────────────────────────────
// ⚠️ 账单脚本没有「最近 N 天」这个窗口（只有 --all / --month / --yesterday），
//    所以成本一律取**全部时间**，分母也用**台账全部行数** —— 两个口径必须同源，
//    不然「每条成本」就是个假数。窗口内那部分单独看投递和评分就够了。
function bill() {
  const args = [path.join(HERE, '刷视频账单.mjs'), '--json', '--all']
  // 账单要解压并解析全部会话日志，偶尔会慢；失败就把原因说出来，别静默降级成「跳过」
  const r = spawnSync(process.execPath, args, { encoding: 'utf8', timeout: 180000 })
  if (r.error) return { error: r.error.message }
  if (r.status !== 0) return { error: `退出码 ${r.status}${r.stderr ? '：' + r.stderr.trim().slice(0, 120) : ''}` }
  if (!r.stdout) return { error: '没有输出' }
  const start = r.stdout.indexOf('{')
  if (start < 0) return { error: '输出里没有 JSON' }
  try { return { data: JSON.parse(r.stdout.slice(start)) } } catch (e) { return { error: 'JSON 解析失败：' + e.message } }
}

const allDelivered = new Set(delivered.map((r) => r.bv).filter(Boolean)).size
const billRes = bill()
const total = (billRes.data && billRes.data.total) || {}
const costYuan = typeof total.costYuan === 'number' ? total.costYuan : null
const perVideoYuan = costYuan !== null && allDelivered ? costYuan / allDelivered : null

const out = {
  window: { days: DAYS, from: dayKeys[0], to: dayKeys[dayKeys.length - 1] },
  delivered: { uniqueVideos: uniqueDelivered, byDay: Object.fromEntries(perDay) },
  ratings: { total: ratings.length, scored: scored.length, texts: texts.length,
             avgScore: avg === null ? null : Number(avg.toFixed(2)), supers, terribles },
  cost: {
    scope: '全部时间',                      // 账单脚本没有按天窗口，别假装有
    costYuan,
    ledgerAllTime: allDelivered,
    perVideoYuan: perVideoYuan === null ? null : Number(perVideoYuan.toFixed(6)),
    perPickYuanFromBill: typeof total.perPickYuan === 'number' ? total.perPickYuan : null,
  },
}

if (AS_JSON) {
  console.log(JSON.stringify(out, null, 2))
  process.exit(0)
}

const f = (n) => n.toLocaleString('en-US')
const yuan = (n) => '¥' + Number(n).toFixed(4)

console.log(`\n窗口：${out.window.from} ~ ${out.window.to}（${DAYS} 天）\n`)

console.log('按天：')
const head = '  日期        投递(唯一)  评分条数'
console.log(head)
for (const d of dayKeys) {
  const rc = ratings.filter((r) => String(r.date) === d).length
  const n = perDay.get(d) || 0
  if (!n && !rc) continue
  console.log(`  ${d}  ${String(n).padStart(8)}  ${String(rc).padStart(8)}`)
}

console.log('\n三个数（审计要求的口径）：')
console.log(`  唯一视频数   ${f(uniqueDelivered)}　（本窗口；台账全部 ${f(allDelivered)} 条）`)
console.log(`  平均评分     ${avg === null ? '（这个窗口里还没打分）' : out.ratings.avgScore.toFixed(2) + ' / 10'}`
  + `　（${scored.length} 条打分 + ${texts.length} 条纯文字）`)
if (scored.length) console.log(`  特别好 / 特别差   ${supers} / ${terribles}`)
if (costYuan === null) {
  console.log(`  总成本       （账单拿不到：${billRes.error || '未知原因'}）`)
} else {
  console.log(`  总成本       ${yuan(costYuan)}　（全部时间，账单脚本没有按天窗口）`)
  console.log(`  每条成本     ${perVideoYuan === null
    ? '（台账还是空的，算不出来 —— 等第一次投递）'
    : yuan(perVideoYuan) + `　= 总成本 ÷ 台账全部 ${f(allDelivered)} 条`}`)
}
console.log('\n（改排序前后各跑一次，比这三行就够了。成本与投递同口径，窗口内另算。）\n')
