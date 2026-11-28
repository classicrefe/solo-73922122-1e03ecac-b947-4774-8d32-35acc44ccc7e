"""Pure publication-chain logic for fixed page links.

A link is minted against the *active* release at minting time and remembers
that release (its origin) together with a page key.  Releases form a
publication chain through their ``parent_id``: a freshly published release is
attached to the release that was active when the publish happened.  Rollbacks
do not rewrite parent pointers, so after a rollback a new release continues
the chain of the release that was rolled back to.

Link resolution walks that chain, applying each child release's
``page_map`` (old page -> new page, or ``None`` for retirement).  Retirement
is sticky: once a link hits a ``None`` mapping, a same-named page
reappearing in a later release never revives it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Sequence

#: The link resolves to ``page`` on the active release.
ACTIVE = "active"
#: The link was retired (explicitly or implicitly) and stays retired.
RETIRED = "retired"
#: The link's origin release is not an ancestor of the active release.
NOT_ON_CHAIN = "not_on_chain"
#: The chain exists but no page mapping covers the page (defensive state).
PAGE_MISSING = "page_missing"


@dataclass(frozen=True)
class LinkTrace:
    """Outcome of tracing a link through the active publication chain."""

    status: str
    page: str | None = None


@dataclass(frozen=True)
class ChainRelease:
    """The subset of release data needed for chain walking."""

    id: int
    pages: tuple[str, ...]
    parent_id: int | None
    page_map: dict[str, str | None] | None


def trace_link(
    *,
    origin_release_id: int,
    origin_page: str,
    active_release_id: int,
    lookup: Callable[[int], ChainRelease],
) -> LinkTrace:
    """Trace *origin_page* from its origin release down to the active release.

    ``lookup(release_id)`` returns the :class:`ChainRelease` for an id.  The
    active release is walked upwards via ``parent_id`` until the origin is
    found (on-chain) or a chain root is reached without it (not-on-chain).
    Legacy releases without chain records have ``parent_id is None`` and are
    therefore independent chain roots.
    """
    ancestors: list[ChainRelease] = []
    current_id: int | None = active_release_id
    seen: set[int] = set()
    on_chain = False
    while current_id is not None:
        if current_id in seen:  # defensive: a cycle can never be written
            return LinkTrace(NOT_ON_CHAIN)
        seen.add(current_id)
        release = lookup(current_id)
        ancestors.append(release)
        if current_id == origin_release_id:
            on_chain = True
            break
        current_id = release.parent_id
    if not on_chain:
        return LinkTrace(NOT_ON_CHAIN)

    # ``ancestors`` runs active -> ... -> origin; reverse to walk forward.
    page = origin_page
    for release in reversed(ancestors):
        if release.id == origin_release_id:
            if page not in release.pages:
                return LinkTrace(PAGE_MISSING)
            continue
        page_map = release.page_map or {}
        if page not in page_map:
            return LinkTrace(PAGE_MISSING)
        destination = page_map[page]
        if destination is None:
            # Retirement is sticky: stop here even if a same-named page
            # reappears in releases further down the chain.
            return LinkTrace(RETIRED)
        page = destination

    active = ancestors[0]
    if page not in active.pages:
        return LinkTrace(PAGE_MISSING)
    return LinkTrace(ACTIVE, page)


def build_page_map(
    *,
    base_pages: Sequence[str],
    draft_pages: Sequence[str],
    explicit: dict[str, str | None],
) -> dict[str, str | None]:
    """Compute the page map for a new publish.

    Explicit destinations win; pages without an explicit destination keep
    the same key when the draft contains a same-named page, otherwise they
    are retired.
    """
    draft = set(draft_pages)
    result: dict[str, str | None] = {}
    for page in base_pages:
        if page in explicit:
            result[page] = explicit[page]
        else:
            result[page] = page if page in draft else None
    return result
