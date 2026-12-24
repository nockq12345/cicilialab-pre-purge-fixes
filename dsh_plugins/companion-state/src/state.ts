/**
 * companion-state —— 她的状态机（TS 版），作为 DSH 插件。
 *
 * ★ 这份是从 旧版的 Python 原版逐行搬过来的，不是重设计：
 *     legacy/drive.py  →  goals / P 矩阵 / ΔP 的数值逻辑
 *   搬的时候遵守一条：**数值常量一个都不改**，
 *   否则「TS 版和 Python 版行为不同」这件事会变成无法归因的噪声。
 *
 * ★ 为什么只用两个状态（goals + P）起步（2604.00009 的教训）：
 *   那个项目花了 $1000+ 做 86 个「大脑子系统」，对输出贡献 <2%。
 *   ⇒ **每加一个状态，必须能测出它对输出的边际贡献；测不出就删。**
 *   先做 goals + P，验它能影响她说的话，再谈 persona / narrative / VAD。
 *
 * ★ 状态放哪：
 *   DSH_HOME 下的 state/ 目录，一个 agent 一份 JSON。
 *   **不进 system prompt**（那是提示词），**作为 systemPrompt 的 section 注入**
 *   —— 因为 section 是「每轮组装时读一次」的动态文本，符合「状态会变」这个事实。
 */

import fs from 'node:fs'
import path from 'node:path'
import { createHash } from 'node:crypto'

export const name = 'companion-state'
export const inject = ['systemPrompt']


// ── 类型（TS 转换 2026-12-14）───────────────────────────────────────────
export type GoalKey = 'his_attention' | 'self_respect' | 'comfort'
export type ActionKey = 'silent' | 'think' | 'send' | 'retreat'
export type GoalVec = Record<GoalKey, number>
export interface Goals extends GoalVec { history: any[] }
export type PRow = Record<GoalKey, number>
export type PMatrix = Record<ActionKey, PRow> & { history: any[] }
export interface Outcome {
  neglected: number
  his_v_mean: number
  expect_miss: number
  thought_advanced: number
  hollow_turns: number
  n_turns: number
  len_ratio: number
  no_question: number
  his_len_first: number
  his_len_last: number
  his_q_first: number
  his_q_last: number
  withdraw_words: number
  /** 主动开口后他接着回了（0/1 计数；2026-12-15） */
  proactive_answered: number
  /** 世界/工具行动的成功/失败次数（2026-12-15 ①） */
  action_ok: number
  action_fail: number
}
export interface Appraisal {
  relevant: number
  goal_congruent: number
  agency: number
  certainty: number
  coping_potential: number
  hits: Record<string, number>
}
export interface VAD { v: number; a: number }
export interface MemItem {
  turn: number
  session: number
  topic: string
  user_seq?:number
  created_at?:string
  her_view: string
  her_stance: string
  vad_v: number
  vad_a: number
  importance: number
  strength: number
  last_accessed: string
  pinned: boolean
  at: string
  /** 2026-12-14：'his_talk'（默认，他说的）| 'her_action'（她在游戏世界里的经历） */
  kind?: string
  /** 2026-12-15 ② 开放结构：她自己写的标签/链接/未解问题/置信度/来源；可遗忘 */
  id?: string
  tags?: string[]
  links?: string[]
  question?: string
  confidence?: number
  source?: string
  forgotten?: boolean
}
export interface RecallHit extends MemItem {
  _sim?: number
  _r?: number
  _score?: number
  _fuzzy?: boolean
  /** 当前 VAD 与记忆写入时 VAD 的一致性（0~1） */
  _aff?: number
  /** 通过她自己写的 links 被拉进来的 */
  _linked?: boolean
}

// ── 常量：与 Python 版逐字对应 ────────────────────────────────────────
export const GOAL_KEYS = ['his_attention', 'self_respect', 'comfort']
export const DELTA_CAP = 0.05 // 论文 F 要求「小幅修正」
export const GOAL_FLOOR = 0.10
export const GOAL_CEIL = 0.90
export const REACH_ALREADY = 0.70 // 超它再被冷落 ⇒ his_attention 转向缩（防催命定时器）

export const ACTION_KEYS = ['silent', 'think', 'send', 'retreat']
export const P_DELTA_CAP = 0.05
export const P_FLOOR = -1.5
export const P_CEIL = 1.5
export const HOT_START = 0.60
export const NEG_DAMPEN = 0.55

const clampGoal = (x) => Math.max(GOAL_FLOOR, Math.min(GOAL_CEIL, x))
const clampP = (x) => Math.max(P_FLOOR, Math.min(P_CEIL, x))
const r4 = (x) => Math.round(x * 10000) / 10000

// ── Goals ────────────────────────────────────────────────────────────
export const DEFAULT_GOALS = {
  his_attention: 0.60, // 想被他注意
  self_respect: 0.50,  // 不想丢面子
  comfort: 0.40,      // 想舒服
}

export function newGoals(init: Partial<Goals> & Record<string, any> = {}): Goals {
  const g: Goals = { ...DEFAULT_GOALS, history: [] }
  for (const k of GOAL_KEYS) if (init[k] != null) g[k] = clampGoal(Number(init[k]))
  g.history = Array.isArray(init.history) ? init.history : []
  return g
}

export function goalsAsDict(g: Goals): GoalVec {
  const out = {} as GoalVec
  for (const k of GOAL_KEYS) out[k] = r4(g[k])
  return out
}

// ── 转移矩阵 P ───────────────────────────────────────────────────────
export function defaultP(): PMatrix {
  return {
    silent: { his_attention: -0.2, self_respect: 0.0, comfort: 0.6 },
    think: { his_attention: 0.1, self_respect: 0.7, comfort: 0.2 },
    send: { his_attention: 1.0, self_respect: 0.3, comfort: -0.2 },
    retreat: { his_attention: -0.4, self_respect: -0.1, comfort: 0.5 },
    history: [],
  } as PMatrix
}

export function newP(rows: Record<string, any> = {}): PMatrix {
  const base = defaultP()
  const out = {} as PMatrix
  for (const a of ACTION_KEYS) {
    out[a] = {}
    for (const k of GOAL_KEYS) {
      const v = rows[a]?.[k]
      out[a][k] = clampP(v == null ? base[a][k] : Number(v))
    }
  }
  out.history = Array.isArray(rows.history) ? rows.history : []
  return out
}

export function pAsDict(p: PMatrix): Record<string, PRow> {
  const out = {}
  for (const a of ACTION_KEYS) {
    out[a] = {}
    for (const k of GOAL_KEYS) out[a][k] = r4(p[a][k])
  }
  return out
}

export function distanceFromDefault(p: PMatrix): number {
  const base = defaultP()
  let s = 0
  for (const a of ACTION_KEYS) for (const k of GOAL_KEYS) s += Math.abs(p[a][k] - base[a][k])
  return r4(s)
}

export function saturate(x: number): number {
  const a = Math.abs(x)
  if (a <= HOT_START) return 1.0
  const span = Math.max(1e-6, P_CEIL - HOT_START)
  const r = Math.min(1.0, (a - HOT_START) / span)
  return Math.max(0.15, 1.0 - 0.85 * r)
}

// ── Outcome：一场结束时的客观信号（与 Python 版字段一致）────────────
export function newOutcome(o: Partial<Outcome> = {}): Outcome {
  return {
    neglected: o.neglected ?? 0,
    his_v_mean: o.his_v_mean ?? 0.0,
    expect_miss: o.expect_miss ?? 0,
    thought_advanced: o.thought_advanced ?? 0,
    hollow_turns: o.hollow_turns ?? 0,
    n_turns: o.n_turns ?? 0,
    len_ratio: o.len_ratio ?? 1.0,
    no_question: o.no_question ?? 0,
    his_len_first: o.his_len_first ?? 0.0,
    his_len_last: o.his_len_last ?? 0.0,
    his_q_first: o.his_q_first ?? 0.0,
    his_q_last: o.his_q_last ?? 0.0,
    withdraw_words: o.withdraw_words ?? 0,
    proactive_answered: o.proactive_answered ?? 0,
    action_ok: o.action_ok ?? 0,
    action_fail: o.action_fail ?? 0,
  }
}

