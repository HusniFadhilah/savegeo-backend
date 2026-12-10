"""DOCX summary of one saved SaveGeo analysis.

The document only restates what the saved job and its server provenance record.
Every carbon number is printed next to its validation evidence, and the document
never says that a number is fit for offset, credit or accounting use.
"""

from __future__ import annotations

from datetime import UTC, datetime
from io import BytesIO
from typing import Any

from docx import Document
from docx.document import Document as DocumentType
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

_C_BLUE = RGBColor(0x1B, 0x52, 0x8A)
_C_RED = RGBColor(0xB7, 0x1C, 0x1C)
_C_GRAY = RGBColor(0x75, 0x75, 0x75)
_HEX_BLUE = "1B528A"
_HEX_HEADER = "EEF2F7"
_FONT = "Aptos"  # falls back to Calibri on older Word

_MONTHS = ("Januari", "Februari", "Maret", "April", "Mei", "Juni", "Juli", "Agustus",
           "September", "Oktober", "November", "Desember")
_VALIDATION_TYPES = {
    "spatial_reference_holdout": "kesesuaian dengan raster referensi pada blok spasial terpisah, bukan akurasi terhadap pengukuran lapangan",
    "spatial_holdout_reference_raster": "kesesuaian dengan raster referensi pada blok spasial terpisah, bukan akurasi terhadap pengukuran lapangan",
    "independent_field_plot_holdout": "uji pada plot lapangan terpisah",
    "leave_one_plot_out": "validasi silang dengan menyisihkan satu plot bergantian",
}
_PARAMETER_LABELS = (
    ("analysis_job_id", "ID analisis"),
    ("analysis_type", "Jenis analisis"),
    ("dataset_version", "Versi dataset"),
    ("crs", "Sistem koordinat"),
    ("resolution", "Resolusi"),
    ("cloud_mask", "Penapisan awan"),
    ("model_version", "Versi model"),
    ("artifact_checksums", "Checksum artefak"),
    ("quality_flags", "Penanda mutu"),
    ("confidence", "Keyakinan tercatat"),
    ("created_at", "Analisis dibuat"),
    ("completed_at", "Analisis selesai"),
)
_USE_BOUNDARY = (
    "Dokumen ini merangkum estimasi untuk penapisan awal. Ini bukan hasil verifikasi dan "
    "bukan dasar penerbitan kredit karbon atau klaim offset."
)


# ── Formatting ───────────────────────────────────────────────────────────────

def _number(value: Any, decimals: int = 1) -> str:
    """Indonesian number format; anything that is not a number stays unavailable."""
    if isinstance(value, bool):
        return "tidak tersedia"
    try:
        text = f"{float(value):,.{decimals}f}"
    except (TypeError, ValueError):
        return "tidak tersedia"
    return text.replace(",", "_").replace(".", ",").replace("_", ".")


def _float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _timestamp() -> str:
    now = datetime.now(UTC)
    return f"{now.day} {_MONTHS[now.month - 1]} {now.year}, {now:%H.%M} UTC"


