"""OBS-08: failed analysis jobs carry a registered code the client can translate."""
from app.api.routes.analysis_jobs import _failed_analysis_job
from app.services.gee_common import AnalysisError


def test_failed_job_keeps_a_registered_code():
    exc = AnalysisError("Tidak ditemukan piksel tutupan pohon yang valid di AOI.", 422, extra={"code": "no_valid_pixels"})
    job = _failed_analysis_job("job-1", "carbon", exc)
    assert job["code"] == "no_valid_pixels"
    assert job["status_code"] == 422 and job["status"] == "failed"
    assert job["error"].startswith("Tidak ditemukan piksel")


def test_failed_job_drops_unregistered_or_server_side_codes():
    assert "code" not in _failed_analysis_job("job-2", "carbon", AnalysisError("x", 422, extra={"code": "made_up"}))
    assert "code" not in _failed_analysis_job("job-3", "carbon", AnalysisError("x", 503, extra={"code": "no_valid_pixels"}))
    assert "code" not in _failed_analysis_job("job-4", "carbon", AnalysisError("x", 422))
