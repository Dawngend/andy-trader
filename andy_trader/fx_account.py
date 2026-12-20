"""In-memory paper FX margin account. All marks and conversion rates are caller supplied."""

from collections import ChainMap
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import isfinite
from zoneinfo import ZoneInfo

from andy_trader.fx_costs import count_rollovers, swap_cost_bps
from andy_trader.fx_sizing import InstrumentSpec, margin_required, notional_account


Quote = tuple[float, float, float]  # bid, ask, account currency per unit of quote currency
Prices = Mapping[str, Quote]


@dataclass(frozen=True)
class Position:
    id: int
    instrument: str
    side: str
    lots: float
    entry_price: float
    entry_time: datetime
    leverage: float
    margin: float
    stop_price: float | None
    target_price: float | None
    contract_size: float
    pip_size: float
    base_to_account_rate_at_entry: float
    accrued_swap: float = 0.0
    rollovers_charged: int = 0


@dataclass(frozen=True)
class Trade:
    position: Position
    exit_price: float
    exit_time: datetime
    exit_reason: str
    gross_pnl: float
    swap: float
    net_pnl: float


def _check_quote(bid: float, ask: float, rate: float) -> None:
    if not (0 < bid <= ask and isfinite(ask)):
        raise ValueError("quote requires 0 < bid <= ask")
    if not (rate > 0 and isfinite(rate)):
        raise ValueError("quote-to-account rate must be positive and finite")


def _mark(position: Position, quote: Quote) -> float:
    bid, ask, rate = quote
    _check_quote(bid, ask, rate)
    return bid if position.side == "long" else ask


def _gross_pnl(position: Position, mark: float, rate: float) -> float:
    # Subtract quoted decimal prices before scaling a pip-sized difference by a full lot.
    change = float(Decimal(str(mark)) - Decimal(str(position.entry_price)))
    pnl = change * position.lots * position.contract_size * rate
    return pnl if position.side == "long" else -pnl


def _unrealized(position: Position, prices: Prices) -> float:
    quote = prices[position.instrument]
    return _gross_pnl(position, _mark(position, quote), quote[2])


def _bracket_exit(position: Position, mark: float) -> str | None:
    long = position.side == "long"
    stop, target = position.stop_price, position.target_price
    if stop is not None and (mark <= stop if long else mark >= stop):
        return "stop"
    if target is not None and (mark >= target if long else mark <= target):
        return "target"
    return None


def _next_rollover(position: Position) -> datetime:
    entry = position.entry_time
    if entry.tzinfo is None:
        entry = entry.replace(tzinfo=UTC)
    local = entry.astimezone(ZoneInfo("America/New_York"))
    close = local.replace(hour=17, minute=0, second=0, microsecond=0)
    return close + timedelta(days=position.rollovers_charged + (local >= close))


