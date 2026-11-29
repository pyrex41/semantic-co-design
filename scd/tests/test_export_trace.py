"""Phase 5A tests: Closed-loop WAL-to-sim-trace exporter & reusable stdlib modules.

Run: nix develop -c python3 -m scd.tests.test_export_trace
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from tool import check, compile as c11, sim, wasm
from tool.check import CheckFailure
from tool.examples.accepted_job.check import MUTANTS, mutate
from tool.host import Client, Cluster, bundle
from tool.host.conform import conform
from tool.schema import Schema

from scd.stdlib.accepted_job import AcceptedJob
from scd.stdlib.outbox import TransactionalOutbox
from scd.verify.export_trace import export_logs_to_trace, replay_exported_trace

ROOT = Path(__file__).resolve().parent.parent.parent
ACCEPTED_JOB_MANIFEST = ROOT / "tool" / "examples" / "accepted_job" / "node.json"


def _run_real_session(packed, directory: Path, *, crash_between: bool = True) -> list[Path]:
    """Run a real loopback OS process for accepted_job with requests, kill -9, and retry."""
    cluster = Cluster(packed, directory)
    client = Client(cluster.clients[0])
    try:
        cluster.start(0)
        # First submission: wait for reply so we have a complete write + ack + reply.
        client.send(("submit", 0, 7, 11))
        reply0 = client.wait(lambda o: o[:2] == ("reply", 0), 5.0)
        assert reply0 is not None, "real process did not answer initial submit"

        if crash_between:
            # Kill the OS process with SIGKILL and restart it on the same WAL dir.
            cluster.kill(0)
            cluster.start(0)

            # Retry the same key/digest (idempotent) + submit a second key + conflict.
            for req_id, key, digest in (
                (1, 7, 11),
                (2, 8, 22),
                (3, 7, 22),
            ):
                # After restart the node loads slots asynchronously; retry until answered.
                got = None
                for attempt in range(20):
                    rid = req_id * 100 + attempt
                    client.send(("submit", rid, key, digest))
                    got = client.wait(lambda o, r=rid: o[:2] == ("reply", r), 0.5)
                    if got is not None:
                        break
                assert got is not None, f"real process did not answer post-restart submit {(req_id, key, digest)}"
    finally:
        cluster.stop()
        client.close()
    return cluster.data


def test_closed_loop_good_node() -> None:
    """Real loopback WASM process (unedited spec) -> WAL export -> deterministic local replay."""
    schema = Schema(ACCEPTED_JOB_MANIFEST)
    with TemporaryDirectory(prefix="scd-closed-loop-good-") as tmp:
        work = Path(tmp)
        packed = bundle(schema, work / "bundle")
        node_dirs = _run_real_session(packed, work / "run", crash_between=True)

        # 1. Confirm real OS logs conform cleanly.
        facts = conform(schema, node_dirs, module=packed["wasm"])
        assert not facts["violations"], f"good node had violations: {facts['violations']}"
        assert facts["segments"] == 2, f"expected 2 segments (1 kill -9), got {facts['segments']}"

        # 2. Export WAL logs to sim-trace/2 JSON file.
        trace_path = work / "good.trace.json"
        trace = export_logs_to_trace(schema, node_dirs, out_path=trace_path)
        assert trace_path.is_file(), "good.trace.json was not written"
        assert trace["format"] == sim.FORMAT
        assert trace["seed"] is None
        assert len(trace["steps"]) >= 10
        assert any(s["kind"] == "crash" for s in trace["steps"])
        assert any(s["kind"] == "restart" for s in trace["steps"])

        # 3. Replay locally against both compiled native C and WASM step.
        native = c11.build(schema, work / "native", executable=False)
        res_native = replay_exported_trace(native, trace_path)
        assert res_native["ok"], f"native replay failed invariants: {res_native['violations']}"
        assert sim.dumps(res_native["trace"]) == trace_path.read_text()

        wasm_step = wasm.Wasm(schema, packed["wasm"])
        res_wasm = replay_exported_trace(wasm_step, trace)
        assert res_wasm["ok"], f"wasm replay failed invariants: {res_wasm['violations']}"

        # 4. Refinement of exported trace against unedited spec.shen passes.
        pairs = check.step_pairs([res_native["trace"]])
        checked = check.refinement(schema, native, pairs)
        assert checked > 0

        print(
            f"closed_loop_good: {len(trace['steps'])} steps exported ({facts['segments']} segments), "
            f"native replay {res_native['elapsed_ms']:.2f}ms, wasm replay {res_wasm['elapsed_ms']:.2f}ms, "
            f"0 violations, {checked} refined pairs"
        )


def test_closed_loop_pending_write_crashes() -> None:
    """Real OS process crashes with pending writes (both persisted and lost) export & replay cleanly."""
    schema = Schema(ACCEPTED_JOB_MANIFEST)
    with TemporaryDirectory(prefix="scd-closed-loop-pending-") as tmp:
        work = Path(tmp)
        packed = bundle(schema, work / "bundle")
        native = c11.build(schema, work / "native", executable=False)

        for point, expect_persisted, expect_lost in (
            ("synced:1", 1, 0),
            ("disk-torn:1", 0, 1),
        ):
            cluster = Cluster(packed, work / f"run_{point.replace(':', '_')}")
            client = Client(cluster.clients[0])
            try:
                cluster.start(0, point)
                client.send(("submit", 0, 7, 11))
                cluster.procs[0].wait(timeout=15)
                # Restart cleanly and retry the submission to completion.
                cluster.start(0)
                got = None
                for attempt in range(20):
                    rid = 10 + attempt
                    client.send(("submit", rid, 7, 11))
                    got = client.wait(lambda o, r=rid: o[:2] == ("reply", r), 0.5)
                    if got is not None:
                        break
                assert got is not None, f"{point}: post-restart retry not answered"
            finally:
                cluster.stop()
                client.close()

            trace = export_logs_to_trace(schema, cluster.data)
            first_crash = next(s for s in trace["steps"] if s["kind"] == "crash")
            assert first_crash["persisted"] == expect_persisted, (point, first_crash)
            assert first_crash["lost_writes"] == expect_lost, (point, first_crash)
            assert first_crash["draws"] == [expect_persisted], (point, first_crash)
            res = replay_exported_trace(native, trace)
            assert res["ok"], f"{point}: replay failed invariants: {res['violations']}"

        print("closed_loop_pending_write_crashes: synced:1 (persisted=1) and disk-torn:1 (lost=1) exported & replayed ok")


def test_killer_tooth_mutant_closed_loop() -> None:
    """Killer tooth: real OS process reply-before-ack mutant -> WAL export -> local replay reproduces inv.ok-is-durable in <100ms."""
    schema = Schema(ACCEPTED_JOB_MANIFEST)
    mutant = MUTANTS["reply-before-ack"]
    mutant_source = mutate(schema.source, mutant)

    with TemporaryDirectory(prefix="scd-closed-loop-mutant-") as tmp:
        work = Path(tmp)
        mutant_shen = work / "reply-before-ack.shen"
        mutant_shen.write_text(mutant_source)

        # 1. Build and run the mutant as a real loopback OS process.
        packed_mutant = bundle(schema, work / "mutant_bundle", source=mutant_source)
        node_dirs = _run_real_session(packed_mutant, work / "mutant_run", crash_between=True)

        # 2. Verify conform rejects it against unedited spec.shen (refinement failure).
        rejected_refinement = False
        try:
            conform(schema, node_dirs, module=packed_mutant["wasm"])
        except CheckFailure as exc:
            assert str(exc).startswith("refinement"), f"unexpected conform failure: {exc}"
            rejected_refinement = True
        assert rejected_refinement, "conform unexpectedly accepted reply-before-ack mutant"

        # Verify conform against the mutant's own source detects inv.ok-is-durable.
        own_facts = conform(schema, node_dirs, source_file=mutant_shen, module=packed_mutant["wasm"])
        own_violated = [name for name, _ in own_facts["violations"]]
        assert "inv.ok-is-durable" in own_violated, (
            f"expected inv.ok-is-durable in real mutant run, got {own_violated}"
        )

        # 3. Export the failing WAL logs to repro.trace.json.
        repro_path = work / "repro.trace.json"
        repro_trace = export_logs_to_trace(schema, node_dirs, out_path=repro_path)
        assert repro_path.is_file(), "repro.trace.json was not written"
        assert repro_trace["format"] == sim.FORMAT
        assert repro_trace["seed"] is None

        # 4. Replay locally against the compiled mutant step: must deterministically
        #    reproduce the EXACT inv.ok-is-durable failure in <100 ms!
        mutant_native = c11.build(schema, work / "mutant_native", mutant_source, executable=False)
        repro = replay_exported_trace(mutant_native, repro_path)
        violated_names = [name for name, _ in repro["violations"]]
        assert not repro["ok"], "replayed mutant trace unexpectedly passed invariants"
        assert "inv.ok-is-durable" in violated_names, (
            f"replayed trace did not reproduce inv.ok-is-durable: {repro['violations']}"
        )
        assert repro["elapsed_ms"] < 100.0, (
            f"local replay took {repro['elapsed_ms']:.2f}ms (expected <100ms)"
        )

        # 5. Exported mutant trace MUST fail refinement against unedited spec.shen
        #    and diverge when replayed against the unedited native binary.
        refinement_failed = False
        try:
            check.refinement(schema, mutant_native, check.step_pairs([repro["trace"]]))
        except CheckFailure as exc:
            assert str(exc).startswith("refinement"), f"unexpected error: {exc}"
            refinement_failed = True
        assert refinement_failed, "exported mutant trace unexpectedly refined unedited spec.shen"

        good_native = c11.build(schema, work / "good_native", executable=False)
        diverged = False
        try:
            replay_exported_trace(good_native, repro_path)
        except sim.Divergence:
            diverged = True
        assert diverged, "exported mutant trace unexpectedly replayed cleanly on unedited spec"

        print(
            f"killer_tooth_mutant: exported {len(repro_trace['steps'])} steps from real OS process, "
            f"local replay reproduced {violated_names} in {repro['elapsed_ms']:.2f}ms (<100ms); "
            f"refinement & good-spec replay both rejected"
        )


def test_stdlib_accepted_job() -> None:
    """Stdlib AcceptedJob: withdraw vs keep compile, disagree on post-cancel delivery, and reject rival witnesses."""
    mod_withdraw = AcceptedJob(policy="withdraw", max_slots=2, digest_equality=True, durability_boundary="fsync")
    mod_keep = AcceptedJob(policy="keep", max_slots=2, digest_equality=True, durability_boundary="fsync")

    assert mod_withdraw.assumptions()["policy"] == "withdraw"
    assert mod_withdraw.assumptions()["max_slots"] == 2
    assert mod_withdraw.assumptions()["durability_boundary"] == "fsync"
    assert mod_keep.assumptions()["policy"] == "keep"

    with TemporaryDirectory(prefix="scd-stdlib-accepted-job-") as tmp:
        work = Path(tmp)
        results = mod_withdraw.rival_witnesses(work)

        w = results["withdraw"]
        k = results["keep"]

        # Both policies pass their own contracts.
        assert w["own_violations"] == [], f"withdraw witness failed own contract: {w['own_violations']}"
        assert k["own_violations"] == [], f"keep witness failed own contract: {k['own_violations']}"

        # Policies disagree on post-cancel delivery reply!
        assert w["deliver_reply"] == ["reply", 2, "withdrawn", 0], f"unexpected withdraw reply: {w['deliver_reply']}"
        assert k["deliver_reply"] == ["reply", 2, "delivered", 0], f"unexpected keep reply: {k['deliver_reply']}"

        # Each policy's contract MUST reject the rival's witness!
        w_on_k = [name for name, _ in results["withdraw_contract_on_keep_witness"]]
        k_on_w = [name for name, _ in results["keep_contract_on_withdraw_witness"]]
        assert "inv.policy-post-cancel" in w_on_k, f"withdraw contract failed to reject keep witness: {w_on_k}"
        assert "inv.policy-post-cancel" in k_on_w, f"keep contract failed to reject withdraw witness: {k_on_w}"

        # Also verify both policies compile to freestanding zero-import WASM and replay their witnesses.
        packed_w = bundle(w["schema"], work / "wasm_withdraw")
        packed_k = bundle(k["schema"], work / "wasm_keep")
        wasm_w = wasm.Wasm(w["schema"], packed_w["wasm"])
        wasm_k = wasm.Wasm(k["schema"], packed_k["wasm"])
        assert Path(wasm_w.library).is_file() and Path(wasm_k.library).is_file()
        assert replay_exported_trace(wasm_w, w["trace"])["ok"]
        assert replay_exported_trace(wasm_k, k["trace"])["ok"]

    # Negative controls on invalid parameters.
    for bad_kwargs in (
        {"policy": "invalid"},
        {"max_slots": 0},
        {"durability_boundary": "none"},
    ):
        rejected = False
        try:
            AcceptedJob(**bad_kwargs)
        except ValueError:
            rejected = True
        assert rejected, f"AcceptedJob unexpectedly accepted {bad_kwargs}"

    print(
        f"stdlib_accepted_job: withdraw ({w['deliver_reply']}) vs keep ({k['deliver_reply']}) "
        f"compiled to native+WASM; rival contracts reject each other's witnesses ({w_on_k}, {k_on_w})"
    )


def test_stdlib_outbox() -> None:
    """Stdlib TransactionalOutbox: local-atomic (1), split-remote (2), remote-dedup retention law (1@9, 2@10)."""
    local = TransactionalOutbox(mode="local-atomic")
    split = TransactionalOutbox(mode="split-remote")
    dedup = TransactionalOutbox(mode="remote-dedup", retention_ticks=10)

    # 1. local-atomic: 1 effect on crash-before-commit + retry
    res_local = local.evaluate(retry_tick=1, crash_after_publish=True)
    assert res_local["committed_effects"] == 1 and res_local["at_most_once"] is True

    # 2. split-remote: 2 effects on crash-after-publish + retry
    res_split = split.evaluate(retry_tick=1, crash_after_publish=True)
    assert res_split["committed_effects"] == 2 and res_split["at_most_once"] is False

    # 3. remote-dedup with retention_ticks=10: retention-expiry law
    res_tick9 = dedup.evaluate(retry_tick=9, crash_after_publish=True)
    res_tick10 = dedup.evaluate(retry_tick=10, crash_after_publish=True)
    assert res_tick9["committed_effects"] == 1 and res_tick9["at_most_once"] is True, res_tick9
    assert res_tick10["committed_effects"] == 2 and res_tick10["at_most_once"] is False, res_tick10

    # 4. Distinguishing witnesses and assumption checker agreement across all 3 modes.
    for mod in (local, split, dedup):
        witnesses = mod.distinguishing_witnesses()
        assert len(witnesses) == 2
        assert all(w["matches_prediction"] for w in witnesses), f"prediction mismatch: {witnesses}"

    # 5. Negative controls on invalid parameters.
    for bad_kwargs in (
        {"mode": "bogus"},
        {"mode": "remote-dedup"},
        {"mode": "remote-dedup", "retention_ticks": 0},
        {"mode": "local-atomic", "retention_ticks": 10},
        {"mode": "split-remote", "retention_ticks": 10},
    ):
        rejected = False
        try:
            TransactionalOutbox(**bad_kwargs)
        except ValueError:
            rejected = True
        assert rejected, f"TransactionalOutbox unexpectedly accepted {bad_kwargs}"

    print(
        f"stdlib_outbox: local-atomic={res_local['committed_effects']}, "
        f"split-remote={res_split['committed_effects']}, "
        f"remote-dedup(retention=10): tick9={res_tick9['committed_effects']}, "
        f"tick10={res_tick10['committed_effects']}; all witnesses match assumption checker"
    )


def main() -> int:
    test_closed_loop_good_node()
    test_closed_loop_pending_write_crashes()
    test_killer_tooth_mutant_closed_loop()
    test_stdlib_accepted_job()
    test_stdlib_outbox()
    print("ALL PHASE 5A CLOSED-LOOP & STDLIB TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