def _plain(value: Any) -> str:
    if isinstance(value, dict):
        return "; ".join(f"{key}: {_plain(item)}" for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return ", ".join(_plain(item) for item in value)
    return str(value)


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


# ── Extraction ───────────────────────────────────────────────────────────────

def _validation(model_info: dict) -> dict | None:
    """Recorded validation of the model behind a result, or None when nothing was recorded."""
    kind = model_info.get("validation_type")
    metrics = _dict(model_info.get("validation_metrics"))
    if not metrics:
        cv = _dict(model_info.get("cv_metrics"))
        metrics = {
            "r2": cv.get("r2_mean", cv.get("r2")),
            "rmse": cv.get("rmse_mean", cv.get("rmse")),
            "mae": cv.get("mae_mean", cv.get("mae")),
        }
        kind = "validasi silang saat pelatihan"
    values = {key: _float(metrics.get(key)) for key in ("r2", "rmse", "mae", "bias")}
    if all(value is None for value in values.values()):
        return None
    return {
        **values,
        "kind": _VALIDATION_TYPES.get(str(kind), str(kind)) if kind else "jenis validasi tidak tercatat",
        "samples": model_info.get("validation_samples"),
        "note": model_info.get("validation_note"),
    }


def extract_carbon_results(analysis: dict) -> list[dict]:
    """One entry per carbon result: a single estimate, or one per saved pool."""
    saved = _dict(analysis.get("carbon_result"))
    if not saved:
        return []
    estimated = _dict(saved.get("carbon_estimated"))
    if estimated.get("statistics"):
        candidates = [(None, saved)]
    else:
        candidates = [(key, value) for key, value in _dict(saved.get("pools")).items() if isinstance(value, dict)]

    results = []
    for pool_key, result in candidates:
        estimated = _dict(result.get("carbon_estimated"))
        model_info = _dict(result.get("model_info"))
        area = _dict(result.get("area_info"))
        unit = str(estimated.get("unit") or "Mg C/ha")
        results.append({
            "label": str(model_info.get("target_pool") or pool_key or "karbon"),
            "unit": unit,
            "productivity": estimated.get("quantity") == "productivity",
            "statistics": _dict(estimated.get("statistics")),
            "area_ha": area.get("calculation_area_ha", area.get("area_ha")),
            "total": area.get("total_carbon_tons"),
            "co2e": area.get("carbon_dioxide_equivalent_tons"),
            "model": " ".join(str(part) for part in (model_info.get("model_name"), model_info.get("model_version")) if part),
            "reference": _dict(result.get("carbon_reference")).get("full_name") or model_info.get("reference_dataset"),
            "data_quality": _dict(result.get("data_quality")),
            "validation": _validation(model_info),
        })
    return results


def extract_landcover(analysis: dict) -> list[tuple[str, list[tuple[str, Any, Any]]]]:
    """Top five classes by area for each saved land cover dataset."""
    saved = _dict(analysis.get("landcover"))
    datasets = [("", saved)] if isinstance(saved.get("classes"), dict) else list(saved.items())
    out = []
    for name, entry in datasets:
        classes = _dict(_dict(entry).get("classes"))
        rows = [(str(label), _dict(item).get("area_ha", _dict(item).get("area")),
                 _dict(item).get("percentage", _dict(item).get("percent"))) for label, item in classes.items()]
        rows.sort(key=lambda row: _float(row[1]) or 0.0, reverse=True)
        if rows:
            out.append((str(_dict(entry).get("dataset_name") or name), rows[:5]))
    return out


def extract_vegetation(analysis: dict) -> list[tuple[str, dict]]:
    saved = _dict(analysis.get("vegetation"))
    indices = _dict(saved.get("indices") or saved.get("statistics") or saved.get("stats"))
    return [(str(name), stats) for name, stats in indices.items() if isinstance(stats, dict)]


# ── Document helpers ─────────────────────────────────────────────────────────

def _run(paragraph: Any, text: str, size: float = 9.5, bold: bool = False, color: RGBColor | None = None) -> None:
    run = paragraph.add_run(text)
    run.font.name = _FONT
    run.font.size = Pt(size)
    run.font.bold = bold
    if color:
        run.font.color.rgb = color


def _para(doc: DocumentType, text: str, size: float = 9.5, bold: bool = False,
          color: RGBColor | None = None, space_after: float = 3) -> Any:
    paragraph = doc.add_paragraph()
    paragraph.paragraph_format.space_after = Pt(space_after)
    _run(paragraph, text, size, bold, color)
    return paragraph


def _heading(doc: DocumentType, text: str) -> None:
    paragraph = doc.add_paragraph()
    paragraph.paragraph_format.space_before = Pt(8)
    paragraph.paragraph_format.space_after = Pt(3)
    paragraph.paragraph_format.keep_with_next = True
    _run(paragraph, text.upper(), 10, True, _C_BLUE)
    borders = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    for key, value in (("w:val", "single"), ("w:sz", "4"), ("w:space", "1"), ("w:color", _HEX_BLUE)):
        bottom.set(qn(key), value)
    borders.append(bottom)
    paragraph._p.get_or_add_pPr().append(borders)


def _bullet(doc: DocumentType, text: str) -> None:
    paragraph = _para(doc, f"• {text}", space_after=2)
    paragraph.paragraph_format.left_indent = Cm(0.4)
    paragraph.paragraph_format.first_line_indent = Cm(-0.4)


def _table(doc: DocumentType, header: list[str], rows: list[list[str]]) -> None:
    table = doc.add_table(rows=1, cols=len(header))
    table.style = "Table Grid"
    for index, cells in enumerate([header, *rows]):
        row = table.rows[0] if index == 0 else table.add_row()
        for cell, value in zip(row.cells, cells, strict=True):
            cell.text = ""
            _run(cell.paragraphs[0], value, 9, index == 0)
            if index == 0:
                shade = OxmlElement("w:shd")
                shade.set(qn("w:val"), "clear")
                shade.set(qn("w:fill"), _HEX_HEADER)
                cell._tc.get_or_add_tcPr().append(shade)


# ── Sections ─────────────────────────────────────────────────────────────────

def _validation_sentence(validation: dict | None) -> str:
    if validation is None:
        return "Tidak ada metrik validasi yang tercatat untuk hasil ini; ketelitiannya tidak diketahui."
    metrics = ", ".join(
        f"{label} = {_number(validation[key], 2)}"
        for key, label in (("r2", "R²"), ("rmse", "RMSE"), ("mae", "MAE"), ("bias", "Bias"))
        if validation[key] is not None
    )
    samples = f", {validation['samples']} sampel" if validation.get("samples") else ""
    return f"{metrics} ({validation['kind']}{samples})."


def _warnings(carbon: list[dict]) -> list[str]:
    out = []
    for result in carbon:
        validation = result["validation"]
        if validation is None:
            out.append(f"{result['label']}: tidak ada metrik validasi yang tercatat.")
        elif validation["r2"] is not None and validation["r2"] <= 0:
            out.append(
                f"{result['label']}: R² = {_number(validation['r2'], 2)}. Pada uji tersebut model tidak lebih baik "
                "daripada menebak nilai rata-rata; angka ini jangan dipakai sebagai dasar keputusan."
            )
    return out


def _add_carbon(doc: DocumentType, carbon: list[dict]) -> None:
    for result in carbon:
        _heading(doc, f"Hasil karbon: {result['label']}")
        unit, stats = result["unit"], result["statistics"]
        if result["productivity"]:
            total_label, total_unit = "Produktivitas total", "Mg C/tahun"
        else:
            total_label, total_unit = "Stok total", unit.replace("/ha", "")
        rows = [
            ["Rata-rata", f"{_number(stats.get('mean'))} {unit}"],
            ["Minimum / maksimum", f"{_number(stats.get('min'))} / {_number(stats.get('max'))} {unit}"],
            ["Simpangan baku antarpiksel", f"{_number(stats.get('std_dev'))} {unit}"],
            ["Luas perhitungan", f"{_number(result['area_ha'])} ha"],
        ]
        if result["total"] is not None:
            rows.append([total_label, f"{_number(result['total'])} {total_unit}"])
        if result["co2e"] is not None:
            rows.append(["Setara CO2", f"{_number(result['co2e'])} Mg CO2e"])
        if result["model"]:
            rows.append(["Model", result["model"]])
        if result["reference"]:
            rows.append(["Dataset referensi", str(result["reference"])])
        quality = result["data_quality"]
        if quality.get("valid_pixel_pct") is not None:
            rows.append(["Piksel valid", f"{_number(quality['valid_pixel_pct'])}%"])
        if quality.get("images_used") is not None:
            rows.append(["Jumlah citra", str(quality["images_used"])])
        _table(doc, ["Besaran", "Nilai"], rows)
        _para(doc, f"Validasi: {_validation_sentence(result['validation'])}", space_after=2)
        note = (result["validation"] or {}).get("note")
        if note:
            _para(doc, str(note), size=8.5, color=_C_GRAY)


def _add_landcover(doc: DocumentType, landcover: list) -> None:
    for name, rows in landcover:
        _heading(doc, f"Tutupan lahan {name}".strip())
        _table(doc, ["Kelas", "Luas", "Persentase"],
               [[label, f"{_number(area)} ha", f"{_number(percent)}%"] for label, area, percent in rows])


def _add_vegetation(doc: DocumentType, vegetation: list) -> None:
    if not vegetation:
        return
    _heading(doc, "Indeks vegetasi")
    _table(doc, ["Indeks", "Rata-rata", "Minimum", "Maksimum"],
           [[name, _number(s.get("mean"), 3), _number(s.get("min"), 3), _number(s.get("max"), 3)] for name, s in vegetation])


def build_executive_summary_docx(payload: dict) -> BytesIO:
    """Build the summary of a saved analysis. Missing sections are stated, never filled in."""
    analysis = _dict(payload.get("analysis"))
    metadata = _dict(payload.get("metadata"))
    parameters = _dict(metadata.get("parameters"))
    period = _dict(payload.get("period"))
    carbon = extract_carbon_results(analysis)
    landcover = extract_landcover(analysis)
    vegetation = extract_vegetation(analysis)
    generated_at = _timestamp()

    doc = Document()
    for section in doc.sections:
        section.top_margin = section.bottom_margin = Cm(1.5)
        section.left_margin = section.right_margin = Cm(1.8)
    doc.styles["Normal"].font.name = _FONT
    doc.styles["Normal"].font.size = Pt(10)

    _para(doc, str(payload.get("title") or "Ringkasan Analisis SaveGeo"), size=16, bold=True, color=_C_BLUE)
    year = period.get("year") or period.get("end_year") or "tidak tercatat"
    _para(doc, f"Wilayah: {payload.get('aoi_name') or 'tidak tercatat'}     |     Tahun analisis: {year}", bold=True)
    _para(doc, f"Dibuat {generated_at} oleh {payload.get('generated_by') or 'SaveGeo'}", size=8.5, color=_C_GRAY)

    for warning in _warnings(carbon):
        _para(doc, f"PERHATIAN. {warning}", bold=True, color=_C_RED)
    _para(doc, _USE_BOUNDARY)

    _add_carbon(doc, carbon)
    _add_landcover(doc, landcover)
    _add_vegetation(doc, vegetation)
    if not (carbon or landcover or vegetation):
        _para(doc, "Tidak ada hasil numerik pada analisis tersimpan ini.")

    _heading(doc, "Keterbatasan")
    for limitation in payload.get("limitations") or []:
        if isinstance(limitation, str) and limitation.strip():
            _bullet(doc, limitation.strip())
    _bullet(doc, "Estimasi dari citra tidak menggantikan pengukuran lapangan.")
    _bullet(doc, "Statistik antarpiksel menggambarkan keragaman wilayah, bukan selang ketidakpastian.")

    _heading(doc, "Langkah lanjut yang disarankan")
    _bullet(doc, "Bandingkan dengan plot lapangan yang mewakili wilayah ini sebelum angka dipakai.")
    _bullet(doc, "Periksa batas wilayah, luas perhitungan, unit, dan tahun sumber sebelum membandingkan antar analisis.")

    _heading(doc, "Provenans")
    rows = [[label, _plain(parameters[key])] for key, label in _PARAMETER_LABELS
            if parameters.get(key) not in (None, "", [], {})]
    if metadata.get("datasets"):
        rows.append(["Dataset", _plain(metadata["datasets"])])
    for model in metadata.get("models") or []:
        rows.append(["Model terkunci", _plain({k: v for k, v in _dict(model).items() if v})])
    if rows:
        _table(doc, ["Catatan server", "Nilai"], rows)
    else:
        _para(doc, "Provenans tidak tersedia.", color=_C_GRAY)

    buffer = BytesIO()
    doc.save(buffer)
    buffer.seek(0)
    return buffer
