"""Command line entry point.

    python -m flight_tracker run           # one sweep, alert if warranted
    python -m flight_tracker days          # low-price-day table from history
    python -m flight_tracker test-alert    # prove the notification path works
    python -m flight_tracker verify        # one live query, sanity-check it
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import sys
import time
from typing import Callable, Dict, List, Optional, Tuple

from . import analysis, deadman, pipeline
from .booking import airline_url, carrier_of
from .config import Config, load_config
from .notify import BLURPLE, GREEN, Message, Notifier
from .sources import ScrapeError, get_source
from .sources.base import Offer, date_pairs
from .state import State, hours_since as _hours_since, parse_ts, utcnow

DEFAULT_CONFIG = "config.yaml"
DEFAULT_STATE = os.path.join("data", "state.json")


# ---------------------------------------------------------------------------
# formatting
# ---------------------------------------------------------------------------


def _money(value: float, currency: str = "USD") -> str:
    symbol = {"USD": "$", "EUR": "€", "GBP": "£"}.get(currency, "")
    return "%s%s" % (symbol, ("%.0f" % value))


def _pretty_date(value: str) -> str:
    return dt.date.fromisoformat(value).strftime("%a %b %-d")


REASON_TEXT = {
    "threshold": "under your %s threshold",
    "baseline": "%s below its own recent median",
    "percentile": "in the cheapest %s of fares we've logged",
}


def describe(deal: analysis.Deal, cfg: Config) -> str:
    bits: List[str] = []
    for reason in deal.reasons:
        if reason == "threshold":
            bits.append(
                REASON_TEXT[reason]
                % _money(
                    analysis.threshold_for(deal.offer, cfg), cfg.search.currency
                )
            )
        elif reason == "baseline" and deal.discount is not None:
            bits.append(REASON_TEXT[reason] % ("%.0f%%" % (deal.discount * 100)))
        elif reason == "percentile":
            bits.append(
                REASON_TEXT[reason] % ("%.0f%%" % (cfg.deals.cheap_percentile * 100))
            )
    return "; ".join(bits)


def _trip_fields(offer: Offer) -> List[Tuple[str, str]]:
    """The "When" and "Flight" fields every fare message carries."""
    airlines = ", ".join(offer.airlines) if offer.airlines else "see link"
    return [
        (
            "When",
            "%s \u2192 %s  \u00b7  %d nights"
            % (_pretty_date(offer.out_date), _pretty_date(offer.ret_date), offer.nights),
        ),
        (
            "Flight",
            "%s  \u00b7  %s\u2192%s  \u00b7  %s"
            % (
                _clock12(offer.dep_time).strip(),
                offer.dep_airport or "???",
                offer.arr_airport or "???",
                offer.flight_no or airlines,
            ),
        ),
    ]


def deal_message(deal: analysis.Deal, cfg: Config) -> Message:
    offer = deal.offer
    fields = _trip_fields(offer) + [
        ("Why", describe(deal, cfg) or "cheapest in this sweep"),
    ]
    if deal.baseline:
        fields.append(
            ("Recent median for these dates", _money(deal.baseline, offer.currency))
        )
    return Message(
        title="%s  ·  %s → %s  ·  %s"
        % (
            _money(offer.price, offer.currency),
            cfg.route.origin_label,
            cfg.route.destination_label,
            offer.label,
        ),
        fields=fields,
        url=offer.url,  # makes the embed title itself tappable
        urgent=True,
        color=GREEN,
        footer="Tap the title to book",
    )


def record_message(record: analysis.RecordLow, cfg: Config) -> Message:
    offer = record.offer
    age = ""
    hours = _hours_since(record.previous_seen)
    if hours is not None:
        age = " \u00b7 set %s ago" % (
            "%dh" % hours if hours < 48 else "%dd" % (hours / 24)
        )
    return Message(
        title="New low  \u00b7  %s  \u00b7  %s \u2192 %s  \u00b7  %s"
        % (
            _money(offer.price, offer.currency),
            cfg.route.origin_label,
            cfg.route.destination_label,
            offer.label,
        ),
        fields=[
            (
                "Beats the previous %s low" % analysis.stop_class(offer),
                "%s, down %s%s"
                % (_money(record.previous), _money(record.saving), age),
            ),
        ]
        + _trip_fields(offer),
        url=offer.url,
        color=BLURPLE,  # informational: no @here, this is not the $250 alarm
        footer="Still above your alert threshold \u00b7 tap the title to book",
    )


def days_table(stats: List[analysis.DayStat], cfg: Config, limit: int = 14) -> str:
    if not stats:
        return "No price history yet."
    rows = [
        "```",
        "%-14s %-14s %8s %-8s %s"
        % ("DEPART", "RETURN", "PRICE", "STOPS", ""),
    ]
    for stat in stats[:limit]:
        rows.append(
            "%-14s %-14s %8s %-8s %s"
            % (
                _pretty_date(stat.out_date),
                _pretty_date(stat.ret_date),
                _money(stat.price, cfg.search.currency),
                "nonstop" if not stat.stops else "%d stop" % stat.stops,
                "<- cheap day" if stat.cheap else "",
            )
        )
    rows.append("```")
    return "\n".join(rows)


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def _load_run_config(args: argparse.Namespace) -> Config:
    cfg = load_config(args.config)
    if getattr(args, "backend", None):
        cfg.source.backend = args.backend
    if getattr(args, "threshold", None) is not None:
        cfg.alerts.threshold_usd = args.threshold
    if getattr(args, "drills", None) is not None:
        cfg.source.drills_per_run = args.drills
    if getattr(args, "no_grid", False):
        cfg.grid.enabled = False
    return cfg


def _print_plan(plan_doc: Dict[str, object]) -> None:
    status = plan_doc.get("grid_status")
    print(
        "grid: %s | %s scans, %s failed, %s requests"
        % (status, plan_doc.get("grid_scans"), plan_doc.get("grid_failed"),
           plan_doc.get("grid_requests"))
    )
    for error in list(plan_doc.get("grid_errors") or [])[:3]:
        print("  ! %s" % str(error)[:200])
    shards = plan_doc.get("shards") or []
    print(
        "plan: %d full searches across %d shard(s)"
        % (sum(len(shard) for shard in shards), len(shards))
    )
    for key, reason, overdue, price in list(plan_doc.get("reasons") or [])[:8]:
        print(
            "  %-28s %-6s x%-5s %s"
            % (key, _money(price) if price else "?", overdue, reason)
        )


def cmd_plan(args: argparse.Namespace) -> int:
    """Stage 1 on its own: calendar scans + choosing the drills, to a file."""
    cfg = _load_run_config(args)
    state = State.load(args.state)
    plan_doc = pipeline.make_plan(cfg, state, shards=args.shards)
    _print_plan(plan_doc)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(plan_doc, fh)
    if args.github_output:
        # The non-empty shards become the next job's matrix: no point paying
        # for a runner that has nothing to search.
        busy = [i for i, shard in enumerate(plan_doc["shards"]) if shard]
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write("shards=%s\n" % json.dumps(busy))
    return 0


def cmd_sweep(args: argparse.Namespace) -> int:
    """Stage 2 on its own: one shard's full searches, to a file."""
    cfg = _load_run_config(args)
    with open(args.plan, "r", encoding="utf-8") as fh:
        plan_doc = json.load(fh)
    result = pipeline.run_drills(cfg, plan_doc, args.shard)
    print(
        "shard %d: %d searches -> %d fares, %d errors"
        % (args.shard, len(result["checked"]), len(result["offers"]), len(result["errors"]))
    )
    for error in result["errors"][:5]:
        print("  ! %s" % error[:200])
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(result, fh)
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    """Stage 3 on its own: fold shard results into state and alert."""
    cfg = _load_run_config(args)
    plan_doc: Dict[str, object] = {}
    if args.plan and os.path.exists(args.plan):
        with open(args.plan, "r", encoding="utf-8") as fh:
            plan_doc = json.load(fh)
    else:
        print("no plan: the plan stage failed, recording this run as empty")
    results = []
    for path in args.results:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                results.append(json.load(fh))
        except (OSError, ValueError) as exc:
            print("skipping unreadable result %s: %s" % (path, exc))
    state = State.load(args.state)
    code = _apply(cfg, state, plan_doc, results, args)
    state.save(args.state)
    return code


