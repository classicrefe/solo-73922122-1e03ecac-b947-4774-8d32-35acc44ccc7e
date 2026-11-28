"""Tests for fixed page links, publication chains and page destinations."""

from __future__ import annotations

import sqlite3

from tests.conftest import (
    copy_payload,
    model_payload,
    publish,
    setup_release,
)


def _enable_default(client):
    release = setup_release(client)
    publish(client, release["id"])
    client.post("/api/models/kiosk-a/enable")
    return release


def _draft(client, *, pages=None, copy=None, note="改稿"):
    payload = copy_payload(note=note)
    if copy is not None:
        payload["copy"] = copy
    if pages is not None:
        payload["pages"] = pages
    response = client.post("/api/releases", json=payload)
    assert response.status_code == 201, response.text
    return response.json()["release"]


def _copy_with_visit_renamed(new_page: str):
    """Base copy with the ``visit`` page re-keyed to *new_page*.

    Renamed pages carry no placeholders: the kiosk model declares parameters
    for the old page key, so placeholder copy on a renamed page would (by the
    existing per-page contract) fail the all-enabled-models publish check.
    """
    base = copy_payload()["copy"]
    return {
        "welcome": base["welcome"],
        "tickets": base["tickets"],
        new_page: {
            "zh": "今日展览，请按现场指引前往。",
            "en": "Today's exhibition. Please follow the signs.",
        },
    }


def _copy_without_visit():
    base = copy_payload()["copy"]
    return {"welcome": base["welcome"], "tickets": base["tickets"]}


def _mint(client, page, note=None):
    response = client.post("/api/links", json={"page": page, "note": note})
    assert response.status_code == 201, response.text
    return response.json()["link"]


def _resolve(client, link_id, model="kiosk-a", language="zh"):
    return client.get(
        f"/api/links/{link_id}/resolve",
        params={"model": model, "language": language},
    )


# ------------------------------------------------------------- minting links
def test_link_is_minted_against_active_release_page(client):
    release = _enable_default(client)
    link = _mint(client, "visit", note="visit 页二维码")
    assert link["origin_release_id"] == release["id"]
    assert link["page"] == "visit"
    assert link["url_path"] == f"/api/links/{link['id']}/resolve"

    response = _resolve(client, link["id"])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["page"] == "visit"
    assert body["page_index"] == 3
    assert body["release"] == release["id"]
    assert body["origin_release_id"] == release["id"]
    assert body["origin_page"] == "visit"
    assert body["language"] == "zh"
    assert body["text"].startswith("展览")


def test_mint_link_requires_active_release(client):
    setup_release(client)  # draft only, nothing active yet
    response = client.post("/api/links", json={"page": "visit"})
    assert response.status_code == 409
    assert response.json()["code"] == "no_active_release"


def test_mint_link_requires_existing_page(client):
    _enable_default(client)
    response = client.post("/api/links", json={"page": "nope"})
    assert response.status_code == 404, response.text
    assert response.json()["code"] == "not_found"


# ------------------------------------------------------- language selection
def test_link_resolution_uses_workflow_language_rules(client):
    release = _enable_default(client)
    link = _mint(client, "welcome")
    body = _resolve(client, link["id"], language="fr").json()
    # fr has no copy anywhere; the workflow falls back to en.
    assert body["language"] == "en"
    assert body["fallback_used"] is True
    assert body["requested_language"] == "fr"
    assert body["page"] == "welcome"
    assert body["text"] == "Welcome, {visitor_name}!"
    assert body["release"] == release["id"]


def test_link_resolution_rejects_disabled_model_and_unknown_language(client):
    _enable_default(client)
    link = _mint(client, "visit")
    client.post("/api/models/kiosk-a/disable")
    response = _resolve(client, link["id"])
    assert response.status_code == 409
    assert response.json()["detail"]

    client.post("/api/models/kiosk-a/enable")
    response = _resolve(client, link["id"], language="ja")
    assert response.status_code == 409
    assert "不支持" in response.json()["detail"]


