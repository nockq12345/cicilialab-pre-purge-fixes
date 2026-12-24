/**
 * companion-state 插件入口：把 goals / P 矩阵接到 DSH 上。
 *
 * 做三件事：
 *   1. 从 `<dsh_home>/state/<agent>.json` 读状态（每次组装时读，不是启动时缓存）
 *      —— 因为状态会变，缓存会让「改 JSON 后看不到效果」变成假故障
 *   2. 把 goals 翻成一句「说话方式」注入 systemPrompt 的 section
 *   3. 提供 `state:{...}` 命令面，供外部脚本读/写（验对照实验要用）
 *
 * ★ 为什么不把状态写进 personaPrefix：
 *   personaPrefix 是**部署级静态配置**，改了要重挂载插件；
 *   section 是**每次组装都重新求值**的动态文本 —— 状态是动态的，必须走 section。
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { GOAL_KEYS, newGoals, newP, goalsAsDict, pAsDict, distanceFromDefault, goalsToWords, goalsToLines, computeDeltaP, applyDelta, homeostasisGoals, computeDeltaPMatrix, applyPDelta, actionScores, pickAction, newOutcome, 
// ★ 被动通道（2026-12-14 深夜加）：appraisal → VAD
newVAD, stepVAD, decayVAD, applyGoalsToAppraisal, appraisalToVA, buildAppraisalPrompt, parseAppraisal, 
// ★ F（路径依赖）：一场结束后从真实对话统计 Outcome
outcomeFromTurns, 
// ★ 跨场记忆（2026-12-14 深夜）：她自己说「我脑子里关于你的信息基本是零」
newMemItem, recall, renderMemories, fmtMemTime, 
// ★ 遗忘曲线（照搬小C memory_strength.py）：防「记忆带偏她」
guessImportance, reinforce, } from './state.js';
export const name = 'companion-state';
// ★ 需要 llm 服务来跑 appraisal（用它判「这句话对三个目标各有利还是有害」）
// ★ 2026-12-14：tools 服务用来注册 mc_state / mc_cmd / mc_chat
export const inject = ['systemPrompt', 'llm', 'tools'];
// ── 2026-12-16 18:40：mem_save 的每轮计数（进程内，不落盘）
//
// ★ 为什么放内存不放 state.meta：
//   第一版写进 st.meta.mem_save_slot，结果实测没拦住——mem_save 里 loadState()
//   拿到的是**上一份快照**，saveState 才写回，同一 turn 内两次调用会互相覆盖。
//   改成模块级 Map，key = 进程 pid + turn，在同一进程内必然共享。
// ★ 为什么要限：
//   10:08 那轮 DSH 跑了 8 个 step，每步重生成整段回复 + 再存一次，
//   堆出 8 条相似度 0.987~1.000 的重复记忆（盘上实据）。
const MEM_SAVE_PER_TURN_MAX = 2;
const memSaveCounts = new Map();
function memSaveTurnKey(turn) {
    return `${process.pid}:${String(turn ?? '?')}`;
}
// ── 路径 ─────────────────────────────────────────────────────────────
function homeDir() {
    return process.env.DSH_HOME || '';
}
export function statePath(agent = 'lead') {
    return path.join(homeDir(), 'state', `${agent}.json`);
}
export function loadState(agent = 'lead') {
    const p = statePath(agent);
    let raw = {};
    try {
        if (fs.existsSync(p))
            raw = JSON.parse(fs.readFileSync(p, 'utf8'));
    }
    catch {
        raw = {};
    }
    return {
        goals: newGoals(raw.goals || {}),
        p: newP(raw.p || {}),
        // ★ VAD：她此刻的感受（-1~+1 愉悦 / 0~1 唤醒）。缺就从中点开始。
        vad: newVAD(raw.vad?.v ?? 0, raw.vad?.a ?? 0),
        meta: raw.meta || {},
    };
}
export function saveState(st, agent = 'lead') {
    const p = statePath(agent);
    fs.mkdirSync(path.dirname(p), { recursive: true });
    const out = {
        goals: { ...goalsAsDict(st.goals), history: st.goals.history.slice(-60) },
        p: { ...pAsDict(st.p), history: st.p.history.slice(-40) },
        vad: { v: st.vad?.v ?? 0, a: st.vad?.a ?? 0 },
        meta: { ...(st.meta || {}), dist_from_default: distanceFromDefault(st.p), saved_at: new Date().toISOString() },
    };
    fs.writeFileSync(p, JSON.stringify(out, null, 2), 'utf8');
    return out;
}
/**
 * 调本地模型判「他这句话对三个目标各有利还是有害」。
 *
 * ★ 与 Python 版对齐的两条关键约束：
 *   1. 温度 0.0，maxTokens 64，超时 —— 这是「一次极短的判定」，不是生成。
 *   2. 失败一律返回 null（上层降级，绝不阻塞回合）。
 *      2026-12-14 的教训：一轮崩掉比判错更糟。
 *
 * ★ DSH 的 llm.stream(options) 需要 options.provider + options.model。
 *   不传 provider 会直接抛（2026-12-14 实测：appraisal 静默不执行、last_appraisal=null）。
 */
async function appraise(ctx, text, goals, config = {}) {
    const prompt = buildAppraisalPrompt(text, goals);
    const timeoutMs = Number(config.appraisalTimeoutMs ?? 8000);
    const provider = config.appraisalProvider || config.provider;
    const model = config.appraisalModel || config.model;
    if (!provider || !model) {
        ctx.logger?.debug?.('[companion-state] appraisal skipped: provider/model not configured');
        return null;
    }
    try {
        const llm = ctx.llm;
        if (!llm)
            return null;
        const run = async () => {
            const chunks = [];
            const seen = [];
            const options = {
                provider,
                model,
                // ★ content 必须是块数组，不是字符串。
                //   2026-12-14 实测：传字符串直接 `content.some is not a function`
                //   （而且失败是以 finish{kind:error} 的形式静默返回，不抛异常）
                messages: [{ role: 'user', content: [{ type: 'text', text: prompt }] }],
                temperature: 0,
                maxTokens: 64,
                // ★★★ 必须显式关思考。
                //   2026-12-14 实测：不传 reasoningEffort 时，DSH 的 resolveCallWithInfo
                //   会用 `reasoning.defaultEffort`（可能是开着的）⇒ 这次判定调用自己也在思考，
                //   思考内容落进 content ⇒ 解析失败 + 输出里出现大段英文。
                //   appraisal 要的是「三个数」，绝不能让它思考。
                reasoningEffort: 'off',
            };
            const iter = llm.stream(options);
            for await (const ev of iter) {
                // ★ 记下前几个 chunk 的真实结构（2026-12-14：我猜的 ev.type 全不对，raw 是空串）
                if (seen.length < 6) {
                    try {
                        seen.push(JSON.stringify(ev).slice(0, 200));
                    }
                    catch {
                        seen.push(String(ev).slice(0, 200));
                    }
                }
                if (typeof ev === 'string') {
                    chunks.push(ev);
                    continue;
                }
                if (ev?.type === 'text-delta' || ev?.type === 'text') {
                    chunks.push(ev.text ?? ev.delta ?? '');
                }
                else if (ev?.type === 'finish' || ev?.type === 'end') {
                    break;
                }
                // 兜底：任何带 text/delta 的字段都收
                else if (ev && (typeof ev.text === 'string' || typeof ev.delta === 'string')) {
                    chunks.push(ev.text ?? ev.delta ?? '');
                }
            }
            if (config.debug === true) {
                try {
                    fs.appendFileSync(path.join(homeDir(), 'state', '_appraise_chunks.jsonl'), JSON.stringify({ t: new Date().toISOString(), seen }) + '\n', 'utf8');
                }
                catch { /* ignore */ }
            }
            return chunks.join('');
        };
        const raw = await Promise.race([
            run(),
            new Promise((_, rej) => setTimeout(() => rej(new Error('appraisal timeout')), timeoutMs)),
        ]);
        // ★ 诊断：把原始返回写盘（logger.debug 在 headless 下看不到）
        if (config.debug === true) {
            try {
                fs.appendFileSync(path.join(homeDir(), 'state', '_appraise_debug.jsonl'), JSON.stringify({ t: new Date().toISOString(), raw: String(raw).slice(0, 200) }) + '\n', 'utf8');
            }
            catch { /* ignore */ }
        }
        const hits = parseAppraisal(raw);
        if (!hits) {
            ctx.logger?.debug?.('[companion-state] appraisal parse failed, raw=%j', String(raw).slice(0, 80));
            return null;
        }
        // 五元组里只有 hits 驱动的两维有值；其余按论文 D 的中性处理
        const base = {
            relevant: 0, goal_congruent: 0, agency: 0.5,
            certainty: 0.5, coping_potential: 0, hits: {},
        };
        return applyGoalsToAppraisal(base, hits, goals);
    }
    catch (e) {
        // ★ 失败必须留痕：2026-12-14 踩过「静默不执行」查了三轮。
        //   ⇒ 这一条**不受 debug 开关控制**：失败永远要留证据，否则下次还要查三轮。
        //   ⇒ 写到独立文件 `_appraise_error.jsonl`，和正常调试日志分开。
        try {
            fs.appendFileSync(path.join(homeDir(), 'state', '_appraise_error.jsonl'), JSON.stringify({
                t: new Date().toISOString(), stage: 'throw',
                name: e?.name, msg: String(e?.message || e).slice(0, 300),
                stack: String(e?.stack || '').split('\n').slice(0, 4).join(' | '),
            }) + '\n', 'utf8');
        }
        catch { /* ignore */ }
        ctx.logger?.debug?.('[companion-state] appraise() gave up: %s', String(e));
        return null;
    }
}
/**
 * 记忆文件：<DSH_HOME>/state/memory.json
 *
 * ★ 只有她该记得的东西才写进来 —— 「他说过什么」是 topic，
 *   `her_view` / `her_stance` 留空（当前不生成，因为那需要额外一次 LLM 调用，
 *   而且 v2 的教训是「她的态度会被她自己复述」）。
 */
export function memoryPath(agent = 'lead') {
    return path.join(homeDir(), 'state', `${agent}-memory.json`);
}
export function loadMemory(agent = 'lead') {
    const p = memoryPath(agent);
    let items = [];
    try {
        if (fs.existsSync(p)) {
            const raw = JSON.parse(fs.readFileSync(p, 'utf8'));
            items = Array.isArray(raw) ? raw.map((x) => newMemItem(x)) : [];
        }
    }
    catch {
        items = [];
    }
    return { items };
}
export function saveMemory(mem, agent = 'lead') {
    const p = memoryPath(agent);
    fs.mkdirSync(path.dirname(p), { recursive: true });
    // ★ 只留最近 200 条：memory 是「她记得的事」，不是全量日志。
    //   无限增长会让 recall 越来越慢、也越来越容易被无关的旧事干扰。
    // ★ 2026-12-15：her_thought 单独设上限（60 条），防止反思独白把 his_talk 挤光。
    const raw = Array.isArray(mem.items) ? mem.items : [];
    const capped = [];
    let htSeen = 0;
    for (let i = raw.length - 1; i >= 0; i--) {
        const it = raw[i];
        if (it?.kind === 'her_thought') {
            if (htSeen >= 60)
                continue;
            htSeen++;
        }
        capped.push(it);
    }
    const items = capped.reverse().slice(-200);
    fs.writeFileSync(p, JSON.stringify(items, null, 2), 'utf8');
    return items.length;
}
/**
 * 从一个 session 里抽出「他说 / 她说」的配对。
 *
 * ★ DSH 的 session 有 deriveMessages()（只追加日志 → 当前可见消息），
 *   直接用它拿角色和文本，比自己解析 jsonl 可靠。
 * ★ 只保留 source.kind === 'user' 与 'model' 的消息；工具结果、system-reminder 一律不算。
 */
