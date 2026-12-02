from scripts.check_security_headers import analyse, parse_header_block

CLEAN = "HTTP/1.1 200 OK\r\nX-Frame-Options: DENY\r\nStrict-Transport-Security: max-age=1\r\nContent-Type: text/plain"


def test_clean_response_has_no_problems():
    assert analyse(parse_header_block(CLEAN)) == []


def test_contradictory_duplicates_and_folded_values_are_reported():
    block = (CLEAN + "\r\nX-Frame-Options: SAMEORIGIN\r\nStrict-Transport-Security: max-age=1\r\n"
             "Content-Security-Policy: default-src 'self';\r\n                 style-src 'self'")
    problems = analyse(parse_header_block(block))
    assert any(p.startswith("x-frame-options") and "contradictory" in p for p in problems)
    assert any(p.startswith("strict-transport-security") and "duplicated" in p for p in problems)
    assert any(p.startswith("content-security-policy") and "several lines" in p for p in problems)
