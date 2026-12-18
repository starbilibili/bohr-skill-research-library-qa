"""Run only the bundled synthetic case. Persist with --keep-out DIR (or --dest NEW_DIRECTORY)."""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

EX = Path(__file__).resolve().parent
S = EX.parent / "scripts"
sys.path.insert(0, str(S))
from common import hashfile, load, signature, write


def execute(name, *args, code=0):
    r = subprocess.run(
        [sys.executable, "-B", S / (name + ".py"), *args], capture_output=True, text=True, timeout=90
    )
    if r.returncode != code:
        raise RuntimeError(f"{name} expected {code}, got {r.returncode}\n{r.stdout}\n{r.stderr}")
    return r.stdout


def run(base, stdlib=False):
    i, w, o = [base / k for k in ("input", "work", "output")]
    shutil.copytree(EX / "minimal_case", i)
    work = ["--work", w]
    case = ["--case", i / "case.json"]
    out = ["--output", o]
    execute(
        "vault_inventory",
        "--input",
        i,
        *case,
        *work,
        *out,
        "--task",
        i / "task.md",
        *(["--stdlib-only"] if stdlib else []),
    )
    assert load(o / "result.json")["status"] == "partial"
    execute("version_and_diff", *work)
    g = load(w / "version_graph.json")
    for args in (
        ["--search", "阈值 校准", "--questions-out", w / "questions.json"],
        ["--diff", g["version_diffs"][0]["lineage_id"]],
        ["--search", "drift", "--include-superseded"],
        ["--search", "独立复现误差分布"],
    ):
        execute("inspect_library", *work, *args)
    write(w / "qa_draft.json", load(EX / "minimal_case_replay.json"))
    execute("qa_auditor", *work, *case, "--draft", w / "qa_draft.json")
    write(w / "draft.md", "合成演练，仅限本次归档快照。")
    execute(
        "contract_compiler", *work, *case, *out, "--draft-report", w / "draft.md", "--append-missing-claims"
    )
    execute("consistency_auditor", *work, *case, *out)
    inv = load(w / "vault_inventory.json")
    qa = load(w / "qa_audit.json")
    report = load(w / "gate_report.json")
    assert len(report["gates"]) == 8 and report["status"] == load(o / "result.json")["status"] == "complete"
    r = base / "recovery"
    shutil.copytree(w, base / "recovery_work")
    execute("version_and_diff", "--work", base / "recovery_work", "--output", r, "--materialize")
    execute("version_and_diff", "--output", r, "--rollback", "--verify")
    assert not any(p.is_file() for p in (r / "library").rglob("*"))
    assert all(hashfile(i / d["path"]) == d["sha256"] for d in inv["documents"])
    return dict(
        summary=load(o / "result.json")["summary"],
        gates=len(report["gates"]),
        rollback="verified",
        fingerprint=signature([g["lineages"], g["version_diffs"], qa["citations"]]),
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--stdlib-only", action="store_true")
    p.add_argument("--keep-out", type=Path)
    p.add_argument("--dest", type=Path)
    a = p.parse_args()
    keep = a.keep_out or a.dest
    if keep:
        keep = keep.resolve()
        if keep.exists():
            if not keep.is_dir() or any(keep.iterdir()):
                p.error("--keep-out must be a new or empty directory")
        else:
            keep.mkdir(parents=True)
        stats = run(keep, a.stdlib_only)
        stats["kept_dir"] = str(keep)
        stats["artifacts"] = {
            name: str(keep / "output" / name)
            for name in (
                "result.json",
                "qa_report.md",
                "final_reply_brief.md",
                "evidence_citations.csv",
                "library_manifest.csv",
                "tool_trace.json",
            )
        }
        print(json.dumps(stats))
    else:
        with tempfile.TemporaryDirectory() as tmp:
            print(json.dumps(run(Path(tmp), a.stdlib_only)))