function extractTurns(session) {
    const turns = [];
    let pending = null;
    const callNames = {};
    try {
        const msgs = typeof session?.deriveMessages === 'function' ? session.deriveMessages() : [];
        for (const m of msgs) {
            const kind = m?.source?.kind;
            const role = m?.role;
            const parts = Array.isArray(m.content) ? m.content : [];
            const text = parts.filter((c) => c?.type === 'text').map((c) => c.text).join('');
            if (kind === 'user' || role === 'user') {
                // 用户消息里可能带 <system-reminder>，剥掉再当「他说的」
                const clean = text.replace(/<system-reminder>[\s\S]*?<\/system-reminder>/g, '').trim();
                if (!clean)
                    continue;
                if (pending)
                    turns.push(pending);
                pending = { user: clean, reply: '', tools: [] };
                continue;
            }
            if (!pending)
                continue;
            // 2026-12-14：工具调用/结果也带上（MC 世界动作要入「她的经历」记忆）
            if (role === 'assistant' || kind === 'model') {
                const said = parts.filter((c) => c?.type === 'text').map((c) => c.text).join('\n').trim();
                if (said)
                    pending.reply = (pending.reply ? pending.reply + '\n' : '') + said;
                for (const c of parts) {
                    if (c && (c.type === 'tool-call' || c.type === 'tool_call')) {
                        const id = String(c.id || '');
                        const nm = String(c.name || '');
                        if (id && nm)
                            callNames[id] = nm;
                        pending.tools.push({ id, name: nm, arguments: String(c.arguments ?? '') });
                    }
                }
            }
            else if (role === 'tool' || kind === 'tool') {
                const id = String(m?.toolCallId || '');
                const out = parts.filter((c) => c?.type === 'text').map((c) => c.text).join('').trim();
                const hit = pending.tools.find((x) => x.id === id);
                if (hit) {
                    hit.result = out.slice(0, 400);
                    hit.isError = !!m?.isError;
                }
                else
                    pending.tools.push({ id, name: callNames[id] || '', arguments: '', result: out.slice(0, 400), isError: !!m?.isError });
            }
        }
        if (pending)
            turns.push(pending);
    }
    catch {
        return [];
    }
    return turns;
}
// ── 2026-12-15：MC 事件的 importance 与工具调用描述 ──────────────────
function mcImportance(text) {
    const t = String(text || '');
    if (/死了|被杀|杀死|幻翼|击杀.*(末影龙|boss|Boss)|血量见底|饿死|溺水|摔死/.test(t))
        return 10;
    if (/首次|第一次|做成了|合成了|做出|工作台|木镐|石镐|铁镐|钻石镐|剑|斧|盔甲|下界|要塞|末地|末影龙|新发现/.test(t))
        return 7;
    if (/击杀|捡到|吃了|建造|庇护所|床|熔炉/.test(t))
        return 5;
    return 4;
}
function describeMcCall(c) {
    const nm = String(c?.name || '');
    let arg = {};
    try {
        arg = JSON.parse(c.arguments || '{}');
    }
    catch {
        arg = {};
    }
    if (nm === 'mc_cmd') {
        const act = String(arg.action || '');
        let extra = '';
        if (act === 'follow' || act === 'look' || act === 'attack')
            extra = String(arg.target || arg.player || '');
        else if (act === 'goto')
            extra = `${arg.x},${arg.y},${arg.z}`;
        else if (act === 'mine')
            extra = String(arg.block || '');
        else if (act === 'say')
            extra = `「${String(arg.text || '')}」`;
        else if (act === 'baritone')
            extra = String(arg.cmd || '');
        else if (act === 'craft')
            extra = `${String(arg.item || '')}${arg.times ? ` x${arg.times}` : ''}`;
        else if (act === 'place')
            extra = String(arg.block || '');
        return `mc_cmd ${act}${extra ? ' ' + extra : ''}`;
    }
    if (nm === 'mc_plan')
        return arg.content ? 'mc_plan 写计划' : 'mc_plan 读计划';
    return nm;
}
// ══════════════════════════════════════════════════════════════════════
// WT 陪玩桌宠 · 真实对话窗口与结算（2026-12-15 第 1 段）
//
// ★ 为什么需要（诊断）：
//   每次 brain 调 DSH 都是全新 session（dsh_ask spawn 一个 node 进程），
//   turn/end 里 extractTurns(session) 永远只有 1 个 turn ⇒ outcomeFromTurns
//   的 n_turns>=3 趋势分支永不触发，4 个信号又硬编码 0 ⇒ ΔP/Δgoals 恒 0。
//   而 _brain.py 是常驻进程，真正的「一场」是跨 DSH 调用的连续对话。
//
// ★ 怎么做到不造假、不重复计分：
//   1. brain 用 env COMPANION_WT_CTX（{mode, his}）精确告诉插件这轮是什么；
//   2. turn/end 只把真实对话轮（mode=talk）append 进 meta.wt_window；
//   3. 结算只在 tick（look/reflect）的 agent/pre-step 里跑（awaited 钩子），
//      用游标 wt_settled_seq 只结算「上次之后新增的轮次」一次，
//      且要求对话已安静 ≥120s 或未结算 ≥8 轮，让一次连续对话攒成一场；
//   4. his_v 独立估计（hisTone：只喂他那句，不带 goals/记忆/屏幕），
//      绝不用 last_appraisal.va（那是 goals 调制后的她自己的情绪 → 自激环）。
// ══════════════════════════════════════════════════════════════════════
const WT_SETTLE_QUIET_MS = 120000;
const WT_SETTLE_FORCE_N = 8;
function readWtCtx() {
    try {
        const raw = process.env.COMPANION_WT_CTX;
        if (!raw)
            return null;
        const d = JSON.parse(raw);
        const mode = String(d?.mode || '');
        if (!mode)
            return null;
        // 2026-12-16：brain 把「距他上一句话多少分钟」一起传进来，给 VAD 衰减用。
        const sinceMin = Number(d?.since_min ?? 0);
        return { mode, his: String(d.his || ''), since_min: Number.isFinite(sinceMin) ? sinceMin : 0, user_seq: d.user_seq, visible: d.visible, cutoff: d.cutoff };
    }
    catch {
        return null;
    }
}
/** ★ 2026-12-17 (Fix2-B2)：recall 的 query 构造 —— 不再用整段 prompt。
 *  - talk 轮：用他的原话（wt.his）；< 6 字（"嗯"/"哈哈"）拼上最近 1 条对话兜底
 *  - tick 轮（reflect/look）：剥掉系统指令壳，取「他最后一句 + 最近 1 条核心对话」
 */
