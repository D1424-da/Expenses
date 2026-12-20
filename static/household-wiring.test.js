// household.js の結線の検証。
//
// DOM・Firebase 初期化に依存するため（$ は document.getElementById を
// 直接呼ぶ）、app-wiring.test.js と同じ方針でソースを静的に検査する。
import { describe, it, expect } from "vitest";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const here = dirname(fileURLToPath(import.meta.url));
const src = readFileSync(join(here, "household.js"), "utf8");
const html = readFileSync(join(here, "login.html"), "utf8");

describe("household.js が参照するDOM要素", () => {
  it("login.html に全てのidが存在する", () => {
    const ids = [...src.matchAll(/\$\("(household-[a-z-]+)"\)/g)].map((m) => m[1]);
    expect(ids.length).toBeGreaterThan(0);
    for (const id of new Set(ids)) {
      expect(html, `id="${id}" が login.html に無い`).toContain(`id="${id}"`);
    }
  });
});

describe("household.js の結線", () => {
  it("3つのボタンと招待コード入力のEnterキーを結線している", () => {
    // DOM要素の有無を確認してから結線するため、$("...") への直接代入ではなく
    // 変数（createBtn 等）経由になっている（要素が無いときに例外で
    // ログインを止めないための防御。下の「結線をスキップします」参照）。
    const initFn = src.slice(src.indexOf("export async function initHousehold"));
    expect(initFn).toMatch(/createBtn\.onclick\s*=\s*_createHousehold/);
    expect(initFn).toMatch(/joinBtn\.onclick\s*=\s*_join/);
    expect(initFn).toMatch(/inviteBtn\.onclick\s*=\s*_invite/);
    expect(initFn).toMatch(/leaveBtn\.onclick\s*=/);
    expect(initFn).toMatch(/joinInput\.addEventListener\("keydown"/);
    expect(initFn, "要素欠落時に結線をスキップするガードが無い").toMatch(/結線をスキップします/);
  });

  it("脱退ボタンは confirm() を経由する（押し間違いで即脱退しない）", () => {
    expect(src).toMatch(/confirm\(.*脱退/);
  });

  it("refreshHouseholdView は dbSetHousehold に反映してから描画する", () => {
    // 他の Firestore 購読より先に向け先を確定させる、という app.js 側の
    // 前提が崩れていないかを、_refresh の内部順序で確認する。
    const refreshFn = src.slice(src.indexOf("async function _refresh"));
    const dbSetIdx = refreshFn.indexOf("dbSetHousehold(");
    const renderIdx = refreshFn.indexOf("_render()");
    expect(dbSetIdx).toBeGreaterThan(-1);
    expect(renderIdx).toBeGreaterThan(dbSetIdx);
  });

  it("APIエラーは toUserMessage を経由せず detail をそのまま出す", () => {
    // app/household.py の HTTPException.detail は既に利用者向けの日本語。
    // showError() 経由にすると toUserMessage() の一般文言に潰されてしまう。
    expect(src).toMatch(/showToast\(err\.message \|\| fallback, "error"\)/);
  });

  it("_render は必須DOM要素が無ければ例外を投げずに抜ける", () => {
    // キャッシュが古い端末で household-none 等が存在しない場合に
    // ここで投げると、呼び出し元を伝ってログイン処理自体が止まる。
    const renderFn = src.slice(src.indexOf("function _render("), src.indexOf("async function _refresh"));
    expect(renderFn).toMatch(/if \(!noneEl \|\| !ownerEl \|\| !memberEl\) \{/);
    expect(renderFn).toMatch(/return;/);
  });

  it("_refresh は _render の例外を握りつぶす（最後の砦）", () => {
    const refreshFn = src.slice(src.indexOf("async function _refresh"), src.indexOf("export async function initHousehold"));
    expect(refreshFn).toMatch(/try \{\s*_render\(\);\s*\} catch/);
  });

  it("作成ボタンはプレミアム会員でなければAPIを呼ばない", () => {
    const createFn = src.slice(
      src.indexOf("async function _createHousehold"),
      src.indexOf("async function _invite")
    );
    expect(createFn).toMatch(/_getIsPremium\?\.\(\)/);
    expect(createFn).toMatch(/return;/);
  });
});
