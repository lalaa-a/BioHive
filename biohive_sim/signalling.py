"""Condition Monitoring and Signalling Engine (component 06), hosted by each Zone Agent.

A. Pressure fields   one field phi per aisle:  phi(t+dt) = phi * e^(-k dt) + deposits
   Deposits come from three INDEPENDENT source kinds (S1):
     occupancy  the aisle occupancy sensor (main deposit, v1.0 O measure)
     delay      own tasks in that aisle waiting longer than wait_target_s, or picks running T_ref_s late
     yield      movers that had to wait before entering the aisle (MOVEMENT_ALERT kind=YIELD)
   Each deposit is scaled by (1 - e^(-k dt)) so phi moves smoothly towards the evidence level.
   signals_mode = "threshold" (spec 16.4 ablation, S6) is the naive alternative: the raw evidence level
   against ONE threshold (congestion_activate), with no decay, no hysteresis and no dwell.
B. Signal rules      activate at congestion_activate, clear at congestion_recover only after
   min_signal_dwell_s (hysteresis + dwell); `sources` = source kinds seen in signal_source_window_s.
   Zone-level CRITICAL needs quorum_sources INDEPENDENT sources: two congested aisles, or one aisle
   plus an active WORKLOAD_SPIKE (S2). Active signals are republished with the SAME signal_id every
   min(6 x signal_refresh_s, ttl / 2) so the retained copy never expires while the condition lasts (S3).
   LOW_STOCK per SKU when available < reorder_min or cover < replen_critical_cover_min; it clears
   (RECOVERY) at low_stock_hysteresis x reorder_min (S4).
C. Receiving side    a neighbour's signal is stored as belief signal:<aisle> until its envelope expires.
   Relevance = share of this zone's planned routes (active tasks + top 5 waiting) through the aisle;
   relevance 0 -> ignored for routing and recorded as a SIGNAL decision (S5).
"""
from __future__ import annotations

import math
from typing import TYPE_CHECKING, Optional

from biohive_contracts import AutonomyLevel, DecisionType, Event, Severity, SignalType
from biohive_contracts.models import MovementAlert, Signal

if TYPE_CHECKING:  # pragma: no cover
    from .zone_agent import ZoneAgent

SOURCE_KINDS = ("occupancy", "delay", "yield")


