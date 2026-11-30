"""Unit tests for utils/csv_importer.py — parse_finnish_number, map_name_to_symbol, NordnetCSVImporter."""
import io
import pytest
from pathlib import Path
from unittest.mock import patch, mock_open

from utils.csv_importer import (
    parse_finnish_number,
    map_name_to_symbol,
    NordnetCSVImporter,
)


# ---------------------------------------------------------------------------
# parse_finnish_number
# ---------------------------------------------------------------------------


class TestParseFinnishNumber:
    def test_empty_string_returns_zero(self):
        assert parse_finnish_number("") == 0.0

    def test_none_value_returns_zero(self):
        assert parse_finnish_number(None) == 0.0

    def test_comma_decimal_separator(self):
        assert parse_finnish_number("32,01") == pytest.approx(32.01)

    def test_space_thousands_separator(self):
        assert parse_finnish_number("2 699,50") == pytest.approx(2699.50)

    def test_non_breaking_space(self):
        # \xa0 is the Finnish Nordnet thousand separator
        assert parse_finnish_number("1\xa0234,56") == pytest.approx(1234.56)

    def test_plain_integer_string(self):
        assert parse_finnish_number("100") == pytest.approx(100.0)

    def test_plain_float_with_dot(self):
        assert parse_finnish_number("25.40") == pytest.approx(25.40)

    def test_invalid_string_returns_zero(self):
        assert parse_finnish_number("N/A") == 0.0

    def test_whitespace_only_returns_zero(self):
        assert parse_finnish_number("   ") == 0.0


# ---------------------------------------------------------------------------
# map_name_to_symbol
# ---------------------------------------------------------------------------


class TestMapNameToSymbol:
    def test_maps_known_nordnet_name(self):
        result = map_name_to_symbol("Nokia", existing_holdings={})
        assert result == "NOKIA.HE"

    def test_maps_known_name_case_insensitive(self):
        result = map_name_to_symbol("NOKIA", existing_holdings={})
        assert result == "NOKIA.HE"

    def test_maps_nordnet_fund_name(self):
        result = map_name_to_symbol("Nordnet Norge Indeks", existing_holdings={})
        assert result == "NN_NORGE"

    def test_prefers_existing_holdings_name_match(self):
        existing = {"CUSTOM.HE": {"name": "Custom Company", "quantity": 10, "avg_price": 5.0}}
        result = map_name_to_symbol("Custom Company AB", existing_holdings=existing)
        assert result == "CUSTOM.HE"

    def test_prefers_existing_holdings_symbol_match(self):
        existing = {"NOKIA.HE": {"quantity": 100, "avg_price": 3.60}}
        result = map_name_to_symbol("NOKIA.HE Stock", existing_holdings=existing)
        assert result == "NOKIA.HE"

    def test_fallback_for_unknown_name(self):
        result = map_name_to_symbol("Unknown Exotic Corp", existing_holdings={})
        assert result == "UNKNOWN_EXOTIC_CORP"

    def test_partial_name_match(self):
        result = map_name_to_symbol("Neste Oyj", existing_holdings={})
        assert result == "NESTE.HE"

    def test_apple_maps_correctly(self):
        result = map_name_to_symbol("Apple Inc", existing_holdings={})
        assert result == "AAPL"

    def test_marimekko_maps_to_mekko_he(self):
        result = map_name_to_symbol("Marimekko", existing_holdings={})
        assert result == "MEKKO.HE"
        result_oyj = map_name_to_symbol("Marimekko Oyj", existing_holdings={})
        assert result_oyj == "MEKKO.HE"

    def test_isin_mapping_takes_precedence(self):
        result = map_name_to_symbol("Marimekko", existing_holdings={}, isin="FI0009007660")
        assert result == "MEKKO.HE"
        result_faron = map_name_to_symbol("Faron Pharma", existing_holdings={}, isin="FI4000153309")
        assert result_faron == "FARON.HE"


# ---------------------------------------------------------------------------
# NordnetCSVImporter
# ---------------------------------------------------------------------------


