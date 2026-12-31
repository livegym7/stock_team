// 관심종목 읽기·담기·빼기 (2026-12-31 사용자 확정). 저장 = cloudflare/fav-store (깃허브 저장소가 공개라 거기에 두지 않음).
// Cloudflare Access 로그인 잠금 안에서만 쓴다: 로그인 표시가 없는 요청은 거절. 주문 기능 없음, 키 없음, Claude 토큰 0.
// GET /api/fav → {items:[{code,name,date,px,why,at}]} · POST {op:"put"|"del", item:{code,…}} → 바뀐 뒤 목록
const H = { "cache-control": "no-store" }, bad = (error, status) => Response.json({ error }, { status, headers: H });
export async function onRequest({ request, env }) {
  if (!request.headers.get("Cf-Access-Jwt-Assertion")) return bad("login", 401);
  if (!env.FAV) return bad("no store", 503);
  const box = env.FAV.get(env.FAV.idFromName("main"));
  let init;
  if (request.method === "POST") {
    if (!(request.headers.get("content-type") || "").startsWith("application/json")) return bad("type", 415);   // 다른 사이트가 몰래 보내는 요청 막기
    let b; try { b = await request.json(); } catch { return bad("json", 400); }
    const x = (b && b.item) || {};
    if (!["put", "del"].includes(b && b.op) || !/^[0-9A-Z]{6}$/.test(x.code || "")) return bad("item", 400);
    if (b.op === "put" && !/^\d{8}$/.test(x.date || "")) return bad("item", 400);
    const item = { code: x.code, name: String(x.name || "").slice(0, 40), date: x.date, px: Number(x.px) > 0 ? Number(x.px) : null, why: String(x.why || "").trim().slice(0, 200), at: Number(x.at) || Date.now() };
    init = { method: "POST", body: JSON.stringify({ op: b.op, item }) };
  } else if (request.method !== "GET") return bad("method", 405);
  const r = await box.fetch("https://fav/", init);
  return new Response(r.body, { status: r.status, headers: { ...H, "content-type": "application/json" } });
}
