"""Version-aware, source-linked methodology review aids (not certification rules)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.dmrv_integrity import DmrvIntegrityRecord
from app.db.models.dmrv_project import DmrvProject
from app.services.dmrv.authz import Principal, authorize
from app.services.dmrv.errors import DmrvError

VERRA_VM0047 = "https://verra.org/methodologies/vm0047-afforestation-reforestation-and-revegetation-v1-1/"
VERRA_DSP = "https://verra.org/methodologies-main/application-for-listed-data-service-providers-under-vm0047/"
VERRA_REVIEWER = "https://verra.org/verra-releases-new-resources-for-arr-projects/"
VERRA_VMD0054 = "https://verra.org/methodologies/vmd0054-estimating-leakage-from-the-displacement-of-agricultural-activities-v1-1/"
VERRA_VM0033 = "https://verra.org/methodologies/vm0033-methodology-for-tidal-wetland-and-seagrass-restoration-v2-1/"
VERRA_VMD0051 = "https://verra.org/methodologies/methods-for-monitoring-of-carbon-stock-changes-and-greenhouse-gas-emissions-and-removals-in-tidal-wetland-restoration-and-conservation-project-activities-m-tw-v1-0/"
VERRA_VM0033_REVISION_NOTICE = "https://verra.org/consultation-revision-to-tidal-wetland-and-seagrass-restoration-methodology-vm0033/"
OFFICIAL_SOURCE_CHECKED_ON = "2026-11-30"
OFFICIAL_SOURCE_DOCUMENTS = [
    {
        "id": "vm0047_v1_1",
        "title": "VM0047 Afforestation, Reforestation, and Revegetation",
        "title_id": "VM0047 Aforestasi, Reforestasi, dan Revegetasi",
        "version": "1.1",
        "document_date": "2025-05-14",
        "effective_date": "2025-05-14",
        "url": "https://verra.org/wp-content/uploads/2025/05/VM0047-v1.1_Final.pdf",
        "landing_page": VERRA_VM0047,
    },
    {
        "id": "vmd0054_v1_1",
        "title": "VMD0054 Estimating Leakage from Displacement of Agricultural Activities",
        "title_id": "VMD0054 Estimasi Kebocoran dari Perpindahan Kegiatan Pertanian",
        "version": "1.1",
        "document_date": "2026-01-13",
        "effective_date": "2026-01-13",
        "url": "https://verra.org/wp-content/uploads/2026/01/VMD0054-Estimating-Leakage-from-the-Displacement-of-Agricultural-Activities-v1.1_FINAL.pdf",
        "landing_page": VERRA_VMD0054,
    },
]

VM0033_SOURCE_DOCUMENTS = [
    {
        "id": "vm0033_v2_1",
        "title": "VM0033 Methodology for Tidal Wetland and Seagrass Restoration",
        "title_id": "VM0033 Metodologi Restorasi Lahan Basah Pasang Surut dan Lamun",
        "version": "2.1",
        "document_date": "2023-09-04",
        "effective_date": "2023-09-04",
        "url": VERRA_VM0033,
        "landing_page": VERRA_VM0033,
    },
    {
        "id": "vmd0051_v1_1",
        "title": "VMD0051 Methods for Monitoring Tidal Wetland Carbon Stock and GHG Changes",
        "title_id": "VMD0051 Metode Pemantauan Perubahan Stok Karbon dan GRK Lahan Basah Pasang Surut",
        "version": "1.1",
        "document_date": "2023-12-18",
        "effective_date": "2023-12-18",
        "url": VERRA_VMD0051,
        "landing_page": VERRA_VMD0051,
    },
]

VM0033_REVISION_NOTICES = [
    {
        "id": "vm0033_v3_0_public_consultation",
        "title": "Proposed revision to VM0033 (draft v3.0; not used by this review aid)",
        "title_id": "Usulan revisi VM0033 (draf v3.0; tidak digunakan oleh daftar periksa ini)",
        "version": "3.0 draft",
        "notice_date": "2026-09-03",
        "consultation_end": "2026-10-05",
        "status": "draft_not_effective",
        "url": VERRA_VM0033_REVISION_NOTICE,
    },
]

RULES = [
    {"key": "approach", "title": "Approach and applicability", "description": "Record the selected area-based or census-based approach, activity type, and evidence that the project meets that approach's applicability conditions.", "source": VERRA_VM0047, "required": True},
    {"key": "project_boundary_and_start", "title": "Project boundary and start date", "description": "Retain the georeferenced project boundary, version history, start date, eligibility evidence, and boundary updates used for accounting.", "source": VERRA_VM0047, "required": True},
    {"key": "land_eligibility_and_baseline", "title": "Land eligibility and baseline", "description": "Document prior land use, land eligibility, baseline scenario, historical evidence, and the basis for the selected reference period.", "source": VERRA_VM0047, "required": True},
    {"key": "additionality", "title": "Additionality and regulatory surplus", "description": "Retain the applicable additionality assessment and evidence for regulatory surplus, investment/barrier, or performance benchmark routes as required by the project and method.", "source": VERRA_VM0047, "required": True},
    {"key": "project_activities_and_monitoring", "title": "Project activities and monitoring plan", "description": "Record the activity schedule, implementation evidence, monitoring parameters, frequency, responsibilities, and changes from the validated plan.", "source": VERRA_VM0047, "required": True},
    {"key": "pool_selection_and_accounting", "title": "Carbon pools and accounting", "description": "List included/excluded pools, measurement methods, stock-change data, uncertainty, project emissions, and reasons for permitted exclusions.", "source": VERRA_VM0047, "required": True},
    {"key": "dynamic_performance_benchmark", "title": "Dynamic performance benchmark", "description": "For area-based projects, retain applicable control-plot design, matched project/control Stocking Index series, annual performance benchmark, and calculations for each monitoring/verification period.", "source": VERRA_VM0047, "required": True, "approach": "area_based"},
    {"key": "stocking_index_specification", "title": "Stocking Index specification and resolution", "description": "Record product/provider, pixel size, calibration/validation relationship to AGB, and current Verra listed-provider requirements; resolution alone does not establish compliance.", "source": VERRA_DSP, "required": True, "approach": "area_based"},
    {"key": "stocking_index_temporal_quality", "title": "Annual coverage, seasonality, and image quality", "description": "Record annual baseline/monitoring coverage, seasonal window, observation gaps, quality filters, sensor/product versions, and time-series comparability evidence.", "source": VERRA_DSP, "required": True, "approach": "area_based"},
    {"key": "census_eligibility_and_records", "title": "Census eligibility and planting records", "description": "For census-based projects, retain evidence for census eligibility, unchanged land use, direct planting, census/plot protocol, planting-unit counts, survival, and initial stock where applicable.", "source": VERRA_VM0047, "required": True, "approach": "census_based"},
    {"key": "emissions_and_uncertainty", "title": "Emission sources and uncertainty", "description": "Document applicable project GHG sources, measurement/model uncertainty, sampling and spatial design, correlation assumptions, and reproducible supporting calculations.", "source": VERRA_VM0047, "required": True},
    {"key": "leakage", "title": "Leakage and VMD0054 applicability", "description": "For area-based projects, document leakage applicability and the VMD0054 pathway, historical production/reference window, mitigation, cross-commodity treatment, factors, evidence, and monitoring duration. Census-based projects must document the method's stated treatment.", "source": VERRA_VMD0054, "required": True},
    {"key": "non_permanence_and_safeguards", "title": "Non-permanence and safeguards", "description": "Retain reversal-risk assessment/buffer evidence, safeguards, stakeholder engagement, grievance handling, and monitoring of identified risks where applicable.", "source": VERRA_VM0047, "required": True},
    {"key": "verification_package", "title": "Verification package and independent review", "description": "Keep traceable versions of monitoring reports, calculations, source data, reviewer findings, corrective actions, and submitted evidence for the verification period.", "source": VERRA_REVIEWER, "required": True},
]

VM0033_RULES = [
    {"key": "activity_and_habitat_eligibility", "title": "Activity and habitat eligibility", "description": "Record the restoration activity, tidal wetland or seagrass habitat, site conditions, eligibility evidence, and any method-specific exclusions for the selected project area.", "source": VERRA_VM0033, "required": True},
    {"key": "project_boundary_and_strata", "title": "Project boundary and habitat strata", "description": "Retain the georeferenced boundary version, habitat classification, strata or subareas, and documented changes used for this monitoring period.", "source": VERRA_VM0033, "required": True},
    {"key": "baseline_and_additionality", "title": "Baseline and additionality", "description": "Document the applicable baseline scenario, reference period, additionality route, evidence, and method-specific conditions for the selected restoration activity.", "source": VERRA_VM0033, "required": True},
    {"key": "biomass_pools_and_monitoring", "title": "Biomass pools and monitoring", "description": "Record included biomass pools, measurement or model methods, sampling design, monitoring dates, uncertainty, and reasons for permitted exclusions.", "source": VERRA_VM0033, "required": True},
    {"key": "soil_carbon_and_vmd0051", "title": "Soil carbon and VMD0051 monitoring", "description": "Record soil organic carbon depth, sampling interval, laboratory method, stock-change evidence, and the applicable VMD0051 procedures and limitations.", "source": VERRA_VMD0051, "required": True},
    {"key": "ghg_emissions_and_leakage", "title": "GHG emissions and leakage", "description": "Document applicable project and baseline greenhouse-gas sources, leakage applicability, factors, evidence, monitoring, and method-specific calculations.", "source": VERRA_VM0033, "required": True},
    {"key": "erosion_submergence_and_sea_level_risk", "title": "Erosion, submergence and sea-level risk", "description": "Retain applicable erosion and submergence monitoring, sea-level-rise risk assessment, area migration evidence, and the required current risk-tool outputs.", "source": VERRA_VM0033, "required": True},
    {"key": "uncertainty_and_reversal_risk", "title": "Uncertainty and reversal risk", "description": "Document measurement and model uncertainty, sampling design, correlation assumptions, permanence risks, and supporting evidence for the monitoring period.", "source": VERRA_VM0033, "required": True},
    {"key": "monitoring_report_and_independent_review", "title": "Monitoring report and independent review", "description": "Keep versioned monitoring reports, calculations, source data, reviewer findings, corrective actions, and submitted evidence for the verification period.", "source": VERRA_VM0033, "required": True},
]

RULE_TRANSLATIONS_ID = {
    "approach": ("Pendekatan dan penerapan", "Catat pendekatan berbasis area atau sensus yang dipilih, jenis kegiatan, serta bukti bahwa proyek memenuhi syarat penerapannya."),
    "project_boundary_and_start": ("Batas proyek dan tanggal mulai", "Simpan batas proyek geospasial, riwayat versinya, tanggal mulai, bukti kelayakan, serta pembaruan batas yang digunakan dalam akuntansi."),
    "land_eligibility_and_baseline": ("Kelayakan lahan dan baseline", "Dokumentasikan penggunaan lahan sebelumnya, kelayakan lahan, skenario baseline, bukti historis, dan dasar periode referensi yang dipilih."),
    "additionality": ("Additionality dan surplus regulasi", "Simpan penilaian additionality yang berlaku dan bukti surplus regulasi, jalur investasi/hambatan, atau tolok ukur kinerja sesuai kebutuhan proyek dan metodologi."),
    "project_activities_and_monitoring": ("Kegiatan proyek dan rencana pemantauan", "Catat jadwal kegiatan, bukti pelaksanaan, parameter dan frekuensi pemantauan, penanggung jawab, serta perubahan dari rencana tervalidasi."),
    "pool_selection_and_accounting": ("Pool karbon dan akuntansi", "Cantumkan pool yang dimasukkan atau dikecualikan, metode pengukuran, data perubahan stok, ketidakpastian, emisi proyek, dan alasan pengecualian yang diizinkan."),
    "dynamic_performance_benchmark": ("Tolok ukur kinerja dinamis", "Untuk proyek berbasis area, simpan rancangan plot kontrol yang berlaku, seri Stocking Index proyek/kontrol yang dipadankan, tolok ukur tahunan, dan perhitungan tiap periode."),
    "stocking_index_specification": ("Spesifikasi dan resolusi Stocking Index", "Catat produk/penyedia, ukuran piksel, kalibrasi/validasi terhadap AGB, serta persyaratan penyedia yang terdaftar di Verra saat ini; resolusi saja tidak membuktikan kepatuhan."),
    "stocking_index_temporal_quality": ("Cakupan tahunan, musim, dan mutu citra", "Catat cakupan baseline/pemantauan tahunan, jendela musim, celah observasi, filter mutu, versi sensor/produk, dan bukti keterbandingan deret waktu."),
    "census_eligibility_and_records": ("Kelayakan sensus dan catatan penanaman", "Untuk proyek sensus, simpan bukti kelayakan sensus, penggunaan lahan yang tidak berubah, penanaman langsung, protokol sensus/plot, jumlah unit tanam, kelangsungan hidup, dan stok awal bila berlaku."),
    "emissions_and_uncertainty": ("Emisi dan ketidakpastian", "Dokumentasikan sumber gas rumah kaca proyek yang berlaku, ketidakpastian pengukuran/model, rancangan sampling dan spasial, asumsi korelasi, serta perhitungan pendukung yang dapat diulang."),
    "leakage": ("Kebocoran dan penerapan VMD0054", "Untuk proyek berbasis area, dokumentasikan penerapan kebocoran dan jalur VMD0054, produksi/periode referensi historis, mitigasi, komoditas lintas sektor, faktor, bukti, dan durasi pemantauan. Proyek sensus harus mencatat perlakuan yang ditetapkan metodologi."),
    "non_permanence_and_safeguards": ("Ketidakpermanenan dan perlindungan", "Simpan penilaian risiko pembalikan/bukti buffer, perlindungan, pelibatan pemangku kepentingan, mekanisme pengaduan, dan pemantauan risiko yang teridentifikasi bila berlaku."),
    "verification_package": ("Paket verifikasi dan review independen", "Simpan versi laporan pemantauan, perhitungan, data sumber, temuan peninjau, tindakan korektif, dan bukti yang diajukan untuk periode verifikasi."),
    "activity_and_habitat_eligibility": ("Kelayakan kegiatan dan habitat", "Catat kegiatan restorasi, habitat lahan basah pasang surut atau lamun, kondisi lokasi, bukti kelayakan, serta pengecualian khusus metodologi untuk wilayah proyek."),
    "project_boundary_and_strata": ("Batas proyek dan strata habitat", "Simpan versi batas geospasial, klasifikasi habitat, strata atau subwilayah, serta perubahan yang didokumentasikan untuk periode pemantauan ini."),
    "baseline_and_additionality": ("Baseline dan additionality", "Dokumentasikan skenario baseline, periode referensi, jalur additionality, bukti, dan persyaratan metodologi untuk kegiatan restorasi yang dipilih."),
    "biomass_pools_and_monitoring": ("Pool biomassa dan pemantauan", "Catat pool biomassa yang dimasukkan, metode pengukuran atau model, rancangan sampling, tanggal pemantauan, ketidakpastian, dan alasan pengecualian yang diizinkan."),
    "soil_carbon_and_vmd0051": ("Karbon tanah dan pemantauan VMD0051", "Catat kedalaman SOC, interval sampling, metode laboratorium, bukti perubahan stok, serta prosedur dan batasan VMD0051 yang berlaku."),
    "ghg_emissions_and_leakage": ("Emisi GRK dan kebocoran", "Dokumentasikan sumber gas rumah kaca proyek dan baseline, penerapan kebocoran, faktor, bukti, pemantauan, dan perhitungan khusus metodologi yang berlaku."),
    "erosion_submergence_and_sea_level_risk": ("Erosi, penenggelaman, dan risiko kenaikan muka laut", "Simpan pemantauan erosi dan penenggelaman yang berlaku, penilaian risiko kenaikan muka laut, bukti migrasi area, dan keluaran perangkat risiko terkini yang diwajibkan."),
    "uncertainty_and_reversal_risk": ("Ketidakpastian dan risiko pembalikan", "Dokumentasikan ketidakpastian pengukuran dan model, rancangan sampling, asumsi korelasi, risiko permanensi, serta bukti pendukung periode pemantauan."),
    "monitoring_report_and_independent_review": ("Laporan pemantauan dan review independen", "Simpan laporan pemantauan berversi, perhitungan, data sumber, temuan reviewer, tindakan korektif, dan bukti yang diajukan untuk periode verifikasi."),
}

def normalize(value: str | None) -> str:
    return "".join((value or "").lower().replace(" ", "").replace("_", "").split())


def methodology_profile(methodology_id: str | None, version: str | None) -> dict | None:
    method = normalize(methodology_id)
    normalized_version = normalize(version)
    if method in {"vm0047", "verravm0047"} and normalized_version in {"1.1", "v1.1"}:
        return {
            "id": "vm0047_v1_1",
            "methodology_id": "VM0047",
            "version": "1.1",
            "pack_id": "verra-vm0047-v1.1-savegeo-review-aid",
            "rules": RULES,
            "sources": OFFICIAL_SOURCE_DOCUMENTS,
            "notices": [],
            "approach_options": ["area_based", "census_based"],
        }
    if method in {"vm0033", "verravm0033"} and normalized_version in {"2.1", "v2.1"}:
        return {
            "id": "vm0033_v2_1",
            "methodology_id": "VM0033",
            "version": "2.1",
            "pack_id": "verra-vm0033-v2.1-savegeo-review-aid",
            "rules": VM0033_RULES,
            "sources": VM0033_SOURCE_DOCUMENTS,
            "notices": VM0033_REVISION_NOTICES,
            "approach_options": [],
        }
    return None


def get_checklist(db: Session, principal: Principal, project_id: str) -> dict:
    authorize(db, project_id, principal, "accounting.read")
    project = db.get(DmrvProject, project_id)
    if project is None:
        raise DmrvError(404, "not_found", "Proyek tidak ditemukan.")
    profile = methodology_profile(project.methodology_id, project.methodology_version)
    supported = profile is not None
    assessment = db.execute(
        select(DmrvIntegrityRecord).where(
            DmrvIntegrityRecord.project_id == project_id,
            DmrvIntegrityRecord.category == "methodology_check",
            DmrvIntegrityRecord.record_key == "current",
        )
    ).scalar_one_or_none()
    approach_options = profile["approach_options"] if profile else []
    stored_approach = assessment.payload.get("approach") if assessment else None
    approach = stored_approach if stored_approach in approach_options else (approach_options[0] if approach_options else None)
    stored_pack_id = assessment.payload.get("pack_id") if assessment else None
    legacy_vm0047_record = bool(profile and profile["id"] == "vm0047_v1_1" and stored_pack_id is None)
    saved_is_compatible = bool(profile and (stored_pack_id == profile["pack_id"] or legacy_vm0047_record))
    saved_items = assessment.payload.get("items", []) if assessment and saved_is_compatible else []
    saved = {item["key"]: item for item in saved_items}
    rules = []
    for rule in profile["rules"] if profile else []:
        saved_item = saved.get(rule["key"], {})
        initial_status = "not_applicable" if rule.get("approach") and rule["approach"] != approach else "not_assessed"
        rule_key = str(rule["key"])
        title_id, description_id = RULE_TRANSLATIONS_ID[rule_key]
        rules.append({**rule, "title_id": title_id, "description_id": description_id,
                      "status": saved_item.get("status", initial_status),
                      "notes": saved_item.get("notes", ""), "evidence": saved_item.get("evidence", [])})
    return {
        "methodology_id": project.methodology_id,
        "methodology_version": project.methodology_version,
        "supported": supported,
        "pack_id": profile["pack_id"] if profile else None,
        # Kept for older API clients. The source check date below is not a reviewer approval.
        "reviewed_on": None,
        "source_checked_on": OFFICIAL_SOURCE_CHECKED_ON if supported else None,
        "official_sources": profile["sources"] if profile else [],
        "revision_notices": profile["notices"] if profile else [],
        "calculation_status": "not_implemented" if supported else None,
        "expert_review_status": "not_recorded_for_pack" if supported else None,
        "approach": approach if supported else None,
        "approach_options": approach_options,
        "items": rules,
        "record_id": assessment.id if assessment else None,
        "revision": assessment.revision if assessment else 0,
        "record_status": assessment.status if assessment else None,
        "qualification": (
            "Curated internal checklist based on linked public Verra resources. It is not exhaustive, does not replace the current methodology text or project-specific VVB review, and does not determine eligibility or certification."
            if supported else
            "No curated checklist is available for this exact methodology/version. Use the project's official methodology and reviewer guidance; do not apply another version's criteria."
        ),
        "qualification_id": "internal_review_aid" if supported else "unsupported_version",
    }


def validate_checklist(
    db: Session, project_id: str, approach: str | None, items: list[dict], pack_id: str | None = None
) -> dict:
    project = db.get(DmrvProject, project_id)
    profile = methodology_profile(project.methodology_id, project.methodology_version) if project else None
    if project is None or profile is None:
        raise DmrvError(422, "methodology_pack_unavailable", "Paket daftar periksa tidak tersedia untuk versi metodologi proyek ini.")
    if pack_id is not None and pack_id != profile["pack_id"]:
        raise DmrvError(409, "methodology_pack_changed", "Versi paket metodologi berubah. Muat ulang daftar periksa sebelum menyimpan.")
    approach_options = profile["approach_options"]
    if approach_options and approach not in approach_options:
        raise DmrvError(422, "methodology_approach_required", "Pilih pendekatan yang tersedia pada paket metodologi ini.")
    if not approach_options and approach is not None:
        raise DmrvError(422, "methodology_approach_not_applicable", "Paket metodologi ini tidak menggunakan pilihan pendekatan VM0047.")
    rules = profile["rules"]
    keys = {rule["key"] for rule in rules}
    if {item["key"] for item in items} != keys:
        raise DmrvError(422, "methodology_items_mismatch", "Daftar butir harus mengikuti paket metodologi proyek.")
    for item in items:
        rule = next(rule for rule in rules if rule["key"] == item["key"])
        conditional_approach = rule.get("approach")
        should_be_not_applicable = bool(conditional_approach and conditional_approach != approach)
        if (item["status"] == "not_applicable") != should_be_not_applicable:
            raise DmrvError(422, "methodology_applicability_mismatch", "Tandai butir bersyarat sesuai pendekatan proyek.")
    return profile