def cmd_run(args: argparse.Namespace) -> int:
    """All three stages in-process, one shard. For local and manual runs."""
    cfg = _load_run_config(args)
    state = State.load(args.state)
    plan_doc = pipeline.make_plan(cfg, state, shards=1)
    _print_plan(plan_doc)
    result = pipeline.run_drills(cfg, plan_doc, 0)
    code = _apply(cfg, state, plan_doc, [result], args)
    state.save(args.state)
    return code


def _apply(
    cfg: Config,
    state: State,
    plan_doc: Dict[str, object],
    results: List[Dict[str, object]],
    args: argparse.Namespace,
) -> int:
    notify = not getattr(args, "no_notify", False)
    notifier = Notifier.from_env(force_console=getattr(args, "console", False))
    now = utcnow()

    offers = pipeline.offers_from(results)
    errors: List[str] = [e for r in results for e in (r.get("errors") or [])]
    searched = sum(len(r.get("checked") or []) for r in results)

    print(
        "%s apply: %d shard result(s), %d searches, %d fares, %d errors"
        % (now.isoformat(timespec="seconds"), len(results), searched, len(offers), len(errors))
    )
    # Partial failures are normal (a date pair with no flights errors), but a
    # count alone can't tell you which kind you have.
    for error in errors[:5]:
        print("  ! %s" % str(error)[:200])
    if len(errors) > 5:
        print("  ! ...and %d more" % (len(errors) - 5))

    # Calendar scans and the planner's memory.
    for key, entry in dict(plan_doc.get("grid") or {}).items():
        state.grid[key] = entry
    for result in results:
        stamp = str(result.get("finished") or now.isoformat())
        for key in result.get("checked") or []:
            state.checked[str(key)] = stamp
    state.runs.append(now.isoformat())

    # Assess BEFORE recording, so a fare is never part of its own baseline.
    assessment = analysis.assess(offers, state, cfg, now=now)

    state.record(offers, cfg.history, now=now)

    # Stamp each fresh full search with what the calendar said about the same
    # trip in this run. The planner measures movement against this, calendar
    # to calendar, so the calendar's systematic offset from full searches
    # cancels out instead of reading as a permanent price drop.
    plan_grid = dict(plan_doc.get("grid") or {})
    for offer in offers:
        snap = state.latest.get(offer.key)
        if snap is None:
            continue
        combo = "%s|%d|%d" % (offer.arr_airport or "?", offer.nights, 1 if offer.stops else 0)
        prices = (plan_grid.get(combo) or {}).get("prices") or {}
        if offer.out_date in prices:
            snap["grid_at"] = prices[offer.out_date]
        else:
            snap.pop("grid_at", None)

    state.trim(
        cfg.history.days,
        now=now,
        max_points_per_pair=cfg.history.max_points_per_pair,
        allowed_nights=cfg.search.trip_nights,
        stale_hours=cfg.history.stale_hours,
        exclude_origins=cfg.route.exclude_origins,
    )

    health = deadman.update(state, cfg, got_data=bool(offers), errors=errors, now=now)
    if health.should_notify and notify:
        notifier.send(_health_message(health, cfg, state))
    if health.down:
        print("DEAD MAN'S SWITCH: %s" % "; ".join(health.reasons))

    grid_notice = _update_grid_health(state, cfg, str(plan_doc.get("grid_status") or ""))
    if grid_notice and notify:
        notifier.send(grid_notice)

    sent = 0
    for deal in assessment.alerts:
        if sent >= cfg.alerts.max_per_run:
            break
        if not state.should_alert(deal.offer, cfg, now=now):
            continue
        print(
            "alert: %s %s->%s %s (%s)"
            % (
                _money(deal.offer.price, deal.offer.currency),
                deal.offer.out_date,
                deal.offer.ret_date,
                deal.offer.arr_airport or "",
                ",".join(deal.reasons),
            )
        )
        if notify:
            notifier.send(deal_message(deal, cfg))
        state.mark_alerted(deal.offer, now=now)
        sent += 1

    for record in analysis.claim_record_lows(offers, state, cfg, now=now):
        print(
            "record low: %s (%s), was %s"
            % (
                _money(record.offer.price, record.offer.currency),
                analysis.stop_class(record.offer),
                _money(record.previous),
            )
        )
        if notify:
            notifier.send(record_message(record, cfg))

    if assessment.cheapest:
        print(
            "cheapest this run: %s on %s -> %s %s"
            % (
                _money(assessment.cheapest.price, assessment.cheapest.currency),
                assessment.cheapest.out_date,
                assessment.cheapest.ret_date,
                assessment.cheapest.arr_airport or "",
            )
        )
    print(
        "alerts sent: %d | fresh fares: %d | runs in last 24h: %d"
        % (sent, len(state.latest), runs_last_day(state, now))
    )

    # The weekly report goes out from whichever run first follows its slot.
    # Marked sent only if a channel accepted it, so a Discord outage means a
    # retry on the next run rather than a lost week.
    if notify and report_due(state, cfg, now):
        results = notifier.send(report_message(state, cfg, cfg.report.limit))
        if any(ok for _, ok, _ in results):
            state.last_report = now.isoformat()
            print("weekly report sent")
        else:
            print("weekly report failed to send; will retry next run")

    if health.down and getattr(args, "fail_on_down", False):
        return 1
    return 0


def runs_last_day(state: State, now: Optional[dt.datetime] = None) -> int:
    now = now or utcnow()
    count = 0
    for stamp in state.runs:
        age = _hours_since(stamp, now)
        # `age or ...` would be wrong here: a run that just happened is 0.0
        # hours old, which is falsy.
        if age is not None and age <= 24:
            count += 1
    return count


