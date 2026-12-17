// Firestore パス解決ユーティリティ。
//
// 世帯に参加しているときは households/{id} 配下を、していなければ
// 個人の users/{uid} 配下を指す。呼び出し側（firestore-data.js・
// budget-view.js など）は dbBase() を呼ぶたびに今の状態を取るだけで、
// 世帯への参加・脱退に合わせて向け先を変える処理をそれぞれで持たない。

let _uid = null;
let _householdId = null;

export function dbSetUser(uid) { _uid = uid; }

// 世帯に参加していなければ null を渡す（個人パスに戻る）。
export function dbSetHousehold(householdId) { _householdId = householdId || null; }

export function dbBase() {
  if (_householdId) return ["households", _householdId];
  return ["users", _uid];
}
