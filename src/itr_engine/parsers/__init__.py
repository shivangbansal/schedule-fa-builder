"""Versioned source parsers with immutable, privacy-safe outputs."""

from .banks import parse_bank_csv, parse_legacy_bank_xls
from .fidelity import (
    parse_fidelity_closed_lots_csv,
    parse_fidelity_open_lots_csv,
    parse_fidelity_statement_text,
)
from .form1042s import parse_form1042s_pdf
from .indmoney import parse_indmoney_xlsx
from .prefill import parse_prefill_json
from .zerodha import parse_zerodha_xlsx

__all__ = [
    "parse_bank_csv",
    "parse_fidelity_closed_lots_csv",
    "parse_fidelity_open_lots_csv",
    "parse_fidelity_statement_text",
    "parse_form1042s_pdf",
    "parse_indmoney_xlsx",
    "parse_legacy_bank_xls",
    "parse_prefill_json",
    "parse_zerodha_xlsx",
]
