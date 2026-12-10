"""Draft monitoring report in Markdown, assembled from what is already stored.

This is a working draft for the project team, not a VCS Monitoring Report template.
Every number comes from a frozen snapshot whose hash is printed beside it; anything
that does not exist is written as not available, never as zero. Nothing is written
to the database.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.dmrv_boundary import BoundaryVersion
from app.db.models.dmrv_job import DmrvSnapshot
from app.db.models.dmrv_monitoring import DmrvMonitoringPeriod
from app.db.models.dmrv_project import DmrvProject
from app.services.dmrv import evidence_assembly
from app.services.dmrv.authz import Principal, authorize
from app.services.dmrv.errors import DmrvError

_MISSING = "tidak tersedia"
_SECTIONS = (
    ("stratified_estimate", "Estimasi stok satu periode"),
    ("stock_change", "Perubahan stok antar periode"),
    ("performance_benchmark", "Tolok ukur kinerja dinamis"),
    ("removal_estimate", "Estimasi serapan (sebelum buffer)"),
    ("model_gate", "Gerbang model (hanya untuk skrining)"),
)
_FIELDS = {
    "stratified_estimate": (("n_plots", "Jumlah plot"), ("mean_mg_c_per_ha", "Rerata (Mg C/ha)"),
                            ("se_mg_c_per_ha", "Galat baku (Mg C/ha)"), ("stock_mg_c", "Stok (Mg C)"),
                            ("confidence_level", "Tingkat kepercayaan")),
    "stock_change": (("design", "Desain plot"), ("delta_c_t_co2e", "Perubahan stok (t CO2e)"),
                     ("se_delta_c_t_co2e", "Galat baku perubahan (t CO2e)"), ("rho", "Korelasi antar periode"),
                     ("unc_fraction", "Pengurangan ketidakpastian (fraksi)")),
    "performance_benchmark": (("n_project_plots", "Plot proyek"), ("k", "Kontrol per plot"),
                              ("project_slope", "Slope SI proyek"), ("control_slope", "Slope SI kontrol"),
                              ("z", "Z"), ("pb", "PB")),
    "removal_estimate": (("cr_t_co2e", "Serapan interval (t CO2e)"),
                         ("cr_annualized_t_co2e_per_year", "Serapan per tahun (t CO2e)"), ("pb", "PB"),
                         ("unc_fraction", "Pengurangan ketidakpastian (fraksi)"),
                         ("leakage_t_co2e", "Kebocoran (t CO2e)"), ("project_emissions_t_co2e", "Emisi proyek (t CO2e)")),
    "model_gate": (("status", "Keputusan gerbang"), ("n_plots", "Jumlah plot"), ("relative_bias", "Bias relatif"),
                   ("relative_rmse", "RMSE relatif"), ("r2", "R2")),
}


def _cell(value) -> str:
    if value is None or value == "":
        return _MISSING
    if isinstance(value, bool):
        return "ya" if value else "tidak"
    if isinstance(value, float):
        return f"{value:,.4f}".rstrip("0").rstrip(".")
    return " ".join(str(value).split()).replace("|", "\\|").replace("<", "&lt;")


def _table(rows: list[tuple[str, object]]) -> list[str]:
    return ["| Butir | Nilai |", "|---|---|", *[f"| {k} | {_cell(v)} |" for k, v in rows], ""]


def build(db: Session, *, project_id: str, principal: Principal) -> str:
    authorize(db, project_id, principal, "evidence.read")
    project = db.get(DmrvProject, project_id)
    if project is None:
        raise DmrvError(404, "not_found", "Proyek tidak ditemukan.")
    boundary = db.execute(select(BoundaryVersion).where(BoundaryVersion.project_id == project_id)
                          .order_by(BoundaryVersion.version.desc()).limit(1)).scalar_one_or_none()
    periods = db.execute(select(DmrvMonitoringPeriod).where(DmrvMonitoringPeriod.project_id == project_id)
                         .order_by(DmrvMonitoringPeriod.start_date, DmrvMonitoringPeriod.name)).scalars().all()
    lines = [
        f"# Draf laporan pemantauan: {_cell(project.name)}", "",
        "> Draf kerja otomatis. Bukan laporan terverifikasi, bukan klaim kredit karbon, dan bukan templat resmi VCS.",
        "",
        "## 1. Proyek", "",
        *_table([("Organisasi", project.organization), ("Jenis kegiatan", project.activity_type),
                 ("Yurisdiksi", project.jurisdiction), ("Metodologi", project.methodology_id),
                 ("Versi metodologi", project.methodology_version),
                 ("Tanggal mulai", project.start_date.isoformat() if project.start_date else None),
                 ("Masa kredit (tahun)", project.crediting_period_years)]),
        "## 2. Batas proyek", "",
        *(_table([("Versi", boundary.version), ("Luas (ha)", boundary.area_ha), ("Metode luas", boundary.area_method),
                  ("Checksum", boundary.checksum)]) if boundary else [f"Batas {_MISSING}.", ""]),
        "## 3. Periode pemantauan", "",
    ]
    if periods:
        lines += ["| Nama | Mulai | Selesai | Status |", "|---|---|---|---|"]
        lines += [f"| {_cell(p.name)} | {p.start_date} | {p.end_date} | {p.status} |" for p in periods]
        lines.append("")
    else:
        lines += [f"Periode {_MISSING}.", ""]

    lines += ["## 4. Hasil perhitungan (snapshot terbaru tiap jenis)", ""]
    for index, (kind, title) in enumerate(_SECTIONS, 1):
        snapshot = db.execute(select(DmrvSnapshot).where(DmrvSnapshot.project_id == project_id, DmrvSnapshot.kind == kind)
                              .order_by(DmrvSnapshot.created_at.desc(), DmrvSnapshot.id.desc()).limit(1)).scalar_one_or_none()
        lines += [f"### 4.{index} {title}", ""]
        if snapshot is None:
            lines += [f"Hasil {_MISSING}.", ""]
            continue
        result = snapshot.outputs["result"]
        lines += [f"Snapshot `{snapshot.id}`, hash `{snapshot.snapshot_hash}`.", ""]
        if result["status"] == "blocked":
            lines += ["Status: **terblokir**, tidak ada angka.", "", *[f"- `{_cell(b)}`" for b in result["blockers"]], ""]
            continue
        lines += _table([(label, result.get(key)) for key, label in _FIELDS[kind]])
        if result.get("failures"):
            lines += ["Tidak lolos:", "", *[f"- `{_cell(f)}`" for f in result["failures"]], ""]
        if result.get("warnings"):
            lines += ["Peringatan:", "", *[f"- `{_cell(w)}`" for w in result["warnings"]], ""]
        if result.get("qualification"):
            lines += [_cell(result["qualification"]), ""]

    components = evidence_assembly.preview(db, project_id=project_id, principal=principal)["components"]
    lines += ["## 5. Kelengkapan bukti", "", "| Komponen | Status | Alasan |", "|---|---|---|"]
    lines += [f"| {c['name']} | {c['status']} | {_cell('; '.join(c['reasons'])) if c['reasons'] else '-'} |" for c in components]
    lines += [
        "", "## 6. Di luar cakupan sistem", "",
        "- Penetapan additionality, pemilihan donor pool dan plot kontrol, serta modul kebocoran VMD0054.",
        "- Buffer non-permanensi dan perhitungan unit kredit.",
        "- Validasi dan verifikasi oleh VVB, serta pendaftaran di registri.",
        "- Karbon tanah, kayu mati, serasah, dan biomassa tak berkayu.", "",
    ]
    return "\n".join(lines)
