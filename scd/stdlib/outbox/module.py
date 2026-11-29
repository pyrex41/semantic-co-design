"""Parameterized TransactionalOutbox semantic module.

Explicitly distinguishes three publication architectures and their assumptions:
- ``"local-atomic"``: job state and outbox emission share one local atomic
  transaction boundary (1 committed effect on crash/retry).
- ``"split-remote"``: worker state and remote provider commit independently
  without deduplication (2 committed effects on crash-after-publish + retry).
- ``"remote-dedup"``: worker and remote provider commit independently, with
  provider-side deduplication receipts valid for ``retention_ticks`` logical
  ticks (retention-expiry law: 1 effect at tick ``retention_ticks - 1``,
  2 effects at tick ``retention_ticks``).
"""
from __future__ import annotations

from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

MODES = ("local-atomic", "split-remote", "remote-dedup")


class TransactionalOutbox:
    """Reusable TransactionalOutbox semantic model, evaluator, and witness generator."""

    def __init__(self, *, mode: str = "local-atomic", retention_ticks: int | None = None):
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}, got {mode!r}")
        if mode == "remote-dedup":
            if not isinstance(retention_ticks, int) or isinstance(retention_ticks, bool) or retention_ticks < 1:
                raise ValueError(
                    f"remote-dedup requires a positive integer retention_ticks, got {retention_ticks!r}"
                )
        elif retention_ticks is not None:
            raise ValueError(
                f"retention_ticks is only valid for mode='remote-dedup', got {retention_ticks!r} for {mode!r}"
            )
        self.mode = mode
        self.retention_ticks = retention_ticks

    def assumptions(self) -> dict:
        """Explicit environment assumptions for the configured mode."""
        if self.mode == "local-atomic":
            return {
                "mode": self.mode,
                "atomic_commit_boundary": True,
                "shared_transaction_store": True,
                "provider_dedup": False,
                "retention_ticks": None,
                "at_most_once_on_retry": True,
            }
        if self.mode == "split-remote":
            return {
                "mode": self.mode,
                "atomic_commit_boundary": False,
                "shared_transaction_store": False,
                "provider_dedup": False,
                "retention_ticks": None,
                "at_most_once_on_retry": False,
            }
        return {
            "mode": self.mode,
            "atomic_commit_boundary": False,
            "shared_transaction_store": False,
            "provider_dedup": True,
            "retention_ticks": self.retention_ticks,
            "at_most_once_within_retention": True,
            "max_safe_retry_tick": self.retention_ticks - 1,
        }

    def check_assumptions(
        self,
        *,
        retry_tick: int = 1,
        crash_after_publish: bool = True,
    ) -> dict:
        """Predict whether at-most-once holds under the configured mode and scenario."""
        if not isinstance(retry_tick, int) or isinstance(retry_tick, bool) or retry_tick < 0:
            raise ValueError(f"retry_tick must be a non-negative integer, got {retry_tick!r}")

        if self.mode == "local-atomic":
            return {
                "mode": self.mode,
                "at_most_once_holds": True,
                "expected_effects": 1,
                "reason": "job mark and outbox effect share one atomic transaction",
            }
        if self.mode == "split-remote":
            if crash_after_publish:
                return {
                    "mode": self.mode,
                    "at_most_once_holds": False,
                    "expected_effects": 2,
                    "reason": "provider commits independently; crash before local mark causes duplicate publish on retry",
                }
            return {
                "mode": self.mode,
                "at_most_once_holds": True,
                "expected_effects": 1,
                "reason": "no crash between provider commit and local mark",
            }
        # remote-dedup
        if crash_after_publish and retry_tick >= self.retention_ticks:
            return {
                "mode": self.mode,
                "at_most_once_holds": False,
                "expected_effects": 2,
                "reason": (
                    f"retry at tick {retry_tick} reaches/exceeds retention window "
                    f"({self.retention_ticks} ticks); dedup receipt expired"
                ),
            }
        return {
            "mode": self.mode,
            "at_most_once_holds": True,
            "expected_effects": 1,
            "reason": (
                f"retry at tick {retry_tick} is within retention window "
                f"(< {self.retention_ticks} ticks); provider deduplicates"
            ),
        }

    def evaluate(
        self,
        *,
        job_id: str = "j",
        retry_tick: int = 1,
        crash_after_publish: bool = True,
    ) -> dict:
        """Execute the outbox protocol on real SQLite store(s) and count committed effects."""
        if not isinstance(retry_tick, int) or isinstance(retry_tick, bool) or retry_tick < 0:
            raise ValueError(f"retry_tick must be a non-negative integer, got {retry_tick!r}")

        if self.mode == "local-atomic":
            return self._eval_local_atomic(job_id, retry_tick, crash_after_publish)
        return self._eval_split(job_id, retry_tick, crash_after_publish)

    def _eval_local_atomic(self, job_id: str, retry_tick: int, crash_after_publish: bool) -> dict:
        with TemporaryDirectory(prefix="scd-outbox-local-") as directory:
            db_path = Path(directory) / "store.db"
            db = sqlite3.connect(db_path)
            attempts = []
            try:
                db.execute("CREATE TABLE job(id TEXT PRIMARY KEY, attempted INTEGER)")
                db.execute("CREATE TABLE effects(job TEXT)")
                db.execute("INSERT INTO job VALUES (?, 0)", (job_id,))
                db.commit()

                # Attempt 0 at tick 0: atomic local transaction.
                attempts.append((job_id, 0))
                db.execute("BEGIN")
                db.execute("INSERT INTO effects VALUES (?)", (job_id,))
                db.execute("UPDATE job SET attempted=1 WHERE id=?", (job_id,))
                if crash_after_publish:
                    # Crash before commit rolls back both effect and mark atomically.
                    db.rollback()
                    db.close()
                    db = sqlite3.connect(db_path)
                else:
                    db.commit()

                # Retry at retry_tick: only publishes if job is still pending.
                pending = not db.execute(
                    "SELECT attempted FROM job WHERE id=?", (job_id,)
                ).fetchone()[0]
                if pending:
                    attempts.append((job_id, retry_tick))
                    with db:
                        db.execute("INSERT INTO effects VALUES (?)", (job_id,))
                        db.execute("UPDATE job SET attempted=1 WHERE id=?", (job_id,))

                count = db.execute(
                    "SELECT count(*) FROM effects WHERE job=?", (job_id,)
                ).fetchone()[0]
            finally:
                db.close()

        return {
            "mode": self.mode,
            "job_id": job_id,
            "retry_tick": retry_tick,
            "crash_after_publish": crash_after_publish,
            "retention_ticks": self.retention_ticks,
            "attempts": tuple(attempts),
            "committed_effects": count,
            "at_most_once": count == 1,
        }

    def _eval_split(self, job_id: str, retry_tick: int, crash_after_publish: bool) -> dict:
        # Matches experiments/outbox/replay.py: independent worker.db and provider.db.
        with TemporaryDirectory(prefix="scd-outbox-split-") as directory:
            worker_path = Path(directory) / "worker.db"
            provider_path = Path(directory) / "provider.db"
            worker = sqlite3.connect(worker_path)
            provider = sqlite3.connect(provider_path)
            attempts = []
            try:
                worker.execute("CREATE TABLE job(id TEXT PRIMARY KEY, attempted INTEGER)")
                worker.execute("INSERT INTO job VALUES (?, 0)", (job_id,))
                worker.commit()
                provider.execute("CREATE TABLE effects(job TEXT)")
                provider.execute("CREATE TABLE receipts(job TEXT PRIMARY KEY, expires INTEGER)")
                provider.commit()

                schedule = (0, retry_tick) if crash_after_publish else (0,)
                for now in schedule:
                    if worker.execute(
                        "SELECT attempted FROM job WHERE id=?", (job_id,)
                    ).fetchone()[0]:
                        break
                    attempts.append((job_id, now))
                    with provider:
                        seen = provider.execute(
                            "SELECT 1 FROM receipts WHERE job=? AND expires > ?",
                            (job_id, now),
                        ).fetchone()
                        if not seen:
                            provider.execute("INSERT INTO effects VALUES (?)", (job_id,))
                            if self.retention_ticks is not None:
                                provider.execute(
                                    "INSERT OR REPLACE INTO receipts VALUES (?, ?)",
                                    (job_id, now + self.retention_ticks),
                                )
                    if now == 0 and crash_after_publish:
                        # Provider committed; worker crashes before recording local mark.
                        worker.close()
                        worker = sqlite3.connect(worker_path)
                    else:
                        with worker:
                            worker.execute("UPDATE job SET attempted=1 WHERE id=?", (job_id,))

                count = provider.execute(
                    "SELECT count(*) FROM effects WHERE job=?", (job_id,)
                ).fetchone()[0]
            finally:
                worker.close()
                provider.close()

        return {
            "mode": self.mode,
            "job_id": job_id,
            "retry_tick": retry_tick,
            "crash_after_publish": crash_after_publish,
            "retention_ticks": self.retention_ticks,
            "attempts": tuple(attempts),
            "committed_effects": count,
            "at_most_once": count == 1,
        }

    def distinguishing_witnesses(self) -> list[dict]:
        """Generate runnable witnesses that distinguish this mode's semantics."""
        if self.mode == "local-atomic":
            scenarios = [
                ("crash-before-commit-then-retry", 1, True),
                ("clean-commit-no-crash", 1, False),
            ]
        elif self.mode == "split-remote":
            scenarios = [
                ("crash-after-publish-duplicates", 1, True),
                ("no-crash-single-effect", 1, False),
            ]
        else:
            # Retention-expiry boundary law: 1 effect at retention-1, 2 at retention.
            scenarios = [
                ("within-retention-window", self.retention_ticks - 1, True),
                ("at-retention-expiry", self.retention_ticks, True),
            ]

        results = []
        for label, retry_tick, crash_after_publish in scenarios:
            predicted = self.check_assumptions(
                retry_tick=retry_tick, crash_after_publish=crash_after_publish
            )
            observed = self.evaluate(
                retry_tick=retry_tick, crash_after_publish=crash_after_publish
            )
            results.append({
                "label": label,
                "predicted": predicted,
                "observed": observed,
                "matches_prediction": (
                    observed["committed_effects"] == predicted["expected_effects"]
                    and observed["at_most_once"] == predicted["at_most_once_holds"]
                ),
            })
        return results