class TestNordnetCSVImporter:
    """Tests for NordnetCSVImporter.import_csv using tmp files."""

    def _write_csv(self, tmp_path: Path, content: str, filename: str = "holdings.csv") -> Path:
        filepath = tmp_path / filename
        filepath.write_text(content, encoding="utf-8")
        return filepath

    def test_raises_file_not_found_for_missing_file(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            NordnetCSVImporter.import_csv(tmp_path / "missing.csv", {})

    def test_raises_value_error_for_empty_file(self, tmp_path):
        filepath = self._write_csv(tmp_path, "")
        with pytest.raises(ValueError, match="empty"):
            NordnetCSVImporter.import_csv(filepath, {})

    def test_imports_basic_tab_separated_csv(self, tmp_path):
        content = "Nimi\tMäärä\tKeskikurssi\nNokia\t100\t3,60\n"
        filepath = self._write_csv(tmp_path, content)
        holdings, count = NordnetCSVImporter.import_csv(filepath, {})
        assert count == 1
        assert "NOKIA.HE" in holdings
        assert holdings["NOKIA.HE"]["quantity"] == 100
        assert holdings["NOKIA.HE"]["avg_price"] == pytest.approx(3.60)

    def test_imports_semicolon_separated_csv(self, tmp_path):
        content = "Nimi;Määrä;Keskikurssi\nNeste;50;25,40\n"
        filepath = self._write_csv(tmp_path, content)
        holdings, count = NordnetCSVImporter.import_csv(filepath, {})
        assert count == 1
        assert "NESTE.HE" in holdings

    def test_skips_rows_with_zero_quantity(self, tmp_path):
        content = "Nimi\tMäärä\tKeskikurssi\nNokia\t0\t3,60\n"
        filepath = self._write_csv(tmp_path, content)
        holdings, count = NordnetCSVImporter.import_csv(filepath, {})
        assert count == 0
        assert "NOKIA.HE" not in holdings

    # ----- Sold position removal (critical bug fix) -------------------------

    def test_removes_sold_positions_not_in_csv(self, tmp_path):
        """Positions absent from the CSV must be removed (they were sold in Nordnet)."""
        existing = {
            "NOKIA.HE": {"quantity": 100, "avg_price": 4.0},
            "NESTE.HE": {"quantity": 50, "avg_price": 25.0},  # will be sold
        }
        content = "Nimi\tMäärä\tKeskikurssi\nNokia\t100\t3,60\n"  # only Nokia
        filepath = self._write_csv(tmp_path, content)
        holdings, _ = NordnetCSVImporter.import_csv(filepath, existing)
        assert "NOKIA.HE" in holdings
        assert "NESTE.HE" not in holdings  # sold → removed

    def test_hodl_position_preserved_even_when_absent_from_csv(self, tmp_path):
        """HODL-locked positions must survive import even if they are not in the CSV."""
        existing = {
            "NOKIA.HE": {"quantity": 100, "avg_price": 4.0},
            "NESTE.HE": {"quantity": 50, "avg_price": 25.0, "hodl": True, "note": "Lottolappu"},
        }
        content = "Nimi\tMäärä\tKeskikurssi\nNokia\t100\t3,60\n"  # NESTE absent
        filepath = self._write_csv(tmp_path, content)
        holdings, _ = NordnetCSVImporter.import_csv(filepath, existing)
        assert "NESTE.HE" in holdings  # HODL → kept
        assert holdings["NESTE.HE"].get("hodl") is True

    def test_non_hodl_not_in_csv_is_removed_hodl_is_not(self, tmp_path):
        """Mixed scenario: sold non-HODL removed, HODL kept, CSV position added."""
        existing = {
            "SOLD.HE": {"quantity": 30, "avg_price": 10.0},          # sold, not HODL → remove
            "LOCKED.HE": {"quantity": 200, "avg_price": 5.0, "hodl": True},  # HODL → keep
        }
        content = "Nimi\tMäärä\tKeskikurssi\nNokia\t100\t3,60\n"  # new position in CSV
        filepath = self._write_csv(tmp_path, content)
        holdings, count = NordnetCSVImporter.import_csv(filepath, existing)
        assert "SOLD.HE" not in holdings
        assert "LOCKED.HE" in holdings
        assert "NOKIA.HE" in holdings
        assert count == 1

    # ----- Metadata preservation --------------------------------------------

    def test_preserves_hodl_flag_for_existing_holdings(self, tmp_path):
        existing = {"NOKIA.HE": {"quantity": 50, "avg_price": 4.0, "hodl": True, "note": "Long-term"}}
        content = "Nimi\tMäärä\tKeskikurssi\nNokia\t100\t3,60\n"
        filepath = self._write_csv(tmp_path, content)
        holdings, _ = NordnetCSVImporter.import_csv(filepath, existing)
        assert holdings["NOKIA.HE"].get("hodl") is True
        assert holdings["NOKIA.HE"].get("note") == "Long-term"

    def test_preserves_target_weight_for_existing_holdings(self, tmp_path):
        existing = {"NOKIA.HE": {"quantity": 50, "avg_price": 4.0, "target_weight": 0.15}}
        content = "Nimi\tMäärä\tKeskikurssi\nNokia\t100\t3,60\n"
        filepath = self._write_csv(tmp_path, content)
        holdings, _ = NordnetCSVImporter.import_csv(filepath, existing)
        assert holdings["NOKIA.HE"]["target_weight"] == pytest.approx(0.15)

    def test_sets_default_target_weight_for_new_holdings(self, tmp_path):
        content = "Nimi\tMäärä\tKeskikurssi\nNokia\t100\t3,60\n"
        filepath = self._write_csv(tmp_path, content)
        holdings, _ = NordnetCSVImporter.import_csv(filepath, {})
        assert holdings["NOKIA.HE"]["target_weight"] == pytest.approx(0.10)

    # ----- avg_price handling ------------------------------------------------

    def test_avg_price_zero_when_column_missing_and_warns(self, tmp_path, caplog):
        """Missing price column must set avg_price=0.0 and emit a warning."""
        import logging
        content = "Nimi\tMäärä\nNokia\t100\n"  # no price column
        filepath = self._write_csv(tmp_path, content)
        with caplog.at_level(logging.WARNING):
            holdings, _ = NordnetCSVImporter.import_csv(filepath, {})
        assert holdings["NOKIA.HE"]["avg_price"] == pytest.approx(0.0)
        assert any("avg_price" in msg for msg in caplog.messages)

    # ----- Multiple rows -----------------------------------------------------

    def test_multiple_rows_imported(self, tmp_path):
        content = "Nimi\tMäärä\tKeskikurssi\nNokia\t100\t3,60\nNeste\t50\t25,40\n"
        filepath = self._write_csv(tmp_path, content)
        holdings, count = NordnetCSVImporter.import_csv(filepath, {})
        assert count == 2
        assert "NOKIA.HE" in holdings
        assert "NESTE.HE" in holdings

    def test_import_csv_header_on_second_line_preserves_holdings(self, tmp_path):
        """When metadata is on row 1 and headers on row 2, holdings must be correctly imported."""
        content = "Nordnet Salkkuraportti 2026-10-14\nNimi\tMäärä\tKeskikurssi\nNokia\t100\t3,60\n"
        filepath = self._write_csv(tmp_path, content)
        existing = {"NESTE.HE": {"quantity": 50, "avg_price": 25.0, "hodl": True}}
        holdings, count = NordnetCSVImporter.import_csv(filepath, existing)
        assert count == 1
        assert "NOKIA.HE" in holdings
        assert holdings["NOKIA.HE"]["quantity"] == 100
        assert "NESTE.HE" in holdings  # HODL preserved

    # ----- Bytes and Preview tests -------------------------------------------

    def test_import_csv_bytes_utf8(self):
        content = "Nimi\tMäärä\tKeskikurssi\nNokia\t100\t3,60\nNeste\t50\t25,40\n"
        raw_bytes = content.encode("utf-8")
        holdings, count = NordnetCSVImporter.import_csv_bytes(raw_bytes, {})
        assert count == 2
        assert "NOKIA.HE" in holdings
        assert holdings["NOKIA.HE"]["quantity"] == 100
        assert holdings["NOKIA.HE"]["avg_price"] == pytest.approx(3.60)

    def test_import_csv_bytes_utf16le(self):
        content = "Nimi\tMäärä\tKeskikurssi\nNokia\t100\t3,60\n"
        raw_bytes = content.encode("utf-16le")
        holdings, count = NordnetCSVImporter.import_csv_bytes(raw_bytes, {})
        assert count == 1
        assert "NOKIA.HE" in holdings

    def test_preview_csv_bytes(self):
        content = "Nimi\tMäärä\tKeskikurssi\nNokia\t100\t3,60\n"
        existing = {
            "SAMPO.HE": {"quantity": 20, "avg_price": 40.0, "hodl": False},
            "FARON.HE": {"quantity": 1000, "avg_price": 1.5, "hodl": True},
        }
        raw_bytes = content.encode("utf-8")
        preview = NordnetCSVImporter.preview_csv_bytes(raw_bytes, existing)

        assert preview["total_rows"] == 1
        assert len(preview["parsed_positions"]) == 1
        assert preview["parsed_positions"][0]["symbol"] == "NOKIA.HE"
        assert preview["parsed_positions"][0]["is_new"] is True
        assert "SAMPO.HE" in preview["removed_symbols"]
        assert "FARON.HE" in preview["hodl_preserved_symbols"]

    def test_import_nordnet_multicurrency_csv(self, tmp_path):
        """Verifies parsing of real Nordnet multi-currency CSV with SEK and EUR positions."""
        content = (
            "Nimi\tValuutta\tMäärä\tKeskikurssi\t% tänään\tViimeisin\tLainoitusarvo, EUR\tArvo\tArvo EUR\tTuotto, %\tTuotto, EUR\tISIN\tMarket\n"
            "Lime Technologies\tSEK\t92\t260,5\t-0,56\t264,5\t1324,47\t24334\t2207,45\t1,54\t33,50\tSE0011870195\tNasdaq Stockholm AB\n"
            "Faron Pharmaceuticals\tEUR\t2700\t0,4041\t-0,42\t0,353\t95,31\t953,1\t953,1\t-12,65\t-138\tFI4000153309\tNasdaq Helsinki Ltd\n"
        )
        filepath = self._write_csv(tmp_path, content)
        holdings, count = NordnetCSVImporter.import_csv(filepath, {})
        assert count == 2
        assert "LIME.ST" in holdings
        assert holdings["LIME.ST"]["quantity"] == 92
        assert holdings["LIME.ST"]["avg_price"] == pytest.approx(260.5)
        assert holdings["LIME.ST"]["currency"] == "SEK"
        assert holdings["LIME.ST"]["market_value_eur"] == pytest.approx(2207.45)
        assert holdings["LIME.ST"]["market_value_native"] == pytest.approx(24334.0)

        assert "FARON.HE" in holdings
        assert holdings["FARON.HE"]["quantity"] == 2700
        assert holdings["FARON.HE"]["avg_price"] == pytest.approx(0.4041)
        assert holdings["FARON.HE"]["currency"] == "EUR"
        assert holdings["FARON.HE"]["market_value_eur"] == pytest.approx(953.1)

    def test_sync_p13_preserves_cash_when_cash_balance_none(self, tmp_path):
        """Importing CSV without explicit cash_balance must not overwrite P13 cash with stale tiuku_portfolio cash."""
        import json
        from core.portfolio import PortfolioManager

        tiuku_file = tmp_path / "tiuku_portfolio.json"
        tiuku_file.write_text(json.dumps({"cash_balance": 3519.0, "holdings": {}}), encoding="utf-8")

        p13_file = tmp_path / "portfolio_P13_Live_Candidate_state.json"
        p13_file.write_text(json.dumps({
            "portfolio_id": "P13_Live_Candidate",
            "starting_balance": 7900.0,
            "cash_balance": 1301.45,
            "positions": [],
        }), encoding="utf-8")

        pm = PortfolioManager(portfolio_file=tiuku_file)
        csv_bytes = "Nimi\tMäärä\tKeskikurssi\nMarimekko\t233\t9,6215\n".encode("utf-8")

        # 1) Without cash_balance: P13's 1301.45 must be preserved (not overwritten by 3519.0)
        res = pm.import_from_csv_bytes(csv_bytes, sync_p13=True, p13_state_path=p13_file, cash_balance=None)
        assert res["p13_synced"] is True
        p13_after = json.loads(p13_file.read_text(encoding="utf-8"))
        assert p13_after["cash_balance"] == pytest.approx(1301.45)
        assert pm.portfolio_state["cash_balance"] == pytest.approx(1301.45)

        # 2) With explicit cash_balance: both tiuku_portfolio and P13 are updated
        pm.import_from_csv_bytes(csv_bytes, sync_p13=True, p13_state_path=p13_file, cash_balance=2000.0)
        p13_after_explicit = json.loads(p13_file.read_text(encoding="utf-8"))
        assert p13_after_explicit["cash_balance"] == pytest.approx(2000.0)
        assert pm.portfolio_state["cash_balance"] == pytest.approx(2000.0)