// ── ΔP → goals ───────────────────────────────────────────────────────
/**
 * 客观结果 → goals 的 ΔP。纯函数，限幅 ±DELTA_CAP。
 * ★ 逐行对应 Python compute_delta_p()，包括「越冷越黏」的防护。
 */
export function computeDeltaP(out: Outcome, goalsHa: number = 0.5): GoalVec {
  const d = { his_attention: 0, self_respect: 0, comfort: 0 }
  const HA = 'his_attention'

  if (out.neglected > 0) {
    const n = Math.min(3, out.neglected)
    d[HA] += 0.02 * n
    d.self_respect -= 0.015 * n
  }
  if (out.his_v_mean > 0.2) {
    d.comfort += 0.02
    d[HA] += 0.01
  } else if (out.his_v_mean < -0.2) {
    d.comfort -= 0.02
  }
  if (out.expect_miss > 0) d.self_respect -= 0.02 * Math.min(2, out.expect_miss)
  if (out.thought_advanced > 0) d.self_respect += 0.02 * Math.min(2, out.thought_advanced)
  // 主动开口被回应：注意力/舒服小幅正向；没回应走 neglected（上面的越冷越黏分支）
  if (out.proactive_answered > 0) {
    const n = Math.min(2, out.proactive_answered)
    d[HA] += 0.01 * n
    d.comfort += 0.01 * n
  }
  // 行动结果：做成一点 comfort/面子，失败扣一点面子（世界后果进状态）
  if (out.action_ok > 0) d.comfort += 0.005 * Math.min(2, out.action_ok)
  if (out.action_fail > 0) d.self_respect -= 0.005 * Math.min(2, out.action_fail)

  if (out.n_turns >= 3) {
    const wantMore = goalsHa < REACH_ALREADY

    if (out.his_len_first > 0 && out.his_len_last > 0) {
      const trend = out.his_len_last / out.his_len_first
      if (trend <= 0.5) {
        if (wantMore) d[HA] += 0.03
        else d[HA] -= 0.025
        d.self_respect -= 0.02
        d.comfort -= 0.02
      } else if (trend <= 0.7) {
        if (wantMore) d[HA] += 0.015
        else d[HA] -= 0.01
        d.self_respect -= 0.01
      }
    }
    if (out.his_q_first > 0 && out.his_q_last <= 0.001) {
      if (wantMore) d[HA] += 0.02
      else d[HA] -= 0.02
      d.comfort -= 0.015
    }
    if (out.withdraw_words >= 2) {
      const n = Math.min(3, out.withdraw_words)
      if (wantMore) d[HA] += 0.02 * n
      else d[HA] -= 0.02 * n
      d.self_respect -= 0.015 * n
    }
    const hollowRate = out.hollow_turns / out.n_turns
    if (hollowRate >= 0.3) {
      const n = Math.min(2, Math.floor(hollowRate * 3))
      d.self_respect -= 0.015 * n
      d.comfort -= 0.01 * n
    }
    if (out.len_ratio < 0.35) {
      d.self_respect -= 0.02
      d[HA] += 0.02
    }
    if (out.no_question >= 4) {
      d[HA] += 0.015
      d.comfort -= 0.015
    }
  }

  const out2 = {} as GoalVec
  for (const k of GOAL_KEYS) out2[k] = r4(Math.max(-DELTA_CAP, Math.min(DELTA_CAP, d[k])))
  return out2
}

export function applyDelta(goals: Goals, delta: GoalVec, session: any = null): GoalVec {
  const applied = {} as GoalVec
  const before = goalsAsDict(goals)
  for (const k of GOAL_KEYS) {
    const old = goals[k]
    const nw = r4(clampGoal(old + (delta[k] ?? 0)))
    goals[k] = nw
    applied[k] = r4(nw - old)
  }
  goals.history.push({ session, delta, applied, before, after: goalsAsDict(goals) })
  if (goals.history.length > 60) goals.history = goals.history.slice(-60)
  return applied
}

/** 2026-12-16：每次 settlement 的极温和稳态回归（防 goals 单向钉死 0.10/0.90）。
 *  只是把当前值往 DEFAULT_GOALS 拉 3%；不是覆盖、不改台词、不产生新指令。 */
export const GOAL_HOMEOSTASIS_RATE = 0.03
export function homeostasisGoals(goals: Goals, rate: number = GOAL_HOMEOSTASIS_RATE): GoalVec {
  const applied = {} as GoalVec
  for (const k of GOAL_KEYS) {
    const old = goals[k]
    const target = (DEFAULT_GOALS as any)[k] as number
    const nw = r4(clampGoal(old + (target - old) * Math.max(0, Math.min(1, Number(rate) || 0))))
    goals[k] = nw
    applied[k] = r4(nw - old)
  }
  return applied
}

// ── ΔP → P 矩阵 ──────────────────────────────────────────────────────
/**
 * 客观结果 → **对 P 的** ΔP。纯函数，每项限幅 ±P_DELTA_CAP。
 *
 * ★ 与 computeDeltaP 的分工：
 *     computeDeltaP → 改 goals（她「想要什么」变了吗）
 *     本函数        → 改 P    （她「为了想要的会怎么做」变了吗）
 *   论文 F(2609.17331) 要的是后者。
 */
export function computeDeltaPMatrix(out: Outcome, p: PMatrix): Record<ActionKey, PRow> {
  const d = {} as Record<ActionKey, GoalVec>
  for (const a of ACTION_KEYS) d[a] = { his_attention: 0, self_respect: 0, comfort: 0 }
  const HA = 'his_attention'
  const SR = 'self_respect'
  const CF = 'comfort'

  const room = (act, k) => {
    const v = p[act][k]
    if (v >= 0) return Math.max(0, (P_CEIL - v) / Math.max(1e-6, P_CEIL))
    return Math.max(0, (v - P_FLOOR) / Math.max(1e-6, Math.abs(P_FLOOR)))
  }
  const scale = (act, k, raw) => {
    if (raw === 0) return 0
    let w = Math.max(0.10, room(act, k))
    const cur = p[act][k]
    if ((raw > 0) === (cur > 0) && Math.abs(cur) > HOT_START) w *= 0.60
    return raw * w
  }

  if (out.neglected > 0) {
    const n = Math.min(3, out.neglected)
    d.send[HA] += scale('send', HA, -0.015 * n)
    d.retreat[CF] += scale('retreat', CF, 0.010 * n)
  }
  if (out.n_turns >= 3 && out.his_len_first > 0 && out.his_len_last > 0) {
    if (out.his_len_last / out.his_len_first <= 0.5) {
      d.send[HA] += scale('send', HA, -0.010)
      d.retreat[CF] += scale('retreat', CF, 0.008)
    }
  }
  if (out.withdraw_words >= 2) {
    d.send[HA] += scale('send', HA, -0.008 * Math.min(3, out.withdraw_words))
  }
  if (out.his_v_mean > 0.2) d.send[HA] += scale('send', HA, 0.012)
  if (out.proactive_answered > 0) {
    const n = Math.min(2, out.proactive_answered)
    d.send[HA] += scale('send', HA, 0.010 * n)
  }
  if (out.thought_advanced > 0) {
    d.think[SR] += scale('think', SR, 0.012 * Math.min(2, out.thought_advanced))
  }
  if (out.n_turns >= 3) {
    const hollowRate = out.hollow_turns / out.n_turns
    if (hollowRate >= 0.3) {
      d.send[SR] += scale('send', SR, -0.010)
      d.send[CF] += scale('send', CF, -0.008)
    }
  }

  const out2 = {} as Record<ActionKey, PRow>
  for (const a of ACTION_KEYS) {
    out2[a] = {}
    for (const k of GOAL_KEYS) {
      out2[a][k] = r4(Math.max(-P_DELTA_CAP, Math.min(P_DELTA_CAP, d[a][k])))
    }
  }
  return out2
}

export function applyPDelta(p: PMatrix, delta: any, session: any = null): Record<ActionKey, PRow> {
  const applied = {} as Record<ActionKey, PRow>
  const before = pAsDict(p)
  for (const a of ACTION_KEYS) {
    applied[a] = {}
    for (const k of GOAL_KEYS) {
      let raw = Number(delta?.[a]?.[k] ?? 0)
      const old = p[a][k]
      if (raw !== 0) {
        let coeff = saturate(old)
        if (raw < 0 && old > 0) coeff *= NEG_DAMPEN
        raw *= coeff
      }
      const nw = r4(clampP(old + raw))
      p[a][k] = nw
      applied[a][k] = r4(nw - old)
    }
  }
  p.history.push({ session, delta, applied, before, after: pAsDict(p), dist: distanceFromDefault(p) })
  if (p.history.length > 40) p.history = p.history.slice(-40)
  return applied
}

