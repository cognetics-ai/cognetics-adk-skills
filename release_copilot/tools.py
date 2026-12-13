"""Plain function tools used by the Release Copilot agent.

`get_table_stats` is never on the agent's tool list by itself. It is handed to
the SkillToolset as an additional tool, and only declared to the model once
the migration-safety-review skill (which names it in `adk_additional_tools`)
has been loaded.
"""

from __future__ import annotations

# Stand-in for a call to your metrics store or pg_stat_user_tables.
_FAKE_CATALOG = {
    "orders": {"rows": 412_000_000, "writes_per_sec": 1_850, "size_gb": 310},
    "customers": {"rows": 9_400_000, "writes_per_sec": 120, "size_gb": 14},
    "feature_flags": {"rows": 2_300, "writes_per_sec": 0.2, "size_gb": 0.01},
}


def get_table_stats(table_name: str) -> dict:
  """Returns production size and write rate for a table.

  Args:
    table_name: Unqualified table name, e.g. "orders".

  Returns:
    {"table", "rows", "writes_per_sec", "size_gb"}, or {"error": ...} when the
    table is unknown.
  """
  stats = _FAKE_CATALOG.get(table_name.lower())
  if stats is None:
    return {
        "error": f"Unknown table '{table_name}'.",
        "known_tables": sorted(_FAKE_CATALOG),
    }
  return {"table": table_name.lower(), **stats}
