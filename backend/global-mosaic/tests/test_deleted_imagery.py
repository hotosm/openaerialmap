"""Deleted imagery leaves the coverage (ADR 0012)."""

from unittest.mock import MagicMock

import gen_coverage_vector as gen


def _queries(monkeypatch, tmp_path) -> list[str]:
    """Run both PgSTAC reads against an empty fake catalogue; return their SQL."""
    cursor = MagicMock()
    cursor.__iter__.return_value = iter([])
    conn = MagicMock()
    conn.__enter__.return_value.cursor.return_value.__enter__.return_value = cursor
    monkeypatch.setattr(gen, "connect", lambda _dsn: conn)
    monkeypatch.setattr(gen, "OUTPUT_DENSITY_GEOJSON", str(tmp_path / "d.geojson"))
    monkeypatch.setattr(gen, "OUTPUT_FOOTPRINTS_PARQUET", str(tmp_path / "f.parquet"))

    gen.get_density_features()
    gen.get_footprint_features()
    return [call.args[0] for call in cursor.execute.call_args_list]


def test_both_queries_leave_out_deleted_imagery(monkeypatch, tmp_path):
    queries = _queries(monkeypatch, tmp_path)

    assert len(queries) == 2
    for query in queries:
        assert "NOT (content->'properties' ? 'expires')" in query
