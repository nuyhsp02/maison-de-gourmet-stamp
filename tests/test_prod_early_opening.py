"""One approved launch-day change on isolated PROD fixtures."""
from contextlib import closing
from datetime import datetime
import hashlib
import json
import os
import secrets
import sqlite3

import pytest

from lifecycle_fixtures import authority_for, before_privacy_cutoff
from prod_fixtures import ORIGIN, prod, ready_state
from test_prod_backup import instance as backup_instance, recipient_cert


pytestmark = [pytest.mark.usefixtures("before_privacy_cutoff"),
              pytest.mark.skipif(os.name != "posix", reason="PROD file locks require POSIX")]
OPEN = "2026-11-27T11:05:00+09:00"


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def dump(path):
    with closing(sqlite3.connect(path)) as db:
        return set(db.iterdump())


@pytest.fixture
def opening(tmp_path, monkeypatch):
    state, old, _, recipient = ready_state(tmp_path)
    new = old.with_name("early.json")
    new.write_text(json.dumps({**json.loads(old.read_bytes()), "starts_at": OPEN}))
    authority = authority_for(state, old)
    clock = [prod.application.timestamp(OPEN) - 180]
    monkeypatch.setattr(prod.time, "time", lambda: clock[0])
    return state, old, new, recipient, authority, clock


def change(opening, *, reverse=False, instance=None, old_hash=None, new_hash=None):
    state, old, new, recipient, authority, _ = opening
    if reverse:
        old, new = new, old
    return prod.update_start(state, old, new, ORIGIN, recipient, instance or authority.binding[1],
                             old_hash or sha(old), new_hash or sha(new), authority=authority)


def test_opening_changes_one_binding_preserves_old_backup_and_can_resume(opening, tmp_path):
    state, old, new, recipient, auth, clock = opening
    database = prod.database_path(state)
    original = dump(database)
    credentials = {p: sha(p) for p in database.parent.glob("*.key")}
    archive = tmp_path / "private-snapshot"
    archive.mkdir(mode=0o700)
    snapshot = archive / database.name
    snapshot.touch(mode=0o600)
    with closing(sqlite3.connect(database)) as source, closing(sqlite3.connect(snapshot)) as dst:
        source.backup(dst)
    profile_key = prod.application.default_profile_key_path(snapshot)
    profile_key.write_bytes(prod.application.default_profile_key_path(database).read_bytes())
    profile_key.chmod(0o600)
    legacy, early = [prod.load_prod_event(path) for path in (old, new)]
    with pytest.raises(prod.ProdError):
        prod.validate_database(database, early, recipient, credentials=True)
    with pytest.raises(prod.ProdError):
        prod.update_catalog(state, old, new, ORIGIN, recipient, authority=auth)
    receipt = change(opening)
    assert receipt == {"source_config_sha256": sha(old), "destination_config_sha256": sha(new),
                       "previous_starts_at": legacy["starts_at"], "effective_starts_at": OPEN}
    prod.check(state, new, ORIGIN, recipient, authority=auth)
    delta = original.symmetric_difference(dump(database))
    assert len(delta) == 2 and all('INSERT INTO "metadata" VALUES(\'prod_inventory_v1\',' in row for row in delta)
    assert credentials == {p: sha(p) for p in database.parent.glob("*.key")}
    prod.validate_database(snapshot, legacy, recipient, require_wal=False)
    with pytest.raises(prod.ProdError):
        prod.validate_database(snapshot, early, recipient, require_wal=False)
    with pytest.raises(prod.ProdError):
        prod.validate_database(database, legacy, recipient)
    clock[0] += 300  # A repeat after commit returns the same receipt even after opening.
    assert change(opening) == receipt
    change(opening, reverse=True)
    assert original == dump(database)


@pytest.mark.parametrize("fault", ["old-pin", "new-pin", "instance", "serving", "backup", "custody",
                                   "reward", "product", "other-day", "backdated", "too-early", "verify"])
def test_start_maintenance_fails_closed(opening, monkeypatch, fault):
    import fcntl
    state, old, new, recipient, authority, clock = opening
    database = prod.database_path(state)
    before = dump(database)
    doc = json.loads(new.read_bytes())
    args = {}
    if fault == "old-pin":
        args["old_hash"] = "0" * 64
    elif fault == "new-pin":
        args["new_hash"] = "0" * 64
    elif fault == "instance":
        args["instance"] = "0" * 64
    elif fault == "custody":
        authority.closed = True
    elif fault == "reward":
        doc["reward"] += " changed"
    elif fault == "product":
        doc["products"][0]["description"] += " changed"
    elif fault == "other-day":
        doc["starts_at"] = "2026-11-28T12:01:00+09:00"
    elif fault == "backdated":
        clock[0] = prod.application.timestamp(OPEN) + 1
    elif fault == "too-early":
        clock[0] = prod.application.timestamp(OPEN) - 901
    elif fault == "verify":
        validate = prod.validate_rows
        def fail_on_new(db, event, *args, **kwargs):
            key = validate(db, event, *args, **kwargs)
            if event == doc:
                raise prod.ProdError("Injected interruption before commit")
            return key
        monkeypatch.setattr(prod, "validate_rows", fail_on_new)
    new.write_text(json.dumps(doc))
    if fault == "backup":
        fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            with pytest.raises(BlockingIOError):
                change(opening)
        finally:
            os.close(fd)
    elif fault == "serving":
        with prod.catalogue_lock(database, serving=True), pytest.raises(BlockingIOError):
            change(opening)
    else:
        with pytest.raises(prod.ProdError):
            change(opening, **args)
    assert before == dump(database)