def _update_grid_health(state: State, cfg: Config, status: str) -> Optional[Message]:
    """Track calendar failures; return a notice when it goes down or comes back.

    The sweep carries on without the calendar -- the planner falls back to the
    last full-search prices -- so this is a heads-up, not the dead man.
    """
    health = state.grid_health
    failures = int(health.get("failures") or 0)
    was_down = bool(health.get("down"))

    if status == "ok":
        state.grid_health = {"failures": 0, "down": False}
        if was_down:
            return Message(
                title="\u2705 Calendar scans are working again",
                body="Full searches are being steered by fresh calendar prices again.",
            )
        return None
    if status not in ("failed", "unavailable"):
        return None  # skipped or disabled: no evidence either way

    failures += 1
    health["failures"] = failures
    if failures >= cfg.grid.notify_after_failures and not was_down:
        health["down"] = True
        return Message(
            title="\u26a0\ufe0f Calendar scans are failing",
            body="\n".join(
                [
                    "%d runs in a row got nothing from Google's calendar endpoint." % failures,
                    "",
                    "Fares are still being tracked -- full searches carry on, "
                    "scheduled from their own last prices -- but they're no "
                    "longer steered toward dates the calendar says are cheap.",
                    "",
                    "Likely cause: Google changed the call the `flights` package "
                    "reverse-engineers. Check: python -m flight_tracker grid",
                ]
            ),
            urgent=False,
        )
    return None


def _health_message(health: deadman.Health, cfg: Config, state: State) -> Message:
    if health.recovered:
        return Message(
            title="✅ Flight tracker is back",
            body="Fares are being fetched again. Normal alerting resumed.",
        )
    return Message(
        title="⚠️ Flight tracker is not getting data",
        body="\n".join(
            [
                "The sweep stopped returning fares. This is almost always the",
                "scraper breaking, not the route being empty.",
                "",
                "Reasons: %s" % "; ".join(health.reasons),
                "Last good data: %s" % (state.last_data or "never"),
                "",
                "Check: pip install -U fast-flights, then "
                "`python -m flight_tracker verify`.",
            ]
        ),
        urgent=True,
    )


