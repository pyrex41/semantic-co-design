"""Thin exchange-session workload and fault adapter for the trading ledger.

Models the exact failure modes of `example/trading-engine`:
- Pre-opening cash adjustments arriving before the opening statement
- Delayed, duplicated, and out-of-order fills and cancels
- Partial fills, overfills, and duplicate order admissions
- Process crashes, restarts, and message drops/duplicates under `tool.sim`
"""
import random

from tool import sim

EXCHANGE_PROFILE = sim.profile(
    budget={"crash": 2, "drop": 2, "dup": 2},
    max_steps=160,
    fault_rate=0.08,
    crash_mid_rate=0.05,
    restart_rate=0.35,
    client_rate=0.35,
)


class ExchangeSession(sim.Workload):
    """Deterministic simulation workload emitting exchange and operator events.

    Every action is injected into the simulator network via `world.request`, so
    network delays, reordering, duplicates, drops, and node crashes apply to
    opening statements, order admissions, fills, cancels, and adjustments alike.
    """

    def __init__(
        self,
        steps=10,
        *,
        opening_usd=100,
        opening_btc=5,
        order_ids=(1, 2),
        prices=(10,),
        sizes=(1, 2),
        adjustments=(1, -1),
    ):
        self.steps = steps
        self.opening_usd = opening_usd
        self.opening_btc = opening_btc
        self.order_ids = tuple(order_ids)
        self.prices = tuple(prices)
        self.sizes = tuple(sizes)
        self.adjustments = tuple(adjustments)

    def initial(self, profile):
        # (next_request_id, remaining_actions)
        return (0, self.steps)

    def actions(self, world):
        _, remaining = world.client
        if remaining <= 0:
            return []
        acts = [("opening", self.opening_usd, self.opening_btc)]
        for asset in ("usd", "btc"):
            for delta in self.adjustments:
                acts.append(("adjust", asset, delta))
        for oid in self.order_ids:
            for side in ("buy", "sell"):
                for price in self.prices:
                    for qty in self.sizes:
                        acts.append(("admit", oid, side, price, qty))
            for price in self.prices:
                for qty in self.sizes:
                    acts.append(("fill", oid, price, qty))
            acts.append(("cancel", oid))
        return acts

    def apply(self, world, action, draw):
        req, remaining = world.client
        tag, *fields = action
        event = (tag, req, *fields)
        world.request(0, event, draw)
        world.client = (req + 1, remaining - 1)
        return {"node": 0, "event": event}


def loopback_script(seed, *, pre_opening_adjust=False):
    """Generate a sequence of exchange events for real loopback OS-process runs."""
    rng = random.Random(seed)
    events = []
    req = 0
    if pre_opening_adjust:
        events.append(("adjust", req, "usd", 1))
        req += 1
    else:
        # Always probe a pre-opening adjustment on half the seeds to exercise the guard.
        if seed % 2 == 0:
            events.append(("adjust", req, "usd", 1))
            req += 1
    events.append(("opening", req, 100, 5))
    req += 1
    for _ in range(8):
        kind = rng.choice(("admit", "fill", "cancel", "adjust", "opening"))
        oid = rng.choice((1, 2))
        if kind == "admit":
            events.append(("admit", req, oid, rng.choice(("buy", "sell")), 10, rng.choice((1, 2))))
        elif kind == "fill":
            events.append(("fill", req, oid, 10, rng.choice((1, 2))))
        elif kind == "cancel":
            events.append(("cancel", req, oid))
        elif kind == "adjust":
            events.append(("adjust", req, rng.choice(("usd", "btc")), rng.choice((1, -1))))
        else:
            events.append(("opening", req, 100, 5))
        req += 1
    return events
