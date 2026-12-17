"""夫婦世帯の共有機能（app/household.py・app/routes/household.py）のテスト。

Firestore は本物を使わず、既存の test_stripe_webhook.py と同じ流儀で
MagicMock チェーンを household._get_firestore() に差し込む。
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import main
from app import household
from app.routes import _shared


@pytest.fixture()
def client():
    return TestClient(main.app)


@pytest.fixture(autouse=True)
def reset_rate_limiter():
    _shared.rate_limiter._by_ip.clear()
    _shared.rate_limiter._global.clear()
    household._join_attempts.clear()
    yield
    _shared.rate_limiter._by_ip.clear()
    _shared.rate_limiter._global.clear()
    household._join_attempts.clear()


def _make_db():
    """users/{uid}/settings/household と households/{id} への
    get/set/update を素朴な dict ストアで模倣する MagicMock を作る。
    """
    db = MagicMock()
    pointers: dict[str, dict] = {}
    households: dict[str, dict] = {}
    subs: dict[str, dict] = {}

    def users_doc(uid):
        doc = MagicMock()
        settings_col = MagicMock()

        def settings_doc(name):
            d = MagicMock()
            if name == "household":
                def get():
                    snap = MagicMock()
                    snap.exists = uid in pointers
                    snap.to_dict.return_value = pointers.get(uid)
                    return snap
                d.get.side_effect = get
                d.set.side_effect = lambda data: pointers.__setitem__(uid, data)
                d.delete.side_effect = lambda: pointers.pop(uid, None)
            elif name == "subscription":
                def get():
                    snap = MagicMock()
                    snap.exists = uid in subs
                    snap.to_dict.return_value = subs.get(uid)
                    return snap
                d.get.side_effect = get
            return d
        settings_col.document.side_effect = settings_doc
        doc.collection.side_effect = lambda name: settings_col if name == "settings" else MagicMock()
        return doc

    households_col = MagicMock()
    _next_id = [0]

    def households_doc(doc_id=None):
        if doc_id is None:
            _next_id[0] += 1
            doc_id = f"hh{_next_id[0]}"
        ref = MagicMock()
        ref.id = doc_id

        def get():
            snap = MagicMock()
            snap.exists = doc_id in households
            snap.to_dict.return_value = households.get(doc_id)
            snap.reference = ref
            return snap
        ref.get.side_effect = get
        ref.set.side_effect = lambda data: households.__setitem__(doc_id, data)
        ref.update.side_effect = lambda data: households[doc_id].update(data)
        return ref
    households_col.document.side_effect = households_doc

    def where(field, op, value):
        q = MagicMock()

        def stream():
            results = []
            for doc_id, data in households.items():
                if data.get(field) == value:
                    snap = MagicMock()
                    snap.exists = True
                    snap.to_dict.return_value = data
                    ref = MagicMock()
                    ref.id = doc_id
                    ref.update.side_effect = lambda d, _id=doc_id: households[_id].update(d)
                    snap.reference = ref
                    results.append(snap)
            return results
        q.limit.return_value.stream.side_effect = stream
        return q
    households_col.where.side_effect = where

    def collection(name):
        if name == "users":
            c = MagicMock()
            c.document.side_effect = users_doc
            return c
        if name == "households":
            return households_col
        return MagicMock()

    db.collection.side_effect = collection
    db._pointers = pointers
    db._households = households
    db._subs = subs
    return db


@pytest.fixture()
def db():
    mock_db = _make_db()
    with patch("app.household._get_firestore", return_value=mock_db):
        yield mock_db


def _set_sub(db, uid, plan="beta", status="active"):
    db._subs[uid] = {"plan": plan, "status": status}


# ---------------------------------------------------------------------------
# create_household
# ---------------------------------------------------------------------------

class TestCreateHousehold:
    def test_premium_でなければ403(self, db):
        with pytest.raises(HTTPException) as exc:
            household._create_household_sync("u1")
        assert exc.value.status_code == 403

    def test_premiumなら世帯を作成できる(self, db):
        _set_sub(db, "u1")
        result = household._create_household_sync("u1")
        assert "householdId" in result
        hh = db._households[result["householdId"]]
        assert hh["ownerUid"] == "u1"
        assert hh["members"] == ["u1"]

    def test_既に世帯に参加していれば400(self, db):
        _set_sub(db, "u1")
        household._create_household_sync("u1")
        with pytest.raises(HTTPException) as exc:
            household._create_household_sync("u1")
        assert exc.value.status_code == 400


# ---------------------------------------------------------------------------
# invite
# ---------------------------------------------------------------------------

class TestInvite:
    def test_世帯が無ければ400(self, db):
        with pytest.raises(HTTPException) as exc:
            household._invite_sync("u1")
        assert exc.value.status_code == 400

    def test_オーナーは招待コードを発行できる(self, db):
        _set_sub(db, "u1")
        household._create_household_sync("u1")
        result = household._invite_sync("u1")
        assert len(result["code"]) == household.INVITE_CODE_LENGTH

    def test_オーナーでなければ403(self, db):
        _set_sub(db, "u1")
        hh_id = household._create_household_sync("u1")["householdId"]
        db._households[hh_id]["members"].append("u2")
        db._pointers["u2"] = {"householdId": hh_id}
        with pytest.raises(HTTPException) as exc:
            household._invite_sync("u2")
        assert exc.value.status_code == 403

    def test_上限人数に達していれば400(self, db):
        _set_sub(db, "u1")
        hh_id = household._create_household_sync("u1")["householdId"]
        db._households[hh_id]["members"] = ["u1", "u2"]
        with pytest.raises(HTTPException) as exc:
            household._invite_sync("u1")
        assert exc.value.status_code == 400


# ---------------------------------------------------------------------------
# join
# ---------------------------------------------------------------------------

class TestJoin:
    def test_無効なコードは400(self, db):
        with pytest.raises(HTTPException) as exc:
            household._join_sync("u2", "NOPE0000")
        assert exc.value.status_code == 400

    def test_有効なコードで参加できる(self, db):
        _set_sub(db, "u1")
        household._create_household_sync("u1")
        invite = household._invite_sync("u1")
        result = household._join_sync("u2", invite["code"])
        hh = db._households[result["householdId"]]
        assert "u2" in hh["members"]
        assert hh["inviteCode"] is None
        assert db._pointers["u2"]["householdId"] == result["householdId"]

    def test_小文字でも参加できる(self, db):
        _set_sub(db, "u1")
        household._create_household_sync("u1")
        invite = household._invite_sync("u1")
        result = household._join_sync("u2", invite["code"].lower())
        assert "u2" in db._households[result["householdId"]]["members"]

    def test_期限切れコードは400(self, db):
        _set_sub(db, "u1")
        hh_id = household._create_household_sync("u1")["householdId"]
        db._households[hh_id]["inviteCode"] = "EXPIRED1"
        db._households[hh_id]["inviteCodeExpiresAt"] = 1  # 大昔
        with pytest.raises(HTTPException) as exc:
            household._join_sync("u2", "EXPIRED1")
        assert exc.value.status_code == 400

    def test_既に世帯に参加していれば400(self, db):
        _set_sub(db, "u1")
        household._create_household_sync("u1")
        invite = household._invite_sync("u1")
        with pytest.raises(HTTPException) as exc:
            household._join_sync("u1", invite["code"])
        assert exc.value.status_code == 400

    def test_試行回数の上限でレートリミット(self, db):
        for _ in range(household.JOIN_MAX_ATTEMPTS):
            with pytest.raises(HTTPException):
                household._join_sync("u2", "NOPE0000")
        with pytest.raises(HTTPException) as exc:
            household._join_sync("u2", "NOPE0000")
        assert exc.value.status_code == 429


# ---------------------------------------------------------------------------
# leave / remove_member
# ---------------------------------------------------------------------------

class TestLeaveAndRemove:
    def _setup_couple(self, db):
        _set_sub(db, "u1")
        hh_id = household._create_household_sync("u1")["householdId"]
        invite = household._invite_sync("u1")
        household._join_sync("u2", invite["code"])
        return hh_id

    def test_オーナーは脱退できない(self, db):
        self._setup_couple(db)
        with pytest.raises(HTTPException) as exc:
            household._leave_sync("u1")
        assert exc.value.status_code == 400

    def test_パートナーは脱退できる(self, db):
        hh_id = self._setup_couple(db)
        household._leave_sync("u2")
        assert "u2" not in db._households[hh_id]["members"]
        assert "u2" not in db._pointers

    def test_オーナーはパートナーを外せる(self, db):
        hh_id = self._setup_couple(db)
        household._remove_member_sync("u1", "u2")
        assert "u2" not in db._households[hh_id]["members"]
        assert "u2" not in db._pointers

    def test_オーナーでなければ外せない(self, db):
        self._setup_couple(db)
        with pytest.raises(HTTPException) as exc:
            household._remove_member_sync("u2", "u1")
        assert exc.value.status_code == 403

    def test_自分自身は外せない(self, db):
        self._setup_couple(db)
        with pytest.raises(HTTPException) as exc:
            household._remove_member_sync("u1", "u1")
        assert exc.value.status_code == 400


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

class TestStatus:
    def test_未参加ならhousehold_null(self, db):
        assert household._status_sync("u1") == {"household": None}

    def test_参加していれば状態を返す(self, db):
        _set_sub(db, "u1")
        household._create_household_sync("u1")
        result = household._status_sync("u1")
        assert result["household"]["isOwner"] is True
        assert result["household"]["members"] == ["u1"]


# ---------------------------------------------------------------------------
# エンドポイント（認証・ルーティングの確認。業務ロジックは上のテストで担保）
# ---------------------------------------------------------------------------

class TestEndpoints:
    def test_認証なしは401(self, client):
        res = client.post("/api/household/create")
        assert res.status_code == 401

    def test_status_は認証済みなら呼び出せる(self, client, monkeypatch, db):
        monkeypatch.setattr("app.security.verify_firebase_token", lambda *_: "u1")
        res = client.get("/api/household/status", headers={"Authorization": "Bearer x"})
        assert res.status_code == 200
        assert res.json() == {"household": None}

    def test_join_はリクエストボディを渡す(self, client, monkeypatch, db):
        monkeypatch.setattr("app.security.verify_firebase_token", lambda *_: "u2")
        res = client.post(
            "/api/household/join",
            json={"code": "NOPE0000"},
            headers={"Authorization": "Bearer x"},
        )
        assert res.status_code == 400