class SignalEngine:
    def __init__(self, host: "ZoneAgent"):
        self.host = host
        self.phi: dict[str, float] = {a: 0.0 for a in host.world.aisles_of(host.zone.value)}
        self.evidence: dict[str, dict[str, float]] = {a: {} for a in self.phi}   # aisle -> kind -> last deposit time
        self.yields: dict[str, list[float]] = {a: [] for a in self.phi}           # aisle -> YIELD alert times
        self.active_aisles: dict[str, dict] = {}       # aisle -> {"sid", "since", "pub", "dec"}
        self.zone_cong: Optional[dict] = None
        self.spike: Optional[dict] = None
        self.low_stock: dict[str, dict] = {}           # sku -> {"sid", "since", "pub", "dec"}
        self.picks: dict[str, list[tuple[float, int]]] = {}   # sku -> recent (time, units) picked here
        self.relevance: dict[str, float] = {}          # neighbour aisle -> last relevance
        self._since_stock = math.inf
        self._sig_n = 0

    # ---------------------------------------------------------------- state for snapshots / restarts
    def reset(self) -> None:
        """Forget volatile state (process restart). The id counter survives: signal ids stay unique."""
        n = self._sig_n
        self.__init__(self.host)          # type: ignore[misc]
        self._sig_n = n

    def dump(self) -> dict:
        return {"phi": self.phi, "evidence": self.evidence, "active_aisles": self.active_aisles, "zone_cong": self.zone_cong,
                "spike": self.spike, "low_stock": self.low_stock, "relevance": self.relevance}

    def load(self, d: dict) -> None:
        self.phi.update({a: float(v) for a, v in d.get("phi", {}).items() if a in self.phi})
        for a, ev in d.get("evidence", {}).items():
            if a in self.evidence:
                self.evidence[a] = dict(ev)
        self.active_aisles = {a: dict(v) for a, v in d.get("active_aisles", {}).items()}
        self.zone_cong = d.get("zone_cong")
        self.spike = d.get("spike")
        self.low_stock = dict(d.get("low_stock", {}))
        self.relevance = dict(d.get("relevance", {}))

    # ---------------------------------------------------------------- publishing
    def _new_id(self) -> str:
        self._sig_n += 1
        return f"SIG-{self.host.zone.value}-{self._sig_n:05d}"

    def _publish(self, ev: Event, stype: SignalType, sid: str, severity: Severity, *, aisle: Optional[str] = None,
                 sku: Optional[str] = None, field: Optional[float] = None, value: Optional[float] = None,
                 sources: int = 1, clears: Optional[str] = None, act: Optional[float] = None,
                 rec: Optional[float] = None, activated: Optional[float] = None) -> None:
        h = self.host
        h.send(ev, Signal(signal_id=sid, signal=stype, zone=h.zone, severity=severity, aisle=aisle, sku=sku,
                          field=None if field is None else round(field, 4), value=value, sources=max(1, sources),
                          activation_threshold=act, recovery_threshold=rec,
                          activated_sim=h.clock.now() if activated is None else activated,
                          ttl_s=h.cfg["signal_ttl_s"], clears_signal_id=clears))

    def signal(self, ev: Event, stype: SignalType, severity: Severity, aisle: Optional[str] = None,
               field: Optional[float] = None, value: Optional[float] = None, sources: int = 1,
               clears: Optional[str] = None, act: Optional[float] = None, rec: Optional[float] = None,
               sku: Optional[str] = None) -> dict:
        """Publish a NEW signal (or its clearing) and record the decision. Returns the active-signal entry."""
        h = self.host
        sid = self._new_id()
        self._publish(ev, stype, sid, severity, aisle=aisle, sku=sku, field=field, value=value, sources=sources,
                      clears=clears, act=act, rec=rec)
        rec_ = h.decision(DecisionType.SIGNAL, aisle or sku or h.zone.value, stype.value,
                          f"field {None if field is None else round(field, 4)} value {value} sources {sources}",
                          beliefs=[f"field:{aisle}"] if aisle else ["zone:load"])
        h.signal_rows(sid, stype, aisle or sku or stype.value.lower(), severity, field, sources, clears)
        return {"sid": sid, "since": h.clock.now(), "pub": h.clock.now(), "dec": rec_.decision_id, "sources": sources,
                "severity": severity.value}

    def _clear(self, entry: dict, ev: Event, stype: SignalType, **kw) -> None:
        """Publish the clearing message and fill in the activation decision's outcome (R4)."""
        h = self.host
        self.signal(ev, stype, Severity.INFO, clears=entry["sid"], **kw)
        h.outcome(entry["dec"], active_s=round(h.clock.now() - entry["since"], 3), cleared_sim=h.clock.now())

    def refresh_period(self) -> float:
        cfg = self.host.cfg
        return min(cfg["signal_refresh_s"] * 6, cfg["signal_ttl_s"] / 2)

    def _refresh(self, entry: dict, ev: Event, stype: SignalType, **kw) -> None:
        """S3: same signal_id, updated field, new message id -> a live retained copy."""
        now = self.host.clock.now()
        if now - entry["pub"] < self.refresh_period():
            return
        entry["pub"] = now
        self._publish(ev, stype, entry["sid"], Severity(entry.get("severity", "WARNING")), activated=entry["since"], **kw)
        self.host.stats["signal_refresh"] += 1

    # ---------------------------------------------------------------- sensing (06 A/B)
    def sources(self, aisle: str) -> int:
        now, win = self.host.clock.now(), self.host.cfg["signal_source_window_s"]
        return sum(1 for k, t in self.evidence[aisle].items() if now - t <= win)

    def on_movement_alert(self, env, p: MovementAlert) -> None:
        if p.kind in ("YIELD", "STOPPED") and p.node in self.yields:   # a mover had to wait: movement evidence
            self.yields[p.node].append(self.host.clock.now())

    def sense(self, dt: float) -> None:
        h = self.host
        cfg = h.cfg
        now, k = h.clock.now(), cfg["field_decay_k"]
        act, rec, dwell = cfg["congestion_activate"], cfg["congestion_recover"], cfg["min_signal_dwell_s"]
        win = cfg["signal_source_window_s"]
        field_mode = cfg["signals_mode"] != "threshold"
        if not field_mode:            # naive threshold (S6): one level, no decay, no hysteresis, no dwell
            rec, dwell = act - 1e-9, 0.0
        delays = h.aisle_delay_fraction()
        for a in self.phi:
            occ = h.world.occupancy(a)
            ys = self.yields[a] = [t for t in self.yields[a] if now - t <= win]
            delay = delays.get(a, 0.0)
            yld = min(1.0, len(ys) / max(1, h.world.capacity.get(a) or 1) * cfg["field_yield_gain"])
            level = occ + cfg["field_w_delay"] * delay + cfg["field_w_yield"] * yld
            if field_mode:
                self.phi[a] = self.phi[a] * math.exp(-k * dt) + (1 - math.exp(-k * dt)) * level
            else:
                self.phi[a] = level
            if occ >= rec:
                self.evidence[a]["occupancy"] = now
            if delay > 0:
                self.evidence[a]["delay"] = now
            if ys:
                self.evidence[a]["yield"] = now
            h.beliefs.set(f"field:{a}", round(self.phi[a], 4), "occupancy-sensor")
            src = self.sources(a)
            active = self.active_aisles.get(a)
            if active is None and self.phi[a] >= act:
                self.active_aisles[a] = self.signal(Event.CONGESTION, SignalType.CONGESTION, Severity.WARNING, a,
                                                    self.phi[a], round(occ, 3), sources=src, act=act, rec=rec)
            elif active and self.phi[a] <= rec and now - active["since"] >= dwell:
                del self.active_aisles[a]
                self._clear(active, Event.CONGESTION_CLEARED, SignalType.CONGESTION_CLEARED, aisle=a, field=self.phi[a],
                            value=round(occ, 3), act=act, rec=rec)
            elif active:
                active["sources"] = src
                self._refresh(active, Event.CONGESTION, SignalType.CONGESTION, aisle=a, field=self.phi[a],
                              value=round(occ, 3), sources=src, act=act, rec=rec)
        self._quorum()

    def zone_sources(self) -> int:
        """Independent sources for a zone-level signal: each congested aisle, plus an active spike."""
        return len(self.active_aisles) + (1 if self.spike is not None else 0)

    def _quorum(self) -> None:
        h = self.host
        now, q, need = h.clock.now(), self.zone_sources(), h.cfg["quorum_sources"]
        if self.zone_cong is None and q >= need and self.active_aisles:
            self.zone_cong = self.signal(Event.CONGESTION, SignalType.CONGESTION, Severity.CRITICAL, sources=q)
            self.zone_cong["severity"] = Severity.CRITICAL.value
        elif self.zone_cong and (q < need or not self.active_aisles) and now - self.zone_cong["since"] >= h.cfg["min_signal_dwell_s"]:
            z, self.zone_cong = self.zone_cong, None
            self._clear(z, Event.CONGESTION_CLEARED, SignalType.CONGESTION_CLEARED)
        elif self.zone_cong:
            self._refresh(self.zone_cong, Event.CONGESTION, SignalType.CONGESTION, sources=q)

    def workload(self, load_now: float, pending: int) -> None:
        h = self.host
        cfg = h.cfg
        now = h.clock.now()
        spike_on = load_now >= cfg["workload_spike"] or pending >= cfg["pending_spike"]
        if self.spike is None and spike_on:
            self.spike = self.signal(Event.WORKLOAD_SPIKE, SignalType.WORKLOAD_SPIKE, Severity.CRITICAL,
                                     value=round(load_now, 3), act=cfg["workload_spike"], rec=cfg["workload_recover"])
            self.spike["severity"] = Severity.CRITICAL.value
        elif self.spike and load_now <= cfg["workload_recover"] and pending < cfg["pending_spike"] / 2 \
                and now - self.spike["since"] >= cfg["min_signal_dwell_s"]:
            s, self.spike = self.spike, None
            self._clear(s, Event.WORKLOAD_NORMAL, SignalType.WORKLOAD_NORMAL, value=round(load_now, 3))
        elif self.spike:
            self._refresh(self.spike, Event.WORKLOAD_SPIKE, SignalType.WORKLOAD_SPIKE, value=round(load_now, 3),
                          act=cfg["workload_spike"], rec=cfg["workload_recover"])

    # ---------------------------------------------------------------- LOW_STOCK (S4)
    def on_pick(self, sku: Optional[str], units: int) -> None:
        if sku and units > 0:
            self.picks.setdefault(sku, []).append((self.host.clock.now(), units))

    def demand_per_min(self, sku: str, window_s: float = 300.0) -> float:
        now = self.host.clock.now()
        recent = [(t, u) for t, u in self.picks.get(sku, []) if now - t <= window_s]
        self.picks[sku] = recent
        return sum(u for _, u in recent) / (window_s / 60.0)

    def stock(self, dt: float) -> None:
        h = self.host
        cfg = h.cfg
        self._since_stock += dt
        if self._since_stock < cfg["stock_check_s"] or not h.ledger.available:
            return
        self._since_stock = 0.0
        now = h.clock.now()
        per_sku: dict[str, dict] = {}
        for r in h.ledger.zone_stock(h.zone.value):
            d = per_sku.setdefault(r["sku"], {"avail": 0, "reorder_min": r["reorder_min"], "locations": []})
            d["avail"] += r["on_hand"] - r["reserved"]
            d["locations"].append(r["location_id"])
        for sku, d in sorted(per_sku.items()):
            avail, rmin = d["avail"], d["reorder_min"]
            h.beliefs.set(f"stock:{sku}@{h.zone.value}", avail, "ledger-read-model", half_life_s=cfg["stock_belief_half_life_s"])
            dem = self.demand_per_min(sku)
            cover = avail / dem if dem > 0 else math.inf
            low = avail < rmin or cover < cfg["replen_critical_cover_min"]
            ok = avail >= cfg["low_stock_hysteresis"] * rmin and cover >= cfg["replen_critical_cover_min"]
            active = self.low_stock.get(sku)
            kw = dict(sku=sku, value=float(avail), act=float(rmin), rec=float(cfg["low_stock_hysteresis"] * rmin))
            if active is None and low:
                sev = Severity.CRITICAL if avail <= 0 else Severity.WARNING
                self.low_stock[sku] = self.signal(Event.LOW_STOCK, SignalType.LOW_STOCK, sev, **kw)
                self.low_stock[sku]["severity"] = sev.value
            elif active and ok and now - active["since"] >= cfg["min_signal_dwell_s"]:
                del self.low_stock[sku]
                self._clear(active, Event.LOW_STOCK, SignalType.RECOVERY, **kw)
            elif active:
                self._refresh(active, Event.LOW_STOCK, SignalType.LOW_STOCK, **kw)

    # ---------------------------------------------------------------- receiving side (06 C)
    def on_signal(self, env, p: Signal) -> None:
        h = self.host
        if p.zone == h.zone:
            return
        if p.signal in (SignalType.WORKLOAD_SPIKE, SignalType.WORKLOAD_NORMAL):
            key = f"signal:workload-{p.zone.value}"
            if p.signal == SignalType.WORKLOAD_SPIKE:
                h.beliefs.set(key, {"sid": p.signal_id, "expires_sim": env.expires_at_sim, "zone": p.zone.value},
                              env.sender, half_life_s=h.cfg["signal_ttl_s"])
            else:
                h.beliefs.drop(key)
            return
        if not p.aisle:
            return
        key = f"signal:{p.aisle}"
        if p.signal in (SignalType.CONGESTION, SignalType.AISLE_BLOCKED):
            rel = self.relevance_of(p.aisle)
            prev = self.relevance.get(p.aisle)
            self.relevance[p.aisle] = rel
            h.beliefs.set(key, {"sid": p.signal_id, "zone": p.zone.value, "type": p.signal.value, "field": p.field,
                                "expires_sim": env.expires_at_sim, "relevance": round(rel, 3)},
                          env.sender, half_life_s=h.cfg["signal_ttl_s"])
            if prev is None or (prev == 0) != (rel == 0):
                why = "ignored: relevance 0" if rel == 0 else f"used: relevance {rel:.2f} (route cost raised)"
                h.decision(DecisionType.SIGNAL, p.aisle, None if rel == 0 else "AVOID", why, beliefs=[key],
                           level=AutonomyLevel.L0)
        else:
            h.beliefs.drop(key)
            self.relevance.pop(p.aisle, None)

    def relevance_of(self, aisle: str) -> float:
        """Share of this zone's planned routes (active tasks + top 5 waiting tasks) that touch the aisle."""
        h = self.host
        routes = h.planned_routes()
        if not routes:
            return 0.0
        hits = sum(1 for a, b in routes if aisle in (a, b) or aisle in h.world.route(a, b)[0])
        return hits / len(routes)

    def neighbour_signals(self, relevant_only: bool) -> set[str]:
        h = self.host
        now, out = h.clock.now(), set()
        for key in h.beliefs.keys("signal:"):
            v = h.beliefs.get(key)
            if not isinstance(v, dict) or "expires_sim" not in v or key.startswith("signal:workload-"):
                continue
            if v["expires_sim"] <= now:                         # expired signals are never acted on (rule 6)
                h.beliefs.drop(key)
                continue
            aisle = key[len("signal:"):]
            if relevant_only and self.relevance.get(aisle, 0.0) <= 0 and v.get("type") != "AISLE_BLOCKED":
                continue
            out.add(aisle)
        return out

    def neighbour_spiking(self, zone: str) -> bool:
        v = self.host.beliefs.get(f"signal:workload-{zone}")
        return isinstance(v, dict) and v.get("expires_sim", 0) > self.host.clock.now()

    def congested(self, for_bid: bool = False) -> set[str]:
        """Aisles treated as congested: own active signals, relevant neighbour signals (all of them when
        pricing a bid for a neighbour's task), and blocked aisles."""
        return set(self.active_aisles) | self.neighbour_signals(relevant_only=not for_bid) | set(self.host.world.blocked)

    def active_signal_ids(self) -> list[str]:
        out = [e["sid"] for e in self.active_aisles.values()]
        out += [x["sid"] for x in (self.zone_cong, self.spike) if x]
        out += [e["sid"] for e in self.low_stock.values()]
        return out
