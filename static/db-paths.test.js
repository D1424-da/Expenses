// db-paths.js のテスト — 個人モード・世帯モードのパス解決。
import { describe, it, expect, beforeEach } from "vitest";
import { dbSetUser, dbSetHousehold, dbBase } from "./db-paths.js";

beforeEach(() => {
  dbSetUser(null);
  dbSetHousehold(null);
});

describe("dbBase", () => {
  it("returns users path for given uid", () => {
    dbSetUser("user-123");
    expect(dbBase()).toEqual(["users", "user-123"]);
  });

  it("returns users path after uid change", () => {
    dbSetUser("user-123");
    dbSetUser("user-456");
    expect(dbBase()).toEqual(["users", "user-456"]);
  });

  it("returns households path when a household is set", () => {
    dbSetUser("user-123");
    dbSetHousehold("hh1");
    expect(dbBase()).toEqual(["households", "hh1"]);
  });

  it("falls back to users path after household is cleared", () => {
    dbSetUser("user-123");
    dbSetHousehold("hh1");
    dbSetHousehold(null);
    expect(dbBase()).toEqual(["users", "user-123"]);
  });

  it("treats empty string householdId as no household", () => {
    dbSetUser("user-123");
    dbSetHousehold("");
    expect(dbBase()).toEqual(["users", "user-123"]);
  });
});
