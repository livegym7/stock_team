// Balance Lab 보유 종목 위젯 (보기 전용). 보유 목록 = 저장소의 config/positions.toml, 오늘 산 수량 = data/trades/trades.jsonl, 가격 = 야후 파이낸스(정규장, 약 20분 지연. 네이버 주소는 위젯에서 쓸 수 없음).
const REPO = "https://raw.githubusercontent.com/livegym7/stock_team/main/";
const QUOTE = "https://query1.finance.yahoo.com/v8/finance/spark?interval=1d&range=";
const INDEX = [["^KS11", "코스피"], ["^KQ11", "코스닥"], ["NQ=F", "나스닥 선물"]];
const COST = 0.0023;   // 세금+수수료: 산 순간부터 평가손익에서 뺌 (config/account.toml cost_rate와 같게)
const UP = { light: "#CF3322", dark: "#FF8578" }, DOWN = { light: "#1F5BD0", dark: "#86AEFF" };
const FULL = { maxWidth: "infinity", maxHeight: "infinity" }, WIDE = { maxWidth: "infinity" }, LEFT = { ...WIDE, frameAlign: "leading" };
const INK = { light: "#1D2330", dark: "#F0F2F6" }, GRAY = { light: "#1D2330B8", dark: "#F0F2F6B8" }, TRACK = { light: "#1D233024", dark: "#F0F2F62E" }, GROUND = { light: "#FFFFFF", dark: "#171A21" };
const settingsOf = ctx => ctx.settings ?? Object.fromEntries(Object.entries(widget.settings).map(([key, s]) => [key, s.default]));

const t = (s, font, weight, o = {}) => Text(String(s), { font, weight, color: INK, lineLimit: 1, ...o });
const tone = v => (v > 0 ? UP : v < 0 ? DOWN : GRAY);
const sign = v => (v > 0 ? "+" : v < 0 ? "−" : "");
const won = v => sign(v) + Math.abs(Math.round(v)).toLocaleString("en-US") + "원";
const pct = (v, k = 1) => { const r = +v.toFixed(k); return sign(r) + Math.abs(r).toFixed(k) + "%"; };
const mult = v => { const r = +v.toFixed(1); return sign(r) + Math.abs(r).toFixed(1) + "R"; };

