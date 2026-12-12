"""Single source of truth for the denormalized aggregates on ``core_major``.

``core_major.first_year`` / ``last_year`` / ``program_count`` are a cache of
``core_program``. The definition is exactly what ``build.finalize()`` has
always used::

    SELECT major_id, COUNT(*), MIN(year), MAX(year)
      FROM core_program GROUP BY major_id

Any script that adds or deletes ``core_program`` rows MUST call ``refresh(con)``
before committing. Otherwise the cache silently drifts and downstream code
reads a wrong number as if it were a fact (this actually happened: 803 of 1557
major_ids went stale, all in the direction cache < truth).

Rows with no programs are handled conservatively: ``program_count`` is forced
to 0, but ``first_year`` / ``last_year`` are left untouched. The 224 majors
added from the 2026 catalog carry ``first_year = last_year = 2026`` as the
*catalog year* provenance — overwriting that with NULL would destroy evidence.

The helper deliberately does NOT commit: it runs inside the caller's
transaction so the counter update and the row change are atomic.
"""
from __future__ import annotations

import sqlite3

AGG_TMP = "_agg_major_refresh"

AGG_DEF_SQL = """
    SELECT major_id, COUNT(*) AS c, MIN(year) AS fy, MAX(year) AS ly
      FROM core_program GROUP BY major_id
"""

# Counts as drift when cached count differs, or (only for majors that actually
# have programs) the cached year range differs. Catalog-only rows are checked
# for count=0 but their year values are intentionally NOT compared.
DRIFT_SQL = """
    SELECT COUNT(*) FROM (
        SELECT m.major_id
          FROM core_major m
          LEFT JOIN (SELECT major_id, COUNT(*) c, MIN(year) fy, MAX(year) ly
                       FROM core_program GROUP BY major_id) a
            ON a.major_id = m.major_id
         WHERE COALESCE(m.program_count, 0) <> COALESCE(a.c, 0)
            OR (a.major_id IS NOT NULL
                AND (m.first_year <> a.fy OR m.last_year <> a.ly))
    )
"""


def refresh(con: sqlite3.Connection) -> int:
    """Recompute the three cached columns in the caller's transaction.

    Returns the number of core_major rows whose values actually changed.
    Does not commit — the caller owns the transaction boundary.
    """
    before = {
        m: (pc, fy, ly)
        for m, pc, fy, ly in con.execute(
            "SELECT major_id, program_count, first_year, last_year FROM core_major"
        )
    }
    con.execute(f"DROP TABLE IF EXISTS {AGG_TMP}")
    con.execute(f"CREATE TEMP TABLE {AGG_TMP} AS {AGG_DEF_SQL}")
    con.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS _ix_{AGG_TMP} ON {AGG_TMP}(major_id)"
    )
    con.execute(
        f"""UPDATE core_major SET
                first_year    = {AGG_TMP}.fy,
                last_year     = {AGG_TMP}.ly,
                program_count = {AGG_TMP}.c
              FROM {AGG_TMP}
             WHERE {AGG_TMP}.major_id = core_major.major_id"""
    )
    # No-program rows: keep year provenance, but the count must be 0.
    con.execute(
        f"""UPDATE core_major SET program_count = 0
             WHERE COALESCE(program_count, 0) <> 0
               AND major_id NOT IN (SELECT major_id FROM {AGG_TMP})"""
    )
    con.execute(f"DROP TABLE IF EXISTS {AGG_TMP}")

    after = {
        m: (pc, fy, ly)
        for m, pc, fy, ly in con.execute(
            "SELECT major_id, program_count, first_year, last_year FROM core_major"
        )
    }
    return sum(1 for m in before if before[m] != after.get(m))


def drift(con: sqlite3.Connection) -> int:
    """Return the number of stale core_major rows (0 = healthy)."""
    return con.execute(DRIFT_SQL).fetchone()[0]
