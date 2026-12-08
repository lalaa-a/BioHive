"""Zone-level cooperation (component 07 C): the contract net with holds, hosted by each Zone Agent.

Owner side    expected_gain() (A3) -> advertise() -> on_bid() -> close_windows(): score every bid with
              the OWNER's cost formula, reserve the winner (CAS), AWARD, BID_LOST to the others.
              Per-neighbour bid statistics are learned at every window close (estimators bid:<zone>,
              bidcost:<zone>); the ADVERTISE decision gets an outcome (bids received, winner).
Bidder side   on_advertisement(): stay silent when overloaded (Z1), else hold one eligible worker in
              the ledger and bid raw components; on_bid_lost(): release the hold.
Fairness (A5) help_given = neighbour tasks won by this zone's workers; help_received = own tasks
              awarded to a neighbour's worker.
"""
from __future__ import annotations

import math
from typing import TYPE_CHECKING, Optional, Sequence

from biohive_contracts import AgentMode, AutonomyLevel, DecisionType, Event, Priority, ZoneId, cost_seconds, zones_within
from biohive_contracts.models import Award, BidLost, OptionScore, TaskAdvertisement, TaskBid
from biohive_core.ledger import Conflict, LedgerError, Rejected

if TYPE_CHECKING:  # pragma: no cover
    from .zone_agent import ZoneAgent

TOP_OPTIONS = 5


def option_scores(rows) -> list[OptionScore]:
    """rows: (label, cost, terms) -> OptionScore with all eight terms (A6)."""
    return [OptionScore(option=label, cost_s=round(cost, 3), terms={k: round(v, 3) for k, v in terms.items()})
            for label, cost, terms in rows]