// ── 行为选择 ─────────────────────────────────────────────────────────
export function actionScores(goals: Goals, p: PMatrix | null = null, drive: number = 0, relation: number = 0): Record<ActionKey, number> {
  const rows = p || defaultP()
  const g = {} as GoalVec
  for (const k of GOAL_KEYS) g[k] = goals[k]
  const out = {} as Record<ActionKey, number>
  for (const act of ACTION_KEYS) {
    const w = rows[act] || {}
    let s = 0
    for (const k of GOAL_KEYS) s += g[k] * Number(w[k] ?? 0)
    if (act === 'send') s += 0.5 * Math.max(0, drive)
    if (act === 'retreat') s += 0.3 * Math.max(0, -relation / 100)
    if (act === 'silent') s += 0.3 * Math.max(0, 1 - drive)
    out[act] = r4(s)
  }
  return out
}

export function pickAction(scores: Record<string, number>): ActionKey {
  let best = null
  let bestV = -1e9
  for (const a of ACTION_KEYS) {
    const v = scores[a] ?? -1e9
    if (v > bestV) {
      bestV = v
      best = a
    }
  }
  return best || 'silent'
}

// ── goals → 她此刻的处境（第二人称、无数字、无否定句、**不是指令**）──────
/**
 * ★ 2026-12-14 重大改写：从「指令」改成「处境」。
 *
 *   旧版写的是「你会把话往他身上带，问他的事」—— 那是一条**行为指令**。
 *   实测后果（思考开着时 dump 出来的 reasoning 原文）：
 *     「the system prompt says to bring the conversation back to them」
 *   ⇒ 她在**执行一条指令**，不是在从状态里反应。
 *   这条不改，做出来的是「一个很听话的助手」，不是「一个有状态的她」。
 *
 * ★ 新口径（沿用用户 2026-12-14 亲口定的两条）：
 *   ① 「不能写『她在做什么』，只能写『她是什么』」
 *   ② 「介质只写一句就够，其他什么都不要有，让她自己长出来」→ 少的比多的好
 *
 *   ⇒ 每一档只写**她此刻的状态事实**，一律不用「你会 / 你要 / 你该」，
 *     也不写「怎么说」「说什么」—— 那是她要自己决定的。
 *     判据：把这句话贴到镜子前，它描述的是一个人当下的样子，不是一条要求。
 *
 * ★ 三条老约束照旧（每条都踩过坑）：
 *   1. 不给数字 —— 数字会被当装饰，她数不清自己多想
 *   2. 不写否定句 —— 「不是下流」会反噬
 *   3. 中间档也要有话说 —— 返回空串会让她滑进舞台剧
 */
export function goalsToWords(goals: Goals): string {
  return goalsToLines(goals, 1)
}

/**
 * 多句版：三轴各出一句，不排序、不压缩。
 *
 * ★ 为什么需要它（2026-12-14 v4 实验的直接后果）
 *   v4 判据成立，结论是否定的：状态**没有**影响可观察的对话行为（0/3，|z|<1.2）。
 *   但同一批数据里 **污染率 H 50% vs L 19%** —— 状态确实改变了生成过程。
 *   ⇒ 两种互斥解释：
 *       A. 一句话承载不了三个轴的信息（带宽太小）
 *       B. 任务不需要状态（日常分享底模先验就够）
 *   这个函数就是测 A 的工具：把带宽从 1 句提到 3 句，其他全不变。
 *
 * ★ 刻意不排序：v4 用的单句版按「偏离 0.5 多远」排序取第一，
 *   结果 H 组永远只听到 his_attention、L 组也永远只听到 his_attention ——
 *   另外两个轴**从来没被说出来过**。多句版把三轴全给，
 *   这样若行为仍不变，就不是「被排序吃掉」的问题。
 *
 * @param goals
 * @param max 最多几句（1 = 单句老行为，3 = 三轴全给）
 * @returns 单行或多行的字符串（行间用 \n，section 里可读）
 */
export function goalsToLines(goals: Goals, max: number = 3): string {
  const g = goals
  const band = (v) => (v >= 0.65 ? 2 : v <= 0.35 ? 0 : 1)
  const out = []

  const bha = band(g.his_attention)
  if (bha === 2) out.push('他今天在你心思里占的地方比平时大')
  else if (bha === 0) out.push('你自己的事占着今天的心思，他的事没怎么进来')

  const bsr = band(g.self_respect)
  if (bsr === 2) out.push('有几句话你心里已经顶回去了')
  else if (bsr === 0) out.push('话到嘴边你自己先收了半句')

  const bcf = band(g.comfort)
  if (bcf === 2) out.push('沉的东西今天在你心里站不住')
  else if (bcf === 0) out.push('有些不好受的东西今天一直摆在你眼前')

  const lines = out.slice(0, Math.max(1, max))
  if (!lines.length) return '今天心思平平的，落在哪儿都不深。'
  return lines.map((s) => s + '。').join('\n')
}

// ══════════════════════════════════════════════════════════════════════
// Appraisal → VAD（2026-12-14 深夜补，从 drive.py 逐字搬）
//
// ★ 为什么加这一层（读计划之后的修正）
//   计划 §文献核对后的结论修订 已经实测证伪「把 goals 翻成一句提示词」（240 次配对）：
//     A 史下换 goals：长度 −3.63，CI 跨 0        → 被稀释成零
//     B 史下换 goals：长度 +252.77，52/56 写分析日志 → 格式崩塌
//   原文：「真正符合论文 E 的通道是 appraisal，那条通道不改提示词，只改她自己感受到的情绪。」
//
// ★ 这条通道和「提示词命令」的区别（这条界线是 旧版实测划出来的）
//   appraisal 的 prompt 里也写了 goals 数值，但那是**评价所依据的事实**
//   （「你有多想要被注意」是判「这句话对我有利吗」的前提），
//   不是**行为命令**（「你该把话题往他身上带」）。
//   证据：旧版不写数值时，H/L 两组 hits 一个字不差、六句话 Δv 全 0.0000。
//
// ★ 常量与公式：一个都不改（否则「TS 和 Python 行为不同」会变成无法归因的噪声）
// ══════════════════════════════════════════════════════════════════════

/** 三目标命中：这句话对「被注意 / 有面子 / 想舒服」分别有利(+)还是有害(-)，-1~+1 */
export function newAppraisal(o: Partial<Appraisal> = {}): Appraisal {
  return {
    relevant: clamp(o.relevant ?? 0, 0, 1),
    goal_congruent: clamp(o.goal_congruent ?? 0, -1, 1),
    agency: clamp(o.agency ?? 0, -1, 1),
    certainty: clamp(o.certainty ?? 0, 0, 1),
    coping_potential: clamp(o.coping_potential ?? 0, -1, 1),
    hits: o.hits || {},
  }
}

function clamp(x: number, lo: number, hi: number): number {
  const n = Number(x)
  if (!Number.isFinite(n)) return lo
  return Math.max(lo, Math.min(hi, n))
}

/**
 * 五元组 → (instant_v, instant_a)。论文 D 的映射。**纯函数，可用真值表验。**
 *
 * 设计依据（论文 D：事件 + 目标 → 评价 → 情绪）：
 *   · 有利且能应对 ⇒ 愉悦上升；有害且无法应对 ⇒ 愉悦下降更多
 *   · relevant 越高，幅度越大（无关的事不该有情绪）
 *   · certainty 低 ⇒ 唤醒上升（不确定本身就是紧张）
 *   · agency 高（他造成的）⇒ 情绪更指向人，幅度加权
 */
