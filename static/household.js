// 夫婦世帯の共有 — アカウントモーダル内のUIとバックエンド呼び出し。
//
// データの実体（expenses・mealPlans・savedRecipes 等）の向け先切り替えは
// db-paths.js の dbSetHousehold() が担う。このファイルは「今の世帯の状態を
// 取得し、画面に出し、作成・招待・参加・脱退・除名の操作を叩く」までが責務。
//
// 世帯の読み書きは Firestore ルールで client 側を常に拒否しているため
// （app/household.py 参照）、ここでは api-client.js 経由で
// /api/household/* を呼ぶだけで、Firestore へ直接アクセスしない。
import { apiJson } from "./api-client.js";
import { $ } from "./dom-utils.js";
import { showToast, showSuccess, showError } from "./ui-feedback.js";
import { dbSetHousehold } from "./db-paths.js";
import { log, logErr } from "./log.js";

let _getUser = null;
let _getIsPremium = null;
let _status = null; // 直近取得した { household: {...} | null }

async function _token() {
  const user = _getUser?.();
  if (!user) throw new Error("ログインしてください。");
  return user.getIdToken();
}

// household.py の HTTPException.detail は利用者向けの日本語で返ってくるので、
// ui-feedback.js の toUserMessage（Firebase/fetch の内部エラー翻訳用）を
// 通さずそのまま出す。fetch 自体が落ちた場合（オフライン等）だけ
// showError に任せる。
function _showApiError(err, fallback) {
  if (err instanceof TypeError) { showError(err, fallback); return; }
  showToast(err.message || fallback, "error");
}

/** 自分の世帯の状態を取得する。参加していなければ household: null。 */
export async function fetchHouseholdStatus() {
  try {
    const token = await _token();
    _status = await apiJson("/api/household/status", { token });
  } catch (err) {
    logErr("世帯状態の取得に失敗:", err.message);
    _status = { household: null };
  }
  return _status;
}

/** 現在参加している世帯のID。未参加なら null。 */
export function currentHouseholdId() {
  return _status?.household?.householdId ?? null;
}

async function _createHousehold() {
  if (!_getIsPremium?.()) {
    showToast("世帯を作成できるのはプレミアム会員のみです。", "error");
    return;
  }
  try {
    const token = await _token();
    await apiJson("/api/household/create", { token, method: "POST" });
    showSuccess("世帯を作成しました。");
    await _refresh();
  } catch (err) {
    _showApiError(err, "世帯の作成に失敗しました。");
  }
}

async function _invite() {
  try {
    const token = await _token();
    const { code, expiresAt } = await apiJson("/api/household/invite", { token, method: "POST" });
    _renderInviteCode(code, expiresAt);
  } catch (err) {
    _showApiError(err, "招待コードの発行に失敗しました。");
  }
}

async function _join() {
  const input = $("household-join-input");
  const code = (input?.value || "").trim();
  if (!code) { showToast("招待コードを入力してください。", "error"); return; }
  try {
    const token = await _token();
    await apiJson("/api/household/join", { token, method: "POST", body: { code } });
    if (input) input.value = "";
    showSuccess("世帯に参加しました。");
    await _refresh();
  } catch (err) {
    _showApiError(err, "世帯への参加に失敗しました。");
  }
}

async function _leave() {
  try {
    const token = await _token();
    await apiJson("/api/household/leave", { token, method: "POST" });
    showSuccess("世帯から脱退しました。");
    await _refresh();
  } catch (err) {
    _showApiError(err, "脱退に失敗しました。");
  }
}

async function _removeMember(targetUid) {
  try {
    const token = await _token();
    await apiJson("/api/household/remove", { token, method: "POST", body: { target_uid: targetUid } });
    showSuccess("パートナーを世帯から外しました。");
    await _refresh();
  } catch (err) {
    _showApiError(err, "除去に失敗しました。");
  }
}

function _renderInviteCode(code, expiresAt) {
  const wrap = $("household-invite-code-wrap");
  const codeEl = $("household-invite-code");
  const expiryEl = $("household-invite-expiry");
  if (!wrap || !codeEl || !expiryEl) return;
  wrap.hidden = false;
  codeEl.textContent = code;
  const hours = Math.max(1, Math.round((expiresAt - Date.now() / 1000) / 3600));
  expiryEl.textContent = `あと約${hours}時間で失効します。`;
}