def cmd_days(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    state = State.load(args.state)
    history = state.all_prices()
    needed = analysis.min_route_samples(cfg.deals.cheap_percentile)
    cutoff = (
        analysis.percentile(history, cfg.deals.cheap_percentile)
        if len(history) >= needed
        else None
    )
    stats = analysis.day_stats([], state, cutoff)
    table = days_table(stats, cfg, limit=args.limit)
    body = table
    if cutoff:
        body += "\nCheap-day cutoff: %s (bottom %.0f%% of %d observations)" % (
            _money(cutoff),
            cfg.deals.cheap_percentile * 100,
            len(history),
        )
    else:
        body += "\nNot enough history yet for a cheap-day cutoff (%d/%d observations)." % (
            len(history),
            needed,
        )

    message = Message(
        title="Cheapest %s \u2192 %s days"
        % (cfg.route.origin_label, cfg.route.destination_label),
        body=body,
    )
    if args.send:
        Notifier.from_env().send(message)
    else:
        print(message.as_text())
    return 0


def cmd_test_alert(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    notifier = Notifier.from_env(force_console=args.console)
    print("channels: %s" % ", ".join(notifier.channel_names))
    results = notifier.send(
        Message(
            title="✈️ Flight tracker test alert",
            body="If you're reading this, alerting works.\nRoute: %s -> %s, nonstop, "
            "threshold %s."
            % (
                cfg.route.origin_label,
                cfg.route.destination_label,
                _money(cfg.alerts.threshold_usd, cfg.search.currency),
            ),
            url="https://www.google.com/travel/flights",
        )
    )
    ok = all(success for _, success, _ in results)
    for name, success, error in results:
        print("  %-8s %s%s" % (name, "ok" if success else "FAILED", "" if success else ": " + str(error)))
    return 0 if ok else 1


def cmd_verify(args: argparse.Namespace) -> int:
    """One live query, printed in full. Run this before trusting any alert."""
    cfg = load_config(args.config)
    cfg.source.backend = args.backend or cfg.source.backend
    pairs = date_pairs(cfg)
    if not pairs:
        print("no date pairs in window; check search config")
        return 1
    out_date, ret_date = pairs[len(pairs) // 2]

    print("config : %s" % args.config)
    dest = args.to or cfg.route.destinations[0]
    print("route  : %s -> %s" % (cfg.route.origin, dest))
    print("dates  : %s -> %s" % (out_date, ret_date))
    print("filters: max_stops=%d carry_on=%d checked=%d %s"
          % (cfg.search.max_stops, cfg.search.carry_on_bags,
             cfg.search.checked_bags, cfg.search.currency))

    try:
        source = get_source(cfg)
    except ScrapeError as exc:
        print("FAIL: %s" % exc)
        return 1

    fetch = getattr(source, "fetch_pair", None)
    if fetch is None:
        offers = source.drill([(out_date, ret_date, dest)])
        offer = offers[0] if offers else None
    else:
        query = source._query(out_date, ret_date, dest)  # noqa: SLF001 - diagnostics
        print("url    : %s" % query.url())
        offer = fetch(out_date, ret_date, dest)

    if source.errors:
        print("errors : %s" % "; ".join(source.errors))
    if offer is None:
        print("FAIL: no fare returned. Either the MIDs are wrong, there are no")
        print("      nonstops on these dates, or the scraper is broken.")
        return 1

    print("price  : %s" % _money(offer.price, offer.currency))
    print("airline: %s" % (", ".join(offer.airlines) or "unknown"))
    print("stops  : %s" % ("unknown" if offer.stops is None else offer.stops))
    print("")
    print("NOW CHECK BY HAND: open the url above, switch the stops filter to")
    print("'Nonstop only', and confirm the price matches. If it doesn't, the")
    print("nonstop filter is being ignored and every alert will be wrong.")
    return 0


# ---------------------------------------------------------------------------


def cmd_probe(args: argparse.Namespace) -> int:
    """Sample fares across an arbitrary lead-time range. Read-only.

    This is the tool for answering "is it worth searching that far out?" --
    it touches no state, sends no alerts, and can look anywhere on the
    calendar regardless of what config.yaml says the live window is.
    """
    cfg = load_config(args.config)
    cfg.search.min_days_ahead = args.min_days
    cfg.search.window_days = args.window
    if args.nights:
        cfg.search.trip_nights = args.nights
    if args.carry_on is not None:
        cfg.search.carry_on_bags = args.carry_on
    if args.max_stops is not None:
        cfg.search.max_stops = args.max_stops
    if args.to:
        cfg.route.destinations = [args.to.upper()]

    today = dt.date.today()
    pairs = date_pairs(cfg, today)
    if not pairs:
        print("no date pairs in that range")
        return 1

    # Spread the samples evenly across the range instead of taking a
    # contiguous block, so the answer isn't one week's worth of weather.
    stride = max(1, len(pairs) // args.pairs)
    sampled = pairs[::stride][: args.pairs]

    print(
        "probing %d-%d days out: %d of %d pairs | nights=%s carry_on=%d "
        "max_stops=%d"
        % (args.min_days, args.min_days + args.window, len(sampled), len(pairs),
           cfg.search.trip_nights, cfg.search.carry_on_bags, cfg.search.max_stops)
    )

    try:
        source = get_source(cfg)
    except ScrapeError as exc:
        print("FAIL: %s" % exc)
        return 1

    results: List[Offer] = []
    for i, (out_date, ret_date) in enumerate(sampled):
        if i:
            time.sleep(random.uniform(2, 5))
        offer = source.fetch_pair(out_date, ret_date, cfg.route.destinations[0])
        lead = (dt.date.fromisoformat(out_date) - today).days
        if offer is None:
            print("  %3d days  %s -> %s   no fare" % (lead, out_date, ret_date))
            continue
        results.append(offer)
        print(
            "  %3d days  %s -> %s   %s  %s"
            % (lead, out_date, ret_date, _money(offer.price, offer.currency),
               ", ".join(offer.airlines) or "?")
        )

    if not results:
        print("\nno fares at all in this range")
        return 1

    prices = sorted(o.price for o in results)
    print(
        "\n%d fares | min %s | median %s | max %s"
        % (
            len(prices),
            _money(prices[0]),
            _money(analysis.median(prices) or 0),
            _money(prices[-1]),
        )
    )
    if source.errors:
        print("errors: %d" % len(source.errors))
    return 0


def _clock12(value: Optional[str]) -> str:
    """"07:05" -> "7:05a". Times are the third thing you read; keep them narrow."""
    if not value or ":" not in value:
        return "  --  "
    try:
        hour, minute = (int(x) for x in value.split(":", 1))
    except ValueError:
        return "  --  "
    suffix = "a" if hour < 12 else "p"
    display = hour % 12 or 12
    return "%d:%02d%s" % (display, minute, suffix)


def _dedupe_key(snap: dict) -> tuple:
    """What makes two rows the same fare rather than two options.

    The sweep checks every return date against every departure date, so one
    cheap outbound flight shows up once per return date -- three rows, same
    price, same plane, same seat. That's one option presented as three, and it
    crowds genuinely different fares out of a top-5.
    """
    return (
        round(float(snap.get("price") or 0)),
        str(snap.get("flight_no") or snap.get("dep_time") or ""),
        str(snap.get("dep_airport") or ""),
        str(snap.get("arr_airport") or ""),
        snap.get("stops"),
    )


def _nights(snap: dict) -> int:
    try:
        return (
            dt.date.fromisoformat(str(snap["ret_date"]))
            - dt.date.fromisoformat(str(snap["out_date"]))
        ).days
    except (KeyError, TypeError, ValueError):
        return 99


def _fare_line(
    price: float,
    snap: dict,
    extras: int,
    cfg: Config,
    linked: bool = True,
    now: Optional[dt.datetime] = None,
) -> str:
    """One fare as ordinary prose, not a table cell.

    A fixed-width table is only readable while it fits the reader's window; at
    ~82 characters Discord breaks every row mid-cell and the alignment that
    justified the monospace font is exactly what's destroyed. Normal text
    reflows at a separator instead, so a narrow window costs a wrapped line
    rather than a mangled grid.
    """
    stops = snap.get("stops")
    stops_text = (
        "nonstop"
        if stops == 0
        else ("%s stop" % stops if isinstance(stops, int) else "? stops")
    )
    airlines = snap.get("airlines") or []
    flight_no = str(snap.get("flight_no") or "")
    who = flight_no or (", ".join(str(a) for a in airlines)[:20] or "?")
    out_date = str(snap.get("out_date", ""))
    ret_date = str(snap.get("ret_date", ""))

    # Link the flight code to the airline's own booking search where the deep
    # link is known to work. Carriers whose format couldn't be verified are
    # left unlinked rather than sent somewhere broken.
    direct = airline_url(
        carrier_of(flight_no),
        str(snap.get("dep_airport") or ""),
        str(snap.get("arr_airport") or ""),
        out_date,
        ret_date,
        cfg.search.adults,
    )
    if linked and direct:
        who = "[%s](%s)" % (who, direct)

    # The price is the link. A flight number is a poor handle on a fare months
    # out -- schedules move and the number alone won't reconstruct the search --
    # whereas the deeplink reopens the exact query that found this price.
    # Masked links render in embeds; `linked=False` is the fallback for
    # channels and sizes where they don't.
    money = _money(price, cfg.search.currency)
    url = str(snap.get("url") or "")
    bits = [
        "**[%s](%s)**" % (money, url) if (linked and url) else "**%s**" % money,
        "%s \u2192 %s"
        % (
            _pretty_date(out_date) if out_date else "?",
            _pretty_date(ret_date) if ret_date else "?",
        ),
        "%dn" % _nights(snap),
        "%s\u2192%s" % (snap.get("dep_airport") or "???", snap.get("arr_airport") or "???"),
        stops_text,
        who,
    ]
    if extras:
        bits.append("+%d more %s" % (extras, "date" if extras == 1 else "dates"))

    # A price nobody can reproduce is worse than no price. Say how old it is
    # once it's old enough that the fare may well have moved.
    age = _hours_since(str(snap.get("seen") or ""), now)
    if age is not None and age >= 12:
        bits.append(
            "_seen %s ago_"
            % ("%dh" % round(age) if age < 48 else "%dd" % round(age / 24))
        )
    return "  \u00b7  ".join(bits)


def _grouped(
    state: State, cfg: Config, keep: Callable[[dict], bool]
) -> List[List[Tuple[float, dict]]]:
    """Fares matching `keep`, de-duplicated, cheapest group first."""
    ranked = []
    for snap in state.latest.values():
        if not keep(snap):
            continue
        try:
            ranked.append((float(snap["price"]), snap))  # type: ignore[arg-type]
        except (KeyError, TypeError, ValueError):
            continue
    ranked.sort(key=lambda r: (r[0], _nights(r[1])))

    groups: Dict[tuple, List[Tuple[float, dict]]] = {}
    order: List[tuple] = []
    for price, snap in ranked:
        key = _dedupe_key(snap)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append((price, snap))
    return [groups[key] for key in order]


def _render(
    groups: List[List[Tuple[float, dict]]],
    limit: int,
    cfg: Config,
    linked: bool,
    now: Optional[dt.datetime] = None,
) -> List[str]:
    """Cheapest `limit` fares, listed in departure order.

    Ranking by price is what makes the list worth reading; reading it in date
    order is what makes it usable for planning a trip.
    """
    chosen = sorted(
        groups[:limit], key=lambda g: str(g[0][1].get("out_date") or "")
    )
    return [
        _fare_line(group[0][0], group[0][1], len(group) - 1, cfg, linked, now)
        for group in chosen
    ]


def _stops_of(snap: dict) -> int:
    value = snap.get("stops")
    return int(value) if isinstance(value, int) else 1


def cheapest_lines(
    state: State,
    cfg: Config,
    limit: int = 3,
    now: Optional[dt.datetime] = None,
) -> str:
    """Cheapest nonstops and cheapest one-stops, as separate lists.

    One ranked list doesn't work on this route: connecting fares are reliably
    cheaper, so they take every slot and the nonstops -- the reason the tracker
    exists -- never appear. Splitting the two means the cheap connection is
    still visible without it hiding what a direct flight costs.
    """
    nonstop = _grouped(state, cfg, lambda snap: _stops_of(snap) == 0)
    connecting = _grouped(state, cfg, lambda snap: _stops_of(snap) >= 1)
    if not nonstop and not connecting:
        return "No fares tracked yet."

    def compose(linked: bool) -> str:
        blocks = []
        for title, groups in (("Nonstop", nonstop), ("One layover", connecting)):
            lines = _render(groups, limit, cfg, linked, now)
            blocks.append(
                "**%s**\n%s"
                % (title, "\n\n".join(lines) if lines else "_none tracked yet_")
            )
        return "\n\n".join(blocks)

    body = compose(linked=True)
    # An embed description is capped at 4096 characters and these deeplinks run
    # ~200 each. Rather than truncate mid-link and break every row after it,
    # drop the links and keep the fares readable.
    if len(body) > 3900:
        body = compose(linked=False)
    return body


def _report_footer(state: State) -> str:
    """Enough to tell at a glance whether the tracker is actually running."""
    bits = [
        "%d runs in the last 24h" % runs_last_day(state),
        "%d fares tracked" % len(state.latest),
    ]
    if state.grid_health.get("down"):
        bits.append("calendar scans DOWN")
    bits.append("outbound airports")
    return " \u00b7 ".join(bits)


def report_message(state: State, cfg: Config, limit: int) -> Message:
    return Message(
        title="Cheapest %s \u2192 %s \u00b7 top %d of each"
        % (cfg.route.origin_label, cfg.route.destination_label, limit),
        body=cheapest_lines(state, cfg, limit=limit),
        footer=_report_footer(state),
        color=GREEN,
    )


def report_slot(cfg: Config, now: dt.datetime) -> dt.datetime:
    """The most recent scheduled report time at or before `now`, in UTC.

    Built from local wall time, so "6am Pacific" stays 6am across DST.
    """
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(cfg.report.timezone)
    local = now.astimezone(tz)
    day = local.date() - dt.timedelta(days=(local.weekday() - cfg.report.weekday) % 7)
    slot = dt.datetime.combine(day, dt.time(cfg.report.hour), tzinfo=tz)
    if slot > local:
        slot = dt.datetime.combine(
            day - dt.timedelta(days=7), dt.time(cfg.report.hour), tzinfo=tz
        )
    return slot.astimezone(dt.timezone.utc)


def report_due(state: State, cfg: Config, now: dt.datetime) -> bool:
    if not cfg.report.enabled:
        return False
    sent = parse_ts(state.last_report)
    return sent is None or sent < report_slot(cfg, now)


def cmd_report(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    state = State.load(args.state)
    message = report_message(state, cfg, args.limit)
    if args.send:
        results = Notifier.from_env().send(message)
        for name, ok, error in results:
            print("  %-8s %s%s" % (name, "ok" if ok else "FAILED", "" if ok else ": %s" % error))
        return 0 if all(ok for _, ok, _ in results) else 1
    print(message.as_text())
    return 0


def cmd_dump(args: argparse.Namespace) -> int:
    """Cross-check extracted flight numbers against the parsed itineraries.

    The numbers come from a second read of the same payload, matched to
    itineraries by list position. Position matching is the weak point: if the
    two walks ever disagree about ordering, every flight number would be
    attached to the wrong flight and nothing would look obviously broken.

    The carrier code inside the flight-number field is the independent check.
    `['WN', '2536', None, 'Southwest']` must agree with the airline the parser
    reports for that same itinerary; if it doesn't, the lists are misaligned.
    """
    cfg = load_config(args.config)
    if args.to:
        cfg.route.destinations = [args.to.upper()]
    if getattr(args, "from_", None):
        cfg.route.origin = args.from_
    pairs = date_pairs(cfg)

    from fast_flights import fetch_flights_html
    from fast_flights.parser import parse

    from .sources.pairs import _explain, _flight_numbers, _format_flight_no, carrier_matches

    source = get_source(cfg)

    # Some date pairs come back in a shape the parser can't read. That's normal
    # and the sweep just skips them; a diagnostic should walk on to the next.
    results = numbers = None
    for offset in range(args.attempts):
        out_date, ret_date = pairs[(len(pairs) // 2 + offset * 7) % len(pairs)]
        html = fetch_flights_html(
            source._query(out_date, ret_date, cfg.route.destinations[0])  # noqa: SLF001
        )
        try:
            results = parse(html)
        except Exception as exc:
            print("skipping %s -> %s: %s" % (out_date, ret_date, _explain(exc)))
            time.sleep(3)
            continue
        numbers = _flight_numbers(html)
        break

    if not results:
        print("no date pair returned a parsable payload in %d attempts" % args.attempts)
        return 1

    print("dates   : %s -> %s" % (out_date, ret_date))
    print("parsed  : %d itineraries" % len(results))
    print("numbers : %d itineraries" % len(numbers))
    if len(results) != len(numbers):
        print("MISALIGNED: counts differ, flight numbers would be suppressed")
        return 1

    agree = disagree = unknown = 0
    from collections import Counter

    origins: "Counter[str]" = Counter()
    arrivals: "Counter[str]" = Counter()
    print("")
    print("%-8s %-10s %-20s %-18s %-10s %s" % ("PRICE", "ROUTE", "AIRLINE (parser)", "FLIGHT (payload)", "SEGMENTS", "MATCH"))
    for item, segment_numbers in zip(results, numbers):
        airlines = list(getattr(item, "airlines", []) or [])
        legs = list(getattr(item, "flights", []) or [])
        flight_no = _format_flight_no(segment_numbers, len(legs))

        if not flight_no or not airlines:
            verdict, unknown = "?", unknown + 1
        elif carrier_matches(flight_no, airlines):
            verdict, agree = "ok", agree + 1
        else:
            verdict, disagree = "MISMATCH", disagree + 1

        route = "?"
        if legs:
            route = "%s\u2192%s" % (
                getattr(getattr(legs[0], "from_airport", None), "code", "?"),
                getattr(getattr(legs[-1], "to_airport", None), "code", "?"),
            )
            arrivals[getattr(getattr(legs[-1], "to_airport", None), "code", "?")] += 1
            origins[getattr(getattr(legs[0], "from_airport", None), "code", "?")] += 1
        print(
            "%-8s %-10s %-20s %-18s %-10s %s"
            % (
                getattr(item, "price", "?"),
                route,
                ", ".join(airlines)[:20],
                flight_no or "-",
                "%d leg(s)" % len(legs),
                verdict,
            )
        )

    print("")
    print("agree %d | MISMATCH %d | unknown %d" % (agree, disagree, unknown))
    print("")
    print("ORIGIN airports offered      : %s"
          % ", ".join("%s x%d" % kv for kv in origins.most_common()))
    print("DESTINATION airports offered : %s"
          % ", ".join("%s x%d" % kv for kv in arrivals.most_common()))
    print("")
    print("These are ALL itineraries Google returned, not just the cheapest --")
    print("so this shows whether the city MIDs really search the whole metro.")
    return 1 if disagree else 0


def cmd_merge(args: argparse.Namespace) -> int:
    """Merge another state file into this one, in place.

    Used by the workflow when a concurrent push beat this run to the remote.
    """
    if not os.path.exists(args.other):
        print("nothing to merge: %s does not exist" % args.other)
        return 0
    cfg = load_config(args.config)
    mine = State.load(args.state)
    theirs = State.load(args.other)
    before = sum(len(v) for v in mine.observations.values())
    mine.merge(theirs)

    # Re-trim after merging. The remote copy still holds everything this run
    # just pruned, and a union can't tell "data you don't have" apart from
    # "data you deliberately deleted" -- so without this, every stale fare is
    # resurrected on every run and the reports quote week-old prices forever.
    stale_before = len(mine.latest)
    mine.trim(
        cfg.history.days,
        max_points_per_pair=cfg.history.max_points_per_pair,
        allowed_nights=cfg.search.trip_nights,
        stale_hours=cfg.history.stale_hours,
        exclude_origins=cfg.route.exclude_origins,
    )
    after = sum(len(v) for v in mine.observations.values())
    mine.save(args.state)
    print(
        "merged %s: %d -> %d observations | fresh fares %d -> %d"
        % (args.other, before, after, stale_before, len(mine.latest))
    )
    return 0


def cmd_grid(args: argparse.Namespace) -> int:
    """Run calendar scans and check them against full-search prices.

    Diagnostic. Answers two questions before the grid is trusted to steer
    anything: does the calendar endpoint answer at all, and when it names a
    price for a date pair, does a full search for that pair agree?
    """
    from .sources.grid import GridUnavailable, combos, get_grid

    cfg = load_config(args.config)
    if args.bags:
        cfg.grid.include_bags = True
    state = State.load(args.state)
    try:
        scanner = get_grid(cfg)
    except GridUnavailable as exc:
        print("FAIL: %s" % exc)
        return 1
    if scanner is None:
        print("grid is disabled in config")
        return 1

    wanted = combos(cfg)
    if args.dest:
        wanted = [c for c in wanted if c.destination == args.dest.upper()]
    if args.nights:
        wanted = [c for c in wanted if c.nights == args.nights]
    if args.limit:
        wanted = wanted[: args.limit]

    print(
        "origins %s | %d scans | bag fees %s"
        % ("+".join(scanner.origins()), len(wanted),
           "included" if cfg.grid.include_bags else "excluded")
    )
    print("")
    print("%-12s %6s %9s  %-12s" % ("SCAN", "DATES", "CHEAPEST", "ON"))

    matched = []
    failed = 0
    for combo in wanted:
        prices = scanner.scan(combo)
        if prices is None:
            failed += 1
            print("%-12s %6s" % (combo.key, "FAILED"))
            continue
        if not prices:
            print("%-12s %6d" % (combo.key, 0))
            continue
        day = min(prices, key=prices.get)
        print("%-12s %6d %9s  %-12s" % (combo.key, len(prices), _money(prices[day]), day))

        # Pair every calendar price with a full search for the same trip.
        for out_date, price in prices.items():
            ret_date = (
                dt.date.fromisoformat(out_date) + dt.timedelta(days=combo.nights)
            ).isoformat()
            key = "%s|%s|%s|%d" % (
                out_date, ret_date, combo.destination, 0 if combo.nonstop else 1
            )
            snap = state.latest.get(key)
            if snap:
                matched.append((combo, out_date, price, float(snap["price"]), snap))

    print("")
    print("requests: %d | failed scans: %d/%d" % (scanner.requests, failed, len(wanted)))
    for error in scanner.errors[:5]:
        print("  ! %s" % error[:200])

    if matched:
        deltas = [grid - drill for _, _, grid, drill, _ in matched]
        exact = sum(1 for d in deltas if abs(d) < 1)
        close = sum(1 for d in deltas if abs(d) <= 15)
        print("")
        print(
            "calendar vs full search on %d shared date pairs: %d exact, %d within $15"
            % (len(matched), exact, close)
        )
        print("median gap %s | worst %s" % (
            _money(analysis.median(deltas) or 0),
            _money(max(deltas, key=abs)),
        ))
        worst = sorted(matched, key=lambda m: -abs(m[2] - m[3]))[:5]
        for combo, out_date, grid, drill, snap in worst:
            print(
                "  %-12s %s  calendar %-6s full search %-6s (seen %s)"
                % (combo.key, out_date, _money(grid), _money(drill),
                   str(snap.get("seen", ""))[:16])
            )
    return 1 if failed == len(wanted) else 0


# ---------------------------------------------------------------------------
# trip mode (trip.py): one trip as two one-way legs, daily report
# ---------------------------------------------------------------------------


def cmd_trip_mode(args: argparse.Namespace) -> int:
    """Print which sweeps this run should do: regular, trip, both or neither."""
    from . import trip

    cfg = load_config(args.config)
    regular = not trip.regular_paused(cfg)
    watching = trip.active(cfg)
    print("mode: regular=%s trip=%s" % (regular, watching))
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write("regular=%s\ntrip=%s\n" % (str(regular).lower(), str(watching).lower()))
    return 0


def cmd_trip_plan(args: argparse.Namespace) -> int:
    from . import trip

    cfg = load_config(args.config)
    doc = trip.load(args.trip_state)
    plan = trip.make_plan(cfg, doc, force=args.force)
    total = sum(len(s) for s in plan["shards"])
    print(
        "trip plan: %s, report %s, %d searches across %d shard(s)"
        % ("scan" if plan["scan"] else "nothing due",
           "due" if plan["report_due"] else "not due", total, len(plan["shards"]))
    )
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(plan, fh)
    if args.github_output:
        busy = [i for i, shard in enumerate(plan["shards"]) if shard]
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write("shards=%s\n" % json.dumps(busy))
    return 0


def cmd_trip_sweep(args: argparse.Namespace) -> int:
    from . import trip

    cfg = load_config(args.config)
    with open(args.plan, "r", encoding="utf-8") as fh:
        plan = json.load(fh)
    result = trip.run_shard(cfg, plan, args.shard)
    print(
        "trip shard %d: %d searches ok, %d failed, %d usable flights, %d errors"
        % (args.shard, len(result["results"]), len(result["failed"]),
           sum(len(v) for v in result["results"].values()), len(result["errors"]))
    )
    for error in result["errors"][:5]:
        print("  ! %s" % error[:200])
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(result, fh)
    return 0


def _trip_hints(doc: Dict[str, object], cfg: Config, now: dt.datetime) -> None:
    """Ask AirHint about every leg the report will show; cache for 12 hours."""
    from . import airhint, trip

    hints = dict(doc.get("hints") or {})
    wanted = {}
    for leg in trip.shown_legs(trip.ranked(doc, cfg)[: cfg.trip.max_options]):
        wanted[trip.hint_key(leg)] = leg
    for key, leg in wanted.items():
        cached = hints.get(key)
        age = _hours_since(cached.get("at"), now) if cached else None
        if cached and age is not None and age < 12:
            continue
        code = trip.airline_code(leg)
        if not code:
            continue
        segs = leg["segments"]
        answer = airhint.predict(code, segs[0]["from"], segs[-1]["to"], leg["date"],
                                 leg["price"], cfg.search.currency)
        print("  airhint %s: %s" % (key, answer.get("suggestion") if answer else "no answer"))
        if answer:
            hints[key] = dict(answer, at=now.isoformat())
        time.sleep(0.6)
    doc["hints"] = {k: v for k, v in hints.items() if k in wanted}


def cmd_trip_apply(args: argparse.Namespace) -> int:
    from . import trip

    cfg = load_config(args.config)
    doc = trip.load(args.trip_state)
    now = utcnow()
    plan: Dict[str, object] = {}
    if args.plan and os.path.exists(args.plan):
        with open(args.plan, "r", encoding="utf-8") as fh:
            plan = json.load(fh)
    results = []
    for path in args.results:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                results.append(json.load(fh))
        except (OSError, ValueError) as exc:
            print("skipping unreadable result %s: %s" % (path, exc))

    before = dict(doc.get("searches") or {})
    searched, found = trip.merge(doc, results, now)
    if searched and not found:
        # Every search "succeeded" with nothing: that's a block, not an empty
        # sky. Keep the last prices and try again next run.
        doc["searches"] = before
        searched = 0
    errors = [e for r in results for e in (r.get("errors") or [])]
    failed = sum(len(r.get("failed") or []) for r in results)
    print("trip apply: %d searches folded in, %d with a fare, %d failed, %d errors"
          % (searched, found, failed, len(errors)))
    if searched:
        # Only a scan that actually searched resets the clock; if every shard
        # died, the next run tries again instead of waiting out the interval.
        doc["last_scan"] = now.isoformat()

    if searched and not args.no_roundtrips and cfg.trip.roundtrip_checks > 0:
        try:
            source = trip.TripSource(cfg)
            roundtrips: Dict[str, object] = {}
            old = dict(doc.get("roundtrips") or {})
            for i, (out_date, ret_date, stops) in enumerate(trip.roundtrip_targets(doc, cfg)):
                if i:
                    time.sleep(random.uniform(1, 3))
                key = "%s|%s|%d" % (out_date, ret_date, stops)
                before = len(source.errors)
                rt = source.roundtrip(out_date, ret_date, stops)
                print("  roundtrip %s %s %s: %s" % (
                    out_date, ret_date, "nonstop" if stops == 0 else "<=1 stop",
                    _money(rt["price"]) if rt else "none"))
                if rt:
                    roundtrips[key] = dict(rt, seen=now.isoformat())
                elif len(source.errors) > before and key in old:
                    # A failed search keeps the last price for one more scan.
                    if (_hours_since(old[key].get("seen"), now) or 99) < 2.5 * cfg.trip.scan_every_hours:
                        roundtrips[key] = old[key]
            doc["roundtrips"] = roundtrips
        except ScrapeError as exc:
            print("  roundtrip checks skipped: %s" % exc)

    if cfg.trip.airhint and not args.no_airhint:
        _trip_hints(doc, cfg, now)

    parts = trip.sections(doc, cfg)
    for key, combos in parts.items():
        for combo in combos:
            print("  %-9s %s" % (key, trip._short(combo)))

    notifier = None if args.no_notify else Notifier.from_env(force_console=args.console)

    def delivered(sent) -> bool:
        # The report is for Discord: if Discord is configured, only Discord
        # succeeding counts. A console-only print never does.
        names = {name for name, _, _ in sent}
        wanted = {"discord"} if "discord" in names else names - {"console"}
        return any(ok for name, ok, _ in sent if name in wanted)

    trip.target_reset(doc, cfg)
    hit = trip.target_alert(doc, cfg)
    if notifier is not None and hit is not None:
        how = "one round-trip ticket" if hit["kind"] == "roundtrip" else "two one-way tickets"
        body = "The cheapest trip is **%s** (%s), at or under your %s target.\n%s" % (
            _money(hit["total"]), how, _money(cfg.trip.target_usd),
            trip._block(0, hit, doc.get("hints") or {}))
        sent = notifier.send(Message(title="%s flights: under %s" % (cfg.trip.name, _money(cfg.trip.target_usd)),
                                     body=trip._fit(body), color=GREEN))
        if delivered(sent):
            doc["target_told"] = hit["total"]

    alerts = trip.drop_alerts(doc, cfg)
    due = trip.report_due(doc, cfg, now)
    sending_report = (due or args.send) and notifier is not None
    if notifier is not None and alerts and not sending_report:
        labels = {"nonstop": "nonstop trip", "adventure": "long-layover trip",
                  "any": "cheapest trip", "top": "cheapest trip"}
        lines = [
            "The %s fell to **%s** (was %s when last reported).\n%s" % (
                labels[key], _money(combo["total"]), _money(low),
                trip._block(0, combo, doc.get("hints") or {}))
            for key, combo, low in alerts
        ]
        sent = notifier.send(Message(title="%s flights: price drop" % cfg.trip.name,
                                     body=trip._fit("\n\n".join(lines)), color=GREEN))
        if delivered(sent):
            told = dict(doc.get("told") or {})
            told.update({key: combo["total"] for key, combo, _ in alerts})
            doc["told"] = told

    if sending_report:
        messages = trip.report(doc, cfg, now)
        if plan.get("scan") and not found:
            title, body, footer = messages[0]
            messages[0] = (title, "Heads up: this search came back empty, so these are "
                           "the last prices we had.\n\n" + body, footer)
        ok = True
        for title, body, footer in messages:
            sent = notifier.send(Message(title=title, body=body, footer=footer, color=GREEN))
            for name, good, error in sent:
                print("  report via %-8s %s" % (name, "ok" if good else "FAILED: %s" % error))
            ok = ok and delivered(sent)
        if ok:
            doc["last_report"] = now.isoformat()
            doc["told"] = trip.bests(doc, cfg)
            reports = list(doc.get("reports") or [])
            reports.append({
                "at": now.isoformat(),
                "best": trip.bests(doc, cfg),
                "top": {k: [trip._short(c) for c in v] for k, v in parts.items()},
            })
            doc["reports"] = reports[-90:]
    elif due:
        print("  report due but notifications are off")

    if searched:
        history = list(doc.get("history") or [])
        history.append(dict(trip.bests(doc, cfg), at=now.isoformat()))
        doc["history"] = history[-400:]

    trip.save(doc, args.trip_state)
    return 0


def cmd_trip_report(args: argparse.Namespace) -> int:
    """Preview (or --send) the trip report from saved state, no searching."""
    from . import trip

    cfg = load_config(args.config)
    doc = trip.load(args.trip_state)
    ok = True
    for title, body, footer in trip.report(doc, cfg, utcnow()):
        message = Message(title=title, body=body, footer=footer, color=GREEN)
        if args.send:
            ok = ok and any(good for _, good, _ in Notifier.from_env().send(message))
        else:
            print(message.as_text() + "\n")
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="flight_tracker", description=__doc__)
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--state", default=DEFAULT_STATE)
    sub = parser.add_subparsers(dest="command", required=True)

    def run_options(p: argparse.ArgumentParser) -> None:
        p.add_argument("--backend", choices=["pairs", "mock"])
        p.add_argument("--threshold", type=float)
        p.add_argument("--drills", type=int, help="full searches this run")
        p.add_argument("--no-grid", action="store_true", dest="no_grid")

    run = sub.add_parser("run", help="plan + drill + apply in one process")
    run_options(run)
    run.add_argument("--no-notify", action="store_true", help="decide but don't send")
    run.add_argument("--console", action="store_true", help="also print alerts")
    run.add_argument("--fail-on-down", action="store_true", help="exit 1 if unhealthy")
    run.set_defaults(func=cmd_run)

    plan_cmd = sub.add_parser("plan", help="stage 1: calendar scans, choose drills")
    run_options(plan_cmd)
    plan_cmd.add_argument("--shards", type=int)
    plan_cmd.add_argument("--out", default="plan.json")
    plan_cmd.add_argument("--github-output", dest="github_output")
    plan_cmd.set_defaults(func=cmd_plan)

    sweep_cmd = sub.add_parser("sweep", help="stage 2: one shard's full searches")
    run_options(sweep_cmd)
    sweep_cmd.add_argument("--plan", default="plan.json")
    sweep_cmd.add_argument("--shard", type=int, required=True)
    sweep_cmd.add_argument("--out", required=True)
    sweep_cmd.set_defaults(func=cmd_sweep)

    apply_cmd = sub.add_parser("apply", help="stage 3: fold results, alert")
    run_options(apply_cmd)
    apply_cmd.add_argument("--plan", default="plan.json")
    apply_cmd.add_argument("results", nargs="*")
    apply_cmd.add_argument("--no-notify", action="store_true")
    apply_cmd.add_argument("--console", action="store_true")
    apply_cmd.add_argument("--fail-on-down", action="store_true")
    apply_cmd.set_defaults(func=cmd_apply)

    days = sub.add_parser("days", help="cheapest departure days from history")
    days.add_argument("--limit", type=int, default=14)
    days.add_argument("--send", action="store_true", help="push the table to alerts")
    days.set_defaults(func=cmd_days)

    report = sub.add_parser("report", help="top N cheapest fares, formatted")
    report.add_argument("--limit", type=int, default=3, help="per section")
    report.add_argument("--send", action="store_true")
    report.set_defaults(func=cmd_report)

    merge = sub.add_parser(
        "merge", help="merge another state file into this one (for push races)"
    )
    merge.add_argument("other")
    merge.set_defaults(func=cmd_merge)

    test = sub.add_parser("test-alert", help="send a test notification")
    test.add_argument("--console", action="store_true")
    test.set_defaults(func=cmd_test_alert)

    probe = sub.add_parser(
        "probe", help="sample fares across a lead-time range (read-only)"
    )
    probe.add_argument("--min-days", type=int, required=True)
    probe.add_argument("--window", type=int, default=30, help="span of departure dates")
    probe.add_argument("--pairs", type=int, default=15)
    probe.add_argument("--nights", type=int, nargs="+")
    probe.add_argument("--carry-on", type=int, dest="carry_on")
    probe.add_argument("--max-stops", type=int, dest="max_stops")
    probe.add_argument("--to")
    probe.set_defaults(func=cmd_probe)

    dump = sub.add_parser(
        "dump", help="cross-check flight numbers against itineraries (diagnostic)"
    )
    dump.add_argument("--attempts", type=int, default=6)
    dump.add_argument("--to", help="override destination (MID or IATA code)")
    dump.add_argument("--from", dest="from_", help="override origin")
    dump.set_defaults(func=cmd_dump)

    grid = sub.add_parser("grid", help="calendar scans vs full searches (diagnostic)")
    grid.add_argument("--dest")
    grid.add_argument("--nights", type=int)
    grid.add_argument("--limit", type=int)
    grid.add_argument("--bags", action="store_true", help="price in bag fees")
    grid.set_defaults(func=cmd_grid)

    verify = sub.add_parser("verify", help="one live query, sanity-checked")
    verify.add_argument("--backend", choices=["pairs", "mock"])
    verify.add_argument("--to", help="destination airport (default: first in config)")
    verify.set_defaults(func=cmd_verify)

    def trip_state(p: argparse.ArgumentParser) -> None:
        p.add_argument("--trip-state", dest="trip_state",
                       default=os.path.join("data", "trip.json"))

    tmode = sub.add_parser("trip-mode", help="print which sweeps should run")
    tmode.add_argument("--github-output", dest="github_output")
    tmode.set_defaults(func=cmd_trip_mode)

    tplan = sub.add_parser("trip-plan", help="trip stage 1: is a scan due?")
    trip_state(tplan)
    tplan.add_argument("--out", default="trip-plan.json")
    tplan.add_argument("--force", action="store_true", help="scan even if not due")
    tplan.add_argument("--github-output", dest="github_output")
    tplan.set_defaults(func=cmd_trip_plan)

    tsweep = sub.add_parser("trip-sweep", help="trip stage 2: one shard")
    tsweep.add_argument("--plan", default="trip-plan.json")
    tsweep.add_argument("--shard", type=int, required=True)
    tsweep.add_argument("--out", required=True)
    tsweep.set_defaults(func=cmd_trip_sweep)

    tapply = sub.add_parser("trip-apply", help="trip stage 3: rank, report")
    trip_state(tapply)
    tapply.add_argument("--plan", default="trip-plan.json")
    tapply.add_argument("results", nargs="*")
    tapply.add_argument("--no-notify", action="store_true")
    tapply.add_argument("--no-roundtrips", action="store_true")
    tapply.add_argument("--no-airhint", action="store_true")
    tapply.add_argument("--send", action="store_true", help="send the report even if not due")
    tapply.add_argument("--console", action="store_true")
    tapply.set_defaults(func=cmd_trip_apply)

    treport = sub.add_parser("trip-report", help="preview the trip report")
    trip_state(treport)
    treport.add_argument("--send", action="store_true")
    treport.set_defaults(func=cmd_trip_report)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