class ContractNet:
    def __init__(self, host: "ZoneAgent"):
        self.host = host
        self.open_ads: dict[str, dict] = {}
        self.my_holds: dict[str, tuple[str, float]] = {}  # remote task -> (my held worker, hold until)
        self.help_given = 0
        self.help_received = 0
        self.runners: dict[str, dict] = {}                # task -> ranked losing bids, kept for a DECLINE
        self.bid_msgs: dict[str, str] = {}                # bid_id -> TASK_BID message id (causation of AWARD / BID_LOST)

    def held_workers(self) -> set[str]:
        return {w for w, _ in self.my_holds.values()}

    def prune(self, now: float) -> None:
        self.my_holds = {k: v for k, v in self.my_holds.items() if v[1] > now}
        self.runners = {k: v for k, v in self.runners.items() if v["until"] > now}
        live = {p.bid_id for ad in self.open_ads.values() for _, p, _ in ad["bids"]}
        live |= {p.bid_id for r in self.runners.values() for _, p, _ in r["bids"]}
        self.bid_msgs = {k: v for k, v in self.bid_msgs.items() if k in live}

    def award_runner_up(self, tid: str) -> bool:
        """The winner DECLINEd: award the next-best bid of the same window without re-advertising."""
        h = self.host
        r = self.runners.pop(tid, None)
        now = h.clock.now()
        if r is None or now > r["until"]:
            return False
        excl = h.excluded(tid)
        for cost, p, terms in r["bids"]:
            if p.worker_id in excl:
                continue
            t = h.ledger.task(tid)
            if not t or t["state"] != "AVAILABLE":
                return False
            try:
                rsv = h.ledger.reserve_task(tid, p.worker_id, h.zone.value, t["version"], now, bid_id=p.bid_id)
            except (Rejected, Conflict):
                continue
            h._award(t, p.worker_id, rsv, p.bid_id, p.bidder_zone)
            self.help_received += 1
            c = p.components
            h.decision(DecisionType.AWARD, tid, p.worker_id, "runner-up bid after the winner declined (no re-advertising)",
                       option_scores([(f"{b[1].worker_id}@{b[1].bidder_zone.value}", b[0], b[2]) for b in r["bids"]]),
                       level=AutonomyLevel.L1,
                       predicted_finish=h.eta(tid, now + c.t_travel + c.t_queue + c.t_cong + c.t_handle))
            return True
        return False

    def dump(self) -> dict:
        return {"open_ads": {k: {"end": v["end"], "radius": v["radius"], "targets": v["targets"], "dec": v["dec"]}
                             for k, v in self.open_ads.items()},
                "my_holds": {k: list(v) for k, v in self.my_holds.items()},
                "help_given": self.help_given, "help_received": self.help_received}

    def load(self, d: dict) -> None:
        self.open_ads = {k: dict(v, bids=[]) for k, v in d.get("open_ads", {}).items()}
        self.my_holds = {k: (v[0], float(v[1])) for k, v in d.get("my_holds", {}).items()}
        self.help_given = int(d.get("help_given", 0))
        self.help_received = int(d.get("help_received", 0))

    # ---------------------------------------------------------------- expected gain (A3)
    def p_bid(self, zone: str) -> float:
        """Laplace-smoothed share of my advertisements to `zone` that received a bid from it."""
        s = self.host.est.stat(f"bid:{zone}")
        n = s.n if s else 0
        k = s.mean * n if s else 0.0
        return (k + 1.0) / (n + 2.0)

    def expected_gain(self, t: dict, local_finish: float, targets: Sequence[ZoneId]) -> tuple[float, float, dict]:
        """(local finish - expected best remote finish, chance that any target bids, per-zone detail).
        A neighbour that is spiking or forecast overloaded will not bid (Z1): p = 0."""
        h = self.host
        now = h.clock.now()
        default_cost = t["est_duration_s"] + 2 * h.travel_mean()      # a remote worker comes from further away
        p_none, best, detail = 1.0, math.inf, {}
        for z in targets:
            zv = z.value
            p = 0.0 if (h.signals.neighbour_spiking(zv) or h.neighbour_overloaded(zv)) else self.p_bid(zv)
            m = h.est.predict(f"bidcost:{zv}", default_cost)
            detail[zv] = {"p_bid": round(p, 3), "cost_s": round(m, 1)}
            p_none *= 1.0 - p
            if p > 0:
                best = min(best, m)
        remote = now + h.cfg["bid_window_s"] + best
        return local_finish - remote, 1.0 - p_none, detail

    # ---------------------------------------------------------------- owner side
    def advertise(self, t: dict, finish: float, why: str, targets: Optional[Sequence[ZoneId]] = None,
                  radius: Optional[int] = None, extra: str = "") -> bool:
        h = self.host
        now = h.clock.now()
        try:
            h.ledger.advertise(t["task_id"], h.zone.value, now)
        except (Rejected, Conflict, LedgerError):
            return False
        radius = radius or t["hops"] + 1
        targets = list(targets) if targets is not None else zones_within(h.zone, radius)
        ad = TaskAdvertisement(task_id=t["task_id"], origin_zone=h.zone, task_type=t["task_type"], location=t["graph_node"],
                               priority=Priority(t["priority"]), estimated_duration_s=t["est_duration_s"],
                               required_capabilities=[c for c in t["required_caps"].split(",") if c],
                               deadline_sim=t["deadline_sim"], bid_window_s=h.cfg["bid_window_s"], hops=min(2, t["hops"]),
                               radius=min(3, radius))
        for z in targets:
            h.send(Event.TASK_ADVERTISEMENT, ad, correlation_id=t["order_id"] or t["task_id"], zone=z.value)
            h.period_msgs += 1
        beliefs = ["zone:load", "param:advertise_margin_s"] + [f"forecast:{z.value}" for z in targets]
        rec = h.decision(DecisionType.ADVERTISE, t["task_id"], ",".join(z.value for z in targets),
                         f"{why}; margin {h.margin:g}s{extra}", level=AutonomyLevel.L1, predicted_finish=finish,
                         beliefs=beliefs)
        self.open_ads[t["task_id"]] = {"end": now + h.cfg["bid_window_s"], "bids": [], "radius": radius,
                                       "targets": [z.value for z in targets], "dec": rec.decision_id}
        return True

    def on_bid(self, env, p: TaskBid) -> None:
        h = self.host
        ad = self.open_ads.get(p.task_id)
        if ad is None or h.clock.now() > ad["end"]:
            h.stats["late_bid"] += 1
            return
        if not h.ledger.available:
            return
        t = h.ledger.task(p.task_id)
        if t and t["state"] == "ADVERTISED":
            try:
                h.ledger.first_bid(p.task_id, h.zone.value, h.clock.now())
            except (Rejected, Conflict):
                pass
        cost, terms = cost_seconds(p.components, h.cfg, h.clock.now(), t["deadline_sim"] if t else None)
        h.ledger.record_bid(p.bid_id, p.task_id, p.bidder_zone.value, p.worker_id, p.components.model_dump(), cost,
                            h.clock.now())
        ad["bids"].append((cost, p, terms))
        if env is not None:                               # handlers may be called directly (tests, replay)
            self.bid_msgs[p.bid_id] = env.message_id

    def close_windows(self) -> None:
        h = self.host
        now = h.clock.now()
        for tid, ad in sorted(self.open_ads.items()):
            if now < ad["end"]:
                continue
            del self.open_ads[tid]
            t = h.ledger.task(tid)
            if not t or t["state"] not in ("ADVERTISED", "BIDDING"):
                continue
            options = [(c, "bid", p, terms) for c, p, terms in ad["bids"]]
            local, removed = h._candidates(t, h.excluded(tid))
            options += [(c[0], "local", c, c[5]) for c in local[:1]]
            options.sort(key=lambda o: (o[0], o[2].worker_id if o[1] == "bid" else o[2][2]))
            won = None
            if t["state"] == "ADVERTISED" and options:
                # only local options (no bids arrived): back to AVAILABLE first
                t = h.ledger.no_bids(tid, h.zone.value, now)
            for cost, kind, obj, terms in options:
                try:
                    t = h.ledger.task(tid)
                    if kind == "bid":
                        rsv = h.ledger.reserve_task(tid, obj.worker_id, h.zone.value, t["version"], now, bid_id=obj.bid_id)
                        h._award(t, obj.worker_id, rsv, obj.bid_id, obj.bidder_zone)
                        won = (obj.worker_id, cost, kind, obj.components)
                        self.help_received += 1
                    else:
                        rsv = h.ledger.reserve_task(tid, obj[2], h.zone.value, t["version"], now)
                        h._award(t, obj[2], rsv, None, h.zone)
                        won = (obj[2], cost, kind, obj[4])
                    break
                except (Rejected, Conflict):
                    continue
            for cost, p, _ in ad["bids"]:
                if not won or p.worker_id != won[0]:
                    h.send(Event.BID_LOST, BidLost(task_id=tid, bid_id=p.bid_id, worker_id=p.worker_id,
                                                   bidder_zone=p.bidder_zone), correlation_id=tid,
                           causation_id=self.bid_msgs.get(p.bid_id))
                    h.period_msgs += 1
            # learn per-neighbour bid statistics (A3) and record the advertisement's outcome (R4)
            bidders = sorted({p.bidder_zone.value for _, p, _ in ad["bids"]})
            for z in ad["targets"]:
                h.est.update(f"bid:{z}", 1.0 if z in bidders else 0.0)
            for cost, p, _ in ad["bids"]:
                h.est.update(f"bidcost:{p.bidder_zone.value}", cost)
            if won and won[2] == "bid":
                rest = sorted([b for b in ad["bids"] if b[1].worker_id != won[0]], key=lambda b: (b[0], b[1].worker_id))
                if rest:
                    self.runners[tid] = {"until": now + h.cfg["lease_reserved_s"] + h.cfg["hold_extra_s"], "bids": rest}
            h.outcome(ad["dec"], bids=len(ad["bids"]), bidders=bidders, won_by=won[2] if won else None,
                      winner=won[0] if won else None)
            labels = [((o[2].worker_id + "@" + o[2].bidder_zone.value) if o[1] == "bid" else o[2][2] + "@local", o[0], o[3])
                      for o in options]
            opts = option_scores(labels[:max(TOP_OPTIONS, len(labels))])
            if won:
                c = won[3]
                h.decision(DecisionType.AWARD, tid, won[0], f"lowest cost of {len(options)} options ({won[2]})", opts,
                           removed, level=AutonomyLevel.L1,
                           predicted_finish=h.eta(tid, now + c.t_travel + c.t_queue + c.t_cong + c.t_handle))
            else:
                t = h.ledger.task(tid)
                if t["state"] in ("ADVERTISED", "BIDDING"):
                    h.ledger.no_bids(tid, h.zone.value, now)
                h.decision(DecisionType.AWARD, tid, None, "no valid bid: hops + 1", opts, removed, level=AutonomyLevel.L1)

    # ---------------------------------------------------------------- bidder side
    def on_advertisement(self, env, p: TaskAdvertisement) -> None:
        h = self.host
        if not h.cooperation or not h.allocate or p.origin_zone == h.zone or h.mode == AgentMode.DEGRADED:
            return
        if not h.ledger.available:
            return
        why = h.overloaded_reason()
        if why:                                         # self-protection (Z1): an overloaded zone never bids
            h.stats["bid_suppressed"] += 1
            h.decision(DecisionType.BID, p.task_id, None, f"silent: {why}", beliefs=["zone:load"], level=AutonomyLevel.L1)
            return
        t = h.ledger.task(p.task_id)
        if not t or h.stopped(t):
            return
        cands, removed = h._candidates(t, set(), for_bid=True)
        now = h.clock.now()
        for cost, _, wid, w, comp, terms, _behind in cands:
            until = now + p.bid_window_s + h.cfg["hold_extra_s"]
            hold = h.ledger.place_hold(wid, p.task_id, h.zone.value, until, now)
            if not hold:
                continue
            self.my_holds[p.task_id] = (wid, until)
            bid = TaskBid(bid_id=f"BID-{h.zone.value}-{hold}", task_id=p.task_id, bidder_zone=h.zone, worker_id=wid,
                          components=comp, bidder_cost_s=cost, hold_until_sim=until)
            h.send(Event.TASK_BID, bid, correlation_id=p.task_id, zone=p.origin_zone.value, causation_id=env.message_id)
            h.period_msgs += 1
            h.decision(DecisionType.BID, p.task_id, wid, f"help zone {p.origin_zone.value}",
                       option_scores([(c[2], c[0], c[5]) for c in cands[:TOP_OPTIONS]]), removed,
                       beliefs=[f"worker:{wid}", "zone:load"], level=AutonomyLevel.L1)
            return

    def on_bid_lost(self, env, p: BidLost) -> None:
        h = self.host
        if p.bidder_zone != h.zone:
            return
        if self.my_holds.get(p.task_id, (None,))[0] == p.worker_id:
            del self.my_holds[p.task_id]
        try:
            h.ledger.release_hold(p.worker_id, p.task_id)
        except LedgerError:
            pass

    def on_award_seen(self, env, p: Award) -> None:
        """Every AWARD passes the resource command topics: count help given (A5) and forget the hold."""
        h = self.host
        if p.bid_id and p.worker_zone == h.zone and p.owner_zone != h.zone:
            if self.my_holds.pop(p.task_id, None) is not None:
                self.help_given += 1