export function appraisalToVA(a: Appraisal): [number, number] {
  const r = clamp(a.relevant, 0, 1)
  const gc = clamp(a.goal_congruent, -1, 1)
  const ag = clamp(a.agency, -1, 1)
  const ct = clamp(a.certainty, 0, 1)
  const cp = clamp(a.coping_potential, -1, 1)

  // 愉悦：有利 - 有害；「能应对」缓和负面、「不能应对」放大负面
  const soothe = 0.5 + 0.5 * cp // cp=-1 → 0（放大）; cp=+1 → 1（缓和）
  let v = gc * r * (0.6 + 0.4 * soothe)
  v *= 1.0 + 0.25 * Math.max(0, ag) // 他造成的比客观事件更动情绪

  // 唤醒：幅度 × 不确定
  const amp = Math.abs(gc) * r
  const aOut = amp * (0.5 + 0.5 * (1.0 - ct))
  return [r4clamp1(v), r4clamp1(aOut)]
}

const r4clamp1 = (x) => Math.round(clamp(x, -1, 1) * 10000) / 10000

/**
 * 用 goals 的权重，把「这句话对各个目标的有利度」合成一个 goal_congruent。
 *
 * ★ 这就是论文 E 的核心：同一件事，目标权重不同 ⇒ 评价不同 ⇒ 情绪不同。
 *
 * ★ 两处修正必须保留（Python 版自测抓出来的，别改回去）：
 *   ① relevant **不能**算成 goals 加权和 —— 那样 goals 高的人 rel 反而更低，
 *      两边情绪被压到几乎一样。rel 只反映「这句话触及得有多深」= hits 绝对值最大那维。
 *   ② goal_congruent 必须**从 hits 加权**：不能拿某个标量去乘。
 *      旧版丢了 hits 的方向信息 ⇒ 四个场景全算出 v=0。
 */
export function applyGoalsToAppraisal(a: Appraisal, hits: Record<string, number> | null | undefined, goals: Goals): Appraisal {
  if (!hits || Object.keys(hits).length === 0) {
    return newAppraisal({ ...a })
  }
  const gd = goalsAsDict(goals)
  const gsum = GOAL_KEYS.reduce((s, k) => s + gd[k], 0) || 1.0
  // 按目标加权：越看重的那一维方向越主导整体评价
  const gc = GOAL_KEYS.reduce((s, k) => s + gd[k] * Number(hits[k] ?? 0), 0) / gsum
  const rel = Math.max(...Object.values(hits).map((x) => Math.abs(Number(x) || 0)), 0)
  return {
    relevant: Math.min(1, rel),
    goal_congruent: r4clamp1(gc),
    agency: a.agency,
    certainty: a.certainty,
    coping_potential: a.coping_potential,
    hits: { ...hits },
  }
}

// ── VAD ───────────────────────────────────────────────────────────────
export function newVAD(v: number = 0, a: number = 0): VAD {
  return { v: clamp(v, -1, 1), a: clamp(a, 0, 1) }
}

/**
 * 2026-12-16：VAD 时间衰减 —— 一段时间没人说话，情绪往中性回。
 *
 * ★ 为什么必须有：原来 VAD 只在 appraisal 命中时被 stepVAD 推进，**没有任何衰减**。
 *   实测 5 句暖话能把 v 推到 0.282 然后永久冻结；今天掉到 0.175 也一直冻着。
 *   情绪应该是「此刻的」，不是「历史平均值」。
 *
 * ★ 为什么半衰期而不是线性：真实情绪前快后慢地回落。
 *   默认 45 分钟；v 往 0 收，a 往 0.2 收（0.2 是"什么都不紧"的基线，不是死寂）。
 */
export const VAD_HALF_LIFE_MIN = 45
export function decayVAD(
  vad: VAD | null | undefined,
  sinceExternalMin: number,
  halfLifeMin: number = VAD_HALF_LIFE_MIN,
): VAD {
  const cur = newVAD(vad?.v ?? 0, vad?.a ?? 0)
  const mins = Math.max(0, Number(sinceExternalMin) || 0)
  const hl = Math.max(1, Number(halfLifeMin) || VAD_HALF_LIFE_MIN)
  if (mins <= 0) return cur
  const k = Math.pow(0.5, mins / hl)
  const av = 0.0
  const aa = 0.2
  return {
    v: Math.round((av + (cur.v - av) * k) * 10000) / 10000,
    a: Math.round((aa + (cur.a - aa) * k) * 10000) / 10000,
  }
}

/**
 * VAD 平滑推进：目标值 → 当前值，按 alpha 逼近。
 *
 * ★ 为什么不直接覆盖：真实情绪不会一跳到底。而且下一轮 appraisal 会再算一遍，
 *   直接覆盖等于「每轮情绪被一句话完全重置」，跨轮就没有惯性了。
 * ★ alpha 取值：0.35。改它之前先想清「她该多容易被一句话拉动」。
 */
export function stepVAD(vad: VAD | null | undefined, targetV: number, targetA: number, alpha: number = 0.35): VAD {
  const k = clamp(alpha, 0, 1)
  const cur = newVAD(vad?.v ?? 0, vad?.a ?? 0)
  return {
    v: Math.round((cur.v + k * (clamp(targetV, -1, 1) - cur.v)) * 10000) / 10000,
    a: Math.round((cur.a + k * (clamp(targetA, 0, 1) - cur.a)) * 10000) / 10000,
  }
}

/**
 * VAD → 一句「此刻的感受」。给 system 用。
 *
 * ★ 三条约束（每条都踩过坑）：
 *   1. **不给数字** —— 数字会被当装饰，她数不清自己多难受
 *   2. **不写否定句** —— 「不是不高兴」会反噬
 *   3. **写「她此刻的样子」，不写「她该怎么做」** —— 这是这条通道的全部意义。
 *      出现「你会 / 你要 / 你该」即视为写错（那就退化成已被证伪的命令通道了）。
 *
 * ★ 只有明显偏离中点时才说 —— 一直说「你心情平和」等于什么都没说。
 */
export function vadToWords(vad: VAD | null | undefined): string {
  const v = Number(vad?.v ?? 0)
  const a = Number(vad?.a ?? 0)
  const parts = []

  // 愉悦维（-1 ~ +1）
  if (v >= 0.35) parts.push('这会儿心里是亮的')
  else if (v <= -0.35) parts.push('这会儿心里沉着一块')

  // 唤醒维（0 ~ 1）
  if (a >= 0.60) parts.push('静不下来，一直在你刚才那句话上打转')
  else if (a <= 0.20) parts.push('整个人是松的，什么都不紧')

  if (!parts.length) return ''
  return '你' + parts.join('，') + '。'
}

/**
 * appraisal 的 prompt（与 Python 版逐字对应，只改了引号写法）。
 *
 * ★ 必须把 goals 数值写进来 —— 不写的话模型判的是「对一般人的这三件事」，
 *   H/L 两组 hits 会一个字不差、加权后归一化又抵消、Δv 全 0.0000（实测原话）。
 */
export function buildAppraisalPrompt(text: string, goals: Goals): string {
  const g = goalsAsDict(goals)
  return (
    `他刚说的话：「${String(text).slice(0, 120)}」\n\n` +
    `你现在最在意三件事，分量分别是：被注意 ${g.his_attention.toFixed(2)}、` +
    `有面子 ${g.self_respect.toFixed(2)}、想舒服 ${g.comfort.toFixed(2)}。\n` +
    `结合这些分量，这句话对你分别是有利还是有害？\n` +
    `有利记正数、有害记负数、无关记 0，范围 -1~+1。\n` +
    `只回三个数，逗号分隔，别的都不要：\n` +
    `注意,面子,舒服`
  )
}

/** 解析「0.3,-0.6,0.1」→ hits。解析不出返回 null（上层降级，不让一轮崩掉）。 */
export function parseAppraisal(raw: string | null | undefined): Record<string, number> | null {
  if (!raw) return null
  const toks = String(raw).replace(/，/g, ',').split(',')
  const nums = []
  for (const t of toks) {
    const n = Number(String(t).trim().replace(/[\[\]()\s]/g, ''))
    if (Number.isFinite(n)) nums.push(Math.max(-1, Math.min(1, n)))
  }
  if (nums.length < 3) return null
  return {
    his_attention: nums[0],
    self_respect: nums[1],
    comfort: nums[2],
  }
}

