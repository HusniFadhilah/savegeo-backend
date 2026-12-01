"""Shared paging for list endpoints whose size grows with stored data (finding C-7).

The response body keeps its existing shape so current clients keep working. Callers
may page with ``limit`` and ``offset``; an omitted ``limit`` still returns at most
``DEFAULT_PAGE_LIMIT`` rows, so no list request can pull an unbounded table. Totals
and the next offset travel in ``X-Total-Count`` and ``X-Next-Offset`` headers.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence, TypeVar

from fastapi import Query, Response

DEFAULT_PAGE_LIMIT = 500
MAX_PAGE_LIMIT = 1000
TOTAL_HEADER = "X-Total-Count"
NEXT_HEADER = "X-Next-Offset"

T = TypeVar("T")


@dataclass(frozen=True)
class PageWindow:
    limit: int = DEFAULT_PAGE_LIMIT
    offset: int = 0


def page_window(
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT, description="Jumlah baris maksimum per halaman"),
    offset: int = Query(0, ge=0, description="Jumlah baris yang dilewati"),
) -> PageWindow:
    return PageWindow(limit=limit, offset=offset)


def set_page_headers(response: Response, total: int, window: PageWindow, returned: int) -> None:
    response.headers[TOTAL_HEADER] = str(total)
    next_offset = window.offset + returned
    if next_offset < total:
        response.headers[NEXT_HEADER] = str(next_offset)
    else:
        if NEXT_HEADER in response.headers:
            del response.headers[NEXT_HEADER]


def paginate_list(items: Sequence[T], window: PageWindow, response: Response) -> list[T]:
    page = list(items[window.offset: window.offset + window.limit])
    set_page_headers(response, len(items), window, len(page))
    return page


def paginate_query(query: Any, window: PageWindow, response: Response) -> list[Any]:
    """Count and slice a SQLAlchemy ``Query`` (ordered by the caller for stable pages)."""
    total = query.order_by(None).count()
    rows = query.offset(window.offset).limit(window.limit).all()
    set_page_headers(response, total, window, len(rows))
    return rows
