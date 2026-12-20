from contextlib import closing
import json
import sqlite3

import pytest

from andy_trader import collector
from andy_trader.instruments import currencies, get_instrument, list_instruments
from andy_trader.store import Candle, connect, initialize_database, record_observations


def test_forex_instrument_metadata():
    bybit = {"EUR-USD": "EURUSDUSDT", "GBP-USD": "GBPUSDUSDT", "USD-JPY": "USDJPYUSDT"}
    forex = list_instruments("forex")
    assert {row.instrument for row in forex} == {
        "EUR-USD", "GBP-USD", "USD-JPY", "AUD-USD", "USD-CAD", "USD-CHF",
        "NZD-USD", "EUR-GBP", "EUR-JPY", "GBP-JPY",
    }
    for row in forex:
        assert row.asset_class == "forex"
        assert row.calendar_id == "fx_ny_close"
        assert (row.base_currency, row.quote_currency) == tuple(row.instrument.split("-"))
        assert row.pip_size == (0.01 if row.quote_currency == "JPY" else 0.0001)
        assert row.contract_size == 100_000
        assert row.lot_step == row.min_lot == 0.01
        assert row.max_leverage == 100.0
        assert row.venue_symbols == ({"bybit": bybit[row.instrument]} if row.instrument in bybit else {})
    eur = get_instrument("EUR-USD")
    assert (eur.instrument, eur.base_currency, eur.quote_currency) == ("EUR-USD", "EUR", "USD")


def test_gold_metadata_and_currency_legs():
    gold = get_instrument("XAU-USD")
    assert gold.asset_class == "gold"
    assert gold.calendar_id == "xau_ny_close"
    assert gold.pip_size is gold.contract_size is gold.lot_step is gold.min_lot is None
    assert gold.max_leverage == 100.0
    assert gold.venue_symbols == {"bybit": "XAUUSDT"}
    assert currencies("XAU-USD") == {"XAU", "USD"}


def test_crypto_metadata_matches_collector():
    crypto = list_instruments("crypto")
    assert {row.instrument for row in crypto} == set(collector._BYBIT_SYMBOLS)
    for row in crypto:
        name = row.instrument
        assert row.calendar_id == "24x7"
        assert row.pip_size is row.contract_size is row.lot_step is row.min_lot is row.max_leverage is None
        assert row.venue_symbols == {
            "bybit": collector._BYBIT_SYMBOLS[name],
            "binance": collector._BINANCE_SYMBOLS[name],
            "tradingview": collector._TRADINGVIEW_SYMBOLS[name],
            "coingecko": collector._COINGECKO_IDS[name],
            "kraken": collector._KRAKEN_PAIRS[name],
            "coinbase": name,
        }


def test_unknown_instrument_has_clear_error():
    with pytest.raises(KeyError, match="Unknown instrument.*USD-UNKNOWN"):
        get_instrument("USD-UNKNOWN")


def test_store_upgrades_and_seeds_without_touching_existing_schema_or_rows(tmp_path):
    path = tmp_path / "market.db"
    schema_sql = "SELECT name, sql FROM sqlite_master WHERE tbl_name != 'instruments' ORDER BY name"
    observations_sql = "SELECT * FROM crypto_observations"
    with connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM instruments").fetchone()[0] == 19
        connection.execute("DROP TABLE instruments")
        record_observations(connection, [Candle(
            "BTC-USD", "bybit", "1h", "2026-12-18T22:00:00+00:00",
            100.0, 110.0, 95.0, 105.0, 12.5,
        )])
        schema = connection.execute(schema_sql).fetchall()
        observations = connection.execute(observations_sql).fetchall()
        assert len(observations) == 1

    with connect(path) as connection:
        connection.execute("UPDATE instruments SET active = 0 WHERE instrument = 'EUR-USD'")
        with closing(sqlite3.connect(path, timeout=0)) as reader:
            reader.row_factory = sqlite3.Row
            initialize_database(reader)
            assert reader.execute(
                "SELECT active FROM instruments WHERE instrument = 'EUR-USD'"
            ).fetchone()[0] == 1
        initialize_database(connection)
        rows = connection.execute("SELECT * FROM instruments").fetchall()
        assert len(rows) == 19
        by_name = {row["instrument"]: row for row in rows}
        assert by_name.keys() == {row.instrument for row in list_instruments()}
        for instrument in list_instruments():
            row = by_name[instrument.instrument]
            for field, value in vars(instrument).items():
                if field == "venue_symbols":
                    assert json.loads(row["venue_symbols_json"]) == value
                else:
                    assert row[field] == value
            assert row["active"] == (0 if instrument.instrument == "EUR-USD" else 1)
        assert connection.execute(schema_sql).fetchall() == schema
        assert connection.execute(observations_sql).fetchall() == observations
        connection.rollback()
        assert connection.execute(
            "SELECT active FROM instruments WHERE instrument = 'EUR-USD'"
        ).fetchone()[0] == 1
