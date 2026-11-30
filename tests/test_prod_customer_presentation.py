"""Presentation dates cannot change signed PROD settings or collection/reward gates."""
from contextlib import closing
from datetime import datetime
from html.parser import HTMLParser
import json
import os

import pytest

from lifecycle_fixtures import authority_for, before_privacy_cutoff
from prod_fixtures import ORIGIN, prod, ready_state
from test_prod_early_opening import change, opening
from test_prod_enrollment import HEADERS, NOTICE, detailed_approval, read_policy


pytestmark = [pytest.mark.usefixtures("before_privacy_cutoff"),
              pytest.mark.skipif(os.name != "posix", reason="PROD fixtures require POSIX")]
EXAMPLE = {"name": "Synthetic display visitor", "phone": "01000000147",
           "collection_consent": True, "notice_version": NOTICE}


class FormTags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.elements = {}

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        if "id" in data:
            self.elements[data["id"]] = (tag, data)


def approved_client(state, config, descriptor, recipient, policy_path, authority):
    active = read_policy(descriptor, policy_path, detailed_approval(recipient.key_id))
    return prod.prod_app(state, config, ORIGIN, active, authority=authority).test_client()


def metadata(database):
    with closing(prod.application.connect_db(database, mode="ro")) as db:
        return dict(db.execute("SELECT key,value FROM metadata"))


def token_headers(client):
    result = client.get("/api/state", base_url=ORIGIN).json
    return {**HEADERS, "X-CSRF-Token": result["csrf"]}


def test_closed_native_privacy_details_preserve_policy_and_early_opening(opening, monkeypatch):
    state, old, new, recipient, auth, clock = opening
    change(opening)
    clock[0] = datetime.fromisoformat("2026-11-30T12:00:00+09:00").timestamp()
    monkeypatch.setattr(prod.application.time, "time", lambda: clock[0])
    client = approved_client(state, new, old.with_name("fixture-recipient.json"), recipient,
                             old.with_name("display-notice.json"), auth)
    before = new.read_bytes(), metadata(prod.database_path(state))
    page = client.get("/", base_url=ORIGIN).text
    tags = FormTags()
    tags.feed(page)
    tag, attrs = tags.elements["registration-policy"]
    assert tag == "details" and "open" not in attrs
    assert '<summary>개인정보 수집·이용 안내</summary>' in page
    assert "tabindex" not in attrs and "role" not in attrs  # Native keyboard/disclosure semantics.
    assert tags.elements["notice-acknowledged"][1]["type"] == "checkbox"
    assert "required" in tags.elements["notice-acknowledged"][1]
    for term in ("Synthetic fixture notice.", "Fixture store", "Synthetic purpose", "Fixture retention",
                 "Fixture refusal terms", "Fixture withdrawal procedure", "Fixture help desk"):
        assert term in page
    assert {"event-period", "reward-period"} <= tags.elements.keys()
    assert "collection-period" not in tags.elements
    public_state = client.get("/api/state", base_url=ORIGIN).json
    assert public_state["phase"] == "running"
    assert public_state["event"]["starts_at"] == json.loads(new.read_bytes())["starts_at"]
    assert client.post("/api/register", base_url=ORIGIN, headers=HEADERS,
                       json={**EXAMPLE, "collection_consent": False}).status_code == 400
    assert client.post("/api/register", base_url=ORIGIN, headers=HEADERS, json=EXAMPLE).status_code == 200
    assert before == (new.read_bytes(), metadata(prod.database_path(state)))


@pytest.mark.parametrize("at,allowed", [
    ("2027-01-08T23:59:59+09:00", True),
    ("2027-01-09T00:00:00+09:00", True),
    ("2027-01-31T23:59:59+09:00", True),
    ("2027-02-01T00:00:00+09:00", False),
])
def test_publicity_end_does_not_change_collection_cutoff(tmp_path, monkeypatch, at, allowed):
    state, config, descriptor, recipient = ready_state(tmp_path)
    now = [datetime.fromisoformat(at).timestamp() - 1]
    monkeypatch.setattr(prod.application.time, "time", lambda: now[0])
    client = approved_client(state, config, descriptor, recipient, tmp_path / "notice.json",
                             authority_for(state, config))
    before = config.read_bytes(), metadata(prod.database_path(state))
    with closing(prod.application.connect_db(prod.database_path(state), mode="ro")) as db:
        qr = db.execute("SELECT qr_key FROM products ORDER BY id LIMIT 1").fetchone()[0]
    assert client.post("/api/register", base_url=ORIGIN, headers=HEADERS, json=EXAMPLE).status_code == 200
    headers = token_headers(client)
    now[0] += 1
    response = client.post("/api/collect", base_url=ORIGIN, headers=headers, json={"qr": qr})
    assert response.status_code == (200 if allowed else 409)
    if not allowed:
        assert response.json["code"] == "event_closed"
    current = client.get("/api/state", base_url=ORIGIN).json
    assert current["customer"]["count"] == int(allowed)
    assert current["event"]["ends_at"] == "2027-02-01T00:00:00+09:00"
    assert current["event"]["reward_until"] == "2027-03-01T00:00:00+09:00"
    assert before == (config.read_bytes(), metadata(prod.database_path(state)))


@pytest.mark.parametrize("at,allowed", [("2027-02-28T23:59:59+09:00", True),
                                        ("2027-03-01T00:00:00+09:00", False)])
def test_reward_cutoff_remains_exclusive_after_publicity_period(tmp_path, monkeypatch, at, allowed):
    state, config, descriptor, recipient = ready_state(tmp_path)
    now = [datetime.fromisoformat("2027-01-31T23:59:00+09:00").timestamp()]
    monkeypatch.setattr(prod.application.time, "time", lambda: now[0])
    client = approved_client(state, config, descriptor, recipient, tmp_path / "notice.json",
                             authority_for(state, config))
    before = config.read_bytes(), metadata(prod.database_path(state))
    assert client.post("/api/register", base_url=ORIGIN, headers=HEADERS, json=EXAMPLE).status_code == 200
    headers = token_headers(client)
    with closing(prod.application.connect_db(prod.database_path(state), mode="ro")) as db:
        keys = [r[0] for r in db.execute("SELECT qr_key FROM products ORDER BY id")]
    for key in keys:
        assert client.post("/api/collect", base_url=ORIGIN, headers=headers, json={"qr": key}).status_code == 200
    now[0] = datetime.fromisoformat(at).timestamp()
    response = client.post("/api/redeem", base_url=ORIGIN, headers=headers,
                           json={"confirm_received": True})
    assert response.status_code == (200 if allowed else 409)
    if not allowed:
        assert response.json["code"] == "reward_closed"
    with closing(prod.application.connect_db(prod.database_path(state), mode="ro")) as db:
        assert db.execute("SELECT COUNT(*) FROM reward_audit").fetchone()[0] == int(allowed)
    assert before == (config.read_bytes(), metadata(prod.database_path(state)))
