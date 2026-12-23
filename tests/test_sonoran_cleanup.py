"""Unit tests for scripts/sonoran_cleanup.py (fake psql runner; the live run is in scripts/verify.py)."""
import importlib.util
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("sonoran_cleanup", Path(__file__).parents[1] / "scripts" /
                                              "sonoran_cleanup.py")
sc = importlib.util.module_from_spec(spec)
sys.modules["sonoran_cleanup"] = sc
spec.loader.exec_module(sc)

NOW = datetime(2027, 6, 26, 12, 0, tzinfo=UTC)
CUT = (NOW - timedelta(hours=24)).isoformat()


class FakeDB:
    """Answers the three phases like psql would. `left` = residual counts per table."""

    def __init__(self, tables=None, caggs=None, left=None, fail_on=None):
        self.tables = set(sc.MANIFEST) if tables is None else set(tables)
        self.caggs = list(sc.KNOWN_CAGGS) if caggs is None else caggs
        self.left = left or {}
        self.fail_on = fail_on
        self.sql: list[str] = []

    def __call__(self, sql):
        self.sql.append(sql)
        if self.fail_on and self.fail_on in sql:
            raise sc.SqlError(["ERROR: boom"])
        if sql == sc.INTROSPECT:
            return [[t, "r"] for t in sorted(self.tables)] + [[c, "cagg"] for c in self.caggs]
        if sql.startswith("BEGIN;"):
            return [[t, "deleted", "3"] for t in self.tables if f'DELETE FROM "{t}"' in sql]
        if "UNION ALL" in sql or sql.startswith("SELECT"):
            names = [s.split("'")[1] for s in sql.split("SELECT ")[1:]]
            return [[n, "left", str(self.left.get(n, 0))] for n in names]
        return []


@pytest.fixture
def stamp(tmp_path):
    return str(tmp_path / "stamps" / "sonoran-cleanup.ok")


def test_clean_run_writes_stamp(stamp):
    db = FakeDB()
    assert sc.run_once(db, stamp, now=NOW, log=lambda m: None) == 0
    assert os.path.exists(stamp)


def test_cutoff_is_24h_and_every_time_table_and_aggregate_is_cleaned(stamp):
    db = FakeDB()
    sc.run_once(db, stamp, now=NOW, log=lambda m: None)
    tx = next(s for s in db.sql if s.startswith("BEGIN;"))
    assert f"'{CUT}'::timestamptz" in tx and tx.rstrip().endswith("COMMIT;")
    for t, spec in sc.MANIFEST.items():
        if spec[0] in ("age", "node", "orphan", "clear"):
            assert f'DELETE FROM "{t}"' in tx, t
        else:
            assert f'DELETE FROM "{t}"' not in tx, t
    assert 'DELETE FROM "node" WHERE last_heard IS NULL OR last_heard <' in tx
    refresh = next(s for s in db.sql if s.startswith("CALL"))
    for c in sc.KNOWN_CAGGS:
        assert refresh.count(f"refresh_continuous_aggregate('{c}', NULL, date_trunc('hour'") == 2
    assert "BEGIN" not in refresh          # refresh can't run in a transaction


def test_node_keyed_tables_cleaned_before_nodes(stamp):
    db = FakeDB()
    sc.run_once(db, stamp, now=NOW, log=lambda m: None)
    tx = next(s for s in db.sql if s.startswith("BEGIN;"))
    node_at = tx.index('DELETE FROM "node"')
    for t in ("gaps_node", "broadcast_node", "channel_node", "link_evidence_node"):
        assert tx.index(f'DELETE FROM "{t}"') < node_at
        assert "NOT IN (SELECT node_num FROM node WHERE last_heard >=" in tx


@pytest.mark.parametrize("case", ["unknown", "missing"])
def test_schema_drift_fails_closed_but_still_deletes(stamp, case):
    tables = set(sc.MANIFEST) | {"new_sonoran_table"} if case == "unknown" else set(sc.MANIFEST) - {"packet"}
    db = FakeDB(tables=tables)
    msgs = []
    assert sc.run_once(db, stamp, now=NOW, log=msgs.append) == 2
    assert not os.path.exists(stamp)
    assert any(s.startswith("BEGIN;") for s in db.sql)            # old rows still deleted
    assert any("ALERT" in m for m in msgs)


def test_residual_rows_fail(stamp):
    db = FakeDB(left={"position_metrics": 4})
    assert sc.run_once(db, stamp, now=NOW, log=lambda m: None) == 1
    assert not os.path.exists(stamp)


def test_unchecked_aggregate_fails(stamp):
    class Lossy(FakeDB):
        def __call__(self, sql):
            r = super().__call__(sql)
            return [x for x in r if x[0] != "packet_hourly"] if "UNION ALL" in sql else r
    assert sc.run_once(Lossy(), stamp, now=NOW, log=lambda m: None) == 1


@pytest.mark.parametrize("phase", [sc.INTROSPECT[:20], "BEGIN;", "CALL refresh", "UNION ALL"])
def test_sql_error_fails_and_keeps_old_stamp(stamp, phase):
    Path(stamp).parent.mkdir(parents=True)
    Path(stamp).write_text("old\n")
    os.utime(stamp, (1000, 1000))
    db = FakeDB(fail_on=phase)
    assert sc.run_once(db, stamp, now=NOW, log=lambda m: None) == 1
    assert os.stat(stamp).st_mtime == 1000


def test_hours_capped_at_24():
    with pytest.raises(SystemExit):
        sc.main(["--hours", "48", "--print-sql"])


def test_print_sql_documents_everything(capsys):
    assert sc.main(["--print-sql"]) == 0
    out = capsys.readouterr().out
    assert out.count("DELETE FROM") == sum(1 for s in sc.MANIFEST.values() if s[0] != "static")
    assert "$cutoff" in out


def test_identifiers_are_checked():
    with pytest.raises(ValueError):
        sc.q('x"; DROP TABLE node; --')
