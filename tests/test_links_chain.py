"""Unit tests for the pure publication-chain trace logic."""

from __future__ import annotations

import pytest

from app.links import (
    ACTIVE,
    NOT_ON_CHAIN,
    PAGE_MISSING,
    RETIRED,
    ChainRelease,
    build_page_map,
    trace_link,
)


def make_release(release_id, pages, parent_id=None, page_map=None):
    return ChainRelease(
        id=release_id,
        pages=tuple(pages),
        parent_id=parent_id,
        page_map=page_map,
    )


def test_origin_equals_active_resolves_directly():
    releases = {1: make_release(1, ["a", "b"])}
    trace = trace_link(
        origin_release_id=1,
        origin_page="a",
        active_release_id=1,
        lookup=releases.__getitem__,
    )
    assert trace.status == ACTIVE
    assert trace.page == "a"


def test_legacy_root_without_parent_is_independent_chain():
    # Two legacy releases, both with parent_id NULL (no chain records).
    releases = {
        1: make_release(1, ["a"]),
        2: make_release(2, ["a"]),
    }
    trace = trace_link(
        origin_release_id=1,
        origin_page="a",
        active_release_id=2,
        lookup=releases.__getitem__,
    )
    assert trace.status == NOT_ON_CHAIN


def test_walks_forward_applying_rename_maps():
    releases = {
        3: make_release(
            3, ["c"], parent_id=2, page_map={"b": "c", "x": None}
        ),
        2: make_release(
            2, ["b"], parent_id=1, page_map={"a": "b", "old": None}
        ),
        1: make_release(1, ["a"]),
    }
    trace = trace_link(
        origin_release_id=1,
        origin_page="a",
        active_release_id=3,
        lookup=releases.__getitem__,
    )
    assert trace.status == ACTIVE
    assert trace.page == "c"


def test_retirement_is_sticky_across_later_releases():
    releases = {
        # v3 reintroduces a same-named "a" page, but the link was retired at v2.
        3: make_release(3, ["a"], parent_id=2, page_map={"a": "a"}),
        2: make_release(2, [], parent_id=1, page_map={"a": None}),
        1: make_release(1, ["a"]),
    }
    trace = trace_link(
        origin_release_id=1,
        origin_page="a",
        active_release_id=3,
        lookup=releases.__getitem__,
    )
    assert trace.status == RETIRED
    assert trace.page is None


def test_side_branch_origin_is_not_on_active_chain():
    releases = {
        # Active chain: 3 -> 1.  Release 2 is a branch off 1.
        3: make_release(3, ["a"], parent_id=1, page_map={"a": "a"}),
        2: make_release(2, ["a"], parent_id=1, page_map={"a": "a"}),
        1: make_release(1, ["a"]),
    }
    trace = trace_link(
        origin_release_id=2,
        origin_page="a",
        active_release_id=3,
        lookup=releases.__getitem__,
    )
    assert trace.status == NOT_ON_CHAIN


def test_missing_page_map_entry_is_defensive_page_missing():
    releases = {
        2: make_release(2, ["a"], parent_id=1, page_map={}),
        1: make_release(1, ["a"]),
    }
    trace = trace_link(
        origin_release_id=1,
        origin_page="a",
        active_release_id=2,
        lookup=releases.__getitem__,
    )
    assert trace.status == PAGE_MISSING


def test_origin_page_absent_from_origin_release():
    releases = {1: make_release(1, ["a"])}
    trace = trace_link(
        origin_release_id=1,
        origin_page="b",
        active_release_id=1,
        lookup=releases.__getitem__,
    )
    assert trace.status == PAGE_MISSING


def test_build_page_map_explicit_wins_implicit_fallback_and_retirement():
    page_map = build_page_map(
        base_pages=["a", "b", "c"],
        draft_pages=["a", "d"],
        explicit={"b": "d", "c": None},
    )
    assert page_map == {"a": "a", "b": "d", "c": None}


def test_build_page_map_unspecified_missing_page_is_retired():
    page_map = build_page_map(
        base_pages=["a", "gone"],
        draft_pages=["a"],
        explicit={},
    )
    assert page_map == {"a": "a", "gone": None}


@pytest.mark.parametrize(
    "explicit",
    [
        {"a": "d", "b": None},
        {"b": "d", "a": None},
    ],
)
def test_build_page_map_covers_every_base_page(explicit):
    page_map = build_page_map(
        base_pages=["a", "b"],
        draft_pages=["d"],
        explicit=explicit,
    )
    assert set(page_map) == {"a", "b"}
