// 관심종목 저장 칸 (2026-12-31 사용자 확정): 종목코드 → {code, date, px, why, at}. 저장소(깃허브)가 공개라 여기에 따로 둔다.
// 바깥 주소가 없고 Balance Lab 화면의 /api/fav 만 부른다(로그인 잠금 안). 주문 기능 없음, 키 없음.
const MAX = 300;
export class FavStore {
  constructor(state) { this.s = state.storage; }
  async items() { return [...(await this.s.list({ prefix: "f:" })).values()]; }
  async fetch(request) {
    if (request.method === "POST") {
      const { op, item } = await request.json(), key = "f:" + item.code;
      if (op === "del") await this.s.delete(key);
      else if (op === "put") {
        if (!(await this.s.get(key)) && (await this.items()).length >= MAX) return Response.json({ error: "full" }, { status: 409 });
        await this.s.put(key, item);
      }
    }
    return Response.json({ items: await this.items() });
  }
}
export default { fetch() { return new Response("not found", { status: 404 }); } };
