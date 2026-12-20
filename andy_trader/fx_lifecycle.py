"""Promotion and demotion lifecycle for paper FX volatility models."""

import argparse
from contextlib import closing
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path
from statistics import fmean

from .fx_volatility import HORIZONS, diebold_mariano, qlike
from .instruments import list_instruments
from .registry import initialize_registry
from .store import connect, default_database_path


def _ensure_tables(connection):
    initialize_registry(connection)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS fx_model_status (
            instrument TEXT,
            horizon TEXT,
            promoted_model TEXT NOT NULL,
            since TEXT NOT NULL,
            PRIMARY KEY (instrument, horizon)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS fx_model_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            instrument TEXT,
            horizon TEXT,
            event TEXT,
            model TEXT,
            previous_model TEXT,
            settled_count INTEGER,
            skill REAL,
            raw_p REAL,
            adjusted_p REAL,
            recent_skill REAL,
            reason TEXT,
            created_at TEXT
        )
        """
    )


def _horizon_label(horizon):
    text = str(horizon).strip()
    return text if text.endswith("d") else f"{text}d"


def _horizon_days(horizon):
    days = int(_horizon_label(horizon).removesuffix("d"))
    if days < 1:
        raise ValueError(f"Horizon must be at least 1 day, got {horizon!r}")
    return days


def _timestamp(now):
    if isinstance(now, datetime):
        dt = now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)
        return dt.isoformat()
    return str(now)


def _qlike_skill(losses, baseline_losses):
    if not baseline_losses:
        return None
    base_mean = fmean(baseline_losses)
    model_mean = fmean(losses)
    if base_mean <= 0 or not isfinite(base_mean) or not isfinite(model_mean):
        return None
    return 1.0 - model_mean / base_mean


def _load_settled_losses(connection, instrument, horizon, models):
    losses = {model: {} for model in models}
    rows = connection.execute(
        """
        SELECT predictor, json_extract(features_json, '$.last_close_date'),
               predicted_value, realized_value
        FROM continuous_predictions
        WHERE instrument = ? AND horizon = ?
          AND target_type = 'volatility' AND mode = 'forward'
          AND settled_at IS NOT NULL AND realized_value IS NOT NULL AND predicted_value IS NOT NULL
        ORDER BY id
        """,
        (instrument, horizon),
    )
    for predictor, origin, forecast, target in rows:
        if predictor not in losses or origin is None or forecast < 0 or target < 0:
            continue
        loss = qlike(forecast, target)
        if loss is not None:
            losses[predictor][origin] = loss
    return losses


def _aligned_losses(model_losses, baseline_losses):
    dates = sorted(model_losses.keys() & baseline_losses.keys())
    return [model_losses[d] for d in dates], [baseline_losses[d] for d in dates]


def _set_status(connection, instrument, horizon, model, since):
    connection.execute(
        """
        INSERT INTO fx_model_status (instrument, horizon, promoted_model, since)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(instrument, horizon) DO UPDATE SET
            promoted_model = excluded.promoted_model,
            since = excluded.since
        """,
        (instrument, horizon, model, since),
    )


def _record_event(
    connection,
    *,
    instrument,
    horizon,
    event,
    model,
    previous_model,
    settled_count,
    skill,
    raw_p,
    adjusted_p,
    recent_skill,
    reason,
    created_at,
):
    cursor = connection.execute(
        """
        INSERT INTO fx_model_events (
            instrument, horizon, event, model, previous_model,
            settled_count, skill, raw_p, adjusted_p, recent_skill,
            reason, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            instrument,
            horizon,
            event,
            model,
            previous_model,
            settled_count,
            skill,
            raw_p,
            adjusted_p,
            recent_skill,
            reason,
            created_at,
        ),
    )
    return {
        "id": cursor.lastrowid,
        "instrument": instrument,
        "horizon": horizon,
        "event": event,
        "model": model,
        "previous_model": previous_model,
        "settled_count": settled_count,
        "skill": skill,
        "raw_p": raw_p,
        "adjusted_p": adjusted_p,
        "recent_skill": recent_skill,
        "reason": reason,
        "created_at": created_at,
    }


