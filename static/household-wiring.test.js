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
    expect(src).toMatch(/household-create-btn"\)\.onclick\s*=\s*_createHousehold/);
    expect(src).toMatch(/household-join-btn"\)\.onclick\s*=\s*_join/);
    expect(src).toMatch(/household-invite-btn"\)\.onclick\s*=\s*_invite/);
    expect(src).toMatch(/household-leave-btn"\)\.onclick/);
    expect(src).toMatch(/household-join-input"\)\.addEventListener\("keydown"/);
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

  it("作成ボタンはプレミアム会員でなければAPIを呼ばない", () => {
    const createFn = src.slice(
      src.indexOf("async function _createHousehold"),
      src.indexOf("async function _invite")
    );
    expect(createFn).toMatch(/_getIsPremium\?\.\(\)/);
    expect(createFn).toMatch(/return;/);
  });
});
