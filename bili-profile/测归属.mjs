/**
 * 评分归属自测：`3=10` 到底算在哪个视频上。
 *
 * 使用者 2026-12-01 定调「ID 就用视频号（BV）」—— 投递台账一条视频一行，BV 是主键。
 * 这个测试钉的就是这条口径，以及它修掉的那个老 bug。
 *
 * ⚠️ 老实现的毛病（这次修掉的）：
 *   `buildBatches()` 从**私信正文**倒推 `[N] → BV`，`batchForMsg()` 找不到时
 *   `return pick || batches[batches.length - 1]` —— **回落到最后一批**。
 *   于是「回复时间比任何一批都早」这种边界会静默算到最新那一批上，
 *   把早先的打分记到后来的视频头上，而且没有任何报错。
 */
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const HERE = path.dirname(path.resolve(process.argv[1] || '.'))
const SRC = path.join(HERE, '评分.mjs')

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'bili-attr-'))
process.env.BILI_SCORING_HOME = tmp

const m = await import(pathToFileURL(SRC).href)

let ok = 0
let fail = 0
function eq(name, got, want) {
  const good = JSON.stringify(got) === JSON.stringify(want)
  if (good) ok++
  else fail++
  console.log((good ? '✓ ' : '✗ ') + name + (good ? '' : `\n    got  ${JSON.stringify(got)}\n    want ${JSON.stringify(want)}`))
}

const LEDGER = path.join(tmp, 'delivered.jsonl')
function writeLedger(rows) {
  fs.writeFileSync(LEDGER, rows.map((r) => JSON.stringify(r)).join('\n') + '\n', 'utf8')
}
function bv(tag) {
  return ('BV1' + tag).padEnd(12, 'x').slice(0, 12)
}

const T1 = '2026-12-01T03:30:00.000Z'     // 第一封（中午场）
const T2 = '2026-12-01T13:30:00.000Z'     // 第二封（深夜场）
const ep = (iso) => Date.parse(iso) / 1000

console.log('=== 1. 台账 → 批次 ===')
writeLedger([
  { bv: bv('aaaaaaa'), n: 1, seq: 1, date: '2026-12-01', at: T1, title: '中午一' },
  { bv: bv('bbbbbbb'), n: 2, seq: 1, date: '2026-12-01', at: T1, title: '中午二' },
  { bv: bv('ccccccc'), n: 1, seq: 2, date: '2026-12-01', at: T2, title: '晚上一' },
  { bv: bv('ddddddd'), n: 2, seq: 2, date: '2026-12-01', at: T2, title: '晚上二' },
])

const batches = m.buildBatches([])          // 台账在 ⇒ 完全不看私信
eq('分成了 2 批', batches.length, 2)
eq('第一批是中午那封', batches[0].items.get(1).title, '中午一')
eq('第二批是晚上那封', batches[1].items.get(1).title, '晚上一')
eq('按时间升序', [batches[0].at, batches[1].at], [ep(T1), ep(T2)])
eq('编号 → BV 对得上', batches[0].items.get(2).bvid, bv('bbbbbbb'))

console.log('\n=== 2. 归属：按回复时间找「那一刻之前最近的一封」 ===')
eq('中午 4 点回复 ⇒ 落在第一封', m.batchForMsg(batches, ep('2026-12-01T04:00:00Z'))?.items.get(1).title, '中午一')
eq('下午 5 点回复 ⇒ 还是第一封', m.batchForMsg(batches, ep('2026-12-01T05:00:00Z'))?.items.get(1).title, '中午一')
eq('晚上 14 点回复 ⇒ 第二封', m.batchForMsg(batches, ep('2026-12-01T14:00:00Z'))?.items.get(1).title, '晚上一')
eq('刚发出那一刻就算（<=）', m.batchForMsg(batches, ep(T2))?.items.get(1).title, '晚上一')

console.log('\n=== 3. ⛔ 老 bug：比所有批次都早 ⇒ 不能回落到最后一批 ===')
eq('回复时间早于任何投递 ⇒ 判不出来（null）', m.batchForMsg(batches, ep('2026-12-01T02:00:00Z')), null)
eq('确实不是被算到晚上那批上', m.batchForMsg(batches, ep('2026-12-01T02:00:00Z'))?.items.get(1).title ?? null, null)

console.log('\n=== 4. 台账为空 ⇒ 退回旧办法，别让历史打分全丢 ===')
fs.unlinkSync(LEDGER)
const msgs = [
  { fromMe: false, ts: ep(T1), text: '[1] 他的回复' },
  {
    fromMe: true,
    ts: ep(T1),
    text: `[1] 中午一\nhttps://www.bilibili.com/video/${bv('aaaaaaa')} · 理由\n[2] 中午二\nhttps://www.bilibili.com/video/${bv('bbbbbbb')} · 理由`,
  },
]
const legacy = m.buildBatches(msgs)
eq('台账空 ⇒ 从私信倒推（1 批）', legacy.length, 1)
eq('倒推出来的编号 → BV', legacy[0].items.get(1).bvid, bv('aaaaaaa'))

console.log('\n=== 5. 台账残缺行不该炸 ===')
fs.writeFileSync(LEDGER, '不是 JSON\n' + JSON.stringify({ bv: bv('eeeeeee'), n: 3, seq: 5, date: '2026-12-01', at: T1, title: '好在' }) + '\n', 'utf8')
const partial = m.buildBatches([])
eq('坏行被跳过，好行照读', partial.length, 1)
eq('编号 3 还在', partial[0].items.get(3).title, '好在')

fs.rmSync(tmp, { recursive: true, force: true })
console.log(`\n通过 ${ok} · 失败 ${fail}`)
process.exit(fail ? 1 : 0)
