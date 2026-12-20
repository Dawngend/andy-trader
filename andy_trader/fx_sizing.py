"""Contract sizing and margin calculations for a paper FX account."""

from dataclasses import dataclass, fields
from fractions import Fraction
from math import isfinite

from .instruments import get_instrument


@dataclass(frozen=True)
class InstrumentSpec:
    instrument: str
    base_currency: str
    quote_currency: str
    pip_size: float
    contract_size: float
    lot_step: float
    min_lot: float
    max_leverage: float


def spec_from_registry(name: str, **overrides) -> InstrumentSpec:
    instrument = get_instrument(name)
    values = {field.name: getattr(instrument, field.name) for field in fields(InstrumentSpec)}
    values.update(overrides)
    for key, value in values.items():
        if value is None:
            raise ValueError(f"{name}: venue spec is unknown for {key}")
    return InstrumentSpec(**values)


def pip_value_per_lot(spec: InstrumentSpec, quote_to_account_rate: float) -> float:
    """Value one pip using account currency units per unit of quote currency."""
    _check_positive_finite(quote_to_account_rate, "quote-to-account rate")
    return spec.contract_size * spec.pip_size * quote_to_account_rate


def _check_positive_finite(value: float, name: str) -> None:
    if not isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be positive and finite")


def notional_account(spec: InstrumentSpec, lots: float, base_to_account_rate: float) -> float:
    """Value the position using account currency units per unit of base currency."""
    _check_positive_finite(base_to_account_rate, "base-to-account rate")
    return lots * spec.contract_size * base_to_account_rate


def _check_leverage(leverage: float, spec: InstrumentSpec | None) -> None:
    _check_positive_finite(leverage, "leverage")
    if spec is not None and leverage > spec.max_leverage:
        raise ValueError(f"leverage exceeds {spec.instrument} maximum of {spec.max_leverage}")


def margin_required(notional: float, leverage: float, spec: InstrumentSpec | None = None) -> float:
    _check_leverage(leverage, spec)
    return notional / leverage


def _exact(value: float) -> Fraction:
    # Floor using the caller's decimal values, not binary approximations near a step.
    return Fraction(str(value))


def _floor_lots(spec: InstrumentSpec, lots: Fraction) -> float:
    step = _exact(spec.lot_step)
    rounded = (lots // step) * step
    return float(rounded) if rounded >= _exact(spec.min_lot) else 0.0


def lots_for_risk(spec: InstrumentSpec, equity: float, risk_fraction: float,
                  stop_distance_price: float, quote_to_account_rate: float) -> float:
    if not stop_distance_price > 0 or not risk_fraction > 0:
        raise ValueError("stop distance and risk fraction must be positive")
    _check_positive_finite(quote_to_account_rate, "quote-to-account rate")
    # Stop distance in pips times pip value: the pip sizes cancel.
    loss_per_lot = _exact(stop_distance_price) * _exact(spec.contract_size) * _exact(quote_to_account_rate)
    return _floor_lots(spec, _exact(equity) * _exact(risk_fraction) / loss_per_lot)


def lots_for_flat_margin(spec: InstrumentSpec, margin_budget: float, leverage: float,
                         price: float, base_to_account_rate: float) -> float:
    """Size from base-to-account notional; the quoted price is not a second conversion."""
    _check_leverage(leverage, spec)
    _check_positive_finite(base_to_account_rate, "base-to-account rate")
    notional_per_lot = _exact(spec.contract_size) * _exact(base_to_account_rate)
    return _floor_lots(spec, _exact(margin_budget) * _exact(leverage) / notional_per_lot)