def _ensure_status(connection, instrument, horizon, baseline, now_iso):
    row = connection.execute(
        "SELECT promoted_model FROM fx_model_status WHERE instrument = ? AND horizon = ?",
        (instrument, horizon),
    ).fetchone()
    if row is not None:
        return row[0]
    _set_status(connection, instrument, horizon, baseline, now_iso)
    _record_event(
        connection,
        instrument=instrument,
        horizon=horizon,
        event="init",
        model=baseline,
        previous_model=None,
        settled_count=0,
        skill=None,
        raw_p=None,
        adjusted_p=None,
        recent_skill=None,
        reason=f"initialized to baseline {baseline}",
        created_at=now_iso,
    )
    return baseline


def _score_challenger(name, model_losses, baseline_losses, lag, recent_n):
    skill = _qlike_skill(model_losses, baseline_losses)
    test = diebold_mariano(baseline_losses, model_losses, lag)
    raw_p = test[1] if test is not None else None
    recent_skill = (
        _qlike_skill(model_losses[-recent_n:], baseline_losses[-recent_n:])
        if len(model_losses) >= recent_n
        else None
    )
    return {
        "model": name,
        "settled_count": len(model_losses),
        "skill": skill,
        "raw_p": raw_p,
        "adjusted_p": None,
        "recent_skill": recent_skill,
    }


def _pick_best(candidates):
    return max(
        candidates,
        key=lambda item: (item["skill"] is not None, item["skill"] if item["skill"] is not None else 0.0),
    )


def _hold_details(
    *,
    current,
    baseline,
    scored,
    max_shared,
    min_settled,
    alpha,
    recent_n,
    current_settled,
    current_skill,
    current_recent_skill,
):
    if current != baseline and current_recent_skill is not None:
        matched = next((item for item in scored if item["model"] == current), None)
        if matched is not None:
            return (
                matched["settled_count"],
                matched["skill"],
                matched["raw_p"],
                matched["adjusted_p"],
                matched["recent_skill"],
                f"holding {current}: recent skill {current_recent_skill:.4f} is positive",
            )
        return (
            current_settled,
            current_skill,
            None,
            None,
            current_recent_skill,
            f"holding {current}: recent skill {current_recent_skill:.4f} is positive",
        )

    if not scored:
        return (
            max_shared,
            None,
            None,
            None,
            None,
            f"not enough settled forecasts: {max_shared} shared dates, need {min_settled}",
        )

    significant = [
        item for item in scored
        if item["skill"] is not None and item["skill"] > 0
        and item["adjusted_p"] is not None and item["adjusted_p"] < alpha
    ]
    if significant:
        best = _pick_best(significant)
        if best["recent_skill"] is None:
            reason = f"not enough recent settled forecasts for {best['model']}: need {recent_n}"
        else:
            reason = f"{best['model']} recent skill {best['recent_skill']:.4f} is not positive"
        return (
            best["settled_count"],
            best["skill"],
            best["raw_p"],
            best["adjusted_p"],
            best["recent_skill"],
            reason,
        )

    positive = [item for item in scored if item["skill"] is not None and item["skill"] > 0]
    if positive:
        best = _pick_best(positive)
        if best["adjusted_p"] is None:
            reason = f"{best['model']} Diebold-Mariano test unavailable"
        else:
            reason = f"{best['model']} adjusted p {best['adjusted_p']:.4g} is not below {alpha}"
        return (
            best["settled_count"],
            best["skill"],
            best["raw_p"],
            best["adjusted_p"],
            best["recent_skill"],
            reason,
        )

    best = _pick_best(scored)
    return (
        best["settled_count"],
        best["skill"],
        best["raw_p"],
        best["adjusted_p"],
        best["recent_skill"],
        f"no challenger beat baseline {baseline}",
    )


def promoted_model(connection, instrument, horizon, *, baseline):
    label = _horizon_label(horizon)
    with connection:
        _ensure_tables(connection)
    row = connection.execute(
        "SELECT promoted_model FROM fx_model_status WHERE instrument = ? AND horizon = ?",
        (instrument, label),
    ).fetchone()
    return row[0] if row is not None else baseline


