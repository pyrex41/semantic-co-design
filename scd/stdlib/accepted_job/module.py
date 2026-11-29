"""Parameterized AcceptedJob semantic module with configurable cancellation policy.

Supports two rival cancellation policies:
- ``policy="withdraw"``: ``cancel`` durably transitions a ``pending`` job to
  ``withdrawn``, so subsequent ``deliver`` returns ``withdrawn`` (no delivery).
- ``policy="keep"``: ``cancel`` acknowledges the caller without withdrawing the
  durable job, so subsequent ``deliver`` still executes and returns ``delivered``.
"""
from __future__ import annotations

from pathlib import Path

from tool import check, compile as c11, sim
from tool.schema import Schema
from scd.verify.export_trace import ScriptedWorkload

POLICIES = ("withdraw", "keep")
DURABILITY_BOUNDARIES = ("fsync", "f_fullfsync")


class AcceptedJob:
    """Reusable AcceptedJob semantic specification with explicit assumptions."""

    def __init__(
        self,
        *,
        policy: str = "withdraw",
        max_slots: int = 2,
        digest_equality: bool = True,
        durability_boundary: str = "fsync",
    ):
        if policy not in POLICIES:
            raise ValueError(f"policy must be one of {POLICIES}, got {policy!r}")
        if not isinstance(max_slots, int) or max_slots < 1:
            raise ValueError(f"max_slots must be a positive integer, got {max_slots!r}")
        if not isinstance(digest_equality, bool):
            raise ValueError(f"digest_equality must be a bool, got {digest_equality!r}")
        if durability_boundary not in DURABILITY_BOUNDARIES:
            raise ValueError(
                f"durability_boundary must be one of {DURABILITY_BOUNDARIES}, "
                f"got {durability_boundary!r}"
            )
        self.policy = policy
        self.max_slots = max_slots
        self.digest_equality = digest_equality
        self.durability_boundary = durability_boundary

    def assumptions(self) -> dict:
        """Explicit environment assumptions required by this module."""
        return {
            "policy": self.policy,
            "max_slots": self.max_slots,
            "digest_equality": self.digest_equality,
            "durability_boundary": self.durability_boundary,
            "atomic_row_write": True,
            "no_completion_across_crash": True,
        }

    def manifest(self, policy: str | None = None) -> dict:
        """Return a ``node.json``-compatible manifest dict."""
        pol = self.policy if policy is None else policy
        if pol not in POLICIES:
            raise ValueError(f"policy must be one of {POLICIES}, got {pol!r}")
        return {
            "name": f"accepted_job_{pol}",
            "spec": "spec.shen",
            "step": "job.step",
            "init": "job.init",
            "symbols": [
                "unknown", "free", "pending", "withdrawn", "delivered",
                "idle", "writing", "cancelling", "delivering",
                "ok", "conflict", "full", "missing",
            ],
            "state": [
                {"capacity": self.max_slots, "of": ["sym", "num", "num"]},
                ["sym", "num", "num", "num", "num"],
            ],
            "events": {
                "restart": {"role": "restart"},
                "submit": {"role": "request", "fields": ["num", "num", "num"]},
                "cancel": {"role": "request", "fields": ["num", "num"]},
                "deliver": {"role": "request", "fields": ["num", "num"]},
                "written": {"role": "disk-ack", "fields": ["num"]},
                "loaded": {
                    "role": "disk-read-result",
                    "fields": ["num", "num", "num", "sym", "num", "num"],
                },
            },
            "effects": {
                "read": {"role": "disk-read", "fields": ["num", "num"]},
                "write": {"role": "disk-write", "fields": ["num", "num", "sym", "num", "num"]},
                "reply": {"role": "output", "fields": ["num", "sym", "num"]},
            },
            "max_effects": max(2, self.max_slots),
            "invariants": {
                "file": "invariants.shen",
                "state": ["inv.one-row-per-key"],
                "trace": ["inv.ok-is-durable", "inv.policy-post-cancel"],
            },
        }

    def generate_spec(self, policy: str | None = None) -> str:
        """Generate the first-order Shen specification for ``policy``."""
        pol = self.policy if policy is None else policy
        if pol not in POLICIES:
            raise ValueError(f"policy must be one of {POLICIES}, got {pol!r}")

        init_slots = " ".join("[unknown 0 0]" for _ in range(self.max_slots))

        if self.digest_equality:
            decide_block = """(define job.decide
  [-1 _] [Jobs Pending] Req Key Digest ->
    (job.insert (job.free Jobs 0) [Jobs Pending] Req Key Digest)
  [Slot Digest] State Req _ Digest -> [State [[reply Req ok Slot]]]
  [Slot _] State Req _ _ -> [State [[reply Req conflict Slot]]])"""
        else:
            decide_block = """(define job.decide
  [-1 _] [Jobs Pending] Req Key Digest ->
    (job.insert (job.free Jobs 0) [Jobs Pending] Req Key Digest)
  [Slot _] State Req _ _ -> [State [[reply Req ok Slot]]])"""

        if pol == "withdraw":
            cancel_block = """(define job.cancel-slot
  [pending Key Digest] [Jobs [idle _ _ _ _]] Req Slot ->
    [[Jobs [cancelling Req Slot Key Digest]] [[write 0 Slot withdrawn Key Digest]]]
  [pending _ _] State _ _ -> [State []]
  [withdrawn _ _] State Req Slot -> [State [[reply Req ok Slot]]]
  [delivered _ _] State Req Slot -> [State [[reply Req conflict Slot]]]
  _ State Req Slot -> [State [[reply Req missing Slot]]])"""
        else:
            cancel_block = """(define job.cancel-slot
  [pending _ _] State Req Slot -> [State [[reply Req ok Slot]]]
  [delivered _ _] State Req Slot -> [State [[reply Req ok Slot]]]
  _ State Req Slot -> [State [[reply Req missing Slot]]])"""

        return f"""\\\\ AcceptedJob ({pol} policy, max_slots={self.max_slots}, durability={self.durability_boundary})

(define job.init
  _ _ -> [[{init_slots}] [idle 0 0 0 0]])

(define job.step
  _ [restart] -> [(job.init 0 0) (job.reads 0 (hd (job.init 0 0)))]
  State [loaded _ Slot Found Status Key Digest] -> [(job.load State Slot Found Status Key Digest) []]
  State [submit Req Key Digest] -> (job.submit State Req Key Digest)
  State [cancel Req Slot] -> (job.cancel State Req Slot)
  State [deliver Req Slot] -> (job.deliver State Req Slot)
  State [written _] -> (job.written State))

(define job.reads
  _ [] -> []
  Slot [_ | Jobs] -> [[read Slot Slot] | (job.reads (+ Slot 1) Jobs)])

(define job.load
  [Jobs Pending] Slot 1 Status Key Digest -> [(job.put Slot [Status Key Digest] Jobs) Pending]
  [Jobs Pending] Slot _ _ _ _ -> [(job.put Slot [free 0 0] Jobs) Pending])

(define job.ready?
  [] -> true
  [[unknown _ _] | _] -> false
  [_ | Jobs] -> (job.ready? Jobs))

(define job.submit
  [Jobs Pending] Req Key Digest ->
    (if (job.ready? Jobs)
        (job.decide (job.find Key Jobs 0) [Jobs Pending] Req Key Digest)
        [[Jobs Pending] []]))

(define job.find
  _ [] _ -> [-1 0]
  Key [[pending Key Digest] | _] Slot -> [Slot Digest]
  Key [[withdrawn Key Digest] | _] Slot -> [Slot Digest]
  Key [[delivered Key Digest] | _] Slot -> [Slot Digest]
  Key [_ | Jobs] Slot -> (job.find Key Jobs (+ Slot 1)))

{decide_block}

(define job.free
  [] _ -> -1
  [[free _ _] | _] Slot -> Slot
  [_ | Jobs] Slot -> (job.free Jobs (+ Slot 1)))

(define job.insert
  -1 [Jobs [idle A B C D]] Req _ _ -> [[Jobs [idle A B C D]] [[reply Req full 0]]]
  Slot [Jobs [idle _ _ _ _]] Req Key Digest ->
    [[Jobs [writing Req Slot Key Digest]] [[write 0 Slot pending Key Digest]]]
  _ State _ _ _ -> [State []])

(define job.at
  _ [] -> [unknown 0 0]
  0 [Job | _] -> Job
  N [_ | Jobs] -> (job.at (- N 1) Jobs))

(define job.cancel
  [Jobs Pending] Req Slot ->
    (if (job.ready? Jobs)
        (job.cancel-slot (job.at Slot Jobs) [Jobs Pending] Req Slot)
        [[Jobs Pending] []]))

{cancel_block}

(define job.deliver
  [Jobs Pending] Req Slot ->
    (if (job.ready? Jobs)
        (job.deliver-slot (job.at Slot Jobs) [Jobs Pending] Req Slot)
        [[Jobs Pending] []]))

(define job.deliver-slot
  [pending Key Digest] [Jobs [idle _ _ _ _]] Req Slot ->
    [[Jobs [delivering Req Slot Key Digest]] [[write 0 Slot delivered Key Digest]]]
  [pending _ _] State _ _ -> [State []]
  [delivered _ _] State Req Slot -> [State [[reply Req delivered Slot]]]
  [withdrawn _ _] State Req Slot -> [State [[reply Req withdrawn Slot]]]
  _ State Req Slot -> [State [[reply Req missing Slot]]])

(define job.written
  [Jobs [writing Req Slot Key Digest]] ->
    [[(job.put Slot [pending Key Digest] Jobs) [idle 0 0 0 0]] [[reply Req ok Slot]]]
  [Jobs [cancelling Req Slot Key Digest]] ->
    [[(job.put Slot [withdrawn Key Digest] Jobs) [idle 0 0 0 0]] [[reply Req ok Slot]]]
  [Jobs [delivering Req Slot Key Digest]] ->
    [[(job.put Slot [delivered Key Digest] Jobs) [idle 0 0 0 0]] [[reply Req delivered Slot]]]
  State -> [State []])

(define job.put
  _ _ [] -> []
  0 Row [_ | Jobs] -> [Row | Jobs]
  N Row [Job | Jobs] -> [Job | (job.put (- N 1) Row Jobs)])
"""

    def invariants(self, policy: str | None = None) -> str:
        """Generate Shen invariants encoding the contract for ``policy``."""
        pol = self.policy if policy is None else policy
        if pol not in POLICIES:
            raise ValueError(f"policy must be one of {POLICIES}, got {pol!r}")

        expected_post_cancel = "withdrawn" if pol == "withdraw" else "delivered"
        if self.digest_equality:
            row_match = """(define inv.has-row?
  _ _ _ [] -> false
  Slot Key Digest [[Slot _ Key Digest] | _] -> true
  Slot Key Digest [_ | Rows] -> (inv.has-row? Slot Key Digest Rows))"""
        else:
            row_match = """(define inv.has-row?
  _ _ _ [] -> false
  Slot Key _ [[Slot _ Key _] | _] -> true
  Slot Key Digest [_ | Rows] -> (inv.has-row? Slot Key Digest Rows))"""

        return f"""\\\\ AcceptedJob invariants ({pol} policy)

(define inv.one-row-per-key
  [_ _ Disks] -> (inv.each-disk Disks))

(define inv.each-disk
  [] -> true
  [Rows | Disks] -> (and (inv.distinct (inv.keys Rows)) (inv.each-disk Disks)))

(define inv.keys
  [] -> []
  [[_ _ Key _] | Rows] -> [Key | (inv.keys Rows)])

(define inv.distinct
  [] -> true
  [K | Ks] -> (and (not (element? K Ks)) (inv.distinct Ks)))

(define inv.ok-is-durable
  Steps -> (inv.check-ok Steps []))

(define inv.check-ok
  [] _ -> true
  [[client _ [submit Req Key Digest] _ _] | Steps] Reqs ->
    (inv.check-ok Steps [[Req submit Key Digest] | Reqs])
  [[client _ [cancel Req Slot] _ _] | Steps] Reqs ->
    (inv.check-ok Steps [[Req cancel Slot 0] | Reqs])
  [[client _ [deliver Req Slot] _ _] | Steps] Reqs ->
    (inv.check-ok Steps [[Req deliver Slot 0] | Reqs])
  [[_ _ _ [] _] | Steps] Reqs -> (inv.check-ok Steps Reqs)
  [[_ Node _ Effects [_ _ Disks]] | Steps] Reqs ->
    (if (inv.ok-effects Effects Reqs (nth (+ Node 1) Disks))
        (inv.check-ok Steps Reqs)
        [violated inv.ok-is-durable Effects Disks]))

(define inv.ok-effects
  [] _ _ -> true
  [[reply Req ok Slot] | Effects] Reqs Rows ->
    (if (inv.submit-durable? (inv.lookup Req Reqs) Slot Rows)
        (inv.ok-effects Effects Reqs Rows)
        false)
  [_ | Effects] Reqs Rows -> (inv.ok-effects Effects Reqs Rows))

(define inv.submit-durable?
  [submit Key Digest] Slot Rows -> (inv.has-row? Slot Key Digest Rows)
  _ _ _ -> true)

{row_match}

(define inv.lookup
  _ [] -> [none 0 0]
  Req [[Req Kind A B] | _] -> [Kind A B]
  Req [_ | Reqs] -> (inv.lookup Req Reqs))

\\\\ Post-cancel delivery contract for {pol}: after a cancelled slot receives
\\\\ [reply _ ok Slot], any subsequent deliver reply for that slot must be `{expected_post_cancel}`.
(define inv.policy-post-cancel
  Steps -> (inv.post-cancel Steps [] []))

(define inv.post-cancel
  [] _ _ -> true
  [[client _ [submit Req Key Digest] _ _] | Steps] Reqs Cancelled ->
    (inv.post-cancel Steps [[Req submit Key Digest] | Reqs] Cancelled)
  [[client _ [cancel Req Slot] _ _] | Steps] Reqs Cancelled ->
    (inv.post-cancel Steps [[Req cancel Slot 0] | Reqs] Cancelled)
  [[client _ [deliver Req Slot] _ _] | Steps] Reqs Cancelled ->
    (inv.post-cancel Steps [[Req deliver Slot 0] | Reqs] Cancelled)
  [[_ _ _ [] _] | Steps] Reqs Cancelled ->
    (inv.post-cancel Steps Reqs Cancelled)
  [[_ _ _ Effects _] | Steps] Reqs Cancelled ->
    (let Next (inv.track-cancels Effects Reqs Cancelled)
      (if (inv.deliver-ok? Effects Reqs Next)
          (inv.post-cancel Steps Reqs Next)
          [violated inv.policy-post-cancel {pol} Effects Next])))

(define inv.track-cancels
  [] _ Cancelled -> Cancelled
  [[reply Req ok Slot] | Effects] Reqs Cancelled ->
    (if (= (hd (inv.lookup Req Reqs)) cancel)
        (inv.track-cancels Effects Reqs [Slot | Cancelled])
        (inv.track-cancels Effects Reqs Cancelled))
  [_ | Effects] Reqs Cancelled -> (inv.track-cancels Effects Reqs Cancelled))

(define inv.deliver-ok?
  [] _ _ -> true
  [[reply Req Status Slot] | Effects] Reqs Cancelled ->
    (if (and (= (hd (inv.lookup Req Reqs)) deliver) (element? Slot Cancelled))
        (and (= Status {expected_post_cancel}) (inv.deliver-ok? Effects Reqs Cancelled))
        (inv.deliver-ok? Effects Reqs Cancelled))
  [_ | Effects] Reqs Cancelled -> (inv.deliver-ok? Effects Reqs Cancelled))
"""

    def materialize(self, directory: Path | str, policy: str | None = None) -> Schema:
        """Write ``node.json``, ``spec.shen``, and ``invariants.shen`` to ``directory``."""
        import json

        pol = self.policy if policy is None else policy
        out = Path(directory)
        out.mkdir(parents=True, exist_ok=True)
        manifest = self.manifest(pol)
        (out / "node.json").write_text(json.dumps(manifest, indent=2) + "\n")
        (out / "spec.shen").write_text(self.generate_spec(pol))
        (out / "invariants.shen").write_text(self.invariants(pol))
        return Schema(out / "node.json")

    def witness_actions(self, policy: str | None = None, *, key: int = 7, digest: int = 11):
        """Return scripted actions for the distinguishing post-cancel delivery witness."""
        pol = self.policy if policy is None else policy
        if pol not in POLICIES:
            raise ValueError(f"policy must be one of {POLICIES}, got {pol!r}")

        actions = [
            (["local", 0, ["loaded", slot, slot, 0, "unknown", 0, 0]], [])
            for slot in range(self.max_slots)
        ]
        # Submit job -> write -> sync -> ack -> reply ok 0
        actions += [
            (["client", 0, ["submit", 0, key, digest]], []),
            (["deliver", 0, ["submit", 0, key, digest]], []),
            (["sync", 0], []),
            (["local", 0, ["written", 0]], []),
        ]
        # Cancel slot 0
        actions += [
            (["client", 0, ["cancel", 1, 0]], []),
            (["deliver", 0, ["cancel", 1, 0]], []),
        ]
        if pol == "withdraw":
            actions += [
                (["sync", 0], []),
                (["local", 0, ["written", 0]], []),
            ]
        # Deliver slot 0
        actions += [
            (["client", 0, ["deliver", 2, 0]], []),
            (["deliver", 0, ["deliver", 2, 0]], []),
        ]
        if pol == "keep":
            actions += [
                (["sync", 0], []),
                (["local", 0, ["written", 0]], []),
            ]
        return actions

    def run_witness(self, work_dir: Path | str, policy: str | None = None, *, key: int = 7, digest: int = 11) -> dict:
        """Compile ``policy`` and execute the post-cancel delivery witness trace.

        Returns a dict with ``policy``, ``schema``, ``trace``, ``deliver_reply``,
        and ``own_violations``.
        """
        pol = self.policy if policy is None else policy
        work = Path(work_dir)
        schema = self.materialize(work / f"spec_{pol}", pol)
        native = c11.build(schema, work / f"build_{pol}", executable=False)
        actions = self.witness_actions(pol, key=key, digest=digest)
        requests = [(a[1], a[2]) for a, _ in actions if a[0] == "client"]
        workload = ScriptedWorkload(requests)
        prof = sim.profile(nodes=1, timed=False, budget={"crash": 0, "drop": 0, "dup": 0, "partition": 0})
        trace = sim.script(native, workload, prof, actions, seed=None)
        deliver_reply = next(
            eff
            for step in trace["steps"]
            for eff in step.get("effects", [])
            if eff[0] == "reply" and eff[1] == 2
        )
        own_violations = check.invariants(schema, [trace])[0]
        return {
            "policy": pol,
            "schema": schema,
            "trace": trace,
            "deliver_reply": deliver_reply,
            "own_violations": own_violations,
        }

    def rival_witnesses(self, work_dir: Path | str) -> dict:
        """Compile both rival policies and verify each rejects the other's witness."""
        w = self.run_witness(work_dir, "withdraw")
        k = self.run_witness(work_dir, "keep")
        withdraw_on_keep = check.invariants(w["schema"], [k["trace"]])[0]
        keep_on_withdraw = check.invariants(k["schema"], [w["trace"]])[0]
        return {
            "withdraw": w,
            "keep": k,
            "withdraw_contract_on_keep_witness": withdraw_on_keep,
            "keep_contract_on_withdraw_witness": keep_on_withdraw,
        }