def test_link_resolution_unknown_model_is_404(client):
    _enable_default(client)
    link = _mint(client, "visit")
    response = _resolve(client, link["id"], model="ghost")
    assert response.status_code == 404


# --------------------------------------------- publish without a plan: rules
def test_publish_without_plan_same_name_keeps_missing_retires(client):
    v1 = _enable_default(client)
    link_visit = _mint(client, "visit")
    link_welcome = _mint(client, "welcome")

    # v2 drops "visit"; welcome/tickets keep their keys.
    v2 = _draft(
        client,
        pages=["welcome", "tickets"],
        copy=_copy_without_visit(),
    )
    response = publish(client, v2["id"])  # no body at all
    assert response.status_code == 200, response.text
    body = response.json()["release"]
    assert body["parent_id"] == v1["id"]
    assert body["page_map_base"] == v1["id"]
    assert body["page_map"] == {
        "welcome": "welcome",
        "tickets": "tickets",
        "visit": None,
    }

    body = _resolve(client, link_welcome["id"]).json()
    assert body["page"] == "welcome"
    assert body["release"] == v2["id"]

    response = _resolve(client, link_visit["id"])
    assert response.status_code == 409
    assert response.json()["reason"] == "retired"


# ------------------------------------------------ explicit publish planning
def test_publish_plan_renames_and_retires_pages(client):
    v1 = _enable_default(client)
    link_visit = _mint(client, "visit")
    link_shop_like = _mint(client, "tickets")

    v2 = _draft(
        client,
        pages=["welcome", "tickets", "exhibit"],
        copy=_copy_with_visit_renamed("exhibit"),
    )
    # visit -> exhibit (rename), tickets -> retired explicitly.
    response = client.post(
        f"/api/releases/{v2['id']}/publish",
        json={
            "base_release_id": v1["id"],
            "page_destinations": {
                "visit": {"destination": "exhibit"},
                "tickets": {"destination": None},
            },
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["release"]["page_map"] == {
        "welcome": "welcome",
        "tickets": None,
        "visit": "exhibit",
    }

    body = _resolve(client, link_visit["id"]).json()
    assert body["page"] == "exhibit"
    assert body["page_index"] == 3
    assert body["origin_page"] == "visit"
    assert body["release"] == v2["id"]
    assert "展览" in body["text"]

    response = _resolve(client, link_shop_like["id"])
    assert response.status_code == 409
    assert response.json()["reason"] == "retired"


def test_publish_plan_rejects_wrong_base_release(client):
    v1 = _enable_default(client)
    v2 = _draft(client)
    # Pretend the plan is based on the non-existent / wrong id 999.
    response = client.post(
        f"/api/releases/{v2['id']}/publish",
        json={
            "base_release_id": 999,
            "page_destinations": {"visit": {"destination": "visit"}},
        },
    )
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == "base_mismatch"
    assert body["base_release_id"] == 999
    assert body["active_release"] == v1["id"]
    # draft and active release remain untouched
    assert client.get("/api/releases/active").json()["id"] == v1["id"]
    assert client.get(f"/api/releases/{v2['id']}").json()["status"] == "draft"


def test_publish_plan_rejects_unknown_source_and_destination_pages(client):
    v1 = _enable_default(client)
    v2 = _draft(client)

    response = client.post(
        f"/api/releases/{v2['id']}/publish",
        json={
            "base_release_id": v1["id"],
            "page_destinations": {"ghost": {"destination": "visit"}},
        },
    )
    assert response.status_code == 409
    assert response.json()["code"] == "unknown_source_page"
    assert client.get("/api/releases/active").json()["id"] == v1["id"]

    response = client.post(
        f"/api/releases/{v2['id']}/publish",
        json={
            "base_release_id": v1["id"],
            "page_destinations": {"visit": {"destination": "ghost"}},
        },
    )
    assert response.status_code == 409
    assert response.json()["code"] == "unknown_destination_page"
    assert client.get(f"/api/releases/{v2['id']}").json()["status"] == "draft"


def test_publish_plan_requires_base_when_destinations_given(client):
    _enable_default(client)
    v2 = _draft(client)
    response = client.post(
        f"/api/releases/{v2['id']}/publish",
        json={"page_destinations": {"visit": {"destination": "visit"}}},
    )
    assert response.status_code == 409
    assert response.json()["code"] == "base_required"


def test_first_publish_rejects_base_and_destinations(client):
    release = setup_release(client)  # nothing active yet
    response = client.post(
        f"/api/releases/{release['id']}/publish",
        json={"base_release_id": 5},
    )
    assert response.status_code == 409
    response = client.post(
        f"/api/releases/{release['id']}/publish",
        json={"page_destinations": {"visit": {"destination": None}}},
    )
    assert response.status_code == 409
    # plain publish still works
    assert publish(client, release["id"]).status_code == 200


# ------------------------------------------------- retirement stickiness
def test_retirement_is_sticky_when_same_named_page_reappears(client):
    v1 = _enable_default(client)
    link_visit = _mint(client, "visit")

    # v2 drops visit -> implicit retirement.
    v2 = _draft(
        client,
        pages=["welcome", "tickets"],
        copy=_copy_without_visit(),
    )
    assert publish(client, v2["id"]).status_code == 200
    assert _resolve(client, link_visit["id"]).status_code == 409

    # v3 reintroduces a same-named visit page; the link must stay retired.
    v3 = _draft(client)  # default payload contains visit again
    assert publish(client, v3["id"]).status_code == 200
    response = _resolve(client, link_visit["id"])
    assert response.status_code == 409
    assert response.json()["reason"] == "retired"
    # the chain link itself is intact
    assert client.get(f"/api/links/{link_visit['id']}").json()["state"] == "retired"


def test_multi_hop_chain_follows_renames(client):
    v1 = _enable_default(client)
    link_visit = _mint(client, "visit")

    # v2 renames visit -> exhibit.
    v2 = _draft(
        client,
        pages=["welcome", "tickets", "exhibit"],
        copy=_copy_with_visit_renamed("exhibit"),
    )
    client.post(
        f"/api/releases/{v2['id']}/publish",
        json={
            "base_release_id": v1["id"],
            "page_destinations": {"visit": {"destination": "exhibit"}},
        },
    )
    # v3 renames exhibit -> gallery.
    v3 = _draft(
        client,
        pages=["welcome", "tickets", "gallery"],
        copy=_copy_with_visit_renamed("gallery"),
    )
    response = client.post(
        f"/api/releases/{v3['id']}/publish",
        json={
            "base_release_id": v2["id"],
            "page_destinations": {"exhibit": {"destination": "gallery"}},
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["release"]["parent_id"] == v2["id"]

    body = _resolve(client, link_visit["id"]).json()
    assert body["page"] == "gallery"
    assert body["release"] == v3["id"]
    state = client.get(f"/api/links/{link_visit['id']}").json()
    assert state["state"] == "active"
    assert state["page"] == "gallery"
    assert state["active_release"] == v3["id"]


# ------------------------------------------------------------- rollback
def test_rollback_resolves_along_target_chain(client):
    v1 = _enable_default(client)
    link_visit = _mint(client, "visit")

    v2 = _draft(
        client,
        pages=["welcome", "tickets"],
        copy=_copy_without_visit(),
    )
    publish(client, v2["id"])  # visit retired on v1 -> v2
    assert _resolve(client, link_visit["id"]).status_code == 409

    # Roll back to v1: the link resolves again, using v1's own chain.
    response = client.post(f"/api/releases/{v1['id']}/rollback")
    assert response.status_code == 200, response.text
    body = _resolve(client, link_visit["id"]).json()
    assert body["page"] == "visit"
    assert body["release"] == v1["id"]


def test_new_publish_after_rollback_continues_target_chain(client):
    v1 = _enable_default(client)
    link_visit = _mint(client, "visit")

    # v2 renames visit -> exhibit, then is published.
    v2 = _draft(
        client,
        pages=["welcome", "tickets", "exhibit"],
        copy=_copy_with_visit_renamed("exhibit"),
    )
    client.post(
        f"/api/releases/{v2['id']}/publish",
        json={
            "base_release_id": v1["id"],
            "page_destinations": {"visit": {"destination": "exhibit"}},
        },
    )
    # Roll back to v1, then publish v3 which continues from v1.
    assert client.post(f"/api/releases/{v1['id']}/rollback").status_code == 200
    v3 = _draft(
        client,
        pages=["welcome", "tickets", "showcase"],
        copy=_copy_with_visit_renamed("showcase"),
    )
    response = client.post(
        f"/api/releases/{v3['id']}/publish",
        json={
            "base_release_id": v1["id"],
            "page_destinations": {"visit": {"destination": "showcase"}},
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["release"]["parent_id"] == v1["id"]

    body = _resolve(client, link_visit["id"]).json()
    assert body["page"] == "showcase"
    assert body["release"] == v3["id"]


def test_link_minted_on_side_branch_is_not_on_chain_after_rollback(client):
    v1 = _enable_default(client)

    # v2 is a side branch off v1; a link is minted while v2 is active.
    v2 = _draft(client, note="v2 分支")
    publish(client, v2["id"])
    link = _mint(client, "visit")
    assert link["origin_release_id"] == v2["id"]

    # Roll back to v1: v2 is no longer on the active chain.
    assert client.post(f"/api/releases/{v1['id']}/rollback").status_code == 200
    response = _resolve(client, link["id"])
    assert response.status_code == 409
    assert response.json()["reason"] == "not_on_chain"
    assert client.get(f"/api/links/{link['id']}").json()["state"] == "not_on_chain"

    # Publishing v3 off v1 keeps v2 (and its links) off the chain.
    v3 = _draft(client, note="v3 接 v1")
    response = client.post(
        f"/api/releases/{v3['id']}/publish",
        json={"base_release_id": v1["id"]},
    )
    assert response.status_code == 200, response.text
    response = _resolve(client, link["id"])
    assert response.status_code == 409
    assert response.json()["reason"] == "not_on_chain"


# ------------------------------------------------- legacy database migration
def test_legacy_releases_without_chain_are_independent_roots(tmp_path):
    """Old databases have no parent_id/page_map columns; every release there
    is an independent chain root, and links only resolve on their own root."""
    from app.store import Store

    db_path = tmp_path / "legacy.db"
    # Hand-build a database using the *original* schema (no chain columns).
    legacy_schema = """
    CREATE TABLE models (
        key TEXT PRIMARY KEY, name TEXT NOT NULL, required_languages TEXT NOT NULL,
        page_params TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, enabled_at TEXT
    );
    CREATE TABLE releases (
        id INTEGER PRIMARY KEY AUTOINCREMENT, note TEXT, pages TEXT NOT NULL,
        fallback_order TEXT NOT NULL, copy TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('draft', 'published')),
        active INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
        published_at TEXT
    );
    CREATE UNIQUE INDEX releases_one_active ON releases(active) WHERE active = 1;
    """
    with sqlite3.connect(db_path) as conn:
        conn.executescript(legacy_schema)
        conn.execute(
            """INSERT INTO releases
               (note, pages, fallback_order, copy, status, active,
                created_at, published_at)
               VALUES ('legacy', '["visit"]', '{}',
               '{"visit": {"zh": "旧文案"}}', 'published', 1,
               '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"""
        )

    # Opening with the current Store must migrate without losing data.
    store = Store(db_path)
    try:
        active = store.active_release()
        assert active is not None and active.id == 1
        assert active.parent_id is None
        assert active.page_map is None
        assert active.page_map_base is None
        from app.models import LinkRequest

        link = store.create_link(LinkRequest(page="visit"))
        state = store.link_state(link.id)
        assert state["state"] == "active"
        assert state["page"] == "visit"
        assert state["active_release"] == 1
    finally:
        store.close()


def test_links_listing_endpoint(client):
    v1 = _enable_default(client)
    first = _mint(client, "visit")
    second = _mint(client, "welcome")
    response = client.get("/api/links")
    assert response.status_code == 200
    body = response.json()
    assert [item["id"] for item in body] == [first["id"], second["id"]]
    assert all(item["origin_release_id"] == v1["id"] for item in body)
