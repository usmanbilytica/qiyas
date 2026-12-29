from decimal import Decimal
from pathlib import Path

import duckdb
import pytest

from qiyas import Model, ModelError, Query, compile_query, naive_sql
from qiyas.cli import main
from qiyas.report import run, to_html, to_text
from qiyas.sample import build

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def model():
    return Model.load(ROOT / "examples" / "retail.yaml")


@pytest.fixture(scope="module")
def con():
    c = duckdb.connect()
    build(c)
    return c


def rows(con, sql):
    return con.execute(sql).fetchall()


def as_dict(con, model, q):
    """{dimension tuple: {measure: value}} from the compiled query."""
    out = {}
    for r in rows(con, compile_query(model, q)):
        k = tuple(r[: len(q.dimensions)])
        out[k] = dict(zip(q.measures, r[len(q.dimensions):]))
    return out


# --- correctness against ground truth computed directly ------------------------

def test_totals_match_the_source_tables(model, con):
    got = as_dict(con, model, Query(["revenue", "shipping_fees", "collected", "orders", "customers"]))[()]
    assert got["revenue"] == rows(con, "SELECT SUM(quantity * unit_price) FROM order_lines")[0][0]
    assert got["shipping_fees"] == rows(con, "SELECT SUM(shipping_fee) FROM orders")[0][0]
    assert got["collected"] == rows(con, "SELECT SUM(amount) FROM payments")[0][0]
    assert got["orders"] == 400
    assert got["customers"] == 60


def test_breakdown_by_region_matches_ground_truth(model, con):
    got = as_dict(con, model, Query(["revenue", "shipping_fees", "collected", "orders"], ["region"]))
    truth_rev = dict(rows(con, """SELECT c.region, SUM(l.quantity * l.unit_price) FROM order_lines l
        JOIN orders o USING (order_id) JOIN customers c USING (customer_id) GROUP BY 1"""))
    truth_ord = dict(rows(con, """SELECT c.region, COUNT(*) FROM orders o JOIN customers c USING (customer_id)
        GROUP BY 1"""))
    truth_pay = dict(rows(con, """SELECT c.region, SUM(p.amount) FROM payments p JOIN orders o USING (order_id)
        JOIN customers c USING (customer_id) GROUP BY 1"""))
    for (region,), v in got.items():
        assert v["revenue"] == truth_rev[region]
        assert v["orders"] == truth_ord[region]
        assert v["collected"] == truth_pay[region]
    # Cash collected = revenue + shipping in the sample data, per region.
    for v in got.values():
        assert v["collected"] == v["revenue"] + v["shipping_fees"]


def test_naive_join_over_counts_and_is_explained(model, con):
    q = Query(["revenue", "shipping_fees", "collected", "orders", "buyers"])
    nsql, fanouts = naive_sql(model, q)
    naive = dict(zip(q.measures, rows(con, nsql)[0]))
    right = as_dict(con, model, q)[()]
    assert naive["orders"] > right["orders"]          # fan trap
    assert naive["revenue"] > right["revenue"]        # chasm trap (lines x payments)
    assert naive["buyers"] == right["buyers"]         # distinct counts are immune
    assert {f.measure for f in fanouts} == {"revenue", "shipping_fees", "collected", "orders"}
    assert "payments" in next(f for f in fanouts if f.measure == "revenue").multiplied_by


def test_no_fanout_when_query_stays_on_one_side(model):
    _, fanouts = naive_sql(model, Query(["orders", "shipping_fees"], ["city", "channel"]))
    assert fanouts == []


def test_time_grain_and_filters(model, con):
    q = Query.from_dict({"measures": ["orders"], "dimensions": ["order_month"],
                         "filters": {"channel": "App", "city": ["Riyadh", "Jeddah"]}})
    got = as_dict(con, model, q)
    truth = dict(rows(con, """SELECT CAST(date_trunc('month', o.order_date) AS DATE), COUNT(*) FROM orders o
        JOIN customers c USING (customer_id) WHERE o.channel = 'App' AND c.city IN ('Riyadh', 'Jeddah')
        GROUP BY 1"""))
    assert {k[0]: v["orders"] for k, v in got.items()} == truth