def _check_demotion(connection, instrument, label, current, baseline, losses, base_losses, recent_n, now_iso):
    if current == baseline:
        return None, 0, None, None
    m_losses, b_losses = _aligned_losses(losses.get(current, {}), base_losses)
    settled = len(m_losses)
    if settled < recent_n:
        return None, settled, None, None
    skill = _qlike_skill(m_losses, b_losses)
    recent_skill = _qlike_skill(m_losses[-recent_n:], b_losses[-recent_n:])
    if recent_skill is not None and recent_skill > 0:
        return None, settled, skill, recent_skill
    _set_status(connection, instrument, label, baseline, now_iso)
    skill_text = "unavailable" if recent_skill is None else f"{recent_skill:.4f}"
    reason = f"demoted {current} to {baseline}: recent skill {skill_text} over last {recent_n} dates is not positive"
    event = _record_event(
        connection,
        instrument=instrument,
        horizon=label,
        event="demote",
        model=baseline,
        previous_model=current,
        settled_count=settled,
        skill=skill,
        raw_p=None,
        adjusted_p=None,
        recent_skill=recent_skill,
        reason=reason,
        created_at=now_iso,
    )
    return event, settled, skill, recent_skill


def evaluate_pair(
    connection,
    instrument,
    horizon,
    *,
    baseline,
    challengers,
    min_settled,
    alpha,
    recent_n,
    now,
):
    if min_settled < 1 or recent_n < 1 or not (0 < alpha <= 1):
        raise ValueError("min_settled and recent_n must be >= 1, and alpha must be in (0, 1]")
    label = _horizon_label(horizon)
    days = _horizon_days(label)
    now_iso = _timestamp(now)
    challenger_names = list(dict.fromkeys(name for name in challengers if name != baseline))

    with connection:
        _ensure_tables(connection)
        current = _ensure_status(connection, instrument, label, baseline, now_iso)
        losses = _load_settled_losses(connection, instrument, label, {baseline, current, *challenger_names})
        base_losses = losses.get(baseline, {})

        demoted, current_settled, current_skill, current_recent_skill = _check_demotion(
            connection, instrument, label, current, baseline, losses, base_losses, recent_n, now_iso
        )
        if demoted is not None:
            return demoted

        scored = []
        max_shared = 0
        for name in challenger_names:
            m_losses, b_losses = _aligned_losses(losses.get(name, {}), base_losses)
            shared = len(m_losses)
            if shared > max_shared:
                max_shared = shared
            if shared < min_settled:
                continue
            scored.append(_score_challenger(name, m_losses, b_losses, days - 1, recent_n))

        eligible_count = len(scored)
        for item in scored:
            raw_p = item["raw_p"]
            item["adjusted_p"] = min(1.0, raw_p * eligible_count) if raw_p is not None else None

        qualifying = [
            item for item in scored
            if item["skill"] is not None and item["skill"] > 0
            and item["adjusted_p"] is not None and item["adjusted_p"] < alpha
            and item["recent_skill"] is not None and item["recent_skill"] > 0
        ]

        if qualifying:
            winner = _pick_best(qualifying)
            if winner["model"] == current:
                return _record_event(
                    connection,
                    instrument=instrument,
                    horizon=label,
                    event="hold",
                    model=current,
                    previous_model=current,
                    settled_count=winner["settled_count"],
                    skill=winner["skill"],
                    raw_p=winner["raw_p"],
                    adjusted_p=winner["adjusted_p"],
                    recent_skill=winner["recent_skill"],
                    reason=f"{current} is already promoted",
                    created_at=now_iso,
                )
            _set_status(connection, instrument, label, winner["model"], now_iso)
            reason = (
                f"promoted {winner['model']} over {baseline}: skill {winner['skill']:.4f}, "
                f"adjusted p {winner['adjusted_p']:.4g}, recent skill {winner['recent_skill']:.4f}"
            )
            return _record_event(
                connection,
                instrument=instrument,
                horizon=label,
                event="promote",
                model=winner["model"],
                previous_model=current,
                settled_count=winner["settled_count"],
                skill=winner["skill"],
                raw_p=winner["raw_p"],
                adjusted_p=winner["adjusted_p"],
                recent_skill=winner["recent_skill"],
                reason=reason,
                created_at=now_iso,
            )

        settled_count, skill, raw_p, adjusted_p, recent_skill, reason = _hold_details(
            current=current,
            baseline=baseline,
            scored=scored,
            max_shared=max_shared,
            min_settled=min_settled,
            alpha=alpha,
            recent_n=recent_n,
            current_settled=current_settled,
            current_skill=current_skill,
            current_recent_skill=current_recent_skill,
        )
        return _record_event(
            connection,
            instrument=instrument,
            horizon=label,
            event="hold",
            model=current,
            previous_model=current,
            settled_count=settled_count,
            skill=skill,
            raw_p=raw_p,
            adjusted_p=adjusted_p,
            recent_skill=recent_skill,
            reason=reason,
            created_at=now_iso,
        )