def test_opening_cannot_be_used_to_reinitialize_or_reset_after_a_customer(opening):
    state, old, new, recipient, _, _ = opening
    other = state.with_name("new-state")
    other.mkdir(mode=0o700)
    with pytest.raises(prod.ProdError):
        prod.prepare(other, new, ORIGIN, recipient)
    assert list(other.iterdir()) == []
    with pytest.raises(ValueError):
        prod.application.validate_event(json.loads(new.read_bytes()))  # Standard 62-day check remains.
    change(opening)
    database = prod.database_path(state)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("INSERT INTO customers VALUES ('example',1,NULL)")
    before = dump(database)
    with pytest.raises(prod.ProdError):
        change(opening, reverse=True)
    assert before == dump(database)
    assert change(opening)["destination_config_sha256"] == sha(new)


def test_opening_controls_registration_separately_from_notice(opening, monkeypatch):
    from test_prod_enrollment import HEADERS, NOTICE, detailed_approval, read_policy
    state, old, new, recipient, auth, clock = opening
    database = prod.database_path(state)
    password = secrets.token_urlsafe(24)
    prod.staff_admin.write_staff_password(database, "fixture-counter", password, role="staff", production=True)
    with closing(sqlite3.connect(database)) as db:
        product, qr = db.execute("SELECT id,qr_key FROM products ORDER BY id LIMIT 1").fetchone()
    change(opening)
    monkeypatch.setattr(prod.application.time, "time", lambda: clock[0])
    locked = prod.prod_app(state, new, ORIGIN, recipient, authority=auth).test_client()
    active = read_policy(old.with_name("fixture-recipient.json"), old.with_name("notice.json"),
                         detailed_approval(recipient.key_id))
    app = prod.prod_app(state, new, ORIGIN, active, authority=auth)
    client, recovery, staff = [app.test_client() for _ in range(3)]
    example = {"name": "예시 손님 1", "phone": "010" + "0000" + "0001"}
    clock[0] = datetime.fromisoformat(OPEN).timestamp() - 1
    def register(visitor):
        return visitor.post("/api/register", base_url=ORIGIN, headers=HEADERS,
                            json={**example, "collection_consent": True, "notice_version": NOTICE})
    assert client.get("/api/state", base_url=ORIGIN).json["phase"] == "upcoming"
    assert register(client).json["code"] == "event_closed"
    clock[0] += 1
    assert locked.get("/api/state", base_url=ORIGIN).json["phase"] == "running"
    assert register(locked).json["code"] == "registration_closed"
    assert register(client).status_code == 200
    assert client.get("/q/" + qr, base_url=ORIGIN).status_code == 200
    assert client.get("/api/state", base_url=ORIGIN).json["customer"]["count"] == 0
    headers = {**HEADERS, "X-CSRF-Token": client.get("/api/state", base_url=ORIGIN).json["csrf"]}
    credit = client.post("/api/collect", base_url=ORIGIN, headers=headers, json={"qr": qr})
    assert credit.status_code == 200 and credit.json["added"] is True and credit.json["product_id"] == product
    assert recovery.post("/api/find", base_url=ORIGIN, headers=HEADERS, json=example).status_code == 200
    recovered = recovery.get("/api/state", base_url=ORIGIN).json["customer"]
    assert recovered["display_name"] == example["name"] and recovered["count"] == 1
    login = staff.post("/api/admin/login", base_url=ORIGIN, headers=HEADERS, json={"password": password})
    assert login.status_code == 200 and login.json["role"] == "staff"
    staff_headers = {**HEADERS, "X-Admin-CSRF": login.json["csrf"]}
    card = staff.post("/api/admin/search", base_url=ORIGIN, headers=staff_headers, json={"phone": example["phone"]}).json
    stamp = next(row for row in card["stamps"] if row["product_id"] == product)
    cancel = staff.post("/api/admin/cancel", base_url=ORIGIN, headers=staff_headers,
                        json={"customer_id": card["customer_id"], "product_id": product, "revision": stamp["revision"]})
    assert cancel.status_code == 200
    assert recovery.get("/api/state", base_url=ORIGIN).json["customer"]["count"] == 0
    clock[0] = prod.COLLECTION_END.timestamp()
    assert client.post("/api/collect", base_url=ORIGIN, headers=headers, json={"qr": qr}).json["code"] == "event_closed"


def test_new_config_supports_encrypted_backup_and_original_purge_deadline(backup_instance, recipient_cert, monkeypatch):
    import prod_backup
    import prod_purge
    root, old, descriptor, state, recipient = backup_instance
    cert, cert_sha, _ = recipient_cert
    new = old.with_name("new-opening.json")
    new.write_text(json.dumps({**json.loads(old.read_bytes()), "starts_at": OPEN}))
    auth = authority_for(state, old)
    monkeypatch.setattr(prod.time, "time", lambda: prod.application.timestamp(OPEN) - 60)
    change((state, old, new, recipient, auth, None))
    with closing(sqlite3.connect(prod.database_path(state))) as db, db:
        db.execute("INSERT INTO customers VALUES ('fixture',1,NULL)")
    archive = root / "prod-vault" / "synthetic.cms"
    record = prod_backup.create(state, new, descriptor, cert, cert_sha, archive)
    assert record["archive_sha256"] == sha(archive) and record["evidence"]["counts"]["customers"] == 1
    assert record["evidence"]["instance_id"] == auth.binding[1]
    clock = auth.binding[2]
    monkeypatch.setattr(prod_purge.time, "time", lambda: clock)
    prod_purge.purge(state, prod.load_prod_event(new), recipient, auth)
    with closing(sqlite3.connect(prod.database_path(state))) as db:
        assert prod_purge.has_local_purge(db)
        assert db.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 10