function buildRecallQuery(wt, text, st) {
    const w = Array.isArray(st?.meta?.wt_window) ? st.meta.wt_window : [];
    const lastTurn = w.length ? w[w.length - 1] : null;
    const recent = lastTurn
        ? `${String(lastTurn.his || '')} ${String(lastTurn.her || '')}`.trim()
        : '';
    const his = String(wt?.his || '').trim();
    if (wt && wt.mode === 'talk') {
        if (his.length >= 6)
            return his.slice(0, 200);
        const q = `${his} ${recent}`.trim();
        return (q || String(text || '')).slice(0, 220);
    }
    // tick：从 prompt 文本里找他最后一句（形如 "[09:30] 他：…" 或 "他：…"）
    let lastHis = his;
    if (!lastHis) {
        const lines = String(text || '').split('\n');
        for (let i = lines.length - 1; i >= 0; i--) {
            const m = lines[i].match(/他[：:]\s*(.+)$/);
            if (m && m[1].trim()) {
                lastHis = m[1].trim();
                break;
            }
        }
    }
    const q = `${lastHis} ${recent}`.trim();
    return (q || String(text || '')).slice(0, 220);
}
/** 拦思考泄漏（2026-12-15 与 brain spoken_reply 同口径；不再从输出里挑一句/裁长/去重）。 */
function cleanHerForWindow(s) {
    let t = String(s || '').trim();
    if (!t)
        return '';
    if (/^\s*SILENT\s*$/i.test(t))
        return '';
    const META = /(思考过程|用户设定|这一拍|我需要描述|内心想法|不是对话输出|prompt|系统提示|角色设定|分析当前|回应策略|构思台词|约束条件|thinking\s*process|thought\s*process|analyze\s*current|character\s*setting)/i;
    if (META.test(t))
        return '';
    if (t.startsWith('（') && t.endsWith('）'))
        return '';
    if (t.length >= 2 && ((t.startsWith('「') && t.endsWith('」')) || (t.startsWith('“') && t.endsWith('”')) || (t.startsWith('"') && t.endsWith('"')))) {
        t = t.slice(1, -1).trim();
    }
    return t;
}
/** 他这一句话的语气 valence（独立估计：无 goals / 无记忆 / 无屏幕描述） */
async function hisTone(ctx, his, config = {}) {
    const text = String(his || '').trim();
    if (!text)
        return null;
    const provider = config.appraisalProvider || config.provider;
    const model = config.appraisalModel || config.model;
    if (!provider || !model || !ctx?.llm)
        return null;
    const prompt = `下面这句话，说话的人语气是偏正面还是偏负面？\n` +
        `只回一个 -1 到 1 的小数（正=正面，负=负面，0=中性），别的都不要。\n` +
        `「${text.slice(0, 200)}」`;
    try {
        const run = async () => {
            const chunks = [];
            const iter = ctx.llm.stream({
                provider,
                model,
                messages: [{ role: 'user', content: [{ type: 'text', text: prompt }] }],
                temperature: 0,
                maxTokens: 8,
                reasoningEffort: 'off',
            });
            for await (const ev of iter) {
                if (typeof ev === 'string') {
                    chunks.push(ev);
                    continue;
                }
                if (ev?.type === 'text-delta' || ev?.type === 'text')
                    chunks.push(ev.text ?? ev.delta ?? '');
                else if (ev?.type === 'finish' || ev?.type === 'end')
                    break;
                else if (ev && (typeof ev.text === 'string' || typeof ev.delta === 'string'))
                    chunks.push(ev.text ?? ev.delta ?? '');
            }
            return chunks.join('');
        };
        const raw = await Promise.race([
            run(),
            new Promise((_, rej) => setTimeout(() => rej(new Error('hisTone timeout')), 6000)),
        ]);
        const m = String(raw || '').match(/-?\d*\.?\d+/);
        if (!m)
            return null;
        const v = Number(m[0]);
        if (!Number.isFinite(v))
            return null;
        return Math.max(-1, Math.min(1, v));
    }
    catch {
        return null;
    }
}
/** talk 轮：只 append 窗口（不跑任何 ΔP / Δgoals） */
function appendWtWindow(st, his, herRaw) {
    const hisT = String(his || '').trim();
    const herT = cleanHerForWindow(herRaw);
    if (!hisT || !herT)
        return false;
    const w = Array.isArray(st.meta.wt_window) ? st.meta.wt_window : [];
    const seq = Number(readWtCtx()?.user_seq ?? (Number(st.meta.wt_seq ?? 0) + 1));
    if (!Number.isSafeInteger(seq) || seq < 1 || w.some(t => t.seq === seq))
        return false;
    st.meta.wt_seq = Math.max(Number(st.meta.wt_seq ?? 0), seq);
    w.push({
        seq, his: hisT.slice(0, 300), her: herT.slice(0, 300),
        his_v: null, his_v_done: false, at: new Date().toISOString(),
    });
    const cur = Number(st.meta.wt_settled_seq ?? 0);
    while (w.length > 20) {
        const i = w.findIndex((x) => Number(x.seq) <= cur);
        if (i < 0)
            break;
        w.splice(i, 1);
    }
    if (w.length > 40)
        w.splice(0, w.length - 40);
    st.meta.wt_window = w;
    return true;
}
/** tick 拍结算：只算上次结算之后新增的真实对话轮，一次 */
/** 主动开口的回应窗：超过这么久没人接话 ⇒ 记一次 ignored outcome */
const PROACTIVE_REPLY_WINDOW_MS = 120000;
// ══════════════════════════════════════════════════════════════════════
// ③ 策略实验室（2026-12-15）：她自己提变体 → 用真实互动结果筛选 → 留存谱系
// ══════════════════════════════════════════════════════════════════════
// 2026-12-16：只保留有真实消费者的参数（affect_weight 被 recall 使用）；
// 旧的 proactive_base / reflect_base 在 loop 改为沉淀决定后已无消费者，删掉。
const STRATEGY_DEFAULTS = { affect_weight: 0.20 };
const STRATEGY_TRIAL_TARGET = 3;
function stratClamp(x, lo, hi, dflt) {
    const n = Number(x);
    if (!Number.isFinite(n))
        return dflt;
    return Math.max(lo, Math.min(hi, n));
}
function normalizeStrategyParams(p, fallback = STRATEGY_DEFAULTS) {
    return {
        affect_weight: stratClamp(p?.affect_weight, 0.00, 0.50, stratClamp(fallback?.affect_weight, 0.00, 0.50, 0.20)),
    };
}
function getStrategyLab(st) {
    const meta = st.meta || (st.meta = {});
    let lab = meta.strategy_lab;
    if (!lab || typeof lab !== 'object') {
        lab = {
            active: { id: 'baseline', params: { ...STRATEGY_DEFAULTS }, started_at: new Date().toISOString(), observations: [] },
            baseline: { params: { ...STRATEGY_DEFAULTS }, observations: [], score: null },
            history: [],
            next_seq: 1,
        };
        meta.strategy_lab = lab;
    }
    if (!lab.active)
        lab.active = { id: 'baseline', params: { ...STRATEGY_DEFAULTS }, started_at: new Date().toISOString(), observations: [] };
    if (!lab.baseline)
        lab.baseline = { params: { ...STRATEGY_DEFAULTS }, observations: [], score: null };
    if (!Array.isArray(lab.history))
        lab.history = [];
    lab.active.params = normalizeStrategyParams(lab.active.params, lab.baseline.params);
    lab.baseline.params = normalizeStrategyParams(lab.baseline.params);
    if (!Number.isFinite(Number(lab.next_seq)))
        lab.next_seq = 1;
    return lab;
}
function strategyActiveParams(st) {
    try {
        return getStrategyLab(st).active.params;
    }
    catch {
        return { ...STRATEGY_DEFAULTS };
    }
}
function strategyObsScore(o) {
    let s = 0;
    if (o?.answered === true)
        s += 1.0;
    if (o?.answered === false)
        s -= 0.5;
    if (o?.neglected)
        s -= 0.3 * Math.min(3, Number(o.neglected) || 0);
    if (typeof o?.his_len === 'number')
        s += 0.5 * Math.min(1, Math.max(0, o.his_len) / 20);
    if (typeof o?.his_q === 'number')
        s += 0.3 * Math.max(0, Math.min(1, o.his_q));
    return Math.round(s * 10000) / 10000;
}
function strategyFinalizeTrial(st, nowIso) {
    const lab = getStrategyLab(st);
    const active = lab.active;
    if (!active || active.id === 'baseline')
        return null;
    const obs = Array.isArray(active.observations) ? active.observations : [];
    const avg = (xs) => (xs.length ? xs.reduce((s, x) => s + strategyObsScore(x), 0) / xs.length : 0);
    const candScore = avg(obs);
    const baseObs = Array.isArray(lab.baseline?.observations) ? lab.baseline.observations : [];
    const baseScore = baseObs.length ? avg(baseObs) : 0.5;
    const kept = candScore > baseScore + 0.05;
    const rec = {
        id: active.id,
        params: { ...active.params },
        rationale: String(active.rationale || '').slice(0, 240),
        n: obs.length,
        score: Math.round(candScore * 10000) / 10000,
        baseline_score: Math.round(baseScore * 10000) / 10000,
        kept,
        started_at: active.started_at || '',
        ended_at: nowIso,
    };
    lab.history.push(rec);
    if (lab.history.length > 40)
        lab.history = lab.history.slice(-40);
    if (kept) {
        lab.baseline.params = { ...active.params };
        lab.baseline.observations = [];
        lab.baseline.score = rec.score;
        lab.active = { id: 'baseline', params: { ...active.params }, started_at: nowIso, observations: [] };
    }
    else {
        lab.active = { id: 'baseline', params: { ...lab.baseline.params }, started_at: nowIso, observations: [] };
    }
    try {
        fs.appendFileSync(path.join(homeDir(), 'state', '_strategy_debug.jsonl'), JSON.stringify({ t: nowIso, kind: 'strategy_finalized', ...rec }) + '\n', 'utf8');
    }
    catch { /* ignore */ }
    return rec;
}
function recordStrategyObservation(st, obs) {
    try {
        const lab = getStrategyLab(st);
        const o = { ...obs, t: new Date().toISOString(), score: strategyObsScore(obs) };
        if (lab.active.id === 'baseline') {
            if (!Array.isArray(lab.baseline.observations))
                lab.baseline.observations = [];
            lab.baseline.observations.push(o);
            if (lab.baseline.observations.length > 50)
                lab.baseline.observations = lab.baseline.observations.slice(-50);
            const xs = lab.baseline.observations;
            lab.baseline.score = Math.round((xs.reduce((s, x) => s + strategyObsScore(x), 0) / xs.length) * 10000) / 10000;
        }
        else {
            if (!Array.isArray(lab.active.observations))
                lab.active.observations = [];
            lab.active.observations.push(o);
            if (lab.active.observations.length >= Number(lab.active.trial_target ?? STRATEGY_TRIAL_TARGET)) {
                strategyFinalizeTrial(st, o.t);
            }
        }
    }
    catch { /* ignore */ }
}
function applyProactiveOutcome(st, answered, item, ageMs, session = null) {
    // 被回应：走新增的 proactive_answered 小幅正向；没回应：复用 neglected 分支
    const out = answered
        ? newOutcome({ proactive_answered: 1 })
        : newOutcome({ neglected: 1 });
    const dp = computeDeltaP(out, st.goals.his_attention);
    const appliedG = applyDelta(st.goals, dp, session);
    const homeoG = homeostasisGoals(st.goals);
    const lastGh = st.goals.history[st.goals.history.length - 1];
    if (lastGh) {
        lastGh.homeostasis = homeoG;
        lastGh.after = goalsAsDict(st.goals);
    }
    const dpM = computeDeltaPMatrix(out, st.p);
    const appliedP = applyPDelta(st.p, dpM, session);
    const rec = {
        answered: !!answered,
        age_ms: Math.round(ageMs),
        text: String(item?.text || '').slice(0, 120),
        at: new Date().toISOString(),
        outcome: out,
        delta_goals: dp,
        applied_goals: appliedG,
        homeostasis_goals: homeoG,
        delta_p_nz: Object.fromEntries(Object.entries(appliedP)
            .map(([a, row]) => [a, Object.fromEntries(Object.entries(row).filter(([, v]) => Math.abs(v) >= 0.001))])
            .filter(([, row]) => Object.keys(row).length)),
    };
    st.meta.last_proactive_feedback = rec;
    recordStrategyObservation(st, { answered, neglected: answered ? 0 : 1 });
    try {
        fs.appendFileSync(path.join(homeDir(), 'state', '_reflect_debug.jsonl'), JSON.stringify({ t: rec.at, kind: 'proactive_feedback', ...rec }) + '\n', 'utf8');
    }
    catch { /* ignore */ }
}
/** 结算待处理的主动开口：talk 拍算 answered（未超窗的）；超窗的算 ignored */
function resolveProactiveIfDue(st, isTalk) {
    const list = Array.isArray(st.meta?.proactive_pending) ? st.meta.proactive_pending : [];
    if (!list.length)
        return 0;
    const now = Date.now();
    const keep = [];
    let n = 0;
    for (const item of list) {
        const at = Date.parse(String(item?.at || ''));
        const age = Number.isFinite(at) ? now - at : Infinity;
        if (age >= PROACTIVE_REPLY_WINDOW_MS) {
            applyProactiveOutcome(st, false, item, age, st.meta.session ?? null);
            n++;
        }
        else if (isTalk) {
            applyProactiveOutcome(st, true, item, age, st.meta.session ?? null);
            n++;
        }
        else {
            keep.push(item);
        }
    }
    st.meta.proactive_pending = keep;
    return n;
}
// ══════════════════════════════════════════════════════════════════════
// ① 行动/工具结果 → outcome（2026-12-15）
// ══════════════════════════════════════════════════════════════════════
const ACTION_TOOL_NAMES = new Set(['mc_cmd', 'mc_plan', 'mem_save', 'mem_forget', 'strategy_propose']);
function actionToolOk(c) {
    const raw = String(c?.result ?? '').trim();
    if (!raw)
        return false;
    try {
        const d = JSON.parse(raw);
        if (typeof d?.ok === 'boolean')
            return d.ok;
        if (typeof d?.success === 'boolean')
            return d.success;
    }
    catch { /* plain text */ }
    if (/(连不上|失败|错误|error|timeout|exception)/i.test(raw))
        return false;
    return true;
}
function recordActionOutcomes(st, turns) {
    const actions = [];
    for (const t of (turns || [])) {
        for (const c of (t?.tools || [])) {
            const nm = String(c?.name || '');
            if (!ACTION_TOOL_NAMES.has(nm))
                continue;
            let arg = {};
            try {
                arg = JSON.parse(c?.arguments || '{}');
            }
            catch {
                arg = {};
            }
            if (nm === 'mc_plan' && !arg?.content)
                continue;
            actions.push({
                name: nm,
                ok: actionToolOk(c),
                args: JSON.stringify(arg).slice(0, 140),
                result: String(c?.result ?? '').replace(/\s+/g, ' ').slice(0, 180),
            });
        }
    }
    if (!actions.length)
        return 0;
    const okN = actions.filter((x) => x.ok).length;
    const failN = actions.length - okN;
    const out = newOutcome({ action_ok: okN, action_fail: failN });
    const dp = computeDeltaP(out, st.goals.his_attention);
    const applied = applyDelta(st.goals, dp, st.meta.session ?? null);
    const homeo = homeostasisGoals(st.goals);
    const lastGh = st.goals.history[st.goals.history.length - 1];
    if (lastGh) {
        lastGh.homeostasis = homeo;
        lastGh.after = goalsAsDict(st.goals);
    }
    const rec = {
        at: new Date().toISOString(), actions, ok: okN, fail: failN,
        delta_goals: dp, applied_goals: applied, homeostasis_goals: homeo,
    };
    st.meta.last_action_outcome = rec;
    try {
        fs.appendFileSync(path.join(homeDir(), 'state', '_reflect_debug.jsonl'), JSON.stringify({ t: rec.at, kind: 'action_outcome', ...rec }) + '\n', 'utf8');
    }
    catch { /* ignore */ }
    return actions.length;
}
async function settleWtIfDue(ctx, st, config, agent) {
    const w = Array.isArray(st.meta?.wt_window) ? st.meta.wt_window : [];
    if (!w.length)
        return null;
    const cur = Number(st.meta?.wt_settled_seq ?? 0);
    const unsettled = w.filter((x) => Number(x.seq) > cur && x.his && x.her);
    if (!unsettled.length)
        return null;
    const lastAt = unsettled.reduce((m, x) => Math.max(m, Date.parse(x.at) || 0), 0);
    const quiet = Date.now() - lastAt >= WT_SETTLE_QUIET_MS;
    if (!(quiet || unsettled.length >= WT_SETTLE_FORCE_N))
        return null;
    for (const x of unsettled) {
        if (x.his_v_done)
            continue;
        const hv = await hisTone(ctx, x.his, config);
        x.his_v = (hv === null ? null : hv);
        x.his_v_done = true;
    }
    const vals = unsettled
        .map((x) => x.his_v)
        .filter((v) => typeof v === 'number' && Number.isFinite(v));
    const hisVM = vals.length ? vals.reduce((s, v) => s + v, 0) / vals.length : 0;
    const out = outcomeFromTurns(unsettled.map((x) => ({ user: x.his, reply: x.her })));
    // ★ 覆盖 outcomeFromTurns 里写死的 0：只取「他语气」的真实估计均值
    out.his_v_mean = Math.round(hisVM * 10000) / 10000;
    const dp = computeDeltaP(out, st.goals.his_attention);
    const appliedG = applyDelta(st.goals, dp, st.meta.session || null);
    const homeoG = homeostasisGoals(st.goals);
    const lastGh = st.goals.history[st.goals.history.length - 1];
    if (lastGh) {
        lastGh.homeostasis = homeoG;
        lastGh.after = goalsAsDict(st.goals);
    }
    const dpM = computeDeltaPMatrix(out, st.p);
    const appliedP = applyPDelta(st.p, dpM, st.meta.session || null);
    const lastSeq = Math.max(...unsettled.map((x) => Number(x.seq)));
    st.meta.last_reflect = {
        n_turns: unsettled.length,
        outcome: out,
        delta_goals: dp,
        applied_goals: appliedG,
        homeostasis_goals: homeoG,
        delta_p_nz: Object.fromEntries(Object.entries(appliedP)
            .map(([a, row]) => [a, Object.fromEntries(Object.entries(row).filter(([, v]) => Math.abs(v) >= 0.001))])
            .filter(([, row]) => Object.keys(row).length)),
        mode: 'wt_settle',
        seqs: unsettled.map((x) => x.seq),
        at: new Date().toISOString(),
    };
    recordStrategyObservation(st, {
        his_len: out.his_len_last, his_q: out.his_q_last,
        neglected: out.neglected, his_v: out.his_v_mean,
    });
    st.meta.wt_settled_seq = lastSeq;
    saveState(st, agent);
    try {
        fs.appendFileSync(path.join(homeDir(), 'state', '_reflect_debug.jsonl'), JSON.stringify({
            t: new Date().toISOString(), kind: 'wt_settle', n_turns: unsettled.length,
            seqs: unsettled.map((x) => x.seq), outcome: out, delta_goals: dp,
            applied_goals: appliedG, delta_p_nz: st.meta.last_reflect.delta_p_nz,
        }) + '\n', 'utf8');
    }
    catch { /* ignore */ }
    return st.meta.last_reflect;
}
function readBuildInfo() {
    try {
        const here = path.dirname(fileURLToPath(import.meta.url));
        const raw = JSON.parse(fs.readFileSync(path.join(here, 'build-info.json'), 'utf8'));
        return `${String(raw.src_hash || '?').slice(0, 12)} ${String(raw.built_at || '?')}`;
    }
    catch {
        return 'unknown';
    }
}
// ── 插件主体 ─────────────────────────────────────────────────────────
export function apply(ctx, config = {}) {
    const agent = config.agent || 'lead';
    // ★★★ 通道选择（2026-12-14 深夜，读了计划之后改的）
    //
    // ⚠ 我先前做错了两件，都记在这里防止再犯：
    //
    //  错误 1：把 goals 翻成一句话塞进 system section。
    //    → 计划 §文献核对后的结论修订（2026-12-14 16:00）已实测证伪（240 次配对）：
    //        A 史下换 goals：长度 −3.63，CI 跨 0（被稀释成零）
    //        B 史下换 goals：长度 +252.77，但 52/56 写成「分析日志」格式崩塌
    //      ⇒ 两端都不是想要的效果。旧版里这条通道 **默认关闭**
    //        （`COMPANION_GOALS_IN_PROMPT` 才打开）。
    //    → 我三轮实验（v4/v6/v8）全是 0/4，就是因为**重复测了一个已被测死的通道**。
    //
    //  错误 2：把 pickAction 接到 maxTokens（限制输出长度）。
    //    → 长度不是目标要的东西；而且 旧版里 pick_action 决定的是
    //      「这一轮走哪条分支」（FLOOR_SILENT / PROPOSE / SEND），从不限字数。
    //
    // ★ 计划指定的被动通道是 appraisal：
    //     他的这句话 + 她的 goals
    //       → appraisal（判这句话对三个目标各有利还是有害）
    //       → VAD（v / a 两个情绪值）
    //       → VAD 进 system（**那不是命令，是她此刻的感受**）
    //   原文：「真正符合论文 E 的通道是 appraisal，那条通道不改提示词，只改她自己感受到的情绪。」
    //
    // ★ 两个通道都保留开关，默认只开 appraisal：
    //   goalsInPrompt: true   —— 已被计划证伪，只为复现旧实验保留
    //   appraisal: false      —— 退回「只有名字」的裸状态
    const goalsInPrompt = config.goalsInPrompt === true;
    const appraisalOn = config.appraisal !== false;
    const lines = Math.max(1, Number(config.lines ?? 1));
    // ① goals → system（**默认关闭**，见上面的错误 1）
    if (goalsInPrompt) {
        ctx.systemPrompt.section({
            name: 'companion:goals-words',
            order: 50,
            text: () => goalsToLines(loadState(agent).goals, lines),
        });
    }
    // ② VAD 不再注入 system 文本
    //   ★ 2026-12-15：固定四句已作废（模板化）。改成状态→记忆召回排序的弱耦合。
    //     状态通过 affectCongruence 只影响「哪些记忆浮上来」，不写任何情绪句。
    // ②b 跨场记忆 → **不走 system section**
    //
    // ★ 为什么删掉了这里的 section（2026-12-14 实测）
    //   `system-prompt/assemble` 在 `agent/pre-step` 的 next() 内部就求值完了。
    //   我在 pre-step 里召回到记忆再 saveState，section 早就取过值 ⇒ 记忆永远进不去。
    //   ⇒ 改成在 pre-step 里把记忆作为一条 system 消息插进本轮 messages。
    // ③ 被动路径的入口：他在轮次里说的话，先过 appraisal → 更新 VAD
    //
    // ★ 为什么用 agent/pre-step
    //   它是每步开始前唯一的 waterfall，payload 里带 `messages`（本轮要送进模型的消息）。
    //   在这里能拿到「他刚说的那句」，算完 appraisal 后把 VAD 写盘，
    //   随后 systemPrompt.section 在组装时会读到新 VAD。
    //   ⚠ 顺序依赖：pre-step 的 next() 会触发 system-prompt/assemble。
    //     所以必须在 next() **之前**算完并落盘，不能之后再算。
    // ★ 诊断日志开关（2026-12-14 深夜加）
    //   为什么要开关：这些 jsonl 是为了查「静默失败」写的，实际调试时救过命，
    //   但长期开着会往 state/ 目录塞垃圾。默认关，排查时 config.debug: true 打开。
    const DEBUG = config.debug === true;
    const dbg = (stage, extra) => {
        if (!DEBUG)
            return;
        try {
            const f = path.join(homeDir(), 'state', '_prestep_debug.jsonl');
            fs.mkdirSync(path.dirname(f), { recursive: true });
            fs.appendFileSync(f, JSON.stringify({
                t: new Date().toISOString(), stage, ...extra,
            }) + '\n', 'utf8');
        }
        catch { /* 诊断失败不影响主流程 */ }
    };
    // ★ 2026-12-15：pre-step 始终注册（appraisal 关闭时记忆召回仍要运行）
    ctx.on('agent/pre-step', async (payload, next) => {
        // ★ memLine 必须在 try 之外声明 —— 它在 try 里赋值、在 next() 之后使用。
        //   写成 let memLine = '' 放在 try 内部会触发 TDZ（暂时性死区），
        //   整个 pre-step 直接抛错，而 DSH 会把它吞掉（静默失败）。
        let memLine = '';
        try {
            const msgs = payload?.messages || [];
            dbg('enter', { n_msgs: msgs.length, keys: Object.keys(payload || {}) });
            // 找他最后说的那句（source.kind === 'user'）
            let text = '';
            for (let i = msgs.length - 1; i >= 0; i--) {
                const m = msgs[i];
                if (m?.source?.kind !== 'user')
                    continue;
                const parts = Array.isArray(m.content) ? m.content : [];
                text = parts.filter((c) => c?.type === 'text').map((c) => c.text).join('\n');
                if (text)
                    break;
            }
            dbg('picked', { text: String(text).slice(0, 60) });
            if (text) {
                const st = loadState(agent);
                const wt = readWtCtx();
                const isTick = /没有人(在)?说话|你一个人待着|现在可以直接发消息给他/.test(text);
                const isTickCtx = isTick || !!(wt && (wt.mode === 'look' || wt.mode === 'reflect'));
                const isTalkNow = wt ? wt.mode === 'talk' : !isTick;
                // ★ 三条修复之②：主动开口的回应/冷落结算（在任何一轮的 pre-step 里跑）。
                try {
                    const nfb = resolveProactiveIfDue(st, isTalkNow);
                    if (nfb)
                        dbg('proactive_feedback', { n: nfb, talk: isTalkNow });
                }
                catch (e) {
                    dbg('proactive-feedback-error', { err: String(e).slice(0, 160) });
                }
                // ★ WT 第 1 段（2026-12-15）：tick 拍的结算点。
                //   放在 awaited 的 pre-step 里，而不是 turn/end（ctx.on 是同步派发，
                //   他的异步 LLM 估计会被进程退出截断）。
                if (wt && (wt.mode === 'look' || wt.mode === 'reflect')) {
                    try {
                        await settleWtIfDue(ctx, st, config, agent);
                    }
                    catch (e) {
                        dbg('settle-error', { err: String(e).slice(0, 160) });
                    }
                }
                // ★ 先 appraisal → 更新当前 VAD；必须放在召回前，召回才能用新一轮状态。
                // ★ 三条修复之③：tick 拍（没有人在说话）不是他说的话，绝不让它进 appraisal 污染状态。
                //
                // ★ 2026-12-16：在 appraisal 之前先做一次时间衰减。
                //   原来 VAD 没有任何衰减，一句话把它推到 0.28 就永久冻结（实测）；
                //   今天掉到 0.175 也是这么冻住的。
                //
                // ⚠ 第一版写错过（同一晚）：拿「距他上一句话多久」当衰减量，而 pre-step 每拍
                //   都会跑一次 ⇒ 60 分钟没说话时，5 拍就把 v 从 0.1752 连衰 5 次到 0.0729。
                //   **必须按「距上一次衰减过了多久」算**，并把衰减时刻落盘。
                if (config.vadDecay !== false) {
                    try {
                        const nowMs = Date.now();
                        const lastMs = Number(st.meta?.vad_decayed_at_ms ?? 0);
                        if (lastMs <= 0) {
                            // 第一次跑：只落基线，不衰减（否则会把「上次运行到现在」这段空档一次性吃掉）
                            ;
                            st.meta.vad_decayed_at_ms = nowMs;
                        }
                        else {
                            const stepMin = Math.max(0, (nowMs - lastMs) / 60000);
                            if (stepMin > 0.05) {
                                const before = { ...st.vad };
                                st.vad = decayVAD(st.vad, stepMin, Number(config.vadHalfLifeMin ?? 45));
                                st.meta.vad_decayed_at_ms = nowMs;
                                if (Math.abs(before.v - st.vad.v) > 1e-4 || Math.abs(before.a - st.vad.a) > 1e-4) {
                                    dbg('vad-decay', { stepMin, before, after: st.vad });
                                }
                            }
                        }
                    }
                    catch (e) {
                        dbg('vad-decay-error', { err: String(e).slice(0, 120) });
                    }
                }
                if (appraisalOn && !isTickCtx) {
                    const out = await appraise(ctx, text, st.goals, config);
                    dbg('appraised', {
                        got: out ? { gc: out.goal_congruent, rel: out.relevant, hits: out.hits } : null,
                    });
                    if (out) {
                        const [v, a] = appraisalToVA(out);
                        st.vad = stepVAD(st.vad, v, a, Number(config.vadAlpha ?? 0.35));
                        st.meta.last_appraisal = {
                            hits: out.hits, va: [v, a],
                            vad: { v: st.vad.v, a: st.vad.a },
                            at: new Date().toISOString(),
                        };
                    }
                }
                // ★ 跨场召回（2026-12-14 深夜加；2026-12-15 改成状态条件化召回）
                //   用他这一轮说的话当 query，去 memory.json 里找「他说过什么」。
                //   ★ 结果**不走盘**：直接在这一层插进 messages（见下面 memLine 的用法）。
                //     原因见文件末尾 `return decision` 前的注释。
                try {
                    const mem = loadMemory(agent);
                    // ★ 排除当轮这句自己：它刚被 turn/end 写进 memory，
                    //   不排除会把「你还记得我上次说的事吗」也召回出来（实测踩过）。
                    // ★ 2026-12-15：her_thought 不参与召回（避免把独白当事实捞回来，挤掉 his_talk）。
                    // ★ 2026-12-18（任务 A-5）：一条发言只作一个事实出现。
                    //   这一轮的他人话（wt.his / prompt 末行的「他刚跟你说：」）已经不只在 memory 里，
                    //   还可能已经在最近一条 wt_window 里；召回池必须把**同一句原文**排掉，
                    //   否则它会被当成「他以前说过」再插一次 system 消息。
                    // Do not re-inject a visible message from the recall pool. Keep distinct input turns intact.
                    const _norm = (v) => String(v ?? '').normalize('NFC').replace(/\s+/g, '');
                    const visible = new Set(wt?.visible || []);
                    const rendered = _norm(text);
                    const cutoff = Date.parse(wt?.cutoff || '');
                    const seen = (x) => {
                        const source = x.user_seq ?? x.source_seq;
                        if (source != null && visible.has(Number(source)))
                            return true;
                        const at = Date.parse(String(x.at || x.created_at || ''));
                        if (Number.isFinite(cutoff) && Number.isFinite(at) && at > cutoff)
                            return true;
                        const topic = _norm(x.topic);
                        return !topic || topic === _norm(wt?.his) || rendered.includes(topic);
                    };
                    const pool = mem.items.filter(x => x.kind !== 'her_thought' && !seen(x));
                    if (pool.length) {
                        // ★ 2026-12-15 改：tick 的 query 用**这拍完整 prompt**（世界事实+目标+计划），
                        //   不再用「最近 3 条 topic」（那会退化成一自我循环）。
                        // ★ 2026-12-17 (Fix2-B2)：改用 buildRecallQuery —— 他的话/他最后一句 + 最近1条对话，
                        //   不再把整段模板喂进 bge-m3（模板噪声稀释向量；keyword 模式下也会把分数冲没）。
                        let q = buildRecallQuery(wt, text, st);
                        const affectRecallOn = config.affectRecall !== false;
                        // ③ 策略实验室：活跃变体可以调整召回的情绪权重（brain 读同一份 active params）
                        const activeStrat = strategyActiveParams(st);
                        const affectWeight = Number(activeStrat.affect_weight ?? config.affectRecallWeight ?? 0.20);
                        const rr = await recall(pool, q, Number(config.recallK ?? 3), null, {
                            vad: affectRecallOn ? st.vad : null,
                            affectWeight,
                        });
                        let hits = rr.hits;
                        const mode = rr.mode;
                        const archived = rr.archived;
                        // ★ 2026-12-17 (Fix2-B1)：embed 不可用退回 keyword 时显式告警，别再静默退化
                        // ★ 2026-12-19（接生产前硬项 #4）：除日志外，把降级原因落成
                        //   state/_embed_warn.json（覆盖写：带上「最后一次降级」和累计次数），
                        //   让 brain 的控制台 / /state 能直接看见，不用去翻日志。
                        let degrade = rr.degrade || null;
                        if (mode === 'keyword' && !degrade)
                            degrade = 'embedding 不可用，召回降级为 keyword';
                        if (degrade) {
                            try {
                                const p = path.join(homeDir(), 'state', '_embed_warn.json');
                                let prev = {};
                                try {
                                    prev = JSON.parse(fs.readFileSync(p, 'utf8'));
                                }
                                catch { /* first time */ }
                                fs.writeFileSync(p, JSON.stringify({
                                    t: new Date().toISOString(), mode, reason: degrade,
                                    query: String(q).slice(0, 80),
                                    count: Number(prev.count || 0) + 1,
                                }, null, 1), 'utf8');
                            }
                            catch { /* ignore */ }
                            ctx.logger?.warn?.('[companion-state] RECALL DEGRADED — %s (fallback: keyword)', degrade);
                        }
                        else if (mode === 'embed') {
                            // 恢复后把上一次的降级标成已恢复，控制台不会一直挂着旧告警
                            try {
                                const p = path.join(homeDir(), 'state', '_embed_warn.json');
                                if (fs.existsSync(p)) {
                                    let prev = {};
                                    try {
                                        prev = JSON.parse(fs.readFileSync(p, 'utf8'));
                                    }
                                    catch { /* ignore */ }
                                    if (!prev.ok) {
                                        fs.writeFileSync(p, JSON.stringify({
                                            ...prev, ok: true, resolved_at: new Date().toISOString(),
                                        }, null, 1), 'utf8');
                                        ctx.logger?.info?.('[companion-state] recall embed restored — 不再是 keyword 退化');
                                    }
                                }
                            }
                            catch { /* ignore */ }
                        }
                        if (isTick) {
                            // 再补最近 2 条 her_action，保证跨拍连续性
                            const recentAct = [...pool]
                                .filter((x) => x.kind === 'her_action')
                                .sort((a, b) => (b.session - a.session) || (b.turn - a.turn))
                                .slice(0, 2);
                            for (const it of recentAct.reverse()) {
                                if (!hits.some((h) => h.session === it.session && h.turn === it.turn && h.topic === it.topic)) {
                                    hits = [it, ...hits];
                                }
                            }
                        }
                        // ★ 2026-12-14 修：这里原先没把 form 传进 renderMemories ⇒ memoryForm
                        //   只在 437 行管前缀，正文永远渲染成 list。四种形态的对照根本测不出来。
                        const form = String(config.memoryForm || 'list');
                        const line = renderMemories(hits, form);
                        if (line) {
                            // ★ 措辞：不写「你记得他以前说过：他说过「…」」（两层重复，模型会照抄）。
                            //   写成陈述句，且明确归属为「以前」。
                            memLine = line;
                        }
                        // ★★ 强化：被召回的条目 strength += 1（6 小时冷却窗内只刷时间）
                        //   这一步是遗忘曲线生效的前提。不做的话 last_accessed 永远停在写入时刻，
                        //   R 一路衰减 ⇒ 她记得的事会无差别遗忘，与"常聊常新"相反。
                        if (hits.length) {
                            const nowSec = Math.floor(Date.now() / 1000);
                            const hitKeys = new Set(hits.map((h) => `${h.session}:${h.turn}`));
                            mem.items = mem.items.map((it) => {
                                if (!hitKeys.has(`${it.session}:${it.turn}`))
                                    return it;
                                const upd = reinforce(it, nowSec);
                                return { ...it, ...upd };
                            });
                            saveMemory(mem, agent);
                        }
                        st.meta.last_recall = line;
                        st.meta.last_recall_meta = {
                            mode, n: hits.length, archived: archived ?? 0,
                            scores: hits.map((h) => h._score),
                            affs: hits.map((h) => (typeof h._aff === 'number' ? h._aff : null)),
                            rs: hits.map((h) => h._r),
                            fuzzy: hits.map((h) => !!h._fuzzy),
                            vad: { v: st.vad?.v ?? 0, a: st.vad?.a ?? 0 },
                            affectWeight: affectRecallOn ? affectWeight : 0,
                            at: new Date().toISOString(),
                        };
                        dbg('recall', { mode, n: hits.length, line: String(line).slice(0, 80), affs: hits.map((h) => h._aff) });
                    }
                }
                catch (e) {
                    dbg('recall-error', { err: String(e).slice(0, 120) });
                }
                saveState(st, agent);
            }
        }
        catch (e) {
            dbg('error', { err: String(e).slice(0, 160) });
            ctx.logger?.warn?.('[companion-state] appraisal failed: %s', String(e));
        }
        // ★ 记忆注入必须在 next() 之前算好、之后插入。
        //   2026-12-14 实测：`system-prompt/assemble` 在 next() 内部就执行完了
        //   （dsh-agent-loop: `waterfall("agent/pre-step", {...}, () => {
        //    const sections = renderContextSections(assembly); ... })`）
        //   ⇒ 改盘上的 state 没用，section 早就求过值。
        //   ⇒ 正确做法：把记忆作为一条 system 消息插进本轮 messages。
        const decision = await next();
        // ★ 注入形态（2026-12-14 深夜，第三版）
        //
        //   v1: role:'system' + 「你记得他以前说过：他说过「…」」 ⇒ 两层嵌套被照抄
        //   v2: role:'system' + 「以前他说过这些事，你还记得：\n…」 ⇒ 人称错位（他的妈→她的妈）
        //   v3: 人称已归一化（absolutizeTopic），形态由 config.memoryForm 控制
        //
        //   ★ 为什么形态值得单独测（用户质疑「减条数会不会让她话题枯竭」）
        //     「你还记得：」+ 分号清单 = **一个待处理的列表** ⇒ 模型要先想"怎么用它们" ⇒ 规划落正文
        //     陈述句（`他以前提过 X。`）可能不触发。**先测形态，再谈条数。**
        if (memLine && decision && Array.isArray(decision.messages)) {
            const form = String(config.memoryForm || 'list');
            // ★ slot / slot2 自己带标签（「关于他：」「他的家人：」），不需要额外引导句。
            //   ★ list 才需要「你还记得：」这个引导 —— 而这正是触发规划的那个"待处理清单"。
            //     所以如果 slot 形态效果好，说明**连引导句都是负担**。
            const head = (form === 'list') ? '以前他说过这些事，你还记得：\n' : '';
            decision.messages = [
                {
                    role: 'system',
                    content: [{ type: 'text', text: `${head}${memLine}` }],
                    source: { kind: 'companion-memory' },
                },
                ...decision.messages,
            ];
            dbg('injected', { form, line: memLine.slice(0, 100) });
        }
        return decision;
    }, true);
    // ★★ ④ F：一场结束后改写状态（路径依赖的接线点）
    //
    // ★ 用什么信号
    //   只从**他真实说的话**统计：他退了几次、他字数在缩吗、他还问问题吗、
    //   她空转了几轮、她/他长度比。这些与 Python 版逐字对应（engine_v4.py:1420-1500）。
    //
    // ★ 绝不做什么
    //   · 不造「他」：2026-12-13 用户原话「你写脚本就不对，你直接去和她发消息」
    //   · 不造信号：DSH 里没有「他多久没回」就传 0，不拿别的东西假装
    //     （2026-12-13 教训：信号不存在就别造假代理，否则双胞胎实验的 0.04 差异全是假的）
    //
    // ★ 为什么在 turn/end 而不是 session/event 的 step/end
    //   一场（turn）结束才有一组完整的「他说 / 她说」配对。step/end 是工具步。
    if (config.reflect !== false) {
        ctx.on('session/event', (session, event) => {
            try {
                if (event?.type !== 'turn/end')
                    return;
                // 从 session 的已提交消息里抽「他说 / 她说」配对（含工具调用）
                // ★ 心跳 tick（"没有人(在)?说话"）不算他说的一句话：不算 outcome、不写「他说」记忆；
                //   ★ 2026-12-14 深夜改：tick 里**真的调了世界工具**的话，要写「她的经历」记忆
                //   （否则世界那一侧永远没有路径依赖）。
                const allTurns = extractTurns(session);
                const isTickText = (s) => /没有人(在)?说话|你一个人待着|现在可以直接发消息给他/.test(String(s || ''));
                const turns = allTurns.filter((t) => !isTickText(t.user));
                const tickTurns = allTurns.filter((t) => isTickText(t.user));
                if (!turns.length && !tickTurns.length)
                    return;
                const st = loadState(agent);
                const wt = readWtCtx();
                if (turns.length) {
                    // ★ WT 第 1 段（2026-12-15）：
                    //   mode=talk 时 turn/end 只把这一轮 append 进 wt_window，**不跑 ΔP/Δgoals**
                    //   （结算统一在 tick 的 pre-step 里做，避免同一窗口每轮重复计分）。
                    //   没有 COMPANION_WT_CTX 的旧调用（MC 路径）保持原逻辑不动。
                    const isWtTalk = !!(wt && wt.mode === 'talk');
                    if (isWtTalk) {
                        const herRaw = turns.map((t) => String(t.reply || '')).join('\n').trim();
                        if (appendWtWindow(st, wt.his, herRaw))
                            saveState(st, agent);
                    }
                    else {
                        const out = outcomeFromTurns(turns);
                        const dp = computeDeltaP(out, st.goals.his_attention);
                        const appliedG = applyDelta(st.goals, dp, st.meta.session || null);
                        const homeoG = homeostasisGoals(st.goals);
                        const lastGh = st.goals.history[st.goals.history.length - 1];
                        if (lastGh) {
                            lastGh.homeostasis = homeoG;
                            lastGh.after = goalsAsDict(st.goals);
                        }
                        const dpM = computeDeltaPMatrix(out, st.p);
                        const appliedP = applyPDelta(st.p, dpM, st.meta.session || null);
                        st.meta.last_reflect = {
                            n_turns: turns.length,
                            outcome: out,
                            delta_goals: dp,
                            applied_goals: appliedG,
                            homeostasis_goals: homeoG,
                            delta_p_nz: Object.fromEntries(Object.entries(appliedP)
                                .map(([a, row]) => [a, Object.fromEntries(Object.entries(row).filter(([, v]) => Math.abs(v) >= 0.001))])
                                .filter(([, row]) => Object.keys(row).length)),
                            at: new Date().toISOString(),
                        };
                        saveState(st, agent);
                        try {
                            fs.appendFileSync(path.join(homeDir(), 'state', '_reflect_debug.jsonl'), JSON.stringify({ t: new Date().toISOString(), out, dp, appliedG }) + '\n', 'utf8');
                        }
                        catch { /* ignore */ }
                    }
                    // ★ ⑤ 把这一场写进跨场记忆（2026-12-14 深夜）
                    //   ★ 只存「他说过什么」当 topic，不存她的态度（带了会让她复述自己）。
                    //
                    // ★★ importance 改用**小C 的规则打分**（guessImportance，1~10 分档）
                    // ★★ 同时初始化遗忘曲线三件套：strength / last_accessed / pinned
                    try {
                        const mem = loadMemory(agent);
                        const sess = Number(st.meta.session ?? 0) + 1;
                        st.meta.session = sess;
                        const nowSec = Math.floor(Date.now() / 1000);
                        let turnNo = 0;
                        for (const t of turns) {
                            turnNo += 1;
                            // WT talk：用 env 透传的他的原话当 topic（不再用整段 prompt 的前 80 字）
                            const rawTopic = (isWtTalk && wt.his) ? wt.his : t.user;
                            const topic = String(rawTopic || '').trim().slice(0, 80);
                            if (!topic)
                                continue;
                            mem.items.push(newMemItem({
                                turn: turnNo, session: sess, topic, user_seq: isWtTalk ? wt?.user_seq : undefined, created_at: wt?.cutoff || new Date().toISOString(),
                                vad_v: st.vad?.v ?? 0, vad_a: st.vad?.a ?? 0,
                                importance: guessImportance(topic),
                                // ★ 刚写下 = 刚被"经历"过，所以 last_accessed 立刻有值、strength 从默认起
                                strength: 2.0,
                                last_accessed: new Date(nowSec * 1000).toISOString().slice(0, 19),
                            }));
                        }
                        const n = saveMemory(mem, agent);
                        st.meta.memory_size = n;
                    }
                    catch (e) {
                        ctx.logger?.warn?.('[companion-state] memory write failed: %s', String(e));
                    }
                }
                // ★ 2026-12-15：tick 轮的三种记忆
                //   her_action（真执行的工具+结果｜失败也记）/ her_thought（没动作的拍也留痕）/
                //   world_event（死亡，pinned）
                if (tickTurns.length) {
                    try {
                        const mem = loadMemory(agent);
                        let sess = Number(st.meta.session ?? 0);
                        const nowSec = Math.floor(Date.now() / 1000);
                        const nowIso = new Date(nowSec * 1000).toISOString().slice(0, 19);
                        let wrote = false;
                        // (1) 世界事件：死亡
                        for (const t of tickTurns) {
                            const m = String(t.user || '').match(/你刚才死了[^。]*。?/);
                            if (m) {
                                sess += 1;
                                mem.items.push(newMemItem({
                                    turn: 1, session: sess, topic: m[0].slice(0, 160),
                                    vad_v: st.vad?.v ?? 0, vad_a: st.vad?.a ?? 0,
                                    importance: 10, strength: 2.0, last_accessed: nowIso,
                                    kind: 'world_event', pinned: true,
                                }));
                                wrote = true;
                            }
                        }
                        // (2) her_action
                        const acts = [];
                        for (const t of tickTurns) {
                            for (const c of (t.tools || [])) {
                                const nm = String(c?.name || '');
                                if (!nm.startsWith('mc_'))
                                    continue;
                                if (nm === 'mc_state' || nm === 'mc_chat' || nm === 'mc_recall')
                                    continue;
                                let arg = {};
                                try {
                                    arg = JSON.parse(c.arguments || '{}');
                                }
                                catch {
                                    arg = {};
                                }
                                if (nm === 'mc_plan' && !arg.content)
                                    continue;
                                const desc = describeMcCall(c);
                                const raw = String(c.result || '').replace(/\s+/g, ' ').trim();
                                let parsed = null;
                                try {
                                    parsed = JSON.parse(raw);
                                }
                                catch { /* ignore */ }
                                const brief = parsed
                                    ? String(parsed.text || parsed.msg || parsed.error || JSON.stringify(parsed))
                                    : raw;
                                acts.push(`${desc} → ${String(brief).replace(/\s+/g, ' ').slice(0, 140)}`);
                            }
                        }
                        if (acts.length) {
                            sess += 1;
                            const topic = acts.join('；').slice(0, 220);
                            mem.items.push(newMemItem({
                                turn: 1, session: sess, topic,
                                vad_v: st.vad?.v ?? 0, vad_a: st.vad?.a ?? 0,
                                importance: mcImportance(topic),
                                strength: 2.0, last_accessed: nowIso, kind: 'her_action',
                            }));
                            st.meta.last_tick_action = { topic, at: new Date().toISOString() };
                            wrote = true;
                        }
                        // (3) her_thought：没调工具（或调了也有话）→ 低重要度留痕；绝不当事实
                        // ★ 2026-12-16：娱乐拍（wt.mode === 'entertain'）的观后感写成可召回的 her_note
                        //   （her_thought 被 recall 排除，不能只写 thought）；查询/选片两个辅助拍不写记忆。
                        const isEnt = wt?.mode === 'entertain';
                        const isAuxEnt = wt?.mode === 'entertain_query' || wt?.mode === 'entertain_pick'
                            || wt?.mode === 'watch_intent';
                        let said = tickTurns
                            .map((t) => String(t.reply || '').trim())
                            .filter(Boolean).join('\n').replace(/\s+/g, ' ').slice(0, 600);
                        if (/\[目标校准\]|\[检查纪律\]|\[四条自检\]|<tool_call>|<function=/.test(said))
                            said = '';
                        if (/^\s*SILENT\s*$/i.test(said))
                            said = '';
                        if (/思考过程|用户设定了一个场景|分析当前情境|回应策略|构思台词|约束条件|不是对话输出|我需要描述|thinking\s*process|thought\s*process|analyze\s*current|character\s*setting/i.test(said))
                            said = '';
                        // ★ 2026-12-17：her_thought（非娱乐的沉淀）不再写进 lead-memory.json —— 断固化。
                        //   旧代码把每拍反思独白都 push 进 memory（importance 2 / her_thought 150 条上限），
                        //   占 200 名额还被 mem_list 看到；现在只留娱乐观后感 her_note（可召回）。
                        if (said && !isAuxEnt && isEnt) {
                            sess += 1;
                            mem.items.push(newMemItem({
                                turn: 1, session: sess, topic: said,
                                vad_v: st.vad?.v ?? 0, vad_a: st.vad?.a ?? 0,
                                importance: 4, strength: 1.5, last_accessed: nowIso,
                                kind: 'her_note', source: 'bili', tags: ['娱乐', 'B站'],
                            }));
                            wrote = true;
                        }
                        // (4) 主动开口（look 拍且真的说了话）→ 记 pending，等回应/超时结算 outcome
                        if (wt?.mode === 'look' && said && !/SILENT/i.test(said)) {
                            const txt = cleanHerForWindow(said);
                            if (txt) {
                                const pend = Array.isArray(st.meta.proactive_pending) ? st.meta.proactive_pending : [];
                                const seq = Number(st.meta.proactive_seq ?? 0) + 1;
                                st.meta.proactive_seq = seq;
                                pend.push({ seq, text: txt.slice(0, 300), at: new Date().toISOString() });
                                if (pend.length > 10)
                                    pend.splice(0, pend.length - 10);
                                st.meta.proactive_pending = pend;
                                wrote = true;
                            }
                        }
                        if (wrote) {
                            st.meta.session = sess;
                            const n = saveMemory(mem, agent);
                            st.meta.memory_size = n;
                            saveState(st, agent);
                        }
                    }
                    catch (e) {
                        ctx.logger?.warn?.('[companion-state] tick memory write failed: %s', String(e));
                    }
                }
                // ① 行动/工具结果落 outcome（talk 和 tick 里的都算）
                try {
                    if (recordActionOutcomes(st, [...turns, ...tickTurns]))
                        saveState(st, agent);
                }
                catch (e) {
                    ctx.logger?.warn?.('[companion-state] action outcome failed: %s', String(e));
                }
            }
            catch (e) {
                ctx.logger?.warn?.('[companion-state] reflect failed: %s', String(e));
            }
        });
    }
    // ③ 规划泄漏后处理：检测 + 重采样一次（2026-12-14）
    //   背景：关思考 + 带 tools 时，约 11% 的回复会把规划写进正文（如「用户问我…」）。
    //   做法：包住 `llm/stream` waterfall —— 缓冲这一回的 chunk，流结束后看文本是否
    //     命中规划腔；命中就记一条 counter，并**重采样一次**（再调 next()，把第二次的
    //     chunk 吐出去）。不静默硬切（可能误杀她在聊设定的正常句子）。
    if (config.leakGuard !== false) {
        // ★ 2026-12-16：只留硬元词（规划/角色自指/第三人称分析腔），删掉「这句话」
        //   「这说明」「用户(在|想|… )」等日常词；并且只拦可见输出（talk/look），
        //   不拦 reflect / entertain 等内部模式 —— 沉淀里写分析、娱乐里引述视频台词都是正常的。
        const LEAK_RE = /(用户(发来|说话|说|问)|他问我在|这个开场|这次对话|我应该说|我应该保持|我应该是个|我要保持|我需要先|我想我应该|根据(我的)?(角色|设定|系统)|The user|I should|Let me|I need to|I'll respond)/;
        const leakLog = path.join(homeDir(), 'state', '_leak_events.jsonl');
        // ★ cordis 的 waterfall next() 只能调一次（第二次调会抛 'next() called multiple times'）。
        //   重采样必须走 ctx.llm.stream(options) 重新进一次 waterfall；
        //   用这个计数器让第二次调用直接放行（不拦截），避免自己拦自己。
        let resampling = 0;
        ctx.on('llm/stream', (options, next) => {
            if (resampling > 0)
                return next();
            // ★ 2026-12-15 三条修复之③：personaPrefix 已清空，不能再靠 system 里的「女生。说中文。」。
            //   主对话/主动/沉淀都由 brain 发起，user prompt 必带这两个舞台标记之一；
            //   appraisal / hisTone 的 prompt 不带，因此不会误判为 main。
            let isMain = false;
            try {
                const msgs = options?.messages || [];
                isMain = msgs.some((m) => {
                    if (m?.role !== 'user')
                        return false;
                    const c = typeof m.content === 'string' ? m.content : JSON.stringify(m.content ?? '');
                    return c.includes('（他刚跟你说：') ||
                        /没有人(在)?说话|你一个人待着|现在可以直接发消息给他/.test(c);
                });
            }
            catch {
                isMain = false;
            }
            // 只拦「她真正说出口的话」：talk / look。reflect、entertain 及其子调用内部允许分析口吻。
            // ★ 2026-12-16 12:20：思考落盘（lead-reasoning.jsonl）对所有 main 调用都要做，
            //   不能跟泄漏护栏一起 return next() —— 否则 reflect/entertain 的思考全丢，
            //   陪玩控制台就显示“这一句没有留下思考记录”。
            const wtMode = readWtCtx()?.mode || '';
            const guardVisible = wtMode ? (wtMode === 'talk' || wtMode === 'look') : true;
            if (!isMain)
                return next();
            return (async function* () {
                const buf = [];
                let text = '';
                // ★ 2026-12-15 19:05（用户选 A：原样显示）：DSH 内核把「思考」单独发成
                //   reasoning-delta。这里把它**原样**落盘给陪玩控制台看，不加任何过滤，
                //   也不改动任何输出（全部 chunk 透传，零副作用）。
                //   落盘：state/lead-reasoning.jsonl，每行 { t, reasoning, text }。
                let reasoning = '';
                for await (const ch of next()) {
                    buf.push(ch);
                    if (ch?.type === 'text-delta')
                        text += ch.text;
                    else if (ch?.type === 'reasoning-delta')
                        reasoning += String(ch.text || '');
                }
                try {
                    if (reasoning.trim()) {
                        // ★ 2026-12-17 09:20 修：text 原来 slice(0,300) 硬切，691 行里 510 行（74%）
                        //   恰好 300 字、末尾断在句子中间（实测尾：'…如果他'）。
                        //   这份日志是 DPO 正负样本的唯一原料，切了就没法用。
                        //   reasoning 本来就不截（max 3612），text 也放开。
                        fs.appendFileSync(path.join(homeDir(), 'state', 'lead-reasoning.jsonl'), JSON.stringify({
                            t: new Date().toISOString(),
                            reasoning,
                            text,
                            mode: wtMode || '',
                        }) + '\n', 'utf8');
                    }
                }
                catch { /* ignore */ }
                const leakHit = guardVisible && LEAK_RE.test(text);
                if (config.debug === true) {
                    try {
                        fs.appendFileSync(path.join(homeDir(), 'state', '_leakguard_debug.jsonl'), JSON.stringify({ t: new Date().toISOString(), isMain, mode: wtMode,
                            guardVisible, len: text.length, leak: leakHit }) + '\n', 'utf8');
                    }
                    catch { /* ignore */ }
                }
                if (!guardVisible || !leakHit) {
                    for (const ch of buf)
                        yield ch;
                }
                else {
                    try {
                        fs.appendFileSync(leakLog, JSON.stringify({ t: new Date().toISOString(), resampled: true, first_len: text.length,
                            first_text: text.slice(0, 400) }) + '\n', 'utf8');
                    }
                    catch { /* ignore */ }
                    ctx.logger?.warn?.('[companion-state] plan leak detected (%d chars), resampling', text.length);
                    // ★ 2026-12-14：原来只重采样 1 次；实测带工具时连续两次都泄漏
                    //   （_leak_events.jsonl 里 second_leak:true 出现 2 次）。改成最多重试 3 次，
                    //   取第一份干净输出；全脏则吐最后一次的（不丢回合）。
                    let cleanChunks = null;
                    let lastChunks = buf;
                    for (let attempt = 1; attempt <= 3; attempt++) {
                        let tn = '';
                        const bn = [];
                        resampling += 1;
                        try {
                            const s = ctx.llm.stream(options);
                            for await (const ch of s) {
                                bn.push(ch);
                                if (ch?.type === 'text-delta')
                                    tn += ch.text;
                            }
                        }
                        finally {
                            resampling -= 1;
                        }
                        const leaked = LEAK_RE.test(tn);
                        try {
                            fs.appendFileSync(leakLog, JSON.stringify({ t: new Date().toISOString(), resampled: true, attempt,
                                len: tn.length, leak: leaked, text: tn.slice(0, 200) }) + '\n', 'utf8');
                        }
                        catch { /* ignore */ }
                        lastChunks = bn;
                        if (!leaked) {
                            cleanChunks = bn;
                            break;
                        }
                    }
                    for (const ch of (cleanChunks || lastChunks))
                        yield ch;
                }
            })();
        }, { global: true, prepend: true });
    }
    // ── MC 世界工具（2026-12-14 深夜）──────────────────────────────────
    // 她是「在 MC 世界里的人」：这三件工具让她自己看世界、在世界里做事。
    // 数据走 ciciliabridge mod 的本地 HTTP 桥（127.0.0.1:25580）。
    if (config.mc !== false) {
        const mcBase = String(config.mcUrl || process.env.COMPANION_MC_URL || 'http://127.0.0.1:25580').replace(/\/+$/, '');
        // 2026-12-15：宿主客户端（shenghuo，内置服务端）的桥，craft/eat/equip 要走它
        const mcHostBase = String(config.mcHostUrl || process.env.COMPANION_MC_HOST_URL || 'http://127.0.0.1:25581').replace(/\/+$/, '');
        const mcFetch = async (url, init) => {
            const r = await fetch(url, { ...(init || {}), signal: AbortSignal.timeout(6000) });
            const txt = await r.text();
            try {
                return JSON.parse(txt);
            }
            catch {
                return { raw: txt };
            }
        };
        const mcGet = (p) => mcFetch(mcBase + p);
        const mcPost = (p, body, base = mcBase) => mcFetch(base + p, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        const summarizeState = (s) => {
            if (s && s.screen === 'DeathScreen') {
                return `你死了，现在在死亡界面（血量 0）。需要重生（respawn）才能回到世界。`;
            }
            if (!s || !s.inGame)
                return `不在游戏世界里（当前界面：${s?.screen || '未知'}）`;
            const pos = s.pos || {};
            const inv = (s.inventory || []).slice(0, 16).map((i) => `${i.name} x${i.count}`).join('、') || '空';
            const nearP = (s.nearbyPlayers || []).map((p) => `${p.name} ${p.dist}格`).join('、') || '无';
            const guguNote = ''
            const nearE = (s.nearbyEntities || []).slice(0, 12).map((e) => {
                const extra = e.item ? `(${e.item}${e.count ? '×' + e.count : ''})` : '';
                return `${e.type}${extra} ${e.dist}格`;
            }).join('、') || '无';
            const others = (s.playersOnline || []).filter((n) => n && n !== s.username);
            const extra = [];
            if (typeof s.dayTime === 'number') {
                const t = s.dayTime;
                const phase = t < 1000 || t > 23000 ? '清晨/深夜' : t < 6000 ? '上午' : t < 11000 ? '中午' : t < 13000 ? '傍晚' : '夜晚';
                extra.push(`游戏内时间 ${t}（${phase}）`);
            }
            if (s.biome)
                extra.push(`群系 ${s.biome}`);
            if (s.isThundering)
                extra.push('正在雷暴');
            else if (s.isRaining)
                extra.push('在下雨');
            if (s.inWater)
                extra.push('你泡在水里');
            if (s.onFire)
                extra.push('你身上着火');
            if (typeof s.air === 'number' && s.air < 300)
                extra.push(`氧气 ${s.air}`);
            if (Array.isArray(s.effects) && s.effects.length) {
                extra.push('状态效果：' + s.effects.map((e) => `${e.id}×${e.amplifier}(${e.duration}s)`).join('、'));
            }
            if (s.nearbyBlocks && Object.keys(s.nearbyBlocks).length) {
                extra.push('附近方块：' + Object.entries(s.nearbyBlocks).slice(0, 8).map(([k, v]) => `${k}×${v}`).join('、'));
            }
            const ext = extra.length ? ' ' + extra.join('；') + '。' : '';
            const thirstTxt = typeof s.thirst === 'number' ? `；口渴 ${s.thirst}/${s.thirstMax || 20}` : '';
            const fightTxt = s.fighting ? `；正在战斗中（已打 ${s.fight_hits || 0} 下）` : (s.fight_last ? `；上次战斗：${s.fight_last}` : '');
            return `你在游戏世界里。坐标 x=${pos.x}, y=${pos.y}, z=${pos.z}；血量 ${s.health}/20；饥饿 ${s.food}/20${thirstTxt}${fightTxt}；站在 ${s.standingOn || '?'} 上；手持 ${s.heldItem || '空'}；维度 ${s.dimension}。${ext}背包：${inv}。附近玩家：${nearP}${guguNote}。附近 24 格内实体：${nearE}。在线玩家：${others.join('、') || '无'}。`;
        };
        const outSchema = {
            type: 'object',
            properties: { ok: { type: 'boolean' }, text: { type: 'string' } },
            required: ['ok', 'text'],
        };
        const renderOut = (_args, v) => [{ type: 'text', text: String(v?.text ?? '') }];
        const errText = (e) => ({ ok: false, text: `连不上游戏世界（${mcBase}）：${String(e?.message || e)}` });
        try {
            ctx.tools.register({
                name: 'mc_state',
                description: '看看自己在游戏世界里现在的情况：坐标、血量、饥饿、站着的地方、背包、附近的东西和人。',
                parameters: { type: 'object', properties: {} },
                output: { schema: outSchema, render: renderOut },
                timeoutMs: 8000,
                async execute() {
                    try {
                        const s = await mcGet('/state');
                        return { ok: true, text: summarizeState(s) };
                    }
                    catch (e) {
                        return errText(e);
                    }
                },
            });
            ctx.tools.register({
                name: 'mc_cmd',
                description: '在游戏世界里做一件事。action：follow（跟着某个玩家，要 player）、goto（去坐标，要 x/y/z）、mine（挖某种方块，要 block，比如 oak_log）、stop（停下）、look（转头看某个玩家，要 player）、say（在游戏聊天里说一句，要 text）、baritone（执行一条 Baritone 指令，要 cmd）、attack（单次攻击最近的敌对生物或 target 指定类型，如 phantom，可选 range 默认 4.5）、fight（持续战斗：自动靠近并连砍，可选 target 指定类型、seconds 默认 8 秒最多 20；打怪优先用这个）、place（把快捷栏里的方块放到身边，要 block 可省略）、use（使用手里的东西）、collect（去捡最近的掉落物）、craft（合成物品，要 item 物品 id、可选 times 次数）、eat（吃掉背包里能吃的）、drink（喝背包里的饮料/水，按口渴模组真实数值补水）、equip（穿最好的护甲、拿最好的武器）、respawn（在死亡界面点重生）。返回的是游戏世界给的原始结果。',
                parameters: {
                    type: 'object',
                    properties: {
                        action: { type: 'string', enum: ['follow', 'goto', 'mine', 'stop', 'look', 'say', 'baritone', 'attack', 'fight', 'place', 'use', 'collect', 'craft', 'eat', 'drink', 'equip', 'respawn'] },
                        player: { type: 'string' }, block: { type: 'string' }, text: { type: 'string' }, cmd: { type: 'string' },
                        target: { type: 'string' }, item: { type: 'string' },
                        x: { type: 'number' }, y: { type: 'number' }, z: { type: 'number' }, times: { type: 'integer' }, seconds: { type: 'number' },
                    },
                    required: ['action'],
                },
                output: { schema: outSchema, render: renderOut },
                timeoutMs: 28000,
                async execute(args) {
                    const action = String(args?.action || '');
                    const a = {};
                    if (action === 'follow' || action === 'look')
                        a.player = String(args.player || '');
                    else if (action === 'goto') {
                        a.x = Number(args.x) || 0;
                        a.y = Number(args.y) || 0;
                        a.z = Number(args.z) || 0;
                    }
                    else if (action === 'mine')
                        a.block = String(args.block || '');
                    else if (action === 'say')
                        a.text = String(args.text || '');
                    else if (action === 'baritone')
                        a.cmd = String(args.cmd || '');
                    else if (action === 'attack') {
                        a.target = String(args.target || '');
                        a.range = Number(args.range) || 4.5;
                    }
                    else if (action === 'fight') {
                        a.target = String(args.target || '');
                        a.seconds = Number(args.seconds) || 8;
                    }
                    else if (action === 'place')
                        a.block = String(args.block || '');
                    else if (action === 'collect')
                        a.range = Number(args.range) || 24;
                    else if (action === 'craft') {
                        a.item = String(args.item || '');
                        a.times = Number(args.times) || 1;
                        a.player = 'Player';
                    }
                    else if (action === 'eat' || action === 'equip' || action === 'drink') {
                        a.player = 'Player';
                    }
                    else if (action === 'stop' || action === 'use' || action === 'respawn') { /* no extra args */ }
                    else
                        return { ok: false, text: '不认识的动作：' + action };
                    // craft / eat / equip 只在宿主的内置服务端上做（真实配方/真实扣材料）
                    const hostActions = ['craft', 'eat', 'drink', 'equip'];
                    const base = hostActions.includes(action) ? mcHostBase : mcBase;
                    try {
                        if (action === 'fight') {
                            try {
                                await mcPost('/cmd', { action: 'equip', args: { player: 'Player' } }, mcHostBase);
                                await new Promise(r => setTimeout(r, 200));
                            }
                            catch { /* 宿主不可达时仍用当前手持 */ }
                        }
                        if (action === 'baritone' && String(a.cmd || '').trim().toLowerCase().startsWith('find')) {
                            return { ok: false, text: JSON.stringify({ ok: false, error: 'baritone 的 find 只是查询，不会寻路也不会移动。要去远处用 action=goto（坐标）或 action=baritone cmd="follow entity cow"；找动物/掉落物看 mc_state 的附近实体（现在显示 64 格内最近的 24 个）。' }) };
                        }
                        if (action === 'place' && a.block) {
                            try {
                                await mcPost('/cmd', { action: 'hotbar', args: { item: a.block, player: 'Player' } }, mcHostBase);
                                await new Promise(r => setTimeout(r, 150));
                            }
                            catch { /* 宿主不可达时仍试客户端 */ }
                        }
                        const r = await mcPost('/cmd', { action, args: a }, base);
                        if (action === 'fight' && r?.ok) {
                            const limitMs = (Number(a.seconds) || 8) * 1000 + 4000;
                            const t0 = Date.now();
                            let last = null;
                            while (Date.now() - t0 < limitMs) {
                                await new Promise(res => setTimeout(res, 250));
                                try {
                                    last = await mcGet('/state');
                                }
                                catch {
                                    last = null;
                                }
                                if (last && last.fighting === false)
                                    break;
                            }
                            if (last) {
                                return { ok: true, text: JSON.stringify({ ok: true, msg: last.fight_last || (last.fighting ? '还在战斗中' : '战斗结束'), hits: last.fight_hits || 0, kills: last.fight_kills || 0, health: last.health }).slice(0, 1500) };
                            }
                        }
                        return { ok: !!r?.ok, text: JSON.stringify(r).slice(0, 1500) };
                    }
                    catch (e) {
                        return { ok: false, text: (action === 'craft' || action === 'eat' || action === 'drink' || action === 'equip')
                                ? `连不上宿主世界（${mcHostBase}）：${String(e?.message || e)}`
                                : errText(e) };
                    }
                },
            });
            ctx.tools.register({
                name: 'mc_chat',
                description: '看看游戏聊天栏里最近的消息（世界里别人说了什么）。',
                parameters: {
                    type: 'object',
                    properties: { since: { type: 'integer' }, limit: { type: 'integer' } },
                },
                output: { schema: outSchema, render: renderOut },
                timeoutMs: 8000,
                async execute(args) {
                    try {
                        const limit = Math.max(1, Math.min(30, Number(args?.limit) || 10));
                        const since = Number(args?.since) || 0;
                        const r = await mcGet(`/chat?since=${encodeURIComponent(String(since))}&limit=200`);
                        const arr = Array.isArray(r?.messages) ? r.messages : [];
                        const take = arr.slice(-limit);
                        const text = take.length ? take.map((m) => `[${m.id}] ${m.text}`).join('\n') : '没有新的聊天。';
                        return { ok: true, text: text + `\n（lastId=${r?.lastId ?? 0}）` };
                    }
                    catch (e) {
                        return errText(e);
                    }
                },
            });
            // ── 2026-12-15：跨拍计划本 + 主动回忆 ──
            const planFile = path.join(homeDir(), 'state', 'mc_plan.md');
            ctx.tools.register({
                name: 'mc_plan',
                description: '你自己的跨拍计划本。不传 content 就是读当前计划；传了 content（最多 800 字）就用自己的新计划整份覆盖写进去。下一次醒来时你会看到这份计划。',
                parameters: {
                    type: 'object',
                    properties: { content: { type: 'string', description: '新计划的全文，最多 800 字；不传或留空表示只读' } },
                },
                output: { schema: outSchema, render: renderOut },
                timeoutMs: 6000,
                async execute(args) {
                    try {
                        const content = args?.content;
                        if (content === undefined || content === null || String(content).trim() === '') {
                            let cur = '';
                            try {
                                cur = fs.readFileSync(planFile, 'utf8');
                            }
                            catch {
                                cur = '';
                            }
                            return { ok: true, text: cur.trim() ? cur.trim() : '（还没有写计划）' };
                        }
                        const txt = String(content).slice(0, 800);
                        fs.mkdirSync(path.dirname(planFile), { recursive: true });
                        fs.writeFileSync(planFile, txt, 'utf8');
                        return { ok: true, text: '计划已更新（' + txt.length + ' 字）：\n' + txt };
                    }
                    catch (e) {
                        return { ok: false, text: '计划读写失败：' + String(e?.message || e) };
                    }
                },
            });
            ctx.tools.register({
                name: 'mc_recall',
                description: '回忆你以前的事。传 query（想找什么）就按相关度找你记得的事；不传就列出最近的记忆。',
                parameters: {
                    type: 'object',
                    properties: { query: { type: 'string' } },
                },
                output: { schema: outSchema, render: renderOut },
                timeoutMs: 10000,
                async execute(args) {
                    try {
                        const mem = loadMemory(agent);
                        const items = mem.items || [];
                        if (!items.length)
                            return { ok: true, text: '记忆里还没有东西。' };
                        const q = String(args?.query || '').trim();
                        if (!q) {
                            const recent = [...items].sort((a, b) => (b.session - a.session) || (b.turn - a.turn)).slice(0, 6);
                            const text = recent.map((it) => `[${it.kind || 'his_talk'}] ${it.topic}`).join('\n');
                            return { ok: true, text };
                        }
                        const r = await recall(items, q, 5);
                        const line = renderMemories(r.hits, 'statement');
                        return { ok: true, text: line || '没想起相关的事。' };
                    }
                    catch (e) {
                        return { ok: false, text: '回忆失败：' + String(e?.message || e) };
                    }
                },
            });
            ctx.logger?.info?.('[companion-state] mc tools registered → %s', mcBase);
        }
        catch (e) {
            ctx.logger?.warn?.('[companion-state] mc tools registration failed: %s', String(e));
        }
    }
    // ── 2026-12-15 ②③：开放记忆 & 策略实验室工具（不依赖 MC 世界）──────────
    //   她可以在聊天/主动拍里用这些工具自己整理记忆、提出策略变体；
    //   结果由真实互动筛选，不设“玩 MC 进度”目标。
    try {
        const openOutSchema = {
            type: 'object',
            properties: { ok: { type: 'boolean' }, text: { type: 'string' } },
            required: ['ok', 'text'],
        };
        const renderOpenOut = (_args, v) => [{ type: 'text', text: String(v?.text ?? '') }];
        const parseStrList = (x, max = 12) => {
            const arr = Array.isArray(x) ? x : (typeof x === 'string' ? x.split(/[,，、\n]+/) : []);
            return arr.map((s) => String(s || '').trim()).filter(Boolean).slice(0, max);
        };
        ctx.tools.register({
            name: 'mem_save',
            description: '整理/写下你自己的记忆。note 是你要记住的内容（你用自己的话写）；要修改一条已有记忆时传 id（记忆行开头的【id:xxx】或 mem_search 返回的 id），会原地更新；可选 tags（你自己起的标签，最多 12 个）、links（相关记忆的 id 或 session:turn）、question（还没想通的问题）、confidence（0~1 的把握）、merge_ids（把旧记忆合并进这条，旧条目会被遗忘）、source（来源，如 his_talk/self_tool）。返回记忆 id。',
            parameters: {
                type: 'object',
                properties: {
                    note: { type: 'string' },
                    id: { type: 'string', description: '要更新的已有记忆 id；不传则新建' },
                    tags: { type: 'array', items: { type: 'string' } },
                    links: { type: 'array', items: { type: 'string' } },
                    question: { type: 'string' },
                    confidence: { type: 'number' },
                    merge_ids: { type: 'array', items: { type: 'string' } },
                    source: { type: 'string' },
                    importance: { type: 'number' },
                },
                required: ['note'],
            },
            output: { schema: openOutSchema, render: renderOpenOut },
            timeoutMs: 6000,
            async execute(args, exec) {
                try {
                    const note = String(args?.note || '').trim().slice(0, 900);
                    if (!note)
                        return { ok: false, text: 'note 不能为空' };
                    const st = loadState(agent);
                    const mem = loadMemory(agent);
                    // ★ 2026-12-16 18:35：同一轮里 mem_save 最多写 2 次。
                    //   起因：10:08 那轮 DSH 跑了 8 个 step，每步都重新生成整段回复 + 再存一次，
                    //   堆出 8 条相似度 0.987~1.000 的重复记忆。
                    //   为什么不调 exec.concludeTurn()：实测那样会让这一轮在工具步结束，
                    //   DSH 的 final 取「最后一条非空 assistant 文本」⇒ 她那句话整个丢掉。
                    //   改成「第 3 次起直接回一条已记过」⇒ 模型拿到结果自然收尾，正文还在。
                    //   只记一个槽位（不按 turn 攒 key），避免 meta 无限增长。
                    //   ⚠ 改成模块级 Map：写进 st.meta 会因 loadState/saveState 时序互相覆盖（实测没拦住）。
                    const tk = memSaveTurnKey(exec?.log?.turn);
                    const cap = memSaveCounts.get(tk) ?? 0;
                    if (cap >= MEM_SAVE_PER_TURN_MAX && !args?.id) {
                        dbg('mem-save-cap', { key: tk, cap });
                        return { ok: true, text: '这一轮已经记过了，不再重复写。把要说的直接说出来就行。' };
                    }
                    memSaveCounts.set(tk, cap + 1);
                    if (memSaveCounts.size > 64) {
                        // 只留最近 64 个 turn 的计数，别让 Map 无限长
                        const keys = [...memSaveCounts.keys()];
                        for (const k of keys.slice(0, keys.length - 64))
                            memSaveCounts.delete(k);
                    }
                    const nowSec = Math.floor(Date.now() / 1000);
                    const nowIsoSec = new Date(nowSec * 1000).toISOString().slice(0, 19);
                    const nowIso = new Date().toISOString();
                    const tags = parseStrList(args?.tags);
                    const links = parseStrList(args?.links);
                    const question = String(args?.question || '').trim().slice(0, 160);
                    const confidence = stratClamp(args?.confidence, 0, 1, 0.5);
                    const source = String(args?.source || 'self_tool').slice(0, 40);
                    const importance = Math.round(stratClamp(args?.importance, 1, 10, 6));
                    const existingId = String(args?.id || '').trim();
                    let item = existingId
                        ? mem.items.find((x) => x.id === existingId || `${x.session}:${x.turn}` === existingId)
                        : null;
                    // ★ 2026-12-16 18:25：近似去重（没给 id 也先找一遍）。
                    //   盘上实据：10:08 那 8 条 note 两两相似度 0.987~1.000，全是同一件事。
                    //   concludeTurn 修好之后理论上不会再连发，但这条是独立保险：
                    //   相似度够高就原地更新，不新建。保留原 id，不新增条目。
                    //   ⚠ 阈值是量出来的，不是拍的：
                    //     重复组 28 对 → min 0.832 / p50 0.957；不相关 189 对 → p90 0.113 / max 0.697。
                    //     取 0.78 落在两者中间（0.697 < 0.78 < 0.832），两边都留了余量。
                    if (!item && note) {
                        const grams = (s) => {
                            const t = String(s).replace(/[\s\p{P}]+/gu, '');
                            const g = new Set();
                            for (let i = 0; i < t.length - 1; i++)
                                g.add(t.slice(i, i + 2));
                            return g;
                        };
                        const G = grams(note);
                        let best = null;
                        for (const x of mem.items) {
                            if (x.forgotten)
                                continue;
                            if (x.kind !== 'her_note')
                                continue;
                            const H = grams(String(x.topic || ''));
                            if (!G.size || !H.size)
                                continue;
                            let hit = 0;
                            for (const g of G)
                                if (H.has(g))
                                    hit++;
                            const sim = hit / Math.max(G.size, H.size);
                            if (sim >= 0.78 && (!best || sim > best.sim))
                                best = { it: x, sim };
                        }
                        if (best) {
                            item = best.it;
                            dbg('mem-dedup', { id: best.it.id, sim: Number(best.sim.toFixed(3)) });
                        }
                    }
                    if (!item) {
                        const id = existingId || ('m' + Date.now().toString(36) + Math.floor(Math.random() * 100).toString(36));
                        const sess = Number(st.meta.session ?? 0);
                        let maxTurn = 0;
                        for (const x of mem.items)
                            if (Number(x.session) === sess)
                                maxTurn = Math.max(maxTurn, Number(x.turn) || 0);
                        item = newMemItem({
                            id, turn: maxTurn + 1, session: sess, topic: note,
                            tags, links, question, confidence, source, kind: 'her_note',
                            importance, strength: 2.0, last_accessed: nowIsoSec, at: nowIso,
                            vad_v: st.vad?.v ?? 0, vad_a: st.vad?.a ?? 0,
                        });
                        mem.items.push(item);
                    }
                    else {
                        item.topic = note;
                        item.tags = tags;
                        item.links = links;
                        item.question = question;
                        item.confidence = confidence;
                        item.source = source;
                        item.kind = 'her_note';
                        item.importance = importance;
                    }
                    // 合并：旧条目被遗忘（不删除，留可追溯）
                    const mergeIds = parseStrList(args?.merge_ids, 20);
                    for (const mid of mergeIds) {
                        const old = mem.items.find((x) => x.id === mid || `${x.session}:${x.turn}` === mid);
                        if (old && old !== item)
                            old.forgotten = true;
                    }
                    const n = saveMemory(mem, agent);
                    st.meta.memory_size = n;
                    saveState(st, agent);
                    // ★ 2026-12-16 18:35：**不调 concludeTurn**。
                    //   试过一版：调 concludeTurn 能立刻停循环（8 次调用→1 次），但 DSH 的 final
                    //   取「最后一条非空 assistant 文本」，而这一轮的最后一步是工具步、正文为空
                    //   ⇒ 她那句话整个丢了（实测 live 落成「（没接上话）」）。
                    //   正解见下面 memSavePerTurn 上限：第 2 次起直接拒绝写盘，模型拿到结果就会停。
                    return { ok: true, text: `记住了 ${item.id}（${item.tags?.length ? '标签：' + item.tags.join('、') + '；' : ''}${question ? '悬着：' + question : '普通记忆'}）` };
                }
                catch (e) {
                    return { ok: false, text: '记忆写入失败：' + String(e?.message || e) };
                }
            },
        });
        ctx.tools.register({
            name: 'mem_forget',
            description: '把你自己的某条记忆标记为遗忘（不删除，之后不再被召回）。要传记忆 id（记忆行开头的【id:xxx】或 mem_search 返回的 id）。',
            parameters: {
                type: 'object',
                properties: { id: { type: 'string' } },
                required: ['id'],
            },
            output: { schema: openOutSchema, render: renderOpenOut },
            timeoutMs: 6000,
            async execute(args, exec) {
                try {
                    const id = String(args?.id || '').trim();
                    if (!id)
                        return { ok: false, text: 'id 不能为空' };
                    const st = loadState(agent);
                    const mem = loadMemory(agent);
                    const it = mem.items.find((x) => x.id === id || `${x.session}:${x.turn}` === id);
                    if (!it)
                        return { ok: false, text: '找不到那条记忆：' + id };
                    it.forgotten = true;
                    const n = saveMemory(mem, agent);
                    st.meta.memory_size = n;
                    saveState(st, agent);
                    return { ok: true, text: '已遗忘：' + id };
                }
                catch (e) {
                    return { ok: false, text: '遗忘失败：' + String(e?.message || e) };
                }
            },
        });
        ctx.tools.register({
            name: 'mem_search',
            description: '查你自己的记忆（只读，不会改动）。传 query 按关键词/语义查，返回每条记忆的 id、时间、内容；可以用返回的 id 配合 mem_save（修改）或 mem_forget（遗忘）。不传 query 就列出最近几条。',
            parameters: {
                type: 'object',
                properties: {
                    query: { type: 'string' },
                    limit: { type: 'number' },
                },
            },
            output: { schema: openOutSchema, render: renderOpenOut },
            timeoutMs: 12000,
            async execute(args) {
                try {
                    const mem = loadMemory(agent);
                    // her_thought 是她每拍的内心独白（不参与召回、不是可整理的“事实”），
                    // 这里排除掉，避免搜索被大段独白淹没。
                    const items = (mem.items || []).filter((x) => !x.forgotten && x.kind !== 'her_thought');
                    if (!items.length)
                        return { ok: true, text: '记忆里还没有东西。' };
                    const q = String(args?.query || '').trim();
                    const limit = Math.max(1, Math.min(12, Number(args?.limit) || 6));
                    let picked = [];
                    if (!q) {
                        picked = [...items]
                            .sort((a, b) => (Date.parse(b.at) || 0) - (Date.parse(a.at) || 0))
                            .slice(0, limit);
                    }
                    else {
                        const ql = q.toLowerCase();
                        const toks = ql.split(/\s+/).filter(Boolean);
                        const lex = items.filter((it) => {
                            const s = `${it.topic || ''} ${(it.tags || []).join(' ')} ${it.question || ''}`.toLowerCase();
                            return s.includes(ql) || (toks.length > 1 && toks.every((t) => s.includes(t)));
                        });
                        const grams = (s) => {
                            const t = String(s || '').replace(/\s+/g, '').toLowerCase();
                            const set = new Set();
                            for (let i = 0; i < t.length - 1; i++)
                                set.add(t.slice(i, i + 2));
                            return set;
                        };
                        const gq = grams(q);
                        const bigramHits = gq.size ? items
                            .map((it) => {
                            const gt = grams(`${it.topic || ''} ${(it.tags || []).join(' ')} ${it.question || ''}`);
                            let hit = 0;
                            for (const g of gq)
                                if (gt.has(g))
                                    hit++;
                            return { it, s: hit / gq.size };
                        })
                            .filter((x) => x.s >= 0.08)
                            .sort((a, b) => b.s - a.s)
                            .map((x) => x.it) : [];
                        picked = [...lex, ...bigramHits];
                        try {
                            const r = await recall(items, q, limit, null, {});
                            picked = [...picked, ...r.hits];
                        }
                        catch { /* 关键词命中已经够用 */ }
                    }
                    const seen = new Set();
                    picked = picked.filter((it) => {
                        const key = String(it.id || `${it.session}:${it.turn}`);
                        if (seen.has(key))
                            return false;
                        seen.add(key);
                        return true;
                    }).slice(0, limit);
                    const lines = picked.map((it) => {
                        const id = String(it.id || `${it.session}:${it.turn}`);
                        const tm = fmtMemTime(it.at);
                        const tags = (it.tags || []).length ? ` 标签：${(it.tags || []).join('、')}` : '';
                        const qq = it.question ? ` 悬着：${it.question}` : '';
                        const raw = String(it.topic || '');
                        const topic = raw.length > 260 ? raw.slice(0, 260) + '…' : raw;
                        return `[id:${id}] [${it.kind || 'his_talk'}]${tm ? ` [${tm}]` : ''} ${topic}${tags}${qq}`;
                    });
                    return { ok: true, text: lines.join('\n') || '没找到相关记忆。' };
                }
                catch (e) {
                    return { ok: false, text: '查记忆失败：' + String(e?.message || e) };
                }
            },
        });
        ctx.tools.register({
            name: 'strategy_propose',
            description: '提出一个策略参数变体，接下来用真实互动结果试验/筛选（不用自己判断对错）。可选参数（没给就沿用当前值）：affect_weight（情绪对记忆召回的权重 0~0.50）。还可以在 rationale 里写你为什么想试试。不传 params 时只返回当前策略状态。',
            parameters: {
                type: 'object',
                properties: {
                    params: {
                        type: 'object',
                        properties: {
                            affect_weight: { type: 'number' },
                        },
                    },
                    rationale: { type: 'string' },
                },
            },
            output: { schema: openOutSchema, render: renderOpenOut },
            timeoutMs: 6000,
            async execute(args) {
                try {
                    const st = loadState(agent);
                    const lab = getStrategyLab(st);
                    const rawParams = args?.params && typeof args.params === 'object' ? args.params : {};
                    if (!Object.keys(rawParams).length) {
                        return {
                            ok: true,
                            text: JSON.stringify({
                                active: lab.active.id, params: lab.active.params,
                                baseline: lab.baseline.params, history_n: lab.history.length,
                            }),
                        };
                    }
                    const nowIso = new Date().toISOString();
                    const prevRec = lab.active.id !== 'baseline' ? strategyFinalizeTrial(st, nowIso) : null;
                    const curParams = { ...lab.active.params };
                    const params = normalizeStrategyParams({ ...curParams, ...rawParams }, curParams);
                    const id = 's' + String(Number(lab.next_seq) || 1).padStart(2, '0');
                    lab.next_seq = (Number(lab.next_seq) || 1) + 1;
                    const rationale = String(args?.rationale || '').slice(0, 240);
                    lab.active = {
                        id, params, rationale, started_at: nowIso,
                        trial_target: STRATEGY_TRIAL_TARGET, observations: [],
                    };
                    saveState(st, agent);
                    try {
                        fs.appendFileSync(path.join(homeDir(), 'state', '_strategy_debug.jsonl'), JSON.stringify({ t: nowIso, kind: 'strategy_proposed', id, params, rationale, prev: prevRec }) + '\n', 'utf8');
                    }
                    catch { /* ignore */ }
                    return { ok: true, text: `策略变体 ${id} 开始试验（用接下来 ${STRATEGY_TRIAL_TARGET} 次真实互动结果筛选）：${JSON.stringify(params)}` };
                }
                catch (e) {
                    return { ok: false, text: '策略提议失败：' + String(e?.message || e) };
                }
            },
        });
        ctx.tools.register({
            name: 'strategy_status',
            description: '查看当前策略实验室状态：正在试验的变体、基准参数、最近保留/淘汰记录。',
            parameters: { type: 'object', properties: {} },
            output: { schema: openOutSchema, render: renderOpenOut },
            timeoutMs: 6000,
            async execute() {
                try {
                    const st = loadState(agent);
                    const lab = getStrategyLab(st);
                    return {
                        ok: true,
                        text: JSON.stringify({
                            active: { id: lab.active.id, params: lab.active.params, observations: (lab.active.observations || []).length },
                            baseline: { params: lab.baseline.params, score: lab.baseline.score, observations: (lab.baseline.observations || []).length },
                            history: (lab.history || []).slice(-5),
                        }, null, 2),
                    };
                }
                catch (e) {
                    return { ok: false, text: '策略状态读取失败：' + String(e?.message || e) };
                }
            },
        });
        ctx.logger?.info?.('[companion-state] open memory/strategy tools registered');
    }
    catch (e) {
        ctx.logger?.warn?.('[companion-state] open tools registration failed: %s', String(e));
    }
    // ── 2026-12-15：单轮步数上限 ─────────────────────────────────────────
    // 起因：tick 2 里她 94 步全在调工具，把 16384 的 context 撑满 →
    //   turn/end reason=max-tokens、content=[] → thought 空白。
    // 做法：数 step/start；超过 maxStepsPerTurn 后，下一次 llm/stream 改走一份
    //   去掉 tools 的请求副本（ctx.llm.stream 重入，用 toolStripPass 放行），
    //   她这一步只能输出文字，轮次正常收尾。
    const maxStepsPerTurn = Number(config.maxStepsPerTurn ?? 16);
    let curTurnSteps = 0;
    let toolStripPass = 0;
    ctx.on('session/event', (session, event) => {
        try {
            if (event?.type === 'turn/start')
                curTurnSteps = 0;
            else if (event?.type === 'step/start')
                curTurnSteps += 1;
        }
        catch { /* ignore */ }
    });
    const noToolsMode = process.env.COMPANION_NO_TOOLS === '1';
    ctx.on('llm/stream', (options, next) => {
        if (toolStripPass > 0)
            return next();
        const overCap = curTurnSteps > maxStepsPerTurn;
        if ((overCap || noToolsMode) && Array.isArray(options?.tools) && options.tools.length > 0) {
            ctx.logger?.warn?.('[companion-state] stripping tools (step=%d cap=%d noTools=%s)', curTurnSteps, maxStepsPerTurn, noToolsMode);
            return (async function* () {
                toolStripPass += 1;
                try {
                    const note = { role: 'user', content: [{ type: 'text', text: '（这一拍不能再调用工具了，只写出你现在的想法，不要输出任何工具调用标记。）' }] };
                    const msgs = Array.isArray(options?.messages) ? [...options.messages, note] : options?.messages;
                    const stripped = { ...options, tools: [], messages: msgs };
                    const s = ctx.llm.stream(stripped);
                    for await (const ch of s)
                        yield ch;
                }
                finally {
                    toolStripPass -= 1;
                }
            })();
        }
        return next();
    }, { global: true, prepend: true });
    // ② 命令面：让外部脚本能读/写状态（对照实验要用）
    //   DSH 的 commands 服务提供这个能力；没挂也不影响主流程。
    try {
        ctx.commands?.register?.({
            name: 'companion-state',
            description: 'Read or update AI companion companion state (goals / P matrix).',
            async run(input = 'show') {
                const st = loadState(agent);
                const cmd = String(input || 'show').trim();
                if (cmd === 'show') {
                    return JSON.stringify({
                        goals: goalsAsDict(st.goals),
                        p: pAsDict(st.p),
                        dist_from_default: distanceFromDefault(st.p),
                        words: goalsToWords(st.goals),
                    }, null, 2);
                }
                // set goals: his_attention=0.85,self_respect=0.2
                if (cmd.startsWith('set-goals')) {
                    const body = cmd.slice('set-goals'.length).replace(/^[:=\s]+/, '');
                    for (const pair of body.split(/[,;\s]+/)) {
                        const m = pair.match(/^([a-z_]+)=(-?\d*\.?\d+)$/);
                        if (m && GOAL_KEYS.includes(m[1]))
                            st.goals[m[1]] = Number(m[2]);
                    }
                    st.goals = newGoals(goalsAsDict(st.goals));
                    saveState(st, agent);
                    return 'goals=' + JSON.stringify(goalsAsDict(st.goals));
                }
                // outcome: neglected=2,n_turns=10,his_len_first=24,his_len_last=8
                if (cmd.startsWith('outcome')) {
                    const body = cmd.slice('outcome'.length).replace(/^[:=\s]+/, '');
                    const o = {};
                    for (const pair of body.split(/[,;\s]+/)) {
                        const m = pair.match(/^([a-z_]+)=(-?\d*\.?\d+)$/);
                        if (m)
                            o[m[1]] = Number(m[2]);
                    }
                    const out = newOutcome(o);
                    const before = goalsAsDict(st.goals);
                    const pb = pAsDict(st.p);
                    const dp = computeDeltaP(out, st.goals.his_attention);
                    applyDelta(st.goals, dp, st.meta.session || null);
                    homeostasisGoals(st.goals);
                    const dpM = computeDeltaPMatrix(out, st.p);
                    applyPDelta(st.p, dpM, st.meta.session || null);
                    saveState(st, agent);
                    return JSON.stringify({
                        before, after: goalsAsDict(st.goals),
                        p_before: pb, p_after: pAsDict(st.p),
                        dist_from_default: distanceFromDefault(st.p),
                    }, null, 2);
                }
                // scores: drive=0.5,relation=10
                if (cmd.startsWith('scores')) {
                    const body = cmd.slice('scores'.length).replace(/^[:=\s]+/, '');
                    let drive = 0;
                    let relation = 0;
                    for (const pair of body.split(/[,;\s]+/)) {
                        const m = pair.match(/^([a-z_]+)=(-?\d*\.?\d+)$/);
                        if (m && m[1] === 'drive')
                            drive = Number(m[2]);
                        if (m && m[1] === 'relation')
                            relation = Number(m[2]);
                    }
                    const sc = actionScores(st.goals, st.p, drive, relation);
                    return JSON.stringify({ scores: sc, pick: pickAction(sc) }, null, 2);
                }
                return 'unknown command: ' + cmd;
            },
        });
    }
    catch (e) {
        ctx.logger?.debug?.('[companion-state] commands registration skipped: %s', String(e));
    }
    const buildInfo = readBuildInfo();
    ctx.logger?.info?.('[companion-state] active — state file: %s | build=%s', statePath(agent), buildInfo);
    // ★ 每次 DSH 调用都是新进程；只有 build 变化时才落一行，方便核对跑的是最新产物
    try {
        const bf = path.join(homeDir(), 'state', '_plugin_build.txt');
        let prev = '';
        try {
            prev = fs.readFileSync(bf, 'utf8');
        }
        catch { /* first run */ }
        if (!prev.split('\n').some((l) => l.startsWith(buildInfo + ' '))) {
            fs.appendFileSync(bf, `${buildInfo} at=${new Date().toISOString()}\n`, 'utf8');
        }
    }
    catch { /* ignore */ }
}
export { GOAL_KEYS, goalsAsDict, pAsDict, distanceFromDefault, goalsToWords, computeDeltaP, applyDelta, computeDeltaPMatrix, applyPDelta, actionScores, pickAction, newOutcome, };
