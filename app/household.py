"""夫婦世帯の共有機能。

課金は「世帯で1契約」: オーナー（Stripe の契約を持つ人）が招待コードを発行し、
パートナーがそれを使って世帯に加わる。パートナーは自分の契約を持たず、
households/{id} 配下のデータに対する読み書き権限だけを得る——
firestore.rules の householdIsPremium() がオーナーの契約を見て判定する。

## なぜ households コレクションをクライアントから直接書かせないか

「招待コードが正しいときだけ members に自分を追加できる」という条件分岐を
Firestore ルールだけで安全に書くのは難しい。クライアントに households/{id} への
書き込みを許すと、招待コードの検証をすり抜けて他人の世帯に自分のUIDを
勝手に追加できてしまう（＝他人の家計簿が読み書きできてしまう、このアプリで
最も避けたい失敗）。そのため households コレクションは firestore.rules で
読み取り専用にし、作成・参加・脱退はすべて Admin SDK（このファイル）を
経由させる。

## データの形

  households/{householdId}
    ownerUid: string            # 契約者のUID
    members: [uid, ...]         # オーナーを含む。最大 HOUSEHOLD_MAX_MEMBERS 人
    createdAt
    inviteCode: string | null   # 発行中の招待コード。使われると null に戻る
    inviteCodeExpiresAt: number | null  # Unix秒

  users/{uid}/settings/household
    householdId: string         # 世帯に参加しているときだけ存在する

既存の users/{uid}/expenses などの「1人用」パスは変更しない。世帯に参加した
人がどちらのパスを読み書きするかは、このファイルの責務ではなくフロント側の
判断（households/{id}/expenses に向け先を切り替える）に委ねる。
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import string
import threading
import time

from fastapi import HTTPException

from app.stripe_billing import _get_firestore, is_premium

logger = logging.getLogger("uvicorn.error")

# 夫婦共有なので2人まで。家族共有へ広げる場合はここを変える
# （firestore.rules 側の上限チェックは無いため、両方直すこと）。
HOUSEHOLD_MAX_MEMBERS = 2

INVITE_CODE_TTL_SEC = 24 * 60 * 60  # 24時間
# 紛らわしい文字（0/O, 1/I）を除いた英数字。口頭やメモで伝える前提のため。
_INVITE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
INVITE_CODE_LENGTH = 8


def _generate_invite_code() -> str:
    return "".join(secrets.choice(_INVITE_ALPHABET) for _ in range(INVITE_CODE_LENGTH))


# 参加コードの試行回数制限。8桁・33文字種（33^8 通り）は十分広いが、
# 招待コードの意味が薄れない程度に絞る（招待コード機能の BETA_CODES と同じ考え方）。
JOIN_MAX_ATTEMPTS = 10
JOIN_ATTEMPT_WINDOW_SEC = 3600

_join_attempts: dict[str, list[float]] = {}
_join_attempts_lock = threading.Lock()


def _check_join_attempts(uid: str) -> None:
    now = time.time()
    cutoff = now - JOIN_ATTEMPT_WINDOW_SEC
    with _join_attempts_lock:
        for key in [k for k, v in _join_attempts.items() if not v or v[-1] < cutoff]:
            del _join_attempts[key]
        attempts = [t for t in _join_attempts.get(uid, []) if t >= cutoff]
        if len(attempts) >= JOIN_MAX_ATTEMPTS:
            logger.warning("世帯参加コードの試行回数超過: uid=%s", uid)
            raise HTTPException(429, "試行回数の上限に達しました。しばらく待ってからお試しください。")
        attempts.append(now)
        _join_attempts[uid] = attempts


def _user_household_ref(db, uid: str):
    return db.collection("users").document(uid).collection("settings").document("household")


def _get_user_household_id(db, uid: str) -> str | None:
    snap = _user_household_ref(db, uid).get()
    if not snap.exists:
        return None
    return (snap.to_dict() or {}).get("householdId")


def _require_premium(uid: str) -> None:
    db = _get_firestore()
    sub_snap = (
        db.collection("users").document(uid).collection("settings").document("subscription").get()
    )
    sub = sub_snap.to_dict() if sub_snap.exists else None
    if not is_premium(sub):
        raise HTTPException(403, "プレミアム会員のみ世帯を作成できます。")


def _create_household_sync(uid: str) -> dict:
    """世帯を作る。本人がプレミアムであることを要求する
    （無料会員が、人を招待するための器だけをタダで作れないようにする）。
    """
    db = _get_firestore()
    if _get_user_household_id(db, uid):
        raise HTTPException(400, "すでに世帯に参加しています。")
    _require_premium(uid)

    from firebase_admin import firestore as admin_fs

    ref = db.collection("households").document()
    ref.set({
        "ownerUid": uid,
        "members": [uid],
        "createdAt": admin_fs.SERVER_TIMESTAMP,
        "inviteCode": None,
        "inviteCodeExpiresAt": None,
    })
    _user_household_ref(db, uid).set({"householdId": ref.id})
    logger.info("世帯を作成: householdId=%s uid=%s", ref.id, uid)
    return {"householdId": ref.id}


def _invite_sync(uid: str) -> dict:
    """招待コードを発行する。オーナーのみ。発行のたびに前のコードは無効になる
    （同時に有効なコードは常に1つ）。
    """
    db = _get_firestore()
    household_id = _get_user_household_id(db, uid)
    if not household_id:
        raise HTTPException(400, "世帯を作成してから招待してください。")
    ref = db.collection("households").document(household_id)
    snap = ref.get()
    if not snap.exists:
        raise HTTPException(404, "世帯が見つかりません。")
    data = snap.to_dict() or {}
    if data.get("ownerUid") != uid:
        raise HTTPException(403, "招待できるのは契約者のみです。")
    if len(data.get("members", [])) >= HOUSEHOLD_MAX_MEMBERS:
        raise HTTPException(400, "すでに上限人数に達しています。")

    code = _generate_invite_code()
    expires_at = time.time() + INVITE_CODE_TTL_SEC
    ref.update({"inviteCode": code, "inviteCodeExpiresAt": expires_at})
    logger.info("招待コードを発行: householdId=%s", household_id)
    return {"code": code, "expiresAt": expires_at}


def _join_sync(uid: str, code: str) -> dict:
    """招待コードで世帯に加わる。"""
    _check_join_attempts(uid)
    db = _get_firestore()
    if _get_user_household_id(db, uid):
        raise HTTPException(400, "すでに世帯に参加しています。")

    code = (code or "").strip().upper()
    if not code:
        raise HTTPException(400, "無効なコードです。")

    # コードから世帯を特定する。同時に有効なコードは「世帯数」件しか無く
    # 規模が小さいため、このクエリは許容する。
    matches = list(
        db.collection("households").where("inviteCode", "==", code).limit(2).stream()
    )
    if len(matches) != 1:
        raise HTTPException(400, "無効なコードです。")
    doc_snap = matches[0]
    doc_ref = doc_snap.reference
    data = doc_snap.to_dict() or {}

    expires_at = data.get("inviteCodeExpiresAt")
    if not expires_at or expires_at < time.time():
        raise HTTPException(400, "コードの有効期限が切れています。")
    members = data.get("members", [])
    if uid in members:
        raise HTTPException(400, "すでに参加しています。")
    if len(members) >= HOUSEHOLD_MAX_MEMBERS:
        raise HTTPException(400, "すでに上限人数に達しています。")

    doc_ref.update({
        "members": members + [uid],
        "inviteCode": None,
        "inviteCodeExpiresAt": None,
    })
    _user_household_ref(db, uid).set({"householdId": doc_ref.id})
    logger.info("世帯に参加: householdId=%s uid=%s", doc_ref.id, uid)
    return {"householdId": doc_ref.id}


def _leave_sync(uid: str) -> dict:
    """世帯から抜ける。オーナー（契約者）は脱退できない
    （脱退を許すと members が空になり、本人も含め誰も読めなくなる）。
    パートナーを外したいときはオーナーが remove_member を使う。
    """
    db = _get_firestore()
    household_id = _get_user_household_id(db, uid)
    if not household_id:
        raise HTTPException(400, "世帯に参加していません。")
    ref = db.collection("households").document(household_id)
    snap = ref.get()
    if not snap.exists:
        # 世帯ドキュメントが無い状態で参照だけ残っていた（事故 or 手動削除）。
        # 整合を戻すためポインタだけ消す。
        _user_household_ref(db, uid).delete()
        return {"ok": True}
    data = snap.to_dict() or {}
    if data.get("ownerUid") == uid:
        raise HTTPException(400, "契約者は脱退できません。パートナーを外すには remove を使ってください。")
    members = [m for m in data.get("members", []) if m != uid]
    ref.update({"members": members})
    _user_household_ref(db, uid).delete()
    logger.info("世帯から脱退: householdId=%s uid=%s", household_id, uid)
    return {"ok": True}


def _remove_member_sync(uid: str, target_uid: str) -> dict:
    """オーナーがパートナーを世帯から外す。"""
    db = _get_firestore()
    household_id = _get_user_household_id(db, uid)
    if not household_id:
        raise HTTPException(400, "世帯に参加していません。")
    ref = db.collection("households").document(household_id)
    snap = ref.get()
    data = snap.to_dict() if snap.exists else {}
    if data.get("ownerUid") != uid:
        raise HTTPException(403, "外せるのは契約者のみです。")
    if target_uid == uid:
        raise HTTPException(400, "自分自身は外せません。脱退ではなく解約の手続きをしてください。")
    members = [m for m in data.get("members", []) if m != target_uid]
    ref.update({"members": members})
    _user_household_ref(db, target_uid).delete()
    logger.info("世帯からメンバーを除去: householdId=%s target=%s by=%s", household_id, target_uid, uid)
    return {"ok": True}


def _status_sync(uid: str) -> dict:
    """自分の世帯の状態。参加していなければ household: None。"""
    db = _get_firestore()
    household_id = _get_user_household_id(db, uid)
    if not household_id:
        return {"household": None}
    snap = db.collection("households").document(household_id).get()
    if not snap.exists:
        return {"household": None}
    data = snap.to_dict() or {}
    expires_at = data.get("inviteCodeExpiresAt")
    return {
        "household": {
            "householdId": household_id,
            "ownerUid": data.get("ownerUid"),
            "members": data.get("members", []),
            "isOwner": data.get("ownerUid") == uid,
            "hasActiveInvite": bool(data.get("inviteCode") and expires_at and expires_at > time.time()),
        }
    }


async def create_household(uid: str) -> dict:
    return await asyncio.to_thread(_create_household_sync, uid)


async def invite(uid: str) -> dict:
    return await asyncio.to_thread(_invite_sync, uid)


async def join(uid: str, code: str) -> dict:
    return await asyncio.to_thread(_join_sync, uid, code)


async def leave(uid: str) -> dict:
    return await asyncio.to_thread(_leave_sync, uid)


async def remove_member(uid: str, target_uid: str) -> dict:
    return await asyncio.to_thread(_remove_member_sync, uid, target_uid)


async def status(uid: str) -> dict:
    return await asyncio.to_thread(_status_sync, uid)