// ══════════════════════════════════════════════════════════════════════
// F：一场结束后改写状态（2026-12-14 深夜）
//
// ★ 这是「路径依赖」那条门槛的接线点。
//   在此之前 goals / P 是**只读的**：`computeDeltaP` / `computeDeltaPMatrix` /
//   `applyDelta` / `applyPDelta` 四个函数写好了、测过了（21/21），**一次都没被回合调用**。
//
// ★ 信号必须来自**他真实说的话**。
//   2026-12-13 的教训：「你写脚本就不对，你直接去和她发消息」。
//   所以 Outcome 只从 session 里真实的 user/message 和 assistant/message 统计，
//   **绝不用脚本模拟一个"他"**。
//
// ★ 与 Python 版逐字对应（engine_v4.py:1420-1500）：
//     他给了多少（不测她，测他）：
//       withdraw_words  他说了几句「算了/不聊了/没事」
//       his_len_first   前 1/3 他的平均字数
//       his_len_last    后 1/3 他的平均字数
//       his_q_first/last 前/后 1/3 他带问号的比例
//     她说得有没有内容：
//       hollow_turns    空转轮数
//       len_ratio       她/他的长度比
//       no_question     连续没问号的最长轮数
//     冷落计数从 session 的等待时间推（这个 DSH 里暂时没有，传 0，不造假）
// ══════════════════════════════════════════════════════════════════════

/** 从一场的 turns 里统计 Outcome。turns = [{user, reply}, ...]（只含真实对话） */
export function outcomeFromTurns(turns: Array<{ user?: string; reply?: string }>): Outcome {
  const rows = (turns || []).filter((r) => (r.user || '').trim() && (r.reply || '').trim())
  const n = rows.length
  if (n === 0) return newOutcome({})

  // ── 他给了多少 ──
  const WITHDRAW = ['算了', '不说了', '没事', '行吧', '算了吧', '不聊了', '没什么', '就这样']
  const us = rows.map((r) => r.user)
  const withdraw_words = us.filter((u) => WITHDRAW.some((w) => u.includes(w))).length

  const third = Math.max(1, Math.floor(us.length / 3))
  const hf = us.slice(0, third)
  const hl = us.slice(-third)
  const avgLen = (xs) => (xs.length ? round2(xs.reduce((s, x) => s + [...x].length, 0) / xs.length) : 0)
  const qRate = (xs) => (xs.length ? round3(xs.filter((x) => x.includes('？') || x.includes('?')).length / xs.length) : 0)

  const his_len_first = avgLen(hf)
  const his_len_last = avgLen(hl)
  const his_q_first = qRate(hf)
  const his_q_last = qRate(hl)

  // ── 她说得有没有内容 ──
  let hollow = 0
  let noqStreak = 0
  let maxNoq = 0
  const lenH = []
  const lenU = []
  for (const r of rows) {
    lenH.push([...r.reply].length)
    lenU.push([...r.user].length)
    if (isHollow(r.user, r.reply)) hollow += 1
    if (r.reply.includes('？') || r.reply.includes('?')) noqStreak = 0
    else {
      noqStreak += 1
      maxNoq = Math.max(maxNoq, noqStreak)
    }
  }
  const avgH = lenH.reduce((s, x) => s + x, 0) / lenH.length
  const avgU = lenU.reduce((s, x) => s + x, 0) / lenU.length
  const len_ratio = avgU > 0 ? round4(avgH / avgU) : 1.0

  return newOutcome({
    neglected: 0, // ★ DSH 里没有「他多久没回」这个信号，不造假，传 0
    n_turns: n,
    hollow_turns: hollow,
    len_ratio,
    no_question: maxNoq,
    withdraw_words,
    his_len_first,
    his_len_last,
    his_q_first,
    his_q_last,
    his_v_mean: 0, // ★ 情绪均值要靠 VAD 估计器，暂时不接，不造假
    thought_advanced: 0,
  })
}

/** 空转判定：他说得有内容，她却只回了一两句没接住的话。 */
function isHollow(user: string, reply: string): boolean {
  const u = [...(user || '')].length
  const r = [...(reply || '')].length
  if (u < 6) return false // 他就说了个短句，她短回不算空转
  if (r > 40) return false
  const FILLER = ['嗯', '哦', '是吗', '这样啊', '好吧', '哈哈', '……']
  return FILLER.some((f) => reply.includes(f)) || r < 12
}

const round2 = (x) => Math.round(x * 100) / 100
const round3 = (x) => Math.round(x * 1000) / 1000
const round4 = (x) => Math.round(x * 10000) / 10000

// ══════════════════════════════════════════════════════════════════════
// 跨场记忆（2026-12-14 深夜）
//
// ★ 为什么必须补（她自己说的，原文）
//   「说实话，我对你其实还不太了解——毕竟我们才刚开始聊，
//     我脑子里关于你的信息基本是零。」
//   这不是配置，是事实：DSH 每次新 session，对话内容一条都不存。
//   状态（goals/P/VAD）能跨场积累，但**经历不能** ⇒ 她不知道状态为什么变成了现在这样。
//
// ★ 这直接关系「路径依赖」门槛
//   状态在变，但她不记得为什么变 ⇒ 变的是数字，不是她的经历。
//
// ★ 照 旧版的 HerMemory 搬（core.py）
//   字段：turn / session / topic / her_view / her_stance / vad_v / vad_a / importance
//   召回：score = cos(query, item) × (0.6 + 0.4 × importance)，取 top-k，阈值 0.15
//   存储：<DSH_HOME>/state/memory.json（纯 JSON，跟 goals/P 一个目录）
//
// ★ embedder 用**台式机的 bge_m3 shim**（http://192.168.10.4:2391/v1/embeddings，1024 维）
//   ★ 2026-12-14 实测：这个 shim 在跑；新机 192.168.10.5:2391 不通（Timeout）。
//   ★ 绝不在本地装模型 —— 显存只剩 819 MiB，而且这会变成"又一个要维护的服务"。
//   ★ 不可用时**退化为关键词重叠打分**，绝不静默返回空（那会让她以为没记忆）。
// ══════════════════════════════════════════════════════════════════════

// 2026-12-16：桌面机 IP 从 .4 漂到 .30，本机 bge-m3 shim 用 127.0.0.1 最稳
const EMBED_URL = process.env.COMPANION_EMBED_URL || 'http://127.0.0.1:2391/v1/embeddings'

/** 一条记忆。字段对齐 core.py 的 MemItem，另加小C 遗忘曲线要的三个。 */
export function newMemItem(o: Partial<MemItem> = {}): MemItem {
  return {
    turn: Number(o.turn ?? 0),
    session: Number(o.session ?? 0),
    topic: String(o.topic ?? ''),
    user_seq:o.user_seq,created_at:o.created_at,
    her_view: String(o.her_view ?? ''),
    her_stance: String(o.her_stance ?? ''),
    vad_v: Number(o.vad_v ?? 0),
    vad_a: Number(o.vad_a ?? 0),
    // ★ importance 现在是 1~10 分档（对齐小C），不是 0~1
    importance: Number(o.importance ?? DEFAULT_IMPORTANCE) || DEFAULT_IMPORTANCE,
    // ★ 遗忘曲线三件套（照搬 memory_strength.py）
    strength: Number(o.strength ?? DEFAULT_STRENGTH) || DEFAULT_STRENGTH,
    last_accessed: String(o.last_accessed ?? ''),
    pinned: Boolean(o.pinned ?? false),
    at: String(o.at ?? new Date().toISOString()),
    kind: String(o.kind ?? 'his_talk'),
    id: String(o.id ?? ''),
    tags: Array.isArray(o.tags) ? o.tags.map((x) => String(x).slice(0, 24)).slice(0, 12) : [],
    links: Array.isArray(o.links) ? o.links.map((x) => String(x).slice(0, 64)).slice(0, 12) : [],
    question: String(o.question ?? ''),
    confidence: Number.isFinite(Number(o.confidence)) ? Math.max(0, Math.min(1, Number(o.confidence))) : 0.5,
    source: String(o.source ?? ''),
    forgotten: Boolean(o.forgotten ?? false),
  }
}

const clamp01 = (x) => Math.max(0, Math.min(1, Number(x) || 0))

export function searchText(item: Pick<MemItem, 'topic' | 'her_view' | 'her_stance'> & Partial<Pick<MemItem, 'tags' | 'question'>>): string {
  const tags = Array.isArray(item.tags) ? item.tags.join(' ') : ''
  return `${item.topic} ${item.her_view} ${item.her_stance} ${tags} ${item.question || ''}`.trim()
}

