"""Stripe サブスクリプション管理。

チェックアウトセッション作成と Webhook 処理を担当する。
Firestore への書き込みは Firebase Admin SDK 経由（バックエンドのみ書き込み可能）。

必要な環境変数（Render.com の Environment Variables に設定）:
  STRIPE_SECRET_KEY      : Stripe シークレットキー (sk_live_... / sk_test_...)
  STRIPE_WEBHOOK_SECRET  : Stripe Webhook 署名シークレット (whsec_...)
  STRIPE_PRICE_ID        : 月額プランの Price ID (price_...)
  APP_URL                : フロントエンドの URL（リダイレクト先）
  FIREBASE_SERVICE_ACCOUNT_JSON: Firebase サービスアカウント JSON 文字列
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time

from fastapi import HTTPException

logger = logging.getLogger("uvicorn.error")

STRIPE_SECRET_KEY     = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
STRIPE_PRICE_ID       = os.environ.get("STRIPE_PRICE_ID", "")
APP_URL               = os.environ.get("APP_URL", "https://get-tohon.online")
BETA_CODES            = {c.strip().upper() for c in os.environ.get("BETA_CODES", "").split(",") if c.strip()}

# ---- Firebase Admin SDK -------------------------------------------------------
# startup_firebase_admin() を FastAPI の startup イベントから一度だけ呼ぶこと。
# リクエストごとの遅延初期化は非同期競合（複数リクエストが同時に initialize_app を
# 呼ぼうとする）やマルチワーカー環境での "app already exists" エラーを招く。

_firestore_client = None


def startup_firebase_admin() -> None:
    """アプリ起動時に一度だけ呼ぶ。Firebase Admin SDK を初期化して Firestore クライアントを準備する。"""
    global _firestore_client
    try:
        import firebase_admin
        from firebase_admin import credentials, firestore as admin_fs

        try:
            firebase_admin.get_app()
        except ValueError:
            sa_json = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON")
            if sa_json:
                cred = credentials.Certificate(json.loads(sa_json))
            else:
                cred = credentials.ApplicationDefault()
            firebase_admin.initialize_app(cred)

        _firestore_client = admin_fs.client()
        logger.info("Firebase Admin SDK を初期化しました。")
    except BaseException as exc:  # noqa: BLE001 — pyo3 PanicException は BaseException
        logger.warning("Firebase Admin SDK の初期化に失敗しました（Stripe 機能は無効）: %s", exc)
        # 起動は続行する。実際に Firestore を使う関数内で 503 を返す。


def _get_firestore():
    if _firestore_client is not None:
        return _firestore_client
    raise HTTPException(503, "サブスクリプション機能が設定されていません。")


def is_premium(sub: dict | None) -> bool:
    """プレミアム判定。static/stripe-billing.js の isPremium() と必ず同じ結果になるよう
    そちらの判定式をそのまま移植している。ロジックがずれると、画面ごとに「無料」と
    「課金中」が食い違う。

    ここ（サブスクリプション本体を持つモジュール）を正とし、admin.py・household.py は
    ここから import する。判定式を複数箇所で書き直さないこと。
    """
    if not sub:
        return False
    if sub.get("plan") == "beta" and sub.get("status") == "active":
        return True
    if sub.get("status") != "active":
        return False
    end = sub.get("currentPeriodEnd")
    if isinstance(end, (int, float)) and end > 0 and end < time.time():
        return False
    return True


def _mask_email(email: str | None) -> str:
    """ログ用にメールアドレスを伏せる（本人特定は uid で足りるため）。"""
    if not email or "@" not in email:
        return "(不明)"
    local, _, domain = email.partition("@")
    head = local[0] if local else ""
    return f"{head}***@{domain}"


# ---- Stripe 操作 ------------------------------------------------------------

def _stripe():
    """stripe ライブラリを返す（インポートをここに集中させる）。"""
    try:
        import stripe as _s
        if not STRIPE_SECRET_KEY:
            raise HTTPException(503, "Stripe が設定されていません（STRIPE_SECRET_KEY）。")
        _s.api_key = STRIPE_SECRET_KEY
        return _s
    except ImportError as exc:
        raise HTTPException(503, "Stripe ライブラリが未インストールです。") from exc


def _create_checkout_session_sync(uid: str, email: str) -> str:
    """Stripe Checkout セッションを作成して URL を返す。
    14日間の無料トライアルはカード登録不要の ensure_trial() 側で提供するため、
    ここでは付与しない（Checkoutに進む＝トライアル終了後の本契約）。
    """
    if not STRIPE_PRICE_ID:
        raise HTTPException(503, "Stripe Price ID が未設定です（STRIPE_PRICE_ID）。")
    stripe = _stripe()
    session = stripe.checkout.Session.create(
        payment_method_types=["card"],
        mode="subscription",
        line_items=[{"price": STRIPE_PRICE_ID, "quantity": 1}],
        customer_email=email,
        metadata={"uid": uid},
        subscription_data={"metadata": {"uid": uid}},
        success_url=f"{APP_URL}/app?checkout=success",
        cancel_url=f"{APP_URL}/app?checkout=cancel",
        idempotency_key=f"checkout-{uid}-{int(time.time() // 300)}",
    )
    logger.info("💳 有料登録: Checkout開始 uid=%s email=%s", uid, _mask_email(email))
    return session.url


def _sync_subscription_sync(uid: str, email: str) -> dict:
    """チェックアウト後にサブスクリプション状態を Stripe から取得して Firestore に同期する。"""
    stripe = _stripe()
    customers = stripe.Customer.list(email=email, limit=5)
    for customer in customers.auto_paging_iter():
        subs = stripe.Subscription.list(customer=customer.id, status="all", limit=5)
        for sub in subs.auto_paging_iter():
            if sub.get("metadata", {}).get("uid") == uid:
                _persist_subscription(uid, sub, customer.id)
                return {"status": sub.get("status"), "synced": True}
    return {"status": "not_found", "synced": False}


def _create_portal_session_sync(uid: str) -> str:
    """Stripe カスタマーポータルセッションを作成して URL を返す（解約・領収書確認用）。"""
    stripe = _stripe()
    db = _get_firestore()
    ref = db.collection("users").document(uid).collection("settings").document("subscription")
    snap = ref.get()
    if not snap.exists:
        raise HTTPException(404, "サブスクリプション情報が見つかりません。")
    customer_id = snap.to_dict().get("stripeCustomerId")
    if not customer_id:
        raise HTTPException(404, "Stripe 顧客 ID が見つかりません。")
    session = stripe.billing_portal.Session.create(
        customer=customer_id,
        return_url=f"{APP_URL}/app",
    )
    return session.url


def _verify_webhook_sync(payload: bytes, sig_header: str) -> dict:
    """署名を検証してイベントを返す。ここでは外部通信も書き込みもしない。

    Stripe は Webhook の応答を待ち、10秒を超えるとタイムアウト扱いにして
    再送する。Render の無料プランは15分アクセスが無いとスリープし、
    復帰に30〜60秒かかるため、反映まで終えてから 200 を返す作りだと
    「決済は成立したのに Firestore が更新されない」が起きる。

    そこで検証だけを応答前に行い、反映は _process_event_sync に分けた。
    Stripe 自身も「まず受領を返し、処理は後回しにせよ」と案内している。
    """
    if not STRIPE_WEBHOOK_SECRET:
        raise HTTPException(503, "Webhook シークレットが未設定です（STRIPE_WEBHOOK_SECRET）。")
    stripe = _stripe()
    try:
        return stripe.Webhook.construct_event(payload, sig_header, STRIPE_WEBHOOK_SECRET)
    except stripe.error.SignatureVerificationError as exc:
        raise HTTPException(400, "Webhook 署名の検証に失敗しました。") from exc


def _process_event_sync(event: dict) -> dict:
    """検証済みイベントを Firestore に反映する。応答を返したあとに走る。

    ここで送出した例外は誰も受け取らない（レスポンスは既に返っている）。
    握りつぶすと反映漏れに気づけないので、必ず logger に残すこと。
    """
    stripe = _stripe()
    evt_type = event["type"]
    logger.info("Stripe webhook: %s", evt_type)

    if evt_type == "checkout.session.completed":
        session = event["data"]["object"]
        uid = session.get("metadata", {}).get("uid")
        amount = session.get("amount_total")
        logger.info(
            "🎉 有料登録が成立: uid=%s email=%s 金額=%s%s",
            uid, _mask_email(session.get("customer_email")),
            amount, session.get("currency", ""),
        )
        if uid and session.get("subscription"):
            sub = stripe.Subscription.retrieve(session["subscription"])
            _persist_subscription(uid, sub, session.get("customer"))

    elif evt_type in ("customer.subscription.updated", "customer.subscription.deleted"):
        sub = event["data"]["object"]
        uid = sub.get("metadata", {}).get("uid")
        if evt_type == "customer.subscription.deleted":
            logger.info("👋 解約（サブスクリプション削除）: uid=%s", uid)
        elif sub.get("cancel_at_period_end"):
            logger.info("⚠️ 解約予約（期間終了で停止）: uid=%s status=%s", uid, sub.get("status"))
        else:
            logger.info("🔄 サブスクリプション更新: uid=%s status=%s", uid, sub.get("status"))
        if uid:
            _persist_subscription(uid, sub, sub.get("customer"))

    elif evt_type == "invoice.payment_failed":
        sub_id = event["data"]["object"].get("subscription")
        logger.warning("💥 支払い失敗: subscription=%s", sub_id)
        if sub_id:
            sub = stripe.Subscription.retrieve(sub_id)
            uid = sub.get("metadata", {}).get("uid")
            if uid:
                _persist_subscription(uid, sub, sub.get("customer"))

    return {"received": True}


# 招待コードの試行回数制限。
#
# レート制限は IP あたり10回/分しかなく、1つのIPから1日14,400回試せる。
# 成功すると currentPeriodEnd=9999999999（実質無期限）のプレミアムが付くため、
# コードの桁数によっては総当たりが成立してしまう。
# アカウント単位でも上限を設け、IP を変えても回数を稼げないようにする。
BETA_MAX_ATTEMPTS = 5
BETA_ATTEMPT_WINDOW_SEC = 3600

_beta_attempts: dict[str, list[float]] = {}
_beta_attempts_lock = threading.Lock()


def _check_beta_attempts(uid: str) -> None:
    """uid ごとの試行回数を数え、上限を超えていれば 429 を投げる。"""
    now = time.time()
    cutoff = now - BETA_ATTEMPT_WINDOW_SEC
    with _beta_attempts_lock:
        # 期限切れの uid ごと捨てる（放置するとメモリが増え続ける）
        for key in [k for k, v in _beta_attempts.items() if not v or v[-1] < cutoff]:
            del _beta_attempts[key]
        attempts = [t for t in _beta_attempts.get(uid, []) if t >= cutoff]
        if len(attempts) >= BETA_MAX_ATTEMPTS:
            logger.warning("招待コードの試行回数超過: uid=%s", uid)
            raise HTTPException(429, "試行回数の上限に達しました。しばらく待ってからお試しください。")
        attempts.append(now)
        _beta_attempts[uid] = attempts


def _redeem_beta_code_sync(uid: str, code: str) -> bool:
    """ベータ招待コードを検証し、有効なら無料プレミアムを付与する。"""
    if not BETA_CODES:
        raise HTTPException(503, "招待コード機能が設定されていません（BETA_CODES）。")
    _check_beta_attempts(uid)
    if code.strip().upper() not in BETA_CODES:
        return False
    from firebase_admin import firestore as admin_fs
    db = _get_firestore()
    ref = (
        db.collection("users")
        .document(uid)
        .collection("settings")
        .document("subscription")
    )
    ref.set({
        "status": "active",
        "plan": "beta",
        "currentPeriodEnd": 9999999999,
        "updatedAt": admin_fs.SERVER_TIMESTAMP,
    })
    logger.info("🎟️ ベータコード適用（無料プレミアム付与）: uid=%s", uid)
    return True


TRIAL_PERIOD_DAYS = 14


def _ensure_trial_sync(uid: str) -> dict:
    """初回ログイン時に14日間の無料トライアルを開始する。
    既にサブスクリプション情報がある場合は何もしない（トライアルは1ユーザー1回のみ）。
    トライアル終了後は currentPeriodEnd が過ぎるため、isPremium() 判定により自動的に無料プランへ戻る。
    """
    from firebase_admin import firestore as admin_fs
    db = _get_firestore()
    ref = (
        db.collection("users")
        .document(uid)
        .collection("settings")
        .document("subscription")
    )
    try:
        snap = ref.get()
    except Exception:
        logger.warning("ensure_trial: Firestore get failed, skipping trial start for uid=%s", uid)
        return {"started": False}
    if snap.exists:
        # 2回目以降のログインではここを通る。新規判定のノイズになるので出さない。
        return {"started": False}

    now = int(time.time())
    ref.set({
        "status": "active",
        "plan": "trial",
        "trialStart": now,
        "currentPeriodEnd": now + TRIAL_PERIOD_DAYS * 86400,
        "updatedAt": admin_fs.SERVER_TIMESTAMP,
    })
    logger.info(
        "🎁 無料登録（新規ユーザー）: uid=%s トライアル%d日間を開始",
        uid, TRIAL_PERIOD_DAYS,
    )
    return {"started": True}


def _persist_subscription(uid: str, subscription: dict, customer_id: str | None) -> None:
    """サブスクリプション情報を Firestore の users/{uid}/settings/subscription に書き込む。"""
    from firebase_admin import firestore as admin_fs
    db = _get_firestore()
    status = subscription.get("status", "unknown")
    period_end = subscription.get("current_period_end")  # Unix timestamp
    cancel_at_period_end = bool(subscription.get("cancel_at_period_end", False))

    ref = (
        db.collection("users")
        .document(uid)
        .collection("settings")
        .document("subscription")
    )
    # merge=True: plan:'beta' など既存フィールドを上書きしない
    ref.set({
        "status": status,
        "stripeCustomerId": customer_id,
        "stripeSubscriptionId": subscription.get("id"),
        "currentPeriodEnd": period_end,
        "cancelAtPeriodEnd": cancel_at_period_end,
        "updatedAt": admin_fs.SERVER_TIMESTAMP,
    }, merge=True)
    period_end_str = (
        time.strftime("%Y-%m-%d", time.localtime(period_end)) if period_end else "不明"
    )
    logger.info(
        "📝 課金状態を保存: uid=%s status=%s 有効期限=%s 解約予約=%s",
        uid, status, period_end_str, "あり" if cancel_at_period_end else "なし",
    )


# ── 非同期ラッパ ──────────────────────────────────────────────────────
#
# Stripe SDK も Firebase Admin SDK も同期（ブロッキング）API しか無い。
# それを async def の中で直接呼ぶと、待っているあいだイベントループ全体が
# 止まり、単一ワーカーの Render では /api/health や /api/ocr を含む
# すべてのリクエストが待たされる。
# app/routes/ocr.py・recipe.py と同じく asyncio.to_thread に逃がす。


async def create_checkout_session(uid: str, email: str) -> str:
    """Stripe Checkout セッションを作成して URL を返す。"""
    return await asyncio.to_thread(_create_checkout_session_sync, uid, email)


async def sync_subscription(uid: str, email: str) -> dict:
    """チェックアウト後に Stripe の状態を Firestore へ同期する。"""
    return await asyncio.to_thread(_sync_subscription_sync, uid, email)


async def create_portal_session(uid: str) -> str:
    """Stripe カスタマーポータルの URL を返す（解約・領収書確認用）。"""
    return await asyncio.to_thread(_create_portal_session_sync, uid)


async def verify_webhook(payload: bytes, sig_header: str) -> dict:
    """Stripe Webhook の署名を検証し、イベントを返す（応答前に行う）。"""
    return await asyncio.to_thread(_verify_webhook_sync, payload, sig_header)


async def process_webhook_event(event: dict) -> dict:
    """検証済みイベントをサブスクリプション状態に反映する（応答後に走る）。

    BackgroundTasks から呼ばれるため、例外は誰も受け取らない。
    反映漏れに気づけるよう、ここで捕まえてログに残す。
    pyo3 由来の PanicException は Exception を継承しないので
    BaseException で受ける（debug_storage.py に前例あり）。
    """
    try:
        return await asyncio.to_thread(_process_event_sync, event)
    except BaseException:
        logger.exception("Stripe webhook の反映に失敗: type=%s", event.get("type"))
        return {"received": True, "processed": False}


async def handle_webhook(payload: bytes, sig_header: str) -> dict:
    """検証と反映をまとめて行う（応答を待たせるため、通常は使わない）。

    分割前からある入口。テストと、背景実行を使えない呼び出し元のために残す。
    """
    event = await verify_webhook(payload, sig_header)
    return await process_webhook_event(event)


async def redeem_beta_code(uid: str, code: str) -> bool:
    """招待コードを検証し、有効なら無料プレミアムを付与する。"""
    return await asyncio.to_thread(_redeem_beta_code_sync, uid, code)


async def ensure_trial(uid: str) -> dict:
    """初回ログイン時に14日間の無料トライアルを開始する。"""
    return await asyncio.to_thread(_ensure_trial_sync, uid)