def test_orders_by_hijri_month():
    model = Model.load(ROOT / "examples" / "hijri.yaml")
    with duckdb.connect() as db:
        db.execute("CREATE TABLE orders (order_id INT, order_date DATE)")
        db.execute("""INSERT INTO orders VALUES
            (1, '2025-03-01'), (2, '2026-02-17'), (3, '2026-02-18'),
            (4, '2026-02-18'), (5, '2026-03-01'), (6, '2026-03-20'), (7, '2026-03-21')""")
        db.execute("CREATE TABLE dim_date (date DATE PRIMARY KEY, hijri_year INT, hijri_month INT)")
        db.execute("""INSERT INTO dim_date VALUES
            ('2025-03-01', 1446, 9), ('2026-02-17', 1447, 8), ('2026-02-18', 1447, 9),
            ('2026-03-01', 1447, 9), ('2026-03-20', 1447, 10)""")

        # Ramadan spans February and March in 1447. Keep it separate from Ramadan 1446.
        q = Query(["orders"], ["hijri_month"])
        assert rows(db, compile_query(model, q)) == [
            ("1446-09", 1), ("1447-08", 1), ("1447-09", 3), ("1447-10", 1), (None, 1)
        ]


def test_dimension_from_two_measure_tables_lines_up(model, con):
    # revenue (order_lines) and orders (orders) both by channel and category is impossible for orders,
    # but by channel it works and lines up on the same keys.
    got = as_dict(con, model, Query(["revenue", "orders"], ["channel"]))
    assert sum(v["orders"] for v in got.values()) == 400


def test_count_distinct_totals_are_recomputed(model, con):
    res = run(model, Query(["buyers"], ["channel"]), con)
    per_channel = sum(r[1] for r in res.rows)
    overall = rows(con, "SELECT COUNT(DISTINCT customer_id) FROM orders")[0][0]
    assert res.totals["buyers"] == overall
    assert per_channel > overall  # a customer can buy on several channels; summing would be wrong


# --- errors --------------------------------------------------------------------

def test_unreachable_dimension_is_refused(model):
    with pytest.raises(ModelError, match="cannot be broken down by category"):
        compile_query(model, Query(["collected"], ["category"]))


def test_ambiguous_paths_are_refused():
    with pytest.raises(ModelError, match="more than one path"):
        Model.from_dict({
            "tables": {"a": {}, "b": {}, "c": {}},
            "relationships": ["a.b_id -> b.id", "a.c_id -> c.id", "b.c_id -> c.id"],
        }).path_up("a", "c")


def test_unknown_names(model):
    with pytest.raises(ModelError, match="Unknown measure"):
        compile_query(model, Query(["profit"]))
    with pytest.raises(ModelError, match="Unknown dimension"):
        compile_query(model, Query(["orders"], ["country"]))


def test_filter_values_are_escaped(model, con):
    q = Query.from_dict({"measures": ["orders"], "filters": {"city": "x'; DROP TABLE orders; --"}})
    sql = compile_query(model, q)
    assert "'x''; DROP TABLE orders; --'" in sql
    assert rows(con, sql)[0][0] is None or rows(con, sql)[0][0] == 0
    assert rows(con, "SELECT COUNT(*) FROM orders")[0][0] == 400


# --- reports -------------------------------------------------------------------

def test_arabic_html_report(model):
    c = duckdb.connect()
    build(c, arabic=True)
    res = run(model, Query(["revenue", "orders"], ["city"]), c)
    page = to_html(model, res, "تقرير", lang="ar", arabic_digits=True)
    assert 'dir="rtl"' in page and "الإيرادات" in page and "ر.س" in page and "الرياض" in page
    assert "٤٠٠" in page  # total orders in Arabic-Indic digits
    assert "الاستعلام بربط واحد" in page  # the fan-out warning


def test_text_report(model, con):
    out = to_text(model, run(model, Query(["orders"], ["region"]), con))
    assert out.splitlines()[0].startswith("| Region") and "| Total" in out


def test_cli(capsys, tmp_path):
    assert main(["demo"]) == 0
    assert "+261%" in capsys.readouterr().out
    model = str(ROOT / "examples" / "retail.yaml")
    assert main(["sql", model, "-m", "revenue", "-b", "city"]) == 0
    assert "agg_order_lines" in capsys.readouterr().out
    assert main(["check", model, "-m", "collected", "-b", "category"]) == 2
    out = tmp_path / "r.html"
    assert main(["report", model, "-m", "revenue", "-b", "region", "--demo", "--html", str(out)]) == 0
    assert out.read_text(encoding="utf-8").startswith("<!DOCTYPE html>")


def test_decimal_formatting():
    from qiyas.report import fmt
    assert fmt(Decimal("1234.5"), "currency") == "SAR 1,234.50"
    assert fmt(Decimal("1234.5"), "currency", "ar", True) == "١٬٢٣٤٫٥٠ ر.س"


def test_bundled_example_matches_examples_folder():
    bundled = ROOT / "qiyas" / "data" / "retail.yaml"
    assert bundled.read_text(encoding="utf-8") == (ROOT / "examples" / "retail.yaml").read_text(encoding="utf-8")