/**
 * 現在の状態をもとに3つの箱（未参加／オーナー／パートナー）を出し分ける。
 *
 * 要素の有無を必ず確認してから触ること。ここで例外を投げると、
 * 呼び出し元の _refresh() → refreshHouseholdView() は try/catch が無いため
 * setupApp() まで伝播し、ログイン処理そのものが止まる
 * （デプロイ直後、SW や HTTP キャッシュが古い login.html を返している端末では
 * この世帯UIの要素がまだ存在せず、実際にこの事故が起きた）。
 */
function _render() {
  const household = _status?.household ?? null;
  const uid = _getUser?.()?.uid;

  const noneEl   = $("household-none");
  const ownerEl  = $("household-owner");
  const memberEl = $("household-member");
  if (!noneEl || !ownerEl || !memberEl) {
    logErr("世帯UIのDOM要素が見つからない（キャッシュが古い可能性）。描画をスキップします。");
    return;
  }
  noneEl.hidden   = !!household;
  ownerEl.hidden  = !household || !household.isOwner;
  memberEl.hidden = !household || household.isOwner;

  if (!household) return;

  if (household.isOwner) {
    const membersEl = $("household-members");
    if (!membersEl) return;
    membersEl.innerHTML = "";
    const members = Array.isArray(household.members) ? household.members : [];
    for (const memberUid of members) {
      if (memberUid === uid) continue;
      const row = document.createElement("div");
      row.className = "household-member-row";
      const label = document.createElement("span");
      label.textContent = `パートナー（${memberUid.slice(0, 8)}…）`;
      const removeBtn = document.createElement("button");
      removeBtn.type = "button";
      removeBtn.className = "household-remove-btn";
      removeBtn.textContent = "外す";
      removeBtn.onclick = () => _removeMember(memberUid);
      row.append(label, removeBtn);
      membersEl.appendChild(row);
    }
    if (members.length <= 1) {
      membersEl.innerHTML = '<p class="household-empty">まだパートナーがいません。招待コードを発行してください。</p>';
    }
    const inviteWrap = $("household-invite-code-wrap");
    if (inviteWrap) inviteWrap.hidden = true;
  }
}

async function _refresh() {
  await fetchHouseholdStatus();
  dbSetHousehold(currentHouseholdId());
  try {
    _render();
  } catch (err) {
    // 描画の失敗でログインそのものを止めないための最後の砦。
    // dbSetHousehold は既に済んでいるのでデータの向け先は正しい。
    logErr("世帯UIの描画に失敗:", err.message);
  }
}

/**
 * アカウントモーダルの世帯セクションを結線する。
 * db-paths.js への反映（dbSetHousehold）もここで行うため、
 * 呼び出し側は結果（{household}）を待ってから他の Firestore 購読を
 * 始めること（households/{id} へ切り替わる前に users/{uid} を
 * 読みに行くと、世帯参加直後の1回だけ古いデータを見ることになる）。
 */
export async function initHousehold({ getUser, getIsPremium }) {
  _getUser = getUser;
  _getIsPremium = getIsPremium;

  // 要素が無い（キャッシュが古いなど）場合は世帯UIの結線だけ諦める。
  // ここで例外を投げると setupApp() 全体が止まり、ログインできなくなる。
  const createBtn = $("household-create-btn");
  const joinBtn   = $("household-join-btn");
  const joinInput = $("household-join-input");
  const inviteBtn = $("household-invite-btn");
  const leaveBtn  = $("household-leave-btn");
  if (!createBtn || !joinBtn || !joinInput || !inviteBtn || !leaveBtn) {
    logErr("世帯UIのDOM要素が見つからない（キャッシュが古い可能性）。結線をスキップします。");
    return;
  }

  createBtn.onclick = _createHousehold;
  joinBtn.onclick   = _join;
  joinInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); _join(); }
  });
  inviteBtn.onclick = _invite;
  leaveBtn.onclick  = () => {
    if (confirm("世帯から脱退しますか？ 以後は個人の家計簿に戻ります。")) _leave();
  };
}

/**
 * 世帯の状態を取得し直し、db-paths.js へ反映して画面を更新する。
 * ログイン直後（他の Firestore 購読を始める前）と、アカウントモーダルを
 * 開いたとき（他端末での変更を拾うため）の両方で呼ぶ。
 */
export async function refreshHouseholdView() {
  await _refresh();
  log("世帯の状態:", _status?.household ? "参加中" : "未参加");
}
