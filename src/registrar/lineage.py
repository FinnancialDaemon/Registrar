"""Headline read helper: one outcome per COUNTED lineage (the representative version, registrar.md 6a), origin included."""
import psycopg
from psycopg.rows import dict_row


def counted_outcomes(dsn: str, *, instance_id: str | None = None, rule_version: int | None = None, origin: str | None = None) -> list[dict]:
    where, args = ["TRUE"], []
    if instance_id:
        where.append("l.instance_id = %s"); args.append(instance_id)
    if rule_version is not None:
        where.append("c.rule_version = %s"); args.append(rule_version)
    if origin:
        where.append("c.origin = %s"); args.append(origin)
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as conn:
        return conn.execute("SELECT c.*, l.instance_id, l.source_thesis_id, l.subject FROM registrar.counted_outcomes c "
                            "JOIN registrar.lineages l ON l.id = c.lineage_id WHERE " + " AND ".join(where) + " ORDER BY c.lineage_id, c.rule_version",
                            args).fetchall()
