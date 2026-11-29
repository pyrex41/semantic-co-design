"""Phase 5B end-to-end closed-loop CLI tests (`scd judge --export-trace` + `scd replay`).

Run: nix develop -c python3 -m scd.tests.test_cli_e2e
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from tool import sim
from tool.examples.accepted_job.check import MUTANTS, mutate
from tool.host import Client, Cluster, bundle
from tool.schema import Schema

ROOT = Path(__file__).resolve().parent.parent.parent
ACCEPTED_JOB_MANIFEST = ROOT / "tool" / "examples" / "accepted_job" / "node.json"


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "scd", *args],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=300,
    )


def _run_loopback_session(packed, directory: Path) -> list[Path]:
    """Run an accepted_job WASM node as a real loopback OS process with kill -9 + restart."""
    cluster = Cluster(packed, directory)
    client = Client(cluster.clients[0])
    try:
        cluster.start(0)
        client.send(("submit", 0, 7, 11))
        reply0 = client.wait(lambda o: o[:2] == ("reply", 0), 5.0)
        assert reply0 is not None, "real loopback process did not answer initial submit"

        # Kill with SIGKILL and restart on the same WAL directory.
        cluster.kill(0)
        cluster.start(0)

        for req_id, key, digest in ((1, 7, 11), (2, 8, 22)):
            got = None
            for attempt in range(20):
                rid = req_id * 100 + attempt
                client.send(("submit", rid, key, digest))
                got = client.wait(lambda o, r=rid: o[:2] == ("reply", r), 0.5)
                if got is not None:
                    break
            assert got is not None, f"post-restart submit {(req_id, key, digest)} not answered"
    finally:
        cluster.stop()
        client.close()
    return cluster.data


def test_cli_closed_loop_mutant_and_good() -> None:
    """Closed-loop CLI workflow:
    1. Mutant loopback run -> `scd judge --export-trace` fails (rc != 0) AND writes valid sim-trace/2.
    2. `scd replay` on exported mutant trace detects divergence against unedited spec (rc != 0).
    3. Good loopback run -> `scd judge --export-trace` exits 0 AND writes valid sim-trace/2.
    4. `scd replay` on exported good trace exits 0.
    """
    schema = Schema(ACCEPTED_JOB_MANIFEST)
    mutant_source = mutate(schema.source, MUTANTS["reply-before-ack"])

    with TemporaryDirectory(prefix="scd-cli-e2e-") as tmp:
        work = Path(tmp)

        # --- 1. Mutant loopback OS process ---
        mutant_shen = work / "reply-before-ack.shen"
        mutant_shen.write_text(mutant_source, encoding="utf-8")
        packed_mutant = bundle(schema, work / "mutant_bundle", source=mutant_source)
        mutant_dirs = _run_loopback_session(packed_mutant, work / "mutant_run")

        # --- 2. `scd judge <node.json> <dir> --export-trace <repro.json>` ---
        repro_path = work / "repro.json"
        res_bad_judge = run_cli(
            "judge",
            str(ACCEPTED_JOB_MANIFEST),
            *(str(d) for d in mutant_dirs),
            "--export-trace",
            str(repro_path),
        )
        assert res_bad_judge.returncode != 0, (
            f"scd judge unexpectedly accepted reply-before-ack mutant:\n"
            f"stdout={res_bad_judge.stdout}\nstderr={res_bad_judge.stderr}"
        )
        assert repro_path.is_file(), "scd judge did not write --export-trace file on failure"

        repro_trace = json.loads(repro_path.read_text(encoding="utf-8"))
        assert repro_trace["format"] == sim.FORMAT, f"unexpected format: {repro_trace.get('format')}"
        assert repro_trace["schema"] == "accepted_job", f"unexpected schema: {repro_trace.get('schema')}"
        assert repro_trace["seed"] is None, f"expected scripted seed=None, got {repro_trace.get('seed')}"
        assert len(repro_trace["steps"]) >= 6, f"expected >=6 steps, got {len(repro_trace['steps'])}"

        # Also verify `--source <mutant.shen> --export-trace` catches inv.ok-is-durable and still exports.
        repro_own_path = work / "repro_own.json"
        res_own_judge = run_cli(
            "judge",
            str(ACCEPTED_JOB_MANIFEST),
            *(str(d) for d in mutant_dirs),
            "--source",
            str(mutant_shen),
            "--export-trace",
            str(repro_own_path),
        )
        assert res_own_judge.returncode != 0, "scd judge with mutant --source unexpectedly exited 0"
        own_facts = json.loads(res_own_judge.stdout)
        own_violations = [name for name, _ in own_facts["violations"]]
        assert "inv.ok-is-durable" in own_violations, f"expected inv.ok-is-durable, got {own_violations}"
        assert repro_own_path.is_file(), "scd judge did not write --export-trace on invariant violation"

        # --- 3. `scd replay <node.json> <repro.json>` detects divergence ---
        res_bad_replay = run_cli("replay", str(ACCEPTED_JOB_MANIFEST), str(repro_path))
        assert res_bad_replay.returncode != 0, (
            f"scd replay unexpectedly accepted mutant trace:\n"
            f"stdout={res_bad_replay.stdout}\nstderr={res_bad_replay.stderr}"
        )
        assert "scd replay:" in res_bad_replay.stderr, (
            f"expected divergence diagnostic on stderr, got: {res_bad_replay.stderr!r}"
        )

        # --- 4. Good loopback OS process -> judge --export-trace exits 0 -> replay exits 0 ---
        packed_good = bundle(schema, work / "good_bundle")
        good_dirs = _run_loopback_session(packed_good, work / "good_run")

        good_trace_path = work / "good.json"
        res_good_judge = run_cli(
            "judge",
            str(ACCEPTED_JOB_MANIFEST),
            *(str(d) for d in good_dirs),
            "--export-trace",
            str(good_trace_path),
        )
        assert res_good_judge.returncode == 0, (
            f"scd judge failed on unedited accepted_job:\n"
            f"stdout={res_good_judge.stdout}\nstderr={res_good_judge.stderr}"
        )
        good_facts = json.loads(res_good_judge.stdout)
        assert good_facts["violations"] == [], f"unexpected violations: {good_facts['violations']}"
        assert good_trace_path.is_file(), "scd judge did not write --export-trace file on success"

        good_trace = json.loads(good_trace_path.read_text(encoding="utf-8"))
        assert good_trace["format"] == sim.FORMAT
        assert good_trace["schema"] == "accepted_job"
        assert good_trace["seed"] is None

        res_good_replay = run_cli("replay", str(ACCEPTED_JOB_MANIFEST), str(good_trace_path))
        assert res_good_replay.returncode == 0, (
            f"scd replay failed on good exported trace:\n"
            f"stdout={res_good_replay.stdout}\nstderr={res_good_replay.stderr}"
        )
        assert "replayed " in res_good_replay.stdout, f"unexpected replay stdout: {res_good_replay.stdout!r}"

        print(
            f"cli_closed_loop_e2e: mutant rejected & exported ({len(repro_trace['steps'])} steps) "
            f"-> replay diverged; good accepted & exported ({len(good_trace['steps'])} steps) "
            f"-> {res_good_replay.stdout.strip()}"
        )


def main() -> int:
    test_cli_closed_loop_mutant_and_good()
    print("ALL PHASE 5B CLI E2E TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
