"""Windows acceptance entry point; writes evidence even for a skipped/failed run."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import struct
import subprocess
import sys
import tempfile
import time
import traceback

ROOT = Path(__file__).resolve().parents[2]


def now():
    return datetime.now(timezone.utc).isoformat()


def report_revision():
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, stderr=subprocess.DEVNULL,
                                       text=True, timeout=3).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def save(path, data):
    # Evidence is never overwritten; the containing run directory is always unique.
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def main(argv=None):
    case_names = ("deadline_safety", "ack_loss", "exit_125", "job_tree", "cleanup_marker")
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", type=Path, default=Path("acceptance-results"),
                   help="parent directory for a new run directory; existing runs are preserved")
    p.add_argument("--case", action="append", choices=case_names,
                   help="run a targeted check; omit for full acceptance")
    args = p.parse_args(argv)
    args.output.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="lmh-win-", dir=args.output.resolve()))
    summary = directory / "results.json"
    report = dict(schema_version=2, started_utc=now(), revision=report_revision(),
                  platform=platform.platform(), python=sys.version, observer_pid=os.getpid(),
                  windows_edition=platform.win32_edition() if os.name == "nt" else None,
                  python_bits=struct.calcsize("P") * 8, executable=sys.executable,
                  base_executable=sys._base_executable,
                  scope="targeted" if args.case else "full",
                  tool_sha256={p.name: sha256(p.read_bytes()).hexdigest()
                               for p in sorted(Path(__file__).parent.glob("*.py"))},
                  runner="github-hosted" if os.environ.get("GITHUB_ACTIONS") == "true" else "local",
                  status="RUNNING", tests=[])
    save(summary, report)
    print(f"Evidence: {summary}", flush=True)
    if os.name != "nt":
        report.update(status="NOT_RUN", reason="Native Windows required; no fixtures launched.", finished_utc=now())
        save(summary, report)
        return 2

    sys.path.insert(0, str(ROOT))
    import test_deadline
    import test_ack_loss
    import test_job_tree
    import test_cleanup_marker
    from test_processes import events

    cases = [
        ("deadline_safety", test_deadline.test),
        ("ack_loss", test_ack_loss.test),
        ("exit_125", test_ack_loss.exit125),
        ("job_tree", test_job_tree.test),
        ("cleanup_marker", test_cleanup_marker.test),
    ]
    if args.case:
        cases = [(name, execute) for name, execute in cases if name in args.case]
    interrupted = False
    for name, execute in cases:
        location = directory / name
        location.mkdir()
        row = dict(name=name, status="RUNNING", started_utc=now(), evidence={})
        report["tests"].append(row)
        save(summary, report)
        begin = time.monotonic()
        try:
            execute(location, row["evidence"])
        except (Exception, KeyboardInterrupt) as error:
            row.update(status="FAIL", error=str(error), error_type=type(error).__name__,
                       winerror=getattr(error, "winerror", None), traceback=traceback.format_exc())
            interrupted = isinstance(error, KeyboardInterrupt)
        else:
            row["status"] = "PASS"
        row["elapsed_s"] = round(time.monotonic() - begin, 3)
        try:
            row["events"] = [{"relative_dir": str(parent.relative_to(location)), **event}
                             for parent in sorted({p.parent for p in location.rglob("*.json")
                                                   if p.name != "config.json"})
                             for event in events(parent, "*") if "reporter_pid" in event]
            for event in row["events"]:
                allowed_pids = ("child_pid", "reporter_pid")
                if any(k in event for k in allowed_pids):
                    row.setdefault("fixture_pids", []).extend(event[k] for k in allowed_pids if k in event)
            def gate_pids(node):
                if isinstance(node, dict):
                    yield from node.get("gate_pids", [])
                    for value in node.values():
                        yield from gate_pids(value)
            row["fixture_pids"] = sorted((set(row.get("fixture_pids", [])) | set(gate_pids(row["evidence"])))
                                         - {report["observer_pid"]})
        except Exception as error:
            row.update(status="FAIL", evidence_error=repr(error))
        save(summary, report)
        print(f"{row['status']:4s} {name}" + (f": {row['error']}" if "error" in row else ""), flush=True)
        if interrupted or row["status"] != "PASS":
            # No new live attempts after a potentially uncleared Job.
            break
    report["finished_utc"] = now()
    report["status"] = "PASS" if (len(report["tests"]) == len(cases) and
                                  all(row["status"] == "PASS" for row in report["tests"])) else "FAIL"
    save(summary, report)
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
