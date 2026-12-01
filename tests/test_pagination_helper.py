"""Shared paging helper behind the C-7 list endpoints."""
from __future__ import annotations

from fastapi import Response

from app.core.pagination import (DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT, NEXT_HEADER, TOTAL_HEADER,
                                 PageWindow, paginate_list)


def test_defaults_are_bounded():
    assert PageWindow().limit == DEFAULT_PAGE_LIMIT <= MAX_PAGE_LIMIT


def test_first_page_reports_total_and_next_offset():
    response = Response()
    page = paginate_list(list(range(25)), PageWindow(limit=10, offset=0), response)
    assert page == list(range(10))
    assert response.headers[TOTAL_HEADER] == "25" and response.headers[NEXT_HEADER] == "10"


def test_last_page_has_no_next_offset():
    response = Response()
    page = paginate_list(list(range(25)), PageWindow(limit=10, offset=20), response)
    assert page == [20, 21, 22, 23, 24]
    assert response.headers[TOTAL_HEADER] == "25" and NEXT_HEADER not in response.headers


def test_offset_past_end_returns_empty_page():
    response = Response()
    assert paginate_list([1, 2, 3], PageWindow(limit=10, offset=50), response) == []
    assert response.headers[TOTAL_HEADER] == "3" and NEXT_HEADER not in response.headers


def test_cors_exposes_paging_headers():
    from app.core.cors import setup_cors  # noqa: F401
    import inspect
    source = inspect.getsource(setup_cors)
    assert TOTAL_HEADER in source and NEXT_HEADER in source
