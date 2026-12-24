# -*- coding: utf-8 -*-
"""P 矩阵 → tick 路由纯函数（2026-12-15 第 2 段，P 的第一个真实消费者）

设计边界：
  - P 只决定「这一拍要不要附加一次 reflect（沉淀）」，**look 每拍保留**
    —— 不削减她看屏幕/开口的机会，也不碰 prompt、不写台词。
  - 纯函数 + 可注入 roll，真值表可单测（教训：硬闸门不靠 LLM 猜）。
  - 探索下限：reflect 概率限幅 [REFLECT_MIN, REFLECT_MAX]，任何一路都不会被 P 压死。
  - 读不到状态 / 异常 → 调用方退回旧固定节奏（reflect-every）。
"""
import math
import random

GOAL_KEYS = ("his_attention", "self_respect", "comfort")
ACTION_KEYS = ("silent", "think", "send", "retreat")

# 与 state.ts defaultP()/newGoals() 保持一致
DEFAULT_P = {
    "silent":  {"his_attention": -0.2, "self_respect": 0.0, "comfort": 0.6},
    "think":   {"his_attention": 0.1,  "self_respect": 0.7, "comfort": 0.2},
    "send":    {"his_attention": 1.0,  "self_respect": 0.3, "comfort": -0.2},
    "retreat": {"his_attention": -0.4, "self_respect": -0.1, "comfort": 0.5},
}
DEFAULT_GOALS = {"his_attention": 0.6, "self_respect": 0.5, "comfort": 0.4}

REFLECT_MIN = 0.15
REFLECT_MAX = 0.85
GAIN = 2.0


def action_scores(goals, p, drive=0.0, relation=0.0):
    """与 dsh_plugins/companion-state/src/state.ts actionScores() 逐项同构。"""
    rows = p or DEFAULT_P
    g = {}
    for k in GOAL_KEYS:
        try:
            g[k] = float((goals or {}).get(k, DEFAULT_GOALS[k]))
        except Exception:
            g[k] = DEFAULT_GOALS[k]
    out = {}
    for act in ACTION_KEYS:
        w = rows.get(act) or {}
        s = 0.0
        for k in GOAL_KEYS:
            try:
                s += g[k] * float(w.get(k, 0.0))
            except Exception:
                pass
        if act == "send":
            s += 0.5 * max(0.0, drive)
        if act == "retreat":
            s += 0.3 * max(0.0, -relation / 100.0)
        if act == "silent":
            s += 0.3 * max(0.0, 1.0 - drive)
        out[act] = round(s, 4)
    return out


def reflect_probability(goals, p, base_prob=0.5):
    """P 的 think 相对 send 越占优 → 这一拍越可能附加 reflect。

    锚点：同一组 goals 下，用默认 P 算出的 (think - send) 差；
    P 偏离默认让差变大 → 概率升，变小 → 概率降。
    默认 P 下严格等于 base_prob（默认 reflect-every=2 → 0.5）。
    限幅 [REFLECT_MIN, REFLECT_MAX]：两个方向都不会被压死。
    """
    try:
        s = action_scores(goals, p)
        s0 = action_scores(goals, DEFAULT_P)
        d = (s["think"] - s["send"]) - (s0["think"] - s0["send"])
    except Exception:
        return max(REFLECT_MIN, min(REFLECT_MAX, base_prob))
    bp = max(1e-4, min(1.0 - 1e-4, float(base_prob)))
    x = math.log(bp / (1.0 - bp)) + GAIN * d
    if x > 30:
        prob = 1.0
    elif x < -30:
        prob = 0.0
    else:
        prob = 1.0 / (1.0 + math.exp(-x))
    return max(REFLECT_MIN, min(REFLECT_MAX, prob))


def route_tick(goals, p, roll=None, base_prob=0.5):
    """-> (want_reflect: bool, prob_reflect: float)

    P 决定这一拍是否附加 reflect；roll 可注入用于确定性单测。
    """
    prob = reflect_probability(goals, p, base_prob=base_prob)
    if roll is None:
        roll = random.random()
    return (float(roll) < prob), prob


# ── P → 节奏（2026-12-16，四条结构修复之①）────────────────────────
# P 原来没有节奏消费者，只在 reflect_probability / proactive_probability /
# tool_gate 里出现，而 loop 早已改成由沉淀决定下一拍 —— P 对 tick 节奏没有影响。
# 这里给 loop 一个纯函数：P 越偏 send/think，下一拍间隔越短；越偏 retreat/silent，
# 间隔越长。默认 P 下严格 1.0；限幅 [0.70, 1.35]，不会把节奏压死或拖死。
RHYTHM_MIN = 0.45
RHYTHM_MAX = 2.20
RHYTHM_GAIN = 0.80


def rhythm_scale(goals, p):
    """P 对 tick 等待间隔的倍率（默认 P = 1.0）。异常返回 1.0。

    ★ 2026-12-16 20:40 修饱和：原来限幅 [0.70, 1.35] 配 GAIN 0.8，
      pref 超过 ±0.4375 就撞限幅 ⇒ 实测单行改 0.3 已经饱和，
      「稍微偏 send」和「极端偏 send」反馈完全一样，P 的连续信息被丢成三档。
      实测：delta -0.6 raw 1.391 / -1.0 raw 1.651 都变 1.35；+0.6 raw 0.610 / +1.0 raw 0.349 都变 0.70。
      现在放到 [0.45, 2.20]：pref 要超过 ±0.69 才饱和，极端时等待差 4.9 倍。
    """
    try:
        s = action_scores(goals, p)
        s0 = action_scores(goals, DEFAULT_P)
        pref = (
            (s["send"] - s0["send"])
            + 0.2 * (s["think"] - s0["think"])
            - 0.6 * (s["retreat"] - s0["retreat"])
            - 0.4 * (s["silent"] - s0["silent"])
        )
        raw = 1.0 - RHYTHM_GAIN * pref
        return round(max(RHYTHM_MIN, min(RHYTHM_MAX, raw)), 4)
    except Exception:
        return 1.0


