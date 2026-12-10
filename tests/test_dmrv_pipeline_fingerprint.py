"""The analysis cache key changes when pipeline source changes, not only the product version."""
from app.core import pipeline_fingerprint as module


def _fingerprint(monkeypatch, root):
    module.pipeline_fingerprint.cache_clear()
    monkeypatch.setattr(module, "_APP", root)
    return module.pipeline_fingerprint()


def test_fingerprint_follows_source_content_and_ignores_line_endings(tmp_path, monkeypatch):
    for package in module.PACKAGES:
        (tmp_path / package).mkdir()
    source = tmp_path / "services" / "mask.py"
    source.write_bytes(b"THRESHOLD = 1\n")
    try:
        first = _fingerprint(monkeypatch, tmp_path)
        source.write_bytes(b"THRESHOLD = 1\r\n")
        assert _fingerprint(monkeypatch, tmp_path) == first
        source.write_bytes(b"THRESHOLD = 2\n")
        assert _fingerprint(monkeypatch, tmp_path) != first
    finally:
        module.pipeline_fingerprint.cache_clear()


def test_the_real_fingerprint_covers_files():
    module.pipeline_fingerprint.cache_clear()
    value = module.pipeline_fingerprint()
    assert len(value) == 64 and value != "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
