import { recall, affectCongruence, newMemItem } from './lib/state.js'

const nowIso = new Date().toISOString()
const mk = (topic, v, a, imp = 5) => newMemItem({
  turn: 1, session: 1, topic, vad_v: v, vad_a: a, importance: imp,
  strength: 1.5, last_accessed: nowIso, kind: 'his_talk',
})
const items = [
  mk('今天去公园散步', 0.9, 0.8),      // matches high VAD
  mk('今天去公园散步', -0.8, 0.1),     // matches low VAD (text identical, tie)
  mk('我昨天修了自行车', 0.9, 0.8),    // unrelated -> must stay below threshold
]
const q = '今天去公园散步'
const hi = await recall(items, q, 3, null, { vad: { v: 0.9, a: 0.8 }, affectWeight: 0.2 })
const lo = await recall(items, q, 3, null, { vad: { v: -0.8, a: 0.1 }, affectWeight: 0.2 })
const off = await recall(items, q, 3, null, { vad: { v: 0.9, a: 0.8 }, affectWeight: 0 })
const irr = await recall(items, q, 3, null, { vad: { v: 0.9, a: 0.8 }, affectWeight: 0.2 })

const out = {
  mode: hi.mode,
  affOpposite: affectCongruence({ v: 0.9, a: 0.8 }, { vad_v: -0.9, vad_a: 0.8 }),
  affSame: affectCongruence({ v: 0.9, a: 0.8 }, { vad_v: 0.9, vad_a: 0.8 }),
  hi: hi.hits.map((h) => ({ topic: h.topic, score: h._score, aff: h._aff })),
  lo: lo.hits.map((h) => ({ topic: h.topic, score: h._score, aff: h._aff })),
  off: off.hits.map((h) => ({ topic: h.topic, score: h._score, aff: h._aff })),
  irrHitCount: irr.hits.filter((h) => h.topic === '我昨天修了自行车').length,
}
console.log(JSON.stringify(out, null, 2))

const okMode = hi.mode === 'keyword'
const okAff = out.affSame === 1 && out.affOpposite < 0.6
const okFlip = hi.hits[0].vad_v === 0.9 && lo.hits[0].vad_v === -0.8
const okThreshold = out.irrHitCount === 0
const okOff = off.hits.every((h) => h._score === 0.9)
if (!(okMode && okAff && okFlip && okThreshold)) {
  console.error('FAIL', { okMode, okAff, okFlip, okThreshold })
  process.exit(1)
}
console.log('PASS affect recall unit')