// [[positions]] 묶음을 읽음
const holdings = text => text.split(/^\s*\[\[positions\]\]\s*$/m).slice(1).map(part => {
  const o = {};
  for (const line of part.split("\n")) {
    if (/^\s*\[/.test(line)) break;
    const m = line.match(/^\s*(\w+)\s*=\s*(?:"([^"]*)"|([\d._]+))/);
    if (m) o[m[1]] = m[2] ?? Number(m[3].replace(/_/g, ""));
  }
  return o;
}).filter(o => o.code && o.qty > 0 && o.avg_price > 0);
// 그날 산 것: 코드 → [수량, 금액]
const boughtOn = (text, day) => {
  const by = {};
  for (const line of text.split("\n")) {
    if (!line.includes(day)) continue;
    try { const x = JSON.parse(line); if (x.type === "buy" && x.date === day && !x.addon) { const b = by[x.code] ?? (by[x.code] = [0, 0]); b[0] += x.qty; b[1] += x.qty * x.price; } } catch { /* 못 읽는 줄은 건너뜀 */ }
  }
  return by;
};
// 지금 들고 있는 것을 처음 산 날: 코드 → 날짜 (다 판 뒤 다시 샀으면 다시 산 날)
const heldSince = text => {
  const held = {}, since = {};
  for (const line of text.split("\n")) {
    try {
      const x = JSON.parse(line);
      if (x.addon || (x.type !== "buy" && x.type !== "sell")) continue;
      if (x.type === "buy" && !(held[x.code] > 0)) since[x.code] = x.date;
      held[x.code] = (held[x.code] ?? 0) + (x.type === "buy" ? x.qty : -x.qty);
    } catch { /* 못 읽는 줄은 건너뜀 */ }
  }
  return since;
};
// 야후 시세 묶음 (한 번에 20개까지)
const quotes = async (range, symbols) => {
  const sets = [];
  for (let i = 0; i < symbols.length; i += 20) sets.push(symbols.slice(i, i + 20).map(encodeURIComponent).join(","));
  return Object.assign({}, ...(await Promise.all(sets.map(async g => { const q = await fetch(QUOTE + range + "&symbols=" + g); if (!q.ok) throw new Error("quotes " + q.status); return q.json(); }))));
};
const both = codes => codes.flatMap(c => [c + ".KS", c + ".KQ"]);   // 코스피·코스닥을 함께 물어 시세가 있는 쪽을 씀
const liveOf = (all, code) => [".KS", ".KQ"].map(k => all[code + k]).find(q => q?.timestamp?.length && q.fulldayPrice > 0 && q.close?.some(v => v > 0));
const moved = q => { const before = q.fulldayPrice - (q.fulldayChange ?? 0); return before > 0 ? (q.fulldayPrice / before - 1) * 100 : 0; };
// 최근 60거래일 [날짜, 종가], 마지막은 지금 가격
const series = (q, day, price) => {
  const days = new Map();
  q.timestamp.forEach((ts, i) => { if (q.close?.[i] > 0) days.set(kst(ts * 1000).slice(0, 10), q.close[i]); });
  days.set(day, price);
  return [...days].sort((a, b) => (a[0] < b[0] ? -1 : 1)).slice(-60);
};
// 종목이 적을 때 빈자리 재료 (2026-12-30 사용자 확정 가+나): 시장 지수
const loadIndex = async () => {
  const symbols = INDEX.map(x => x[0]), [now, past] = await Promise.all([quotes("1d", symbols), quotes("3mo", symbols)]);
  return INDEX.filter(([k]) => now[k]?.fulldayPrice > 0 && now[k].timestamp?.length).map(([k, name]) => ({ name, price: now[k].fulldayPrice, chg: moved(now[k]),
    v: past[k]?.timestamp?.length ? series(past[k], kst(now[k].timestamp.at(-1) * 1000).slice(0, 10), now[k].fulldayPrice).map(d => +d[1].toFixed(2)) : [] }));
};
// 확정 감시 목록에서 종목 조건을 통과하고 아직 기준가 아래인 종목, 가까운 순 (보유 종목은 뺌)
const loadNear = async held => {
  const get = async path => { const q = await fetch(REPO + "data/bus/" + path); if (!q.ok) throw new Error("list " + q.status); return q.json(); };
  const day = String((await get("lines.json")).as_of).replace(/^(\d{4})(\d\d)(\d\d)$/, "$1-$2-$3"), book = await get(day + "/screener.json"), by = new Map();
  for (const x of [...(book.candidates ?? []), ...(book.watch ?? [])]) if (x.gate_pass && x.base?.pivot > 0 && !held.includes(x.code)) by.set(x.code, { code: x.code, name: x.stock, pivot: x.base.pivot, close: x.close });
  const list = [...by.values()].sort((a, b) => a.pivot / a.close - b.pivot / b.close).slice(0, 20), all = list.length ? { ...(await quotes("1d", both(list.slice(0, 10).map(x => x.code)))), ...(list.length > 10 ? await quotes("1d", both(list.slice(10).map(x => x.code))) : {}) } : {};
  return { day, list: list.flatMap(x => { const q = liveOf(all, x.code); return q && q.fulldayPrice <= x.pivot ? [{ code: x.code, name: x.name, price: q.fulldayPrice, chg: moved(q), gap: (x.pivot / q.fulldayPrice - 1) * 100 }] : []; }).sort((a, b) => a.gap - b.gap).slice(0, 6) };
};
const kst = ms => new Date(ms + 9 * 3600000).toISOString();

// 합계와 줄: 전부 저장된 값에서 계산
const sums = ctx => {
  const rows = ctx.state.rows ?? [], add = f => rows.reduce((a, x) => a + f(x), 0);
  const cost = add(x => x.avg * x.qty), pnl = add(x => Math.round((x.price - x.avg) * x.qty) - Math.round(x.avg * x.qty * COST)), day = add(x => Math.round(x.day));
  const list = rows.map(x => ({ ...x, r: x.avg > x.first ? (x.price - x.avg) / (x.avg - x.first) : null, under: x.stop > 0 && x.price <= x.stop })).sort((a, b) => b.chg - a.chg);
  const at = ctx.state.at ?? "", now = kst(ctx.now);
  return { list, pnl, day, rate: cost ? pnl / cost * 100 : 0, under: list.filter(x => x.under).length,
    dayWord: at.slice(0, 10) === now.slice(0, 10) ? "오늘" : at ? +at.slice(5, 7) + "/" + +at.slice(8, 10) : "오늘", clock: at.slice(11, 16),
    fall: add(x => (x.stop > 0 ? Math.min(0, x.stop - x.price) * x.qty : 0)) };
};

const secret = { privacy: true }, digits = { monospacedDigit: true };
const site = (x, ...kids) => Link("https://balance-lab.pages.dev/#s" + x.code, ...kids);
const again = (o = {}) => Button({ action: "refresh", label: "새로고침", ...o }, Icon("arrow-clockwise", { font: 17, color: GRAY, width: 32, height: 32, frameAlign: "trailing", label: "새로고침" }));
const warn = n => HStack({ spacing: 4 }, Icon("warning-circle", { font: 13, style: "fill", color: INK, label: "주의" }), t("손절가 아래 " + n, 11, "semibold"));
// R 막대: 왼쪽 끝 −1R · 세로선 매수가 · 오른쪽 끝 3R
const ruler = (r, w) => {
  const zero = w / 4, at = Math.max(0, Math.min(w, zero + (r ?? 0) * w / 4)), a = Math.min(zero, at), b = Math.max(zero, at);
  return ZStack({ align: "leading", width: w, height: 14, label: r == null ? "R 없음" : "매수가 대비 " + mult(r) },
    Capsule({ fill: TRACK, width: w, height: 8 }),
    r == null ? null : Rectangle({ fill: tone(+r.toFixed(1)), width: Math.max(1, b - a), height: 8, offset: { x: a, y: 0 }, privacy: true }),
    Rectangle({ fill: INK, width: 2, height: 14, offset: { x: zero - 1, y: 0 } }));
};
const change = (x, w, font = 12) => t(pct(x.chg), font, "semibold", { color: tone(x.chg), ...digits, width: w, frameAlign: "trailing" });
const multiple = (x, w) => t(x.r == null ? "–" : mult(x.r), 12, "semibold", { color: tone(x.r == null ? 0 : +x.r.toFixed(1)), ...digits, width: w, frameAlign: "trailing", ...secret });
const nameOf = (x, o = {}) => HStack({ spacing: 3, ...LEFT }, t(x.name, o.font ?? 12, "semibold", { minScale: 0.7 }), x.under ? Icon("warning-circle", { font: 13, style: "fill", color: INK, label: "손절가 아래" }) : null, o.after ?? null);
const tall = (x, h, W) => site(x, HStack({ spacing: 8, height: h, ...WIDE },
  VStack({ align: "leading", spacing: 1, ...LEFT }, nameOf(x), t(x.price.toLocaleString("en-US"), 11, "regular", { color: GRAY, ...digits })), change(x, 50), ruler(x.r, W), multiple(x, 41)));
// 60일 흐름: 사기 전은 회색, 산 뒤는 색 + 매수가와 벌어진 면 (2026-12-30 사용자 확정 A)
const flow = (x, w, h) => {
  const v = x.flow?.v ?? [];
  if (v.length < 2) return HStack({ width: w, height: h }, Spacer());
  const lo = Math.min(...v, x.avg), hi = Math.max(...v, x.avg), Y = p => 0.1 + (hi - p) / (hi - lo || 1) * 0.8, n = v.length, step = 0.94 / 59, X = i => 0.96 - (n - 1 - i) * step, from = x.flow.from;
  const cut = Math.max(0, from), color = tone(x.price - x.avg), mine = from < 0 ? v.map((p, i) => [X(i), Y(p)]) : [[X(cut), Y(x.avg)], ...v.slice(cut + 1).map((p, i) => [X(cut + 1 + i), Y(p)])];
  if (mine.length < 2) mine.push([0.99, Y(x.price)]);
  const path = a => a.map((p, i) => [i ? "L" : "M", +p[0].toFixed(4), +p[1].toFixed(4)]), start = mine[0][0], end = mine[mine.length - 1][0], base = +Y(x.avg).toFixed(4), box = { width: w, height: h };
  return ZStack({ ...box, label: from < 0 ? "60일 흐름" : "60일 흐름, 색은 산 뒤" },
    cut > 0 ? Path({ d: path([...v.slice(0, cut).map((p, i) => [X(i), Y(p)]), mine[0]]), stroke: { light: "#1D233047", dark: "#F0F2F64D" }, lineWidth: 1.3, ...box }) : null,
    Path({ d: [...path(mine), ["L", end, base], ["L", start, base], ["Z"]], fill: { color, opacity: 0.3 }, ...box }),
    Path({ d: [["M", start, base], ["L", end, base]], stroke: { color, opacity: 0.6 }, lineWidth: 0.8, ...box }),
    Path({ d: path(mine), stroke: color, lineWidth: 1.7, lineCap: "round", ...box }));
};
const trend = (x, h) => site(x, HStack({ spacing: 6, height: h, ...WIDE },
  VStack({ align: "leading", spacing: 1, ...LEFT }, nameOf(x), t(x.price.toLocaleString("en-US"), 11, "regular", { color: GRAY, ...digits })), flow(x, 74, Math.min(44, h - 6)), change(x, 50), multiple(x, 41)));
// 빈자리 채우기: 남은 높이에 맞춰 시장 지수 → 기준가에 가까운 종목
const line = () => Rectangle({ fill: TRACK, height: 1, ...WIDE });
const spark = (v, w, h, color) => {
  const lo = Math.min(...v), hi = Math.max(...v), box = { width: w, height: h }, d = v.map((p, i) => [i ? "L" : "M", +(0.02 + i / (v.length - 1) * 0.95).toFixed(4), +(0.08 + (hi - p) / (hi - lo || 1) * 0.84).toFixed(4)]);
  return ZStack({ ...box, label: "60일 흐름" }, Path({ d: [...d, ["L", 0.97, 1], ["L", 0.02, 1], ["Z"]], fill: { color, opacity: 0.14 }, ...box }), Path({ d, stroke: color, lineWidth: 1.5, ...box }));
};
const market = (list, h) => HStack({ align: "top", spacing: 12, height: h, ...WIDE }, list.map(x => VStack({ align: "leading", spacing: 1, ...LEFT }, t(x.name, 11, "regular", { color: GRAY }),
  HStack({ spacing: 4, ...LEFT }, t(Math.round(x.price).toLocaleString("en-US"), 12, "semibold", digits), t(pct(x.chg), 11, "semibold", { color: tone(x.chg), ...digits })), h > 56 && x.v.length > 1 ? spark(x.v, 92, h - 33, tone(x.chg)) : null)));
const nearRow = (x, h) => site(x, HStack({ spacing: 6, height: h, ...WIDE }, t(x.name, 12, "semibold", { ...LEFT, minScale: 0.7 }), t(x.price.toLocaleString("en-US"), 11, "regular", { color: GRAY, ...digits, width: 58, frameAlign: "trailing" }), change(x, 50), t(x.gap.toFixed(1) + "%", 11, "semibold", { ...digits, width: 50, frameAlign: "trailing" })));
const filler = (ctx, room) => {
  const index = ctx.state.index ?? [], near = ctx.state.near ?? { list: [] }, most = near.list.length;
  if (!index.length && !most) return null;
  const split = most > 0 && (room >= 134 || !index.length), top = !index.length ? 0 : !split ? Math.min(room - 8, 110) : room >= 210 ? 72 : 36;
  const rest = split ? room - (top ? top + 8 : 0) : 0, k = Math.min(most, Math.floor((rest - 26) / 32)), gap = () => Spacer({ height: 7 });
  return VStack({ align: "leading", spacing: 0, height: room, ...WIDE }, top ? line() : null, top ? gap() : null, top ? market(index, top) : null,
    k > 0 ? VStack({ spacing: 0, ...WIDE }, line(), gap(), HStack({ height: 18, spacing: 6, ...WIDE }, HStack({ spacing: 5, ...LEFT }, t("기준가에 가까운 종목", 11, "semibold"), t(+near.day.slice(5, 7) + "/" + +near.day.slice(8) + " 목록", 10, "regular", { color: GRAY })), t("남은 폭", 10, "regular", { color: GRAY })),
      near.list.slice(0, k).map(x => nearRow(x, Math.min(40, (rest - 26) / k)))) : null, Spacer({ minLength: 0 }));
};
const head = (s, w, align = "trailing") => t(s, 10, "regular", { color: GRAY, width: w, frameAlign: align });
const half = (x, h) => HStack({ spacing: 2, height: h, ...WIDE }, nameOf(x, { font: 11 }), change(x, 46, 11));

const root = { containerBackground: { linear: [GROUND, GROUND] }, tint: INK, color: INK, lineGap: 2, padding: 4, align: "leading", spacing: 0, ...FULL };
const hero = (ctx, s, font) => settingsOf(ctx).showAmounts
  ? HStack({ align: "baseline", spacing: 8 }, t(won(s.pnl), font, "bold", { color: tone(s.pnl), accentable: true, contentTransition: "numericText", minScale: 0.6, ...secret }), t(pct(s.rate, 2), 12, "semibold", { color: tone(s.rate), fixedSize: true, ...secret }))
  : t(pct(s.rate, 2), font, "bold", { color: tone(s.rate), accentable: true, contentTransition: "numericText", minScale: 0.6, ...secret });
const today = (ctx, s, font = 12) => settingsOf(ctx).showAmounts
  ? HStack({ spacing: 4 }, t(s.dayWord, font, "regular", { color: GRAY }), t(won(s.day), font, "semibold", { color: tone(s.day), minScale: 0.7, ...secret }))
  : t(s.dayWord + " 오름 " + s.list.filter(x => x.chg > 0).length + " · 내림 " + s.list.filter(x => x.chg < 0).length, font, "regular", { color: GRAY });
const basis = s => t(s.dayWord === "오늘" ? s.clock + " 기준" : s.dayWord + " " + s.clock + " 기준", 11, "regular", { color: GRAY });
const empty = ctx => VStack({ ...root, spacing: 8, align: "center" }, Icon("chart-line", { font: 48, style: "duotone", color: INK, fill: UP, label: "보유 종목" }),
  t(ctx.loadError ? "값을 받지 못했습니다" : ctx.state.at === undefined || ctx.state.at === null ? "값을 받는 중" : "보유 종목 없음", 15, "semibold", { minScale: 0.8 }), Button({ action: "refresh" }, t("새로고침", 13, "semibold", { height: 36, padding: { horizontal: 16 }, background: TRACK, clip: "capsule" })));

const top = (ctx, s) => HStack({ align: "top", spacing: 8, height: 56, ...WIDE },
  VStack({ align: "leading", spacing: 2, ...LEFT }, t("보유 " + s.list.length + "종목 평가손익", 12, "regular", { color: GRAY }), hero(ctx, s, 22)),
  VStack({ align: "trailing", spacing: 8 }, today(ctx, s), s.under ? warn(s.under) : basis(s)));
const facts = (ctx, s) => {
  const near = s.list.filter(x => x.stop > 0 && !x.under).sort((a, b) => a.price / a.stop - b.price / b.stop)[0], far = s.list.filter(x => x.r != null).sort((a, b) => b.r - a.r)[0];
  const fact = (k, v, o = {}) => HStack({ spacing: 8, height: 28, ...WIDE }, t(k, 12, "regular", { color: GRAY, ...LEFT }), t(v, 12, "semibold", { minScale: 0.8, ...o }));
  return VStack({ spacing: 0, ...WIDE }, fact("손절가에 가장 가까움", near ? near.name + " " + pct((near.stop / near.price - 1) * 100) : "없음"), fact("3R에 가장 가까움", far ? far.name + " " + mult(far.r) : "없음"),
    settingsOf(ctx).showAmounts ? fact("모두 손절가까지 내리면", won(s.fall), { color: tone(s.fall), ...secret }) : fact("가격 기준", s.dayWord + " " + s.clock));
};

widget = {
  layout: 2,
  settings: { showAmounts: { title: "금액 보기", type: "toggle", default: true } },
  initialState: { rows: [], at: null, market: {}, index: [], near: { day: "", list: [] } },
  refreshMinutes: 15,
  async load(ctx) {
    const res = await fetch(REPO + "config/positions.toml");
    if (!res.ok) throw new Error("positions " + res.status);
    const mine = holdings(await res.text());
    // 빈자리 재료는 5종목 이하일 때만 받고, 못 받으면 지난 값을 그대로 둠
    const extra = Promise.all([mine.length > 5 ? null : loadIndex().then(v => { if (v.length) ctx.state.index = v; }, () => {}), mine.length > 3 ? null : loadNear(mine.map(x => x.code)).then(v => { ctx.state.near = v; }, () => {})]);
    if (!mine.length) { await extra; ctx.state.rows = []; ctx.state.at = kst(ctx.now); return; }
    const [log, all] = await Promise.all([fetch(REPO + "data/trades/trades.jsonl").then(r => (r.ok ? r.text() : ""), () => ""), quotes("1d", both(mine.map(x => x.code))), extra]);
    const kept = ctx.state.market ?? {}, market = {}, by = {};
    for (const x of mine) {
      const live = liveOf(all, x.code) ?? all[kept[x.code]];
      if (live?.fulldayPrice > 0) { by[x.code] = live; market[x.code] = live.symbol; }
    }
    const last = Math.max(0, ...Object.values(by).map(q => q.timestamp?.at(-1) ?? 0)), at = last ? kst(last * 1000) : ctx.state.at ?? kst(ctx.now), bought = boughtOn(log, at.slice(0, 10));
    // 최근 60거래일 종가. 못 받으면 지난번 것을 그대로 둠
    const past = {}, old = Object.fromEntries((ctx.state.rows ?? []).map(x => [x.code, x])), since = heldSince(log), names = Object.values(market);
    try {
      Object.assign(past, await quotes("3mo", names));
    } catch { /* 흐름 그림만 지난 값 */ }
    const flowOf = (code, price) => {
      const q = past[market[code]];
      if (!q?.timestamp?.length) return old[code]?.flow ?? null;
      const list = series(q, at.slice(0, 10), price), day = since[code];
      return { v: list.map(d => d[1]), from: day ? list.findLastIndex(d => d[0] <= day) : -1 };   // from = 산 날의 자리(휴일 기록이면 바로 앞 거래일), 창보다 오래됐으면 -1
    };
    const rows = mine.filter(x => by[x.code]).map(x => {
      const q = by[x.code], price = q.fulldayPrice, before = price - (q.fulldayChange ?? 0), chg = moved(q), b = bought[x.code];
      const fresh = b ? Math.min(b[0], x.qty) : 0, paid = b ? b[1] / b[0] : 0;   // 그날 산 수량은 어제 종가가 아니라 산 가격부터 셈
      return { code: x.code, name: x.name, qty: x.qty, avg: x.avg_price, first: x.initial_stop ?? 0, stop: x.stop ?? 0, price, chg, flow: flowOf(x.code, price), day: (price - before) * (x.qty - fresh) + (price - paid - paid * COST) * fresh };
    });
    if (!rows.length) throw new Error("no quotes");
    ctx.state.rows = rows; ctx.state.at = at; ctx.state.market = market;
  },
  actions: { async refresh(ctx) { await widget.load(ctx); } },
  leftOut: { small: ["refresh"] },
  render(ctx) {
    const s = sums(ctx), f = ctx.family, H = ctx.height, n = s.list.length;
    if (!n) {
      const fill = f === "large" && ctx.state.at && !ctx.loadError ? filler(ctx, H - 40 - 40) : null;
      return fill ? VStack(root, HStack({ height: 32, ...WIDE }, t("보유 종목 없음", 15, "semibold", LEFT), again()), Spacer({ height: 8 }), fill) : empty(ctx);
    }
    if (f === "small") return VStack(root, t("평가손익", 12, "regular", { color: GRAY }),
      t(settingsOf(ctx).showAmounts ? won(s.pnl) : pct(s.rate, 2), 20, "bold", { color: tone(s.pnl), accentable: true, contentTransition: "numericText", minScale: 0.6, height: 25, ...secret }), VStack({ align: "leading", height: 16, ...LEFT }, today(ctx, s)), Spacer({ height: 5 }),
      List({ id: "all", spacing: 0 }, [...s.list].sort((a, b) => b.under - a.under).map(x => site(x, VStack({ align: "leading", spacing: 1, height: 32, ...LEFT }, nameOf(x),
        HStack({ spacing: 6 }, t(pct(x.chg), 11, "semibold", { color: tone(x.chg), ...digits }), t(x.r == null ? "" : mult(x.r), 11, "semibold", { color: tone(x.r == null ? 0 : +x.r.toFixed(1)), ...digits, ...secret })))))));
    if (f === "medium") {
      const pairs = s.list.reduce((a, x, i) => (i % 2 ? a[a.length - 1].push(x) : a.push([x]), a), []), h = (H - 68) / 4;
      return ZStack({ ...root, padding: { leading: 4, trailing: 4, bottom: 4 }, align: "topTrailing" }, List({ id: "all", spacing: 0 },
        Header({ height: 32, padding: { trailing: 32 } }, HStack({ align: "baseline", spacing: 10, ...LEFT }, t(settingsOf(ctx).showAmounts ? won(s.pnl) : pct(s.rate, 2), 17, "bold", { color: tone(s.pnl), minScale: 0.7, ...secret }), n > 8 ? null : today(ctx, s))),
        pairs.map(p => HStack({ spacing: 12, height: h, ...WIDE }, half(p[0], h), p[1] ? half(p[1], h) : HStack({ height: h, ...WIDE }, Spacer())))), again());
    }
    if (f === "extraWide") return ZStack({ ...root, padding: { leading: 4, trailing: 4, bottom: 4 }, align: "topTrailing" }, HStack({ align: "top", spacing: 32, ...FULL },
      VStack({ align: "leading", spacing: 0, ...FULL, padding: { top: 20 } }, t("보유 " + n + "종목 평가손익", 13, "regular", { color: GRAY }), Spacer({ height: 4 }), hero(ctx, s, 34), Spacer({ height: 12 }), today(ctx, s, 13), Spacer({ height: 12 }), s.under ? warn(s.under) : null, Spacer({ minLength: 8 }), facts(ctx, s), HStack({ height: 28 }, basis(s))),
      List({ id: "all", spacing: 0, ...FULL }, Header({ height: 32, padding: { trailing: 32 } }, t("종목", 13, "semibold", LEFT)), s.list.map(x => tall(x, (H - 68) / 6, 60)))), again());
    if (f === "extraLarge") return VStack(root, top(ctx, s), Spacer({ height: 8 }), List({ id: "all", spacing: 0 }, s.list.map(x => tall(x, (H - 40 - 64 - 120 - 26) / 6, 60))), HStack({ height: 36, ...WIDE }, HStack({ ...LEFT }, basis(s)), again()), facts(ctx, s));
    const first = HStack({ spacing: 6, height: n > 8 ? 32 : 20, ...WIDE }, t("평가손익 · " + (s.dayWord === "오늘" ? "" : s.dayWord + " ") + s.clock, 12, "regular", { color: GRAY, ...LEFT }), today(ctx, s), again(n > 8 ? {} : { margin: { vertical: -6 } }));
    // 9종목부터: 넘기기 버튼이 손익 줄 오른쪽에 붙고 7줄씩 넘김 (칸 이름과 '손절가 아래 n'은 뺌, ! 표시는 종목 옆에 그대로)
    if (n > 8) return VStack(root, first, List({ id: "all", spacing: 0 }, Header({ height: 32 }, HStack(LEFT, hero(ctx, s, 22))), s.list.map(x => trend(x, (H - 40 - 70) / 7))));
    const each = n > 2 ? 40 : 44, fill = n <= 5 ? filler(ctx, H - 40 - 62 - n * each) : null;   // 5종목 이하면 남는 자리에 시장 지수·기준가에 가까운 종목
    return VStack(root, first,
      HStack({ spacing: 8, height: 28, ...WIDE }, HStack(LEFT, hero(ctx, s, 22)), s.under ? warn(s.under) : null),
      HStack({ spacing: 6, height: 14, ...WIDE }, t("종목", 10, "regular", { color: GRAY, ...LEFT }), head("60일 흐름", 74, "center"), head(s.dayWord, 50), head("지금", 41)),
      List({ id: "all", spacing: 0 }, s.list.map(x => trend(x, fill ? each : Math.min(60, (H - 40 - 62) / n)))), fill);
  },
  extraWide: ctx => widget.render(ctx),
  lockScreen: {
    circular: ctx => { const s = sums(ctx); return VStack({ spacing: 0 }, Text("평가", { font: 13 }), Text(s.list.length ? pct(s.rate) : "–", { font: 17, weight: "semibold", lineLimit: 1, minScale: 0.6, privacy: true })); },
    rectangular: ctx => { const s = sums(ctx); return VStack({ align: "leading", spacing: 0, maxWidth: "infinity", frameAlign: "leading" },
      Text(s.list.length ? "보유 " + s.list.length + "종목" : "보유 종목", { font: 15, weight: "semibold", lineLimit: 1 }),
      Text(s.list.length ? "평가 " + pct(s.rate, 2) : "값 없음", { font: 15, lineLimit: 1, minScale: 0.7, privacy: true }),
      Text(s.under ? "손절가 아래 " + s.under + "종목" : s.list.length ? "오름 " + s.list.filter(x => x.chg > 0).length + " · 내림 " + s.list.filter(x => x.chg < 0).length : "", { font: 15, lineLimit: 1, minScale: 0.7 })); },
    inline: ctx => { const s = sums(ctx); return Text(s.list.length ? "보유 종목 " + pct(s.rate, 2) : "보유 종목 값 없음", { privacy: true }); },
  },
};
