"""Small synthetic stand-ins for the CMS downloads, shaped like the real files
(nested ZIP of CSVs with the MCD data-dictionary column names; PDFs with a
code table). Text is invented for tests; it is not CMS policy text."""
from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path


def _csv_bytes(header: list[str], rows: list[list]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return buf.getvalue().encode("utf-8")


def _package(path: Path, inner_name: str, tables: dict[str, tuple[list[str], list[list]]], readme: str) -> Path:
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as z:
        for name, (header, rows) in tables.items():
            z.writestr(f"{name}.csv", _csv_bytes(header, rows))
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(inner_name, inner.getvalue())
        z.writestr("readme_first.txt", readme)
        z.writestr("data.mdb", b"not a real access file")
    return path


CONTRACTOR_TABLES = {
    "contractor": (["contractor_id", "contractor_type_id", "contractor_version", "contractor_bus_name",
                    "contractor_number"],
                   [["1", "1", "1", "CGS Administrators, LLC", "15202"],
                    ["2", "1", "1", "Novitas Solutions, Inc.", "12502"]]),
    "contractor_jurisdiction": (["contractor_id", "contractor_type_id", "contractor_version", "state_id",
                                 "active_date", "term_date"],
                                [["1", "1", "1", "36", "2019-01-01 00:00:00", ""],
                                 ["2", "1", "1", "39", "2019-01-01 00:00:00", ""]]),
    "state_lookup": (["state_id", "state_abbrev", "description"], [["36", "OH", "Ohio"], ["39", "PA", "Pennsylvania"]]),
}

FACET_TEXT = ("<p>Facet joint interventions are covered for chronic axial neck or back pain when the pain has "
              "lasted at least three months and conservative care has failed.</p><ul><li>Diagnostic medial branch "
              "blocks must be performed under imaging guidance.</li><li>A second confirmatory block is required "
              "before radiofrequency ablation.</li></ul>")
FACET_DOCS = ("<p>The medical record must document pain duration, functional impairment, prior conservative "
              "therapy and the percentage of pain relief after each block.</p>")
CAPSULE_TEXT = ("<p>Capsule endoscopy is covered for suspected small bowel bleeding after upper and lower "
                "endoscopy are non-diagnostic.</p>")


def make_lcd_zip(path: Path) -> Path:
    lcd_cols = ["lcd_id", "lcd_version", "display_id", "title", "orig_det_eff_date", "rev_eff_date", "rev_end_date",
                "indication", "doc_reqs", "util_guide", "coding_guidelines", "associated_info", "status",
                "date_retired"]
    tables = {
        "lcd": (lcd_cols, [
            ["38765", "3", "", "Facet Joint Interventions for Pain Management", "2021-04-25 00:00:00",
             "2025-11-01 00:00:00", "", FACET_TEXT, FACET_DOCS, "<p>Limit to four sessions per year.</p>", "", "",
             "A", ""],
            ["38765", "2", "", "Facet Joint Interventions (old version)", "2021-04-25 00:00:00",
             "2023-01-01 00:00:00", "2025-10-31 00:00:00", "<p>old</p>", "", "", "", "", "A", ""],
            ["39000", "1", "", "Capsule Endoscopy", "2020-01-01 00:00:00", "2024-02-01 00:00:00", "",
             CAPSULE_TEXT, "", "", "", "", "A", ""],
        ]),
        "lcd_x_contractor": (["lcd_id", "lcd_version", "contractor_id", "contractor_type_id", "contractor_version"],
                             [["38765", "3", "1", "1", "1"], ["39000", "1", "2", "1", "1"]]),
        "lcd_related_documents": (["lcd_id", "lcd_version", "related_num", "r_article_id", "r_article_version"],
                                  [["38765", "3", "1", "58405", "4"]]),
        **CONTRACTOR_TABLES,
    }
    return _package(path, "current_lcd_csv.zip", tables, "Data as of 11/08/2026\nReleased 11/12/2026\n")


def make_article_zip(path: Path) -> Path:
    tables = {
        "article": (["article_id", "article_version", "display_id", "title", "article_eff_date", "article_end_date",
                     "description", "other_comments", "status", "date_retired"],
                    [["58405", "4", "", "Billing and Coding: Facet Joint Interventions for Pain Management",
                      "2025-11-01 00:00:00", "", "<p>Report one unit per level. Bilateral procedures use modifier "
                      "50.</p>", "", "A", ""]]),
        "article_x_hcpc_code_group": (["article_id", "article_version", "hcpc_code_group", "paragraph"],
                                      [["58405", "4", "1", "<p>Group 1: diagnostic and therapeutic facet "
                                                         "procedures.</p>"]]),
        "article_x_hcpc_code": (["article_id", "article_version", "hcpc_code_id", "hcpc_code_version",
                                 "hcpc_code_group", "range", "long_description", "short_description"],
                                [["58405", "4", "64490", "1", "1", "N", "licensed text", "lic"],
                                 ["58405", "4", "64493", "1", "1", "N", "licensed text", "lic"],
                                 ["58405", "4", "64633", "1", "1", "N", "licensed text", "lic"]]),
        "article_x_contractor": (["article_id", "article_version", "article_type", "contractor_id",
                                  "contractor_type_id", "contractor_version"], [["58405", "4", "1", "1", "1", "1"]]),
        "article_related_documents": (["article_id", "article_version", "related_num", "r_lcd_id", "r_lcd_version"],
                                      [["58405", "4", "1", "38765", "3"]]),
        "article_x_icd10_covered": (["article_id", "article_version", "icd10_code_id", "icd10_code_version",
                                     "icd10_covered_group", "description"], [["58405", "4", "M47.816", "1", "1", "x"]]),
        **CONTRACTOR_TABLES,
    }
    return _package(path, "current_article_csv.zip", tables, "Data as of 11/08/2026\n")


def make_ncd_zip(path: Path) -> Path:
    tables = {
        "ncd_trkg": (["NCD_id", "NCD_vrsn_num", "NCD_mnl_sect", "NCD_mnl_sect_title", "NCD_efctv_dt",
                      "itm_srvc_desc", "indctn_lmtn", "xref_txt", "othr_txt"],
                     [["999", "2", "160.99", "Test Nerve Stimulator", "2024-06-01", "<p>An implanted stimulator.</p>",
                       "<p>Covered nationally when trial stimulation gives at least 50 percent relief.</p>", "", ""]]),
    }
    return _package(path, "ncd_csv.zip", tables, "Data as of 11/08/2026\n")


def _text_pdf(path: Path, pages: list[list[str]]) -> Path:
    """One text line per entry, like pdfplumber sees the CMS lists."""
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(path), pagesize=letter)
    for lines in pages:
        y = 750
        for ln in lines:
            c.drawString(40, y, ln)
            y -= 14
        c.showPage()
    c.save()
    return path


