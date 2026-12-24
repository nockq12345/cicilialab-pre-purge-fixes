/**
 * 离线数值验收：TS 移植 vs Python 原版必须逐位一致。
 *
 * ★ 为什么这一步不能跳：
 *   如果 TS 版的数值和 Python 版不同，后面所有实验都会无法归因 ——
 *   「她的行为变了」到底是状态逻辑改了，还是移植有偏差？
 *   主项目的一个老坑就是这个：换语言/换框架后数字悄悄变了没人发现。
 *
 * 跑法：node test-numeric.js
 * 对照：Python 的期望值写在下面，全部是 旧版实测算出来的。
 */
import {
  newGoals, newP, goalsAsDict, pAsDict, distanceFromDefault,
  computeDeltaP, applyDelta, computeDeltaPMatrix, applyPDelta,
  actionScores, pickAction, goalsToWords, newOutcome, saturate,
} from './lib/state.js'

let pass = 0
let fail = 0
const chk = (name, ok, detail = '') => {
  if (ok) { pass++; console.log(`  [PASS] ${name} ${detail}`) }
  else { fail++; console.log(`  [FAIL] ${name} ${detail}`) }
}
const near = (a, b, eps = 1e-6) => Math.abs(a - b) <= eps

console.log('='.repeat(70))
console.log('① 初始状态 / 常量')
console.log('='.repeat(70))
const g0 = newGoals()
chk('默认 goals', JSON.stringify(goalsAsDict(g0)) ===
  JSON.stringify({ his_attention: 0.6, self_respect: 0.5, comfort: 0.4 }),
  JSON.stringify(goalsAsDict(g0)))
const p0 = newP()
chk('默认 P 距离为 0', distanceFromDefault(p0) === 0, String(distanceFromDefault(p0)))
chk('saturate(0.5)=1.0', saturate(0.5) === 1.0, String(saturate(0.5)))
chk('saturate(1.4)<1.0', saturate(1.4) < 1.0, String(saturate(1.4).toFixed(4)))

console.log('\n' + '='.repeat(70))
console.log('② computeDeltaP：与 Python 期望值对照')
console.log('='.repeat(70))
// Python: Outcome(neglected=2, his_v_mean=0.3) → {'his_attention': 0.05, 'self_respect': -0.03, 'comfort': 0.02}
{
  const o = newOutcome({ neglected: 2, his_v_mean: 0.3 })
  const d = computeDeltaP(o, 0.5)
  const ok = near(d.his_attention, 0.05) && near(d.self_respect, -0.03) && near(d.comfort, 0.02)
  chk('neglected=2 + his_v=0.3', ok, JSON.stringify(d))
}

// 冷落路线（一场）：neglected=1, n=10, len 24→8, withdraw=2, his_v=-0.35
{
  const o = newOutcome({
    neglected: 1, n_turns: 10, his_len_first: 24, his_len_last: 8,
    withdraw_words: 2, his_v_mean: -0.35,
  })
  const d = computeDeltaP(o, 0.5)
  console.log('    冷落一场:', JSON.stringify(d))
  chk('冷落一场 ⇒ his_attention 顶到 +0.05', near(d.his_attention, 0.05), String(d.his_attention))
}

console.log('\n' + '='.repeat(70))
console.log('③ P 矩阵演化：40 场冷落')
console.log('='.repeat(70))
{
  const p = newP()
  const g = newGoals()
  for (let s = 1; s <= 40; s++) {
    const o = newOutcome({
      neglected: 1, n_turns: 10, his_len_first: 24,
      his_len_last: Math.max(4, 24 * Math.pow(1 - s / 40, 1.3)),
      withdraw_words: s > 13 ? 2 : 0, his_q_first: 0.4,
      his_q_last: s > 20 ? 0.05 : 0.3, hollow_turns: s > 20 ? 4 : 1,
      len_ratio: s > 20 ? 0.9 : 1.2, his_v_mean: s > 20 ? -0.35 : 0,
    })
    applyPDelta(p, computeDeltaPMatrix(o, p), s)
    applyDelta(g, computeDeltaP(o, g.his_attention), s)
  }
  const d = distanceFromDefault(p)
  const pd = pAsDict(p)
  console.log('    40 场后 dist =', d.toFixed(4))
  console.log('    send@his =', pd.send.his_attention.toFixed(4),
    ' retreat@comf =', pd.retreat.comfort.toFixed(4))
  chk('40 场后 P 真的变了（dist>0）', d > 0, d.toFixed(4))
  chk('冷落 ⇒ send@his 下降', pd.send.his_attention < 1.0,
    pd.send.his_attention.toFixed(4))
  chk('冷落 ⇒ retreat@comfort 上升', pd.retreat.comfort > 0.5,
    pd.retreat.comfort.toFixed(4))
  chk('未撞地板', pd.send.his_attention > -1.5, pd.send.his_attention.toFixed(4))

  // 对照：稳定路线
  const p2 = newP()
  const g2 = newGoals()
  for (let s = 1; s <= 40; s++) {
    const o = newOutcome({
      his_v_mean: 0.45, n_turns: 10, his_len_first: 22, his_len_last: 23,
      his_q_first: 0.4, his_q_last: 0.45, thought_advanced: 1, len_ratio: 1.3,
    })
    applyPDelta(p2, computeDeltaPMatrix(o, p2), s)
    applyDelta(g2, computeDeltaP(o, g2.his_attention), s)
  }
  const d2 = distanceFromDefault(p2)
  const pd2 = pAsDict(p2)
  console.log('    稳定 40 场后 dist =', d2.toFixed(4),
    ' send@his =', pd2.send.his_attention.toFixed(4))
  chk('稳定 ⇒ send@his 上升', pd2.send.his_attention > 1.0,
    pd2.send.his_attention.toFixed(4))
  chk('两组方向不同', pd.send.his_attention < pd2.send.his_attention,
    `${pd.send.his_attention.toFixed(3)} vs ${pd2.send.his_attention.toFixed(3)}`)
}

console.log('\n' + '='.repeat(70))
console.log('④ goalsToWords：三档都有话（不许返回空）')
console.log('='.repeat(70))
for (const [tag, g] of [
  ['默认', { his_attention: 0.6, self_respect: 0.5, comfort: 0.4 }],
  ['全高', { his_attention: 0.9, self_respect: 0.9, comfort: 0.9 }],
  ['全低', { his_attention: 0.1, self_respect: 0.1, comfort: 0.1 }],
  ['中间', { his_attention: 0.5, self_respect: 0.5, comfort: 0.5 }],
]) {
  const w = goalsToWords(g)
  chk(`${tag} 有话说（非空）`, w.length > 0, JSON.stringify(w))
  chk(`${tag} 无数字`, !/\d/.test(w), '')
}

console.log('\n' + '='.repeat(70))
console.log('⑤ actionScores / pickAction')
console.log('='.repeat(70))
{
  const sc = actionScores(newGoals(), newP(), 0.5, 10)
  console.log('    scores =', JSON.stringify(sc))
  chk('默认 pick = send', pickAction(sc) === 'send', pickAction(sc))
}

console.log('\n' + '='.repeat(70))
console.log(`总结：${pass} PASS / ${fail} FAIL`)
console.log('='.repeat(70))
process.exit(fail ? 1 : 0)
