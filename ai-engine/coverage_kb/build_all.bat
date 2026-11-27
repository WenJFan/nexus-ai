@echo off
REM Rebuild the coverage knowledge base from the files in data\cms\raw.
REM Run from Nexus-AI\ai-engine with the venv active:  coverage_kb\build_all.bat
setlocal
set RAW=..\data\cms\raw
set OPD_GUIDE=%RAW%\op-guide-opd-v37.pdf
set WISER_GUIDE=%RAW%\wiser-providersupplierguidev7_7_30_26.pdf

python -m coverage_kb.load_mcd load || exit /b 1

python -m coverage_kb.load_guides --pdf %OPD_GUIDE% --key OPD --title "OPD Prior Authorization Operational Guide" --effective 2026-03-02 --url https://www.cms.gov/files/document/opd-operational-guide.pdf --skip-pages 35-50 || exit /b 1
python -m coverage_kb.load_guides --pdf %WISER_GUIDE% --key WISER --title "WISeR Provider and Supplier Operational Guide (v7.0)" --effective 2026-07-24 --states AZ,NJ,OH,OK,TX,WA --url https://www.cms.gov/files/document/wiser-provider-supplier-guide.pdf --skip-pages 43-47,52-73 || exit /b 1

REM Code lists: the reviewed CSVs in data\cms\review are the source of truth.
REM To re-extract after CMS publishes a new guide, see README (pa_codes extract).
python -m coverage_kb.pa_codes load --program OPD || exit /b 1
python -m coverage_kb.pa_codes load --program WISER || exit /b 1

python -m coverage_kb.build_index %* || exit /b 1
echo.
echo Done. Try:  python -m coverage_kb.search "documentation for facet joint radiofrequency ablation" --state OH