/** 调 shim 拿向量。返回 null 表示不可用（调用方退化到关键词）。 */
export async function embed(texts: string[]): Promise<number[][] | null> {
  try {
    const r = await fetch(EMBED_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ input: texts }),
      signal: AbortSignal.timeout(8000),
    })
    if (!r.ok) return null
    const d = await r.json()
    if (Array.isArray(d?.data)) {
      return d.data.map((x) => x.embedding)
    }
    if (Array.isArray(d)) return d
    return null
  } catch {
    return null
  }
}

// 2026-12-16：记忆向量磁盘缓存（bge-m3 1024 维）。
// 之前每次 recall 都重算 query + 全部存活记忆的 embedding；整批超 8s 就退化 keyword。
// 现在按文本 sha1 缓存每条记忆向量，召回只算当前 query + 新增/改过的条目。
const VECTOR_CACHE_VERSION = 'bge-m3-1024-v1'
const VECTOR_DIM = 1024

function _vectorCachePath(): string {
  const home = process.env.DSH_HOME || ''
  return home ? path.join(home, 'state', 'lead-vectors.json') : ''
}

function _loadVectorCache(): Record<string, number[]> {
  const p = _vectorCachePath()
  if (!p) return {}
  try {
    const d = JSON.parse(fs.readFileSync(p, 'utf8'))
    if (d?.version === VECTOR_CACHE_VERSION && d.vectors && typeof d.vectors === 'object') {
      return d.vectors as Record<string, number[]>
    }
  } catch { /* ignore */ }
  return {}
}

function _saveVectorCache(vectors: Record<string, number[]>) {
  const p = _vectorCachePath()
  if (!p) return
  try {
    fs.mkdirSync(path.dirname(p), { recursive: true })
    fs.writeFileSync(p, JSON.stringify({ version: VECTOR_CACHE_VERSION, vectors }), 'utf8')
  } catch { /* ignore */ }
}

function _vecKey(text: string): string {
  return createHash('sha1').update(String(text)).digest('hex')
}

/** 带磁盘缓存的 embed：query + aliveTexts（调用方保证顺序 [query, ...texts]）。 */
async function embedCached(texts: string[], aliveTexts: string[]): Promise<number[][] | null> {
  const cache = _loadVectorCache()
  const keys = texts.map(_vecKey)
  const needIdx: number[] = []
  const needTexts: string[] = []
  for (let i = 0; i < texts.length; i++) {
    const v = cache[keys[i]]
    if (!Array.isArray(v) || v.length !== VECTOR_DIM) {
      needIdx.push(i)
      needTexts.push(texts[i])
    }
  }
  const out: number[][] = new Array(texts.length)
  if (needTexts.length) {
    const got = await embed(needTexts)
    if (!got || got.length !== needTexts.length) return null
    for (let j = 0; j < needIdx.length; j++) {
      const idx = needIdx[j]
      out[idx] = got[j]
      cache[keys[idx]] = got[j]
    }
    // 只保留当前存活记忆的向量；已删除/改写的自然淘汰
    const keep: Record<string, number[]> = {}
    for (const t of aliveTexts) {
      const k = _vecKey(t)
      if (Array.isArray(cache[k])) keep[k] = cache[k]
    }
    _saveVectorCache(keep)
  }
  for (let i = 0; i < texts.length; i++) {
    if (!out[i]) out[i] = cache[keys[i]]
  }
  return out.every((v) => Array.isArray(v) && v.length === VECTOR_DIM) ? out : null
}

const dot = (a, b) => {
  let s = 0
  for (let i = 0; i < a.length; i++) s += a[i] * b[i]
  return s
}
const norm = (a) => Math.sqrt(dot(a, a)) || 1e-8
const cos = (a, b) => dot(a, b) / (norm(a) * norm(b))

/** 关键词退化打分：字面重叠比例（中文按 2-gram）。 */
function keywordScore(query: string, item: Pick<MemItem, 'topic' | 'her_view' | 'her_stance'> & Partial<Pick<MemItem, 'tags' | 'question'>>): number {
  const grams = (s) => {
    const t = String(s).replace(/\s+/g, '')
    const g = new Set()
    for (let i = 0; i < t.length - 1; i++) g.add(t.slice(i, i + 2))
    return g
  }
  const Q = grams(query)
  const T = grams(searchText(item))
  if (!Q.size || !T.size) return 0
  let hit = 0
  for (const g of Q) if (T.has(g)) hit++
  return hit / Q.size
}

/**
 * 召回 top-k。
 *
 * ★ 排序用**小C 的三维公式**（memory_strength.py），不是 core.py 那个简版：
 *     fin = sim × (1 − 0.3 − 0.2) + sim × (0.3×R + 0.2×imp)
 *   sim 是语义相似度，R 是遗忘衰减，imp 是重要度（1~10）。
 *   为什么必须是乘性：**相似度太低的记忆，再新再重也不该被捞出来**
 *   （原论文 Generative Agents 是相加，小C 改成了乘性，实测更稳）。
 *
 * ★ embedder 不可用时用 keywordScore 代替 sim —— **并在返回值里标明**，
 *   否则「召回为空」和「embedder 挂了」分不清（2026-12-14 踩过这个坑）。
 */
export function affectCongruence(cur: VAD | null | undefined, item: Pick<MemItem, 'vad_v' | 'vad_a'>): number {
  const cv = Number(cur?.v ?? 0)
  const ca = Number(cur?.a ?? 0)
  const mv = Number(item?.vad_v ?? 0)
  const ma = Number(item?.vad_a ?? 0)
  const dv = Math.abs(cv - mv) / 2
  const da = Math.abs(ca - ma)
  return clamp(1 - (Math.min(1, dv) + Math.min(1, da)) / 2, 0, 1)
}

export async function recall(items: MemItem[], query: string, k: number = 3, now: any = null,
  opts: { vad?: VAD | null; affectWeight?: number; expandLinks?: boolean } = {}): Promise<{ hits: RecallHit[]; mode: string; archived?: number; degrade?: string }> {
  if (!items || !items.length) return { hits: [], mode: 'empty' }
  // ★ 先淘汰已沉档的（R < 0.08 且非 pinned）与她自己遗忘的，它们连参与排序的资格都没有
  const alive = []
  const archived = []
  for (const it of items) {
    if (it.forgotten) continue
    const r = recallStrength(it.strength, it.last_accessed, now)
    if (shouldArchive(it, r)) archived.push(it)
    else alive.push(it)
  }
  if (!alive.length) return { hits: [], mode: 'all-archived', archived: archived.length }

  const texts = alive.map(searchText)
  const vecs = await embedCached([query, ...texts], texts)
  let mode = 'embed'
  let sims
  if (vecs && vecs.length === alive.length + 1) {
    const q = vecs[0]
    sims = vecs.slice(1).map((v) => cos(q, v))
  } else {
    mode = 'keyword'
    sims = texts.map((t) => keywordScore(query, { topic: t, her_view: '', her_stance: '' }))
  }
  // ★ 2026-12-19（接生产前硬项 #4）：embed 不可用不是「召回为空」，也不能只在
  //   日志里留一行。把「为什么降级、连的是哪个地址」带回调用方，由它把提示
  //   写进 state 并让 brain 的控制台 / /state 看得到。
  const degrade = mode === 'keyword' ? `embedding ${EMBED_URL} 不可用，召回降级为 keyword` : undefined
  const useAffect = !!opts.vad
  const affW = useAffect ? clamp(Number(opts.affectWeight ?? 0.20), 0, 1) : 0
  const scored = alive.map((it, i) => {
    const r = recallStrength(it.strength, it.last_accessed, now)
    const baseScore = finalScore(sims[i], r, it.importance)
    const aff = useAffect ? affectCongruence(opts.vad, it) : 0
    // ★ 阈值只看 baseScore（语义相关），情绪只改排序，不让低相关旧事越过门槛。
    return {
      item: it,
      sim: sims[i],
      r,
      fuzzy: isFuzzy(it, r),
      aff,
      baseScore,
      score: baseScore * (1 + affW * aff),
    }
  })
  scored.sort((a, b) => b.score - a.score)
  const hits = scored.filter((x) => x.baseScore > 0.15).slice(0, k)
  // ② 开放结构：她自己写的 links 可以把相关记忆拉进来（不受语义阈值限制）
  let linkedExtra: any[] = []
  if (opts.expandLinks !== false) {
    const seen = new Set(hits.map((x) => x.item))
    for (const h of hits) {
      for (const l of (h.item.links || [])) {
        const hit = scored.find((x) =>
          (x.item.id && x.item.id === l) || `${x.item.session}:${x.item.turn}` === l)
        if (hit && !seen.has(hit.item)) {
          seen.add(hit.item)
          linkedExtra.push(hit)
        }
      }
    }
  }
  const outHits = [
    ...hits.map((x) => ({
      ...x.item, _sim: round4(x.sim), _r: round4(x.r),
      _score: round4(x.score), _fuzzy: x.fuzzy,
      ...(useAffect ? { _aff: round4(x.aff) } : {}),
    })),
    ...linkedExtra.map((x) => ({
      ...x.item, _sim: round4(x.sim), _r: round4(x.r),
      _score: round4(x.score), _fuzzy: x.fuzzy, _linked: true,
      ...(useAffect ? { _aff: round4(x.aff) } : {}),
    })),
  ]
  return {
    hits: outHits.slice(0, Math.max(k, Math.min(10, k + linkedExtra.length))),
    mode,
    archived: archived.length,
    ...(degrade ? { degrade } : {}),
  }
}

