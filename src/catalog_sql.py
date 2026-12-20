"""SQL fragments that restrict queries to reviewed (approved) tech names."""

from __future__ import annotations


def approved_name(column: str) -> str:
    """EXISTS predicate: `column` has an approved alias. Pass a trusted column literal."""
    return (
        f"EXISTS (SELECT 1 FROM tech_aliases ta_ok "
        f"WHERE ta_ok.alias = LOWER({column}) AND ta_ok.status = 'approved')"
    )