def make_pa_pdf(path: Path) -> Path:
    """OPD layout: 'Code (i) Category<footnote>' headings, running date header, footnotes."""
    return _text_pdf(path, [
        ["March 2, 2026", "Appendix A", "(i) Blepharoplasty",
         "Code (i) Blepharoplasty, Blepharoptosis Repair, and Brow Ptosis Repair1",
         "15820 Eyelid procedure, lower", "67904 Eyelid repair, external approach",
         "Code (ii) Botulinum Toxin Injection", "J0585 Injection, toxin, per unit"],
        ["March 2, 2026", "Code Facet Joint Interventions4", "64490 Facet injection, cervical, first level",
         "64493 Facet injection, lumbar, first level", "4 CPT codes 64492 and 64495 will be removed on August 16, 2024.",
         "38"],
    ])


def make_wiser_pdf(path: Path) -> Path:
    """WISeR layout: 'Table A1. Title (NCD x)' headings that wrap, then a column header line."""
    return _text_pdf(path, [
        ["Table A1. Arthroscopic Lavage and Arthroscopic Debridement for the Osteoarthritic Knee (NCD",
         "150.9)", "Code Code description", "29877 Knee arthroscopy, debridement",
         "Table A7. Sacral Nerve Stimulation for Urinary Incontinence (NCD 230.18)",
         "Code Code description When Paired With", "64561a Implant sacral electrodes 64590a",
         "Table A13. Application of Bioengineered Skin Substitutes to Lower Extremity Chronic Non-Healing",
         "Wounds (LCD L35041) and Wound Application of CTPs, Lower Extremities (LCD L36690)",
         "WISeR removed some codes to align with a rule (90 FR",
         "53748) that went into effect on January 1, 2026.",
         "Code Code description", "15271 Skin substitute, trunk, first 25 sq cm"],
    ])


def make_opd_appendix_b_pdf(path: Path) -> Path:
    """OPD Appendix B: plain category line, then a column header line."""
    return _text_pdf(path, [
        ["Appendix B", "OPD PA Part B Associated Codes List",
         "Blepharoplasty, Blepharoptosis Repair, and Brow Ptosis Repair", "HCPCS HCPCS Description", "Codes",
         "00103 Anesthesia for eyelid surgery", "15820 Eyelid procedure, lower"],
        ["March 2, 2026", "HCPCS HCPCS Description", "Codes", "67875 Temporary eyelid closure",
         "Facet Joint Interventions", "HCPCS HCPCS Description", "77003 Fluoroscopic guidance"],
    ])


def make_guide_pdf(path: Path) -> Path:
    from reportlab.lib.pagesizes import letter
    from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate
    from reportlab.lib.styles import getSampleStyleSheet

    ss = getSampleStyleSheet()
    body = ("Section 4. Submitting a prior authorization request. The provider submits the request to the MAC "
            "with the beneficiary information, the procedure code, the facility, and the medical records that "
            "support medical necessity. The MAC postmarks a decision within ten business days for initial "
            "requests. An expedited review may be requested when the standard timeframe could jeopardize the "
            "life or health of the beneficiary.")
    codes = " ".join(["64490 64491 64492 64493 64494 64495 64633 64634 64635 64636"] * 5)
    doc = SimpleDocTemplate(str(path), pagesize=letter)
    doc.build([Paragraph(body, ss["Normal"]), PageBreak(), Paragraph("Appendix A codes " + codes, ss["Normal"])])
    return path