/**
 * 记忆 → 一句可放进 system 的话。
 *
 * ★ 只用「他说过什么」，不带她的态度 —— 带了会让她复述自己的立场（老坑）。
 * ★ 时间坐标（2026-12-15 改，用户要真实世界时间感）：
 *   R < 0.30 仍标「记得不太清楚」；每条记忆前加【今天 13:40】/【12-14 21:10】
 *   这种**客观时间**（只陈述何时，不写“几天前/你该想他”这种判断）。
 *   2026-12-14 原版只写「不是今天刚发生的」是防旧事当今天，现已升级为直接给时间。
 *
 * ★★ 必须做人称归一化（2026-12-14 实测事故）
 *   原样注入 `他说过「我妈查出来肺上有阴影」` 时，她答：
 *     「我妈下周做穿刺，我这几天老想着这事儿。」
 *   ⇒ 她把**他的妈**说成了**她自己的妈**。
 *   根因：「我妈」是**相对说话人**的称谓，而她读到这句时自己是说话人。
 *   ⇒ 写入时把相对称谓换成绝对指称（我妈 → 你妈）。
 *   ★ 这不是给她方向，是把「谁的事」说清 —— 方向是「你该怎么做」，这是「事实属于谁」。
 */
const RELATIVE_TO_ABSOLUTE: Array<[RegExp, string]> = [
  [/我妈|我的妈|母亲/g, '你妈'],
  [/我爸|我的爸|父亲/g, '你爸'],
  [/我哥/g, '你哥'],
  [/我姐/g, '你姐'],
  [/我弟/g, '你弟'],
  [/我妹/g, '你妹'],
  [/我老婆|我媳妇|我妻子/g, '你老婆'],
  [/我老公|我丈夫/g, '你老公'],
  [/我女朋友/g, '你女朋友'],
  [/我男朋友/g, '你男朋友'],
  [/我儿子/g, '你儿子'],
  [/我女儿/g, '你女儿'],
  [/我家/g, '你家'],
  [/我的猫|我家猫/g, '你的猫'],
  [/我猫/g, '你的猫'],
]

/** 把「他的相对称谓」换成「你X」，避免她把自己代入。 */
export function absolutizeTopic(topic: string): string {
  let t = String(topic || '')
  for (const [re, rep] of RELATIVE_TO_ABSOLUTE) t = t.replace(re, rep)
  return t
}

/** 记忆的客观时间标记：同一天给「今天 HH:MM」，更早给日期（本地时区）。 */
export function fmtMemTime(at: any, nowMs: number = Date.now()): string {
  const t = Date.parse(String(at || ''))
  if (!Number.isFinite(t)) return ''
  const d = new Date(t)
  const n = new Date(nowMs)
  const p = (x: number) => String(x).padStart(2, '0')
  const hm = `${p(d.getHours())}:${p(d.getMinutes())}`
  if (d.getFullYear() === n.getFullYear() && d.getMonth() === n.getMonth() && d.getDate() === n.getDate()) {
    return `今天 ${hm}`
  }
  const md = `${p(d.getMonth() + 1)}-${p(d.getDate())} ${hm}`
  return d.getFullYear() === n.getFullYear() ? md : `${d.getFullYear()}-${md}`
}

export function renderMemories(hits: RecallHit[], form: string = 'list'): string {
  if (!hits || !hits.length) return ''
  // ★ memoryForm（2026-12-14 深夜）
  //
  //   起因一（用户质疑）：「减到 1 条会不会让她话题枯竭」
  //     ⇒ 实测发现变量是**形态**不是条数（清单1条 33% > 清单3条 17%）。
  //
  //   起因二（文献）：
  //     没有任何一篇文献记录「在 prompt 层阻止规划泄漏」，它们都用架构绕开。
  //     其中一条：**事实作为有标签的槽位，绝不用引语/对话形态**
  //       （arXiv 2604.11563 六域槽位、2505.20231 QA 单元）。
  //     理由是：引语形态（`他说过「X」`）本身就是"一段可以继续/讨论的话"，
  //     给了模型一个"我要怎么接这段"的入口；槽位形态是已消化的事实，没有这个入口。
  //
  //   形态：
  //     list       : 以前他说过这些事，你还记得：\n他说过「X」；他说过「Y」
  //     statement  : 他以前提过：X。他以前提过：Y。
  //     slot       : 关于他：X。Y。            （无引号、无"他说过"）
  //     slot2      : 他的家人：X。他那边：Y。   （按类别分槽）
  const one = (h) => {
    const t = absolutizeTopic(String(h.topic).slice(0, 40))
    if (h._fuzzy) return `记不太清了，${t}`
    return t
  }
  // ★ 2026-12-15：把记忆引用 id 一起注入，她才能在后续轮次用
  //   mem_save(id=...) 更新或 mem_forget(id=...) 遗忘某条具体记忆。
  const refOf = (h: any) => {
    const id = String(h?.id || '').trim() || (
      Number.isFinite(Number(h?.session)) && Number.isFinite(Number(h?.turn))
        ? `${Number(h.session)}:${Number(h.turn)}` : ''
    )
    return id ? `【id:${id}】` : ''
  }
  if (form === 'slot' || form === 'slot2') {
    const items = hits.map(one).filter(Boolean)
    if (!items.length) return ''
    if (form === 'slot') {
      return `关于他：${items.join('。')}。`
    }
    // slot2：按关键词分槽（规则版，不上 LLM —— 分类错了也只是措辞，不影响事实）
    const bucket = (t) => {
      if (/(妈|爸|母亲|父亲|老婆|媳妇|丈夫|老公|儿子|女儿|哥|姐|弟|妹|朋友|同事)/.test(t)) return '他的家人和身边的人'
      if (/(喜欢|讨厌|想|怕|在乎|累|烦)/.test(t)) return '他的心里'
      if (/(在医院|穿刺|检查|病|手术|体检)/.test(t)) return '他家里的事'
      return '他那边'
    }
    const groups: Record<string, string[]> = {}
    for (const t of items) {
      const k = bucket(t)
      ;(groups[k] = groups[k] || []).push(t)
    }
    return Object.entries(groups)
      .map(([k, v]) => `${k}：${v.join('，')}。`)
      .join('\n')
  }
  if (form === 'statement') {
    // ★ 时间坐标（2026-12-15）：有 at 就给客观时间【今天 13:40】/【12-14 21:10】；
    //   没有 at 的旧条目退回「（不是今天刚发生的）」。
    const when = '（不是今天刚发生的）'
    const tagOf = (h: any) => {
      const s = fmtMemTime(h?.at)
      return `${refOf(h)}${s ? `【${s}】` : ''}`
    }
    return hits
      .map((h) => {
        const t = one(h)
        if (!t) return ''
        const tag = tagOf(h)
        if (h.kind === 'her_action') {
          return tag ? `${tag}你在游戏里做过：${t}。` : `你以前在游戏里做过${when}：${t}。`
        }
        if (h.kind === 'world_event') {
          return tag ? `${tag}你经历过：${t}。` : `你以前经历过${when}：${t}。`
        }
        if (h.kind === 'her_thought') {
          return tag ? `${tag}你自己想过：${t}。` : `你自己以前想过${when}：${t}。`
        }
        if (h.kind === 'her_note') {
          const tags = (h.tags || []).length ? `（标签：${(h.tags || []).join('、')}）` : ''
          const q = h.question ? `（还悬着：${h.question}）` : ''
          return tag ? `${tag}你自己记过：${t}。${tags}${q}` : `你自己记过${when}：${t}。${tags}${q}`
        }
        if (h.kind === 'episode') {
          return tag ? `${tag}你一段经历的摘要：${t}。` : `你以前一段经历的摘要${when}：${t}。`
        }
        if (h._fuzzy) return tag ? `${tag}以前的事你记不太清了：${t}。` : `以前的事你记不太清了：${t}。`
        return tag ? `${tag}他提过：${t}。` : `他以前提过${when}：${t}。`
      })
      .filter(Boolean)
      .join('')
  }
  // 默认 list 形态
  return hits
    .map((h) => {
      const t = one(h)
      if (!t) return ''
      const s = fmtMemTime(h?.at)
      const tag = `${refOf(h)}${s ? `【${s}】` : ''}`
      if (h._fuzzy) return `${tag}你记得不太清楚了，以前他说过「${t}」`
      return `${tag}他说过「${t}」`
    })
    .filter(Boolean)
    .join('；')
}

