"""Instrument metadata for the existing crypto and paper FX/gold markets."""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Instrument:
    instrument: str
    asset_class: str
    base_currency: str
    quote_currency: str
    calendar_id: str
    pip_size: float | None = None
    contract_size: float | None = None
    lot_step: float | None = None
    min_lot: float | None = None
    max_leverage: float | None = None
    venue_symbols: dict[str, str] = field(default_factory=dict)


def _crypto(name: str, symbol: str, kraken: str, coingecko: str) -> Instrument:
    base, quote = name.split("-")
    return Instrument(
        name, "crypto", base, quote, "24x7",
        venue_symbols={
            "binance": symbol,
            "bybit": symbol,
            "tradingview": f"BINANCE:{symbol}",
            "coinbase": name,
            "kraken": kraken,
            "coingecko": coingecko,
        },
    )


def _forex(name: str, bybit: str | None = None) -> Instrument:
    base, quote = name.split("-")
    return Instrument(
        name, "forex", base, quote, "fx_ny_close",
        pip_size=0.01 if quote == "JPY" else 0.0001,
        contract_size=100_000,
        lot_step=0.01,
        min_lot=0.01,
        max_leverage=100.0,
        venue_symbols={"bybit": bybit} if bybit else {},
    )


INSTRUMENTS = [
    _crypto("BTC-USD", "BTCUSDT", "XBTUSD", "bitcoin"),
    _crypto("ETH-USD", "ETHUSDT", "ETHUSD", "ethereum"),
    _crypto("SOL-USD", "SOLUSDT", "SOLUSD", "solana"),
    _crypto("XRP-USD", "XRPUSDT", "XRPUSD", "ripple"),
    _crypto("DOGE-USD", "DOGEUSDT", "XDGUSD", "dogecoin"),
    _crypto("ADA-USD", "ADAUSDT", "ADAUSD", "cardano"),
    _crypto("AVAX-USD", "AVAXUSDT", "AVAXUSD", "avalanche-2"),
    _crypto("LINK-USD", "LINKUSDT", "LINKUSD", "chainlink"),
    _forex("EUR-USD", "EURUSDUSDT"),
    _forex("GBP-USD", "GBPUSDUSDT"),
    _forex("USD-JPY", "USDJPYUSDT"),
    _forex("AUD-USD"),
    _forex("USD-CAD"),
    _forex("USD-CHF"),
    _forex("NZD-USD"),
    _forex("EUR-GBP"),
    _forex("EUR-JPY"),
    _forex("GBP-JPY"),
    # Gold pip and lot specifications are broker-dependent until a feed is chosen.
    Instrument("XAU-USD", "gold", "XAU", "USD", "xau_ny_close", max_leverage=100.0,
               venue_symbols={"bybit": "XAUUSDT"}),
]


def get_instrument(name: str) -> Instrument:
    for instrument in INSTRUMENTS:
        if instrument.instrument == name:
            return instrument
    raise KeyError(f"Unknown instrument {name!r}")


def list_instruments(asset_class: str | None = None) -> list[Instrument]:
    return [instrument for instrument in INSTRUMENTS
            if asset_class is None or instrument.asset_class == asset_class]


def currencies(name: str) -> set[str]:
    instrument = get_instrument(name)
    return {instrument.base_currency, instrument.quote_currency}
