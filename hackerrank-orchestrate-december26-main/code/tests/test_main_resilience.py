import csv
import importlib.util
import json
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = CODE_DIR.parent
DATASET_DIR = REPO_ROOT / "dataset"

if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

_spec = importlib.util.spec_from_file_location("code_main", CODE_DIR / "main.py")
assert _spec is not None and _spec.loader is not None
main_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(main_mod)


def test_run_pipeline_falls_back_on_persistent_json_error(monkeypatch, tmp_path: Path):
    def always_fail(*args, **kwargs):
        raise json.JSONDecodeError("persistent bad json", "{bad", 1)

    monkeypatch.setattr(main_mod, "generate_plan", always_fail)

    out_csv = tmp_path / "out.csv"
    traces_dir = tmp_path / "cases"
    failed_dir = tmp_path / "failed"

    rows = main_mod.run_pipeline(
        input_csv=DATASET_DIR / "sample_marketing_requests.csv",
        output_csv=out_csv,
        start=0,
        end=2,
        dry_run=True,
        dataset_dir=DATASET_DIR,
        cache_path=tmp_path / "creatives.json",
        traces_dir=traces_dir,
        failed_dir=failed_dir,
        inspect_missing_creatives=False,
    )

    assert len(rows) == 2
    assert (failed_dir / "case_01.txt").exists()
    assert (failed_dir / "case_02.txt").exists()
    assert "JSONDecodeError" in (failed_dir / "case_01.txt").read_text(encoding="utf-8")

    with open(out_csv, encoding="utf-8", newline="") as f:
        parsed = list(csv.DictReader(f))
    assert [r["case_id"] for r in parsed] == ["case_01", "case_02"]
    assert "[fallback]" in parsed[0]["rationale"]


def test_start_end_and_resume_preserves_previous_rows(tmp_path: Path):
    out_csv = tmp_path / "out.csv"
    traces_dir = tmp_path / "cases"
    cache_path = tmp_path / "creatives.json"

    # Chunk 1: rows 0..2
    main_mod.run_pipeline(
        input_csv=DATASET_DIR / "sample_marketing_requests.csv",
        output_csv=out_csv,
        start=0,
        end=2,
        dry_run=True,
        dataset_dir=DATASET_DIR,
        cache_path=cache_path,
        traces_dir=traces_dir,
        failed_dir=tmp_path / "failed",
        inspect_missing_creatives=False,
    )
    # Chunk 2: rows 2..4 with --resume
    main_mod.run_pipeline(
        input_csv=DATASET_DIR / "sample_marketing_requests.csv",
        output_csv=out_csv,
        start=2,
        end=4,
        dry_run=True,
        resume=True,
        dataset_dir=DATASET_DIR,
        cache_path=cache_path,
        traces_dir=traces_dir,
        failed_dir=tmp_path / "failed",
        inspect_missing_creatives=False,
    )

    with open(out_csv, encoding="utf-8", newline="") as f:
        parsed = list(csv.DictReader(f))
    assert [r["case_id"] for r in parsed] == ["case_01", "case_02", "case_03", "case_04"]