// ══════════════════════════════════════════════════════════════════════
// 遗忘曲线（2026-12-14 深夜，照搬小C 的 memory_strength.py）
//
// ★ 为什么照搬而不是自己设计
//   小C 那套是**实测调过的**，而且踩过我要防的那个坑：
//     原文（memory_strength.py:REINFORCE_COOLDOWN_SECS 注释）：
//       「`R = exp(-0/s) = 1.0` 衰减永远不生效。
//        10-30 约会夜的记忆一路爬到 MAX_STRENGTH=12 + importance:10，
//        双满档霸榜，**她每次吃饭都绕回蛋炒饭**。」
//   ⇒ 这就是「记忆带偏她」的现成案例，不是我推理出来的。
//
// ★ 三条公式（全部纯函数，可脱网单测）
//   ① R   = exp(-Δdays / S)              MemoryBank 艾宾浩斯
//   ② fin = sim × (0.5 + 0.3×R + 0.2×imp) Generative Agents 三维
//      注意是**乘性**：相似度太低的记忆再新再重也不该被捞出来
//   ③ reinforce：被召回后 S += 1（**6 小时冷却**，防止刷爆）
//
// ★ 两个阈值直接决定「她能不能记住/会不会记错」
//   ARCHIVE_BELOW = 0.08  → 沉档（不删）
//   FUZZY_BELOW   = 0.30  → 注入时标「记得不太清楚了」（这就是时间感）
// ══════════════════════════════════════════════════════════════════════

export const DEFAULT_IMPORTANCE = 4      // 1~10 分档，缺省日常档
export const DEFAULT_STRENGTH = 2.0      // 约等于被回忆过 1 次
export const W_RECENCY = 0.3
export const W_IMPORTANCE = 0.2
export const ARCHIVE_BELOW = 0.08
export const FUZZY_BELOW = 0.30
export const MAX_STRENGTH = 12.0
/** 同一轮的"刷分"冷却（秒）。★ 6 小时，别改小 —— 见文件头那段蛋炒饭事故。 */
export const REINFORCE_COOLDOWN_SECS = 6 * 3600.0

/** ISO 字符串 / epoch → epoch 秒。解析不了 = 0（视为"从没被强化过"）。 */
function isoToTs(value: any): number | null {
  if (!value) return 0
  if (typeof value === 'number') return value
  const t = Date.parse(String(value).trim())
  if (!Number.isNaN(t)) return t / 1000
  const n = Number(value)
  return Number.isFinite(n) ? n : 0
}

/**
 * MemoryBank 衰减：R = exp(-Δdays / S)。返回 0~1。
 *
 * ★ last_accessed 缺失 ⇒ 恒 1.0。
 *   原文：「强度模型只**收紧新记忆的排序**，不追溯惩罚历史 ——
 *   否则上线那一刻她过去两个月的记忆会整体塌掉一次，表现为『突然忘光以前的事』。」
 */
export function recallStrength(strength: number, lastAccessed: string, now: any = null): number {
  let s = Number(strength || DEFAULT_STRENGTH)
  s = Math.max(0.5, Math.min(MAX_STRENGTH, s))
  const ts = isoToTs(lastAccessed)
  if (ts <= 0) return 1.0
  const t = Number(now != null ? now : Date.now() / 1000)
  const days = Math.max(0, (t - ts) / 86400)
  return Math.exp(-days / s)
}

/**
 * 检索排序分：相似度做主轴，R / importance 做**乘性**调节。
 * fin = sim × (1 - W_RECENCY - W_IMPORTANCE) + sim × (W_RECENCY×R + W_IMPORTANCE×imp)
 */
export function finalScore(sim: number, r: number, importance: number): number {
  let q = Number.isFinite(Number(sim)) ? Number(sim) : 0.5
  q = Math.max(0, Math.min(1, q))
  let imp = Number(importance || DEFAULT_IMPORTANCE)
  if (!Number.isFinite(imp)) imp = DEFAULT_IMPORTANCE
  imp = Math.max(0, Math.min(10, imp)) / 10.0
  const rr = Math.max(0, Math.min(1, Number(r)))
  return q * (1.0 - W_RECENCY - W_IMPORTANCE) + q * (W_RECENCY * rr + W_IMPORTANCE * imp)
}

/**
 * 被想起之后：strength += 1（上限 12），last_accessed = now。
 *
 * ★★ 冷却窗（6 小时）：刚强化过 ⇒ **只刷新时间、不 +1**。
 *   不加这一条，衰减模型对高频记忆完全失效（R 恒 1.0），
 *   最后变成「每次吃饭都绕回蛋炒饭」。
 */
export function reinforce(fm: MemItem, now: any = null): Partial<MemItem> {
  const t = Number(now != null ? now : Date.now() / 1000)
  let cur = Number(fm?.strength || DEFAULT_STRENGTH)
  if (!Number.isFinite(cur)) cur = DEFAULT_STRENGTH
  const lastTs = isoToTs(fm?.last_accessed)
  // ⚠ 未来时间（时钟偏差）也按"刚强化过"处理 —— 写成 (t-last)>=0 会把负数排除，
  //   时钟一跳反而走 +1 分支（小C 那边的单测当场抓到这个）。
  const cooling = lastTs > 0 && (t - lastTs) < REINFORCE_COOLDOWN_SECS
  const s = cooling ? cur : Math.min(MAX_STRENGTH, cur + 1.0)
  return {
    strength: Math.round(s * 100) / 100,
    last_accessed: new Date(t * 1000).toISOString().slice(0, 19),
  }
}

/** R 低于 0.08 且非 pinned ⇒ 该沉档（挪走，不删）。 */
export function shouldArchive(fm: MemItem, r: number): boolean {
  if (fm?.pinned) return false
  const x = Number(r)
  return Number.isFinite(x) ? x < ARCHIVE_BELOW : false
}

/** R 低于 0.30 且非 pinned ⇒ 注入时标「记得不太清楚了」。 */
export function isFuzzy(fm: MemItem, r: number): boolean {
  if (fm?.pinned) return false
  const x = Number(r)
  return Number.isFinite(x) ? x < FUZZY_BELOW : false
}

/**
 * 规则版重要度打分（不上 LLM，零成本）。
 * ★ 直接抄小C 的锚点词表与档位（1~10），别自己编。
 */
export function guessImportance(text: string): number {
  const t = String(text || '')
  const HIGH = ['承诺', '答应', '约定', '纪念日', '生日', '表白', '告白', '第一次',
    '喜欢', '爱你', '求婚', '结婚', '周年', '死', '病', '医院', '手术', '穿刺']
  const MID = ['一起', '陪', '做饭', '偏好', '喜欢什么', '讨厌', '害怕', '过敏',
    '工作', '学校', '家', '妈', '爸']
  if (HIGH.some((k) => t.includes(k))) return 10
  if (MID.some((k) => t.includes(k))) return 5
  return DEFAULT_IMPORTANCE
}