@dataclass
class MarginAccount:
    currency: str
    balance: float
    stop_out_fraction: float
    positions: list[Position] = field(default_factory=list, init=False)
    trades: list[Trade] = field(default_factory=list, init=False)

    def equity(self, prices: Prices) -> float:
        return self.balance + sum(_unrealized(p, prices) - p.accrued_swap for p in self.positions)

    def used_margin(self) -> float:
        return sum(p.margin for p in self.positions)

    def free_margin(self, prices: Prices) -> float:
        return self.equity(prices) - self.used_margin()

    def margin_level(self, prices: Prices) -> float | None:
        return self.equity(prices) / self.used_margin() if self.positions else None

    def open_position(
        self, spec: InstrumentSpec, side: str, lots: float, bid: float, ask: float,
        leverage: float, when: datetime, *, stop_price: float | None = None,
        target_price: float | None = None, base_to_account_rate: float,
        quote_to_account_rate: float, prices: Prices | None = None,
    ) -> Position:
        """Supply current prices for any other instruments already held in the account."""
        quote = (bid, ask, quote_to_account_rate)
        _check_quote(*quote)
        if side not in ("long", "short"):
            raise ValueError("side must be long or short")
        if (not isfinite(lots) or lots < spec.min_lot
                or Decimal(str(lots)) % Decimal(str(spec.lot_step)) != 0):
            raise ValueError("lots must meet min_lot and be a multiple of lot_step")
        long = side == "long"
        fill = ask if long else bid
        if stop_price is not None and not (stop_price < fill if long else stop_price > fill):
            raise ValueError("stop must be on the loss side of the fill")
        if target_price is not None and not (target_price > fill if long else target_price < fill):
            raise ValueError("target must be on the profit side of the fill")
        notional = notional_account(spec, lots, base_to_account_rate)
        margin = margin_required(notional, leverage, spec)
        current = {spec.instrument: quote}
        marks = ChainMap(current, prices) if prices is not None else current
        try:
            available = self.free_margin(marks)
        except KeyError as exc:
            raise ValueError(f"missing current quote for {exc.args[0]}") from exc
        if available < margin:
            raise ValueError("insufficient free margin")
        position = Position(
            id=len(self.positions) + len(self.trades) + 1, instrument=spec.instrument,
            side=side, lots=lots, entry_price=fill, entry_time=when, leverage=leverage,
            margin=margin, stop_price=stop_price, target_price=target_price,
            contract_size=spec.contract_size, pip_size=spec.pip_size,
            base_to_account_rate_at_entry=base_to_account_rate,
        )
        self.positions.append(position)
        return position

    def _position_index(self, position_id: int) -> int:
        for i, position in enumerate(self.positions):
            if position.id == position_id:
                return i
        raise ValueError(f"no open position with id {position_id}")

    def close_position(
        self, position_id: int, bid: float, ask: float, when: datetime,
        quote_to_account_rate: float, reason: str = "manual",
    ) -> Trade:
        if reason not in ("stop", "target", "stop_out", "manual"):
            raise ValueError(f"unknown exit reason: {reason}")
        index = self._position_index(position_id)
        position = self.positions[index]
        fill = _mark(position, (bid, ask, quote_to_account_rate))
        gross = _gross_pnl(position, fill, quote_to_account_rate)
        trade = Trade(position, fill, when, reason, gross, position.accrued_swap,
                      gross - position.accrued_swap)
        self.balance += trade.net_pnl
        self.positions.pop(index)
        self.trades.append(trade)
        return trade

    def check_exits(self, prices: Prices, when: datetime) -> list[Trade]:
        start = len(self.trades)
        for position in self.positions.copy():
            quote = prices[position.instrument]
            reason = _bracket_exit(position, _mark(position, quote))
            if reason:
                bid, ask, rate = quote
                self.close_position(position.id, bid, ask, when, rate, reason)
        while (level := self.margin_level(prices)) is not None and level <= self.stop_out_fraction:
            worst = min(self.positions, key=lambda p: _unrealized(p, prices))
            bid, ask, rate = prices[worst.instrument]
            self.close_position(worst.id, bid, ask, when, rate, "stop_out")
        return self.trades[start:]

    def charge_swap(
        self, position_id: int, swap_long_bps_per_day: float, swap_short_bps_per_day: float,
        now: datetime, triple_swap_weekday: int | None = None,
    ) -> None:
        index = self._position_index(position_id)
        position = self.positions[index]
        total = count_rollovers(position.entry_time, now)
        unpaid = total - position.rollovers_charged
        if unpaid <= 0:
            return
        bps = swap_cost_bps(
            position.side, swap_long_bps_per_day, swap_short_bps_per_day, unpaid,
            triple_swap_weekday, _next_rollover(position) if triple_swap_weekday is not None else None,
        )
        notional = position.lots * position.contract_size * position.base_to_account_rate_at_entry
        self.positions[index] = replace(
            position, accrued_swap=position.accrued_swap + notional * bps / 10_000,
            rollovers_charged=total,
        )