# ── 主动开口路由（2026-12-15，三条修复之①）──────────────────────────
# 主动不再由定时器无条件触发：P 矩阵 + VAD + 记忆积累共同决定概率。
# 默认空状态 + 刚出厂（记忆 0 条）时概率很低；随着 P 偏向 send、
# 情绪唤醒/愉悦上升、可召回记忆变多，主动概率才升高（限幅防极端）。
PROACTIVE_MIN = 0.02
PROACTIVE_MAX = 0.60
PROACTIVE_BASE = 0.12
PROACTIVE_GAIN = 1.2
VAD_GAIN = 1.0
MEM_GAIN = 0.8
MEM_FULL = 20.0


def proactive_probability(goals, p, vad=None, memory_n=0, base_prob=PROACTIVE_BASE):
    """状态驱动的主动开口概率。

    三个输入项：
      - P/goals：send 相对其他三项的优势（与默认 P 同 goals 作锚点）越大 → 越可能主动
      - VAD：a 高/低 + v 正/负 的线性偏移（每项都有界，不会压死）
      - memory_n：可召回的非 her_thought 记忆条数；0 条时保守，MEM_FULL 条封顶
    返回限幅在 [PROACTIVE_MIN, PROACTIVE_MAX] 的概率。
    """
    try:
        s = action_scores(goals, p)
        s0 = action_scores(goals, DEFAULT_P)
        best = max(s["silent"], s["think"], s["retreat"])
        best0 = max(s0["silent"], s0["think"], s0["retreat"])
        d = (s["send"] - best) - (s0["send"] - best0)
    except Exception:
        d = 0.0
    try:
        v = max(-1.0, min(1.0, float((vad or {}).get("v", 0.0))))
        a = max(0.0, min(1.0, float((vad or {}).get("a", 0.0))))
    except Exception:
        v, a = 0.0, 0.0
    vad_shift = 0.7 * (a - 0.5) + 0.3 * v
    try:
        mn = max(0.0, float(memory_n or 0))
    except Exception:
        mn = 0.0
    mfac = min(1.0, math.log1p(mn) / math.log1p(MEM_FULL))
    mem_shift = 2.0 * mfac - 1.0
    bp = max(1e-4, min(1.0 - 1e-4, float(base_prob)))
    x = math.log(bp / (1.0 - bp)) + PROACTIVE_GAIN * d + VAD_GAIN * vad_shift + MEM_GAIN * mem_shift
    if x > 30:
        pr = 1.0
    elif x < -30:
        pr = 0.0
    else:
        pr = 1.0 / (1.0 + math.exp(-x))
    return max(PROACTIVE_MIN, min(PROACTIVE_MAX, pr))


def route_proactive(goals, p, vad=None, memory_n=0, roll=None, base_prob=PROACTIVE_BASE):
    """-> (want_proactive: bool, prob: float)。与 route_tick 同款可注入 roll。"""
    prob = proactive_probability(goals, p, vad=vad, memory_n=memory_n, base_prob=base_prob)
    if roll is None:
        roll = random.random()
    return (float(roll) < prob), prob


def tool_gate(goals, p, vad=None):
    """① 行动/工具通道的状态闸门 -> (allow: bool, reason: str)

    不是固定开关：P 偏向 retreat，或处于低能量+负面，或 P 偏 silent 且唤醒低时，
    工具会被关掉；其余情况允许行动工具（记忆整理/策略提议/世界动作）。

    ★ 2026-12-16 20:40：原来 `retreat >= top` 一旦成立就整关，中间没有过渡
      （retreat 领先 0.001 和领先 0.9 结果一样）。加一条「轻微领先」中间档：
      retreat 只领先不到 RETREAT_SOFT_LEAD 时仍然放行，但要他能量别太低。
      这样 P 从「略偏退」到「强烈退」不再是同一档。
    """
    try:
        s = action_scores(goals, p)
        top = max(s.values())
        retreat = s.get("retreat", 0)
        try:
            v = max(-1.0, min(1.0, float((vad or {}).get("v", 0.0))))
            a = max(0.0, min(1.0, float((vad or {}).get("a", 0.0))))
        except Exception:
            v, a = 0.0, 0.0
        if retreat >= top - 1e-9:
            # 轻微领先：retreat 只比最强项高出一点点，且他还不是低落低唤醒 ⇒ 仍然放行
            RETREAT_SOFT_LEAD = 0.12
            others_top = max([val for k, val in s.items() if k != "retreat"] or [0.0])
            if retreat - others_top <= RETREAT_SOFT_LEAD and not (v <= -0.35 and a <= 0.25):
                return True, "retreat_slight"
            return False, "retreat_top"
        if v <= -0.35 and a <= 0.25:
            return False, "low_energy_negative"
        if s.get("silent", 0) > s.get("send", 0) + 0.15 and a < 0.35:
            return False, "silent_low_arousal"
        return True, "ok"
    except Exception:
        return True, "fallback"