def evaluate_all(
    connection,
    instruments,
    horizons,
    *,
    baseline,
    challengers,
    min_settled,
    alpha,
    recent_n,
    now,
):
    events = []
    for instrument in instruments:
        for horizon in horizons:
            events.append(
                evaluate_pair(
                    connection,
                    instrument,
                    horizon,
                    baseline=baseline,
                    challengers=challengers,
                    min_settled=min_settled,
                    alpha=alpha,
                    recent_n=recent_n,
                    now=now,
                )
            )
    return events


def write_report(connection, path):
    with connection:
        _ensure_tables(connection)
    rows = connection.execute(
        """
        SELECT instrument, horizon, event, model, reason, created_at
        FROM fx_model_events
        WHERE id IN (SELECT MAX(id) FROM fx_model_events GROUP BY instrument, horizon)
        ORDER BY instrument, horizon
        """
    ).fetchall()
    lines = ["FX volatility model lifecycle report.", ""]
    if not rows:
        lines.append("No lifecycle events recorded yet.")
    for instrument, horizon, event, model, reason, created_at in rows:
        lines.append(
            f"{instrument} {horizon}: active model is {model}. "
            f"Latest event is {event} at {created_at}. "
            f"Reason: {reason}."
        )
    report_path = Path(path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evaluate", action="store_true")
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--challengers", required=True)
    parser.add_argument("--min-settled", type=int, required=True)
    parser.add_argument("--alpha", type=float, required=True)
    parser.add_argument("--recent-n", type=int, required=True)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--instruments")
    parser.add_argument("--horizons")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)

    if not args.evaluate:
        parser.error("--evaluate is required")
    challengers = [name.strip() for name in args.challengers.split(",") if name.strip()]
    if not challengers:
        parser.error("--challengers must name at least one model")
    if args.min_settled < 1 or args.recent_n < 1 or not (0 < args.alpha <= 1):
        parser.error("--min-settled and --recent-n must be >= 1, and --alpha must be in (0, 1]")

    instruments = (
        [name.strip() for name in args.instruments.split(",") if name.strip()]
        if args.instruments
        else [item.instrument for item in list_instruments("forex")]
    )
    try:
        horizons = (
            [_horizon_label(item) for item in args.horizons.split(",") if item.strip()]
            if args.horizons
            else [_horizon_label(h) for h in HORIZONS]
        )
        for item in horizons:
            _horizon_days(item)
    except ValueError as exc:
        parser.error(str(exc))

    now = datetime.now(UTC)
    with closing(connect(args.db or default_database_path())) as connection:
        events = evaluate_all(
            connection,
            instruments,
            horizons,
            baseline=args.baseline,
            challengers=challengers,
            min_settled=args.min_settled,
            alpha=args.alpha,
            recent_n=args.recent_n,
            now=now,
        )
        for event in events:
            print(f"{event['instrument']} {event['horizon']} {event['event']} {event['model']}: {event['reason']}")
        if args.report is not None:
            write_report(connection, args.report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
