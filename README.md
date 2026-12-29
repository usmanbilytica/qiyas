# qiyas · قياس

**A metrics engine and report builder that cannot double count.** Define your measures once in YAML. qiyas writes SQL that gets them right however many tables a report touches, explains what a naive query would have got wrong, and renders the report in English or in Arabic, right to left.

[![tests](https://github.com/usmanbilytica/qiyas/actions/workflows/tests.yml/badge.svg)](https://github.com/usmanbilytica/qiyas/actions/workflows/tests.yml)
![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![DuckDB and PostgreSQL SQL](https://img.shields.io/badge/SQL-DuckDB%20%7C%20PostgreSQL-orange)

## Why two dashboards never agree

A retailer has orders. Each order has several lines, and many orders are paid in four installments. Someone asks for *revenue, shipping fees, cash collected and number of orders by region*. The usual query joins everything and aggregates once:

```sql
SELECT region, SUM(quantity * unit_price), SUM(shipping_fee), SUM(amount), COUNT(*)
FROM order_lines JOIN orders ... JOIN customers ... JOIN payments ...
GROUP BY region
```

It runs, and it's wrong. Every order is repeated once per line **and** once per payment, so every number is inflated by a different amount:

```text
$ qiyas demo
Sample Saudi retailer: 400 orders, several lines per order, some paid in 4 installments.

| Region   | Revenue        | Shipping fees | Cash collected | Orders |
|----------|----------------|---------------|----------------|--------|
| Central  | SAR 126,885.27 |  SAR 1,355.00 | SAR 128,240.27 |     91 |
| Eastern  | SAR 222,074.47 |  SAR 2,315.00 | SAR 224,389.47 |    157 |
| Southern |  SAR 31,434.35 |    SAR 340.00 |  SAR 31,774.35 |     19 |
| Western  | SAR 192,934.10 |  SAR 2,035.00 | SAR 194,969.10 |    133 |
| Total    | SAR 573,328.19 |  SAR 6,045.00 | SAR 579,373.19 |    400 |

The same report from one big join (what most report tools generate):

  Revenue             991,189.79  instead of   573,328.19  (+73%)
  Shipping fees        21,660.00  instead of     6,045.00  (+258%)
  Cash collected    1,562,061.61  instead of   579,373.19  (+170%)
  Orders                1,444.00  instead of       400.00  (+261%)
```

Data people call these the **fan trap** (a parent's numbers repeated by its children: shipping fees × order lines) and the **chasm trap** (two child tables multiplying each other: order lines × payments). Neither raises an error. The numbers are simply wrong, and usually only by enough to start an argument between finance and sales.

## How qiyas gets it right

1. **Each measure is aggregated at its own table first.** Revenue is summed over order lines, shipping fees over orders, cash over payments.
2. **Joins only go upward.** From a measure's table qiyas joins only along many-to-one relationships (line → order → customer), which can never multiply rows.
3. **Results are lined up on the dimensions afterwards**, with a null-safe join, so a region with orders but no payments still appears.
4. **Totals are recomputed, never summed from the rows.** A customer who bought through the app and the website counts once in the total, not twice.
5. **It refuses impossible questions.** "Cash collected by product category" has no right answer, because a payment covers a whole order, not a product. Instead of guessing, qiyas says so:

```text
$ qiyas check examples/retail.yaml -m collected -b category
error: Measure(s) collected on payments cannot be broken down by category: products is not reachable
from payments through many-to-one relationships, so any join would repeat or drop rows.
```

It also refuses models where one table reaches another by two routes (a customer's city and a store's city), because silently picking one is how a report changes meaning.

The SQL is plain and readable, so you can paste it into any tool:

```text
$ qiyas sql examples/retail.yaml -m revenue,orders -b city
WITH agg_order_lines AS (
  SELECT customers.city AS city, SUM(order_lines.quantity * order_lines.unit_price) AS revenue
  FROM order_lines AS order_lines
  LEFT JOIN orders AS orders ON order_lines.order_id = orders.order_id
  LEFT JOIN customers AS customers ON orders.customer_id = customers.customer_id
  GROUP BY 1
),
agg_orders AS (
  SELECT customers.city AS city, COUNT(*) AS orders
  FROM orders AS orders
  LEFT JOIN customers AS customers ON orders.customer_id = customers.customer_id
  GROUP BY 1
),
keys AS (
  SELECT city FROM agg_order_lines
  UNION
  SELECT city FROM agg_orders
)
SELECT keys.city, agg_order_lines.revenue, agg_orders.orders
FROM keys
LEFT JOIN agg_order_lines ON keys.city IS NOT DISTINCT FROM agg_order_lines.city
LEFT JOIN agg_orders ON keys.city IS NOT DISTINCT FROM agg_orders.city
ORDER BY city ASC NULLS LAST
```

## Reports in English and Arabic

```bash
qiyas report examples/retail.yaml -m revenue,shipping_fees,collected,orders -b region --demo \
  --html report.html --title "Sales by region"
qiyas report examples/retail.yaml -m revenue,orders,buyers,collected -b city --demo \
  --lang ar --arabic-digits --html report_ar.html --title "تقرير المبيعات حسب المدينة"
```

Each report is one self-contained HTML file. Every report shows, under the table, what a single-join query would have reported, so the people who read it learn why the numbers can be trusted. Arabic reports are right to left, with Arabic labels from the model, Arabic month names, ر.س and, if you want them, Arabic-Indic digits.

| English | العربية |
|---|---|
| ![English report](assets/report_en.png) | ![Arabic report](assets/report_ar.png) |

## Define a model

```yaml
tables:
  customers:   {primary_key: customer_id}
  orders:      {primary_key: order_id}
  order_lines: {primary_key: line_id}
  payments:    {primary_key: payment_id}

relationships:            # many rows on the left -> one row on the right
  - orders.customer_id -> customers.customer_id
  - order_lines.order_id -> orders.order_id
  - payments.order_id -> orders.order_id

measures:
  revenue:
    table: order_lines
    sql: "{quantity} * {unit_price}"   # {column} refers to the measure's table
    agg: sum                           # sum, count, count_distinct, avg, min, max
    format: currency
    label: {en: Revenue, ar: الإيرادات}
  orders:
    table: orders
    agg: count
    label: {en: Orders, ar: الطلبات}

dimensions:
  region:      {table: customers, sql: region, label: {en: Region, ar: المنطقة}}
  order_month: {table: orders, sql: order_date, time_grain: month}
```

The full example is [`examples/retail.yaml`](examples/retail.yaml).

### Group orders by Hijri month

A single Hijri month can span two Gregorian months. In [`examples/hijri.yaml`](examples/hijri.yaml),
`orders.order_date` joins to `dim_date.date`. The dimension combines `hijri_year` and
`hijri_month` into a key such as `1447-09`, so each year's Ramadan has its own group.
Leave off `time_grain: month`, which would truncate a Gregorian date.

```bash
qiyas sql examples/hijri.yaml -m orders -b hijri_month
```

To run the SQL, load a calendar such as [gulf-date-dim](https://github.com/usmanbilytica/gulf-date-dim)
as `dim_date` alongside your orders. Use one row per date. Orders with no matching date
appear in a single `NULL` group.

## Use it from Python

```python
import duckdb
from qiyas import Model, Query, compile_query
from qiyas.report import run, to_html

model = Model.load("examples/retail.yaml")
q = Query.from_dict({
    "measures": ["revenue", "orders"],
    "dimensions": ["order_month"],
    "filters": {"channel": "App", "city": ["Riyadh", "Jeddah"]},
})
sql = compile_query(model, q)            # run it anywhere that speaks DuckDB or PostgreSQL SQL

con = duckdb.connect("warehouse.duckdb")
html = to_html(model, run(model, q, con), title="App orders", lang="ar")
```

## Tested against the raw tables

The test suite builds the sample data in DuckDB and checks every compiled number against hand-written SQL over the raw tables: totals, breakdowns by region and month, filters, count-distinct totals, and the identity *cash collected = revenue + shipping fees* in every region. It also checks that the naive query over-counts exactly the measures qiyas says it will, and that distinct counts are correctly reported as safe.

## Scope and limits

- SQL output targets **DuckDB and PostgreSQL** (`date_trunc`, `IS NOT DISTINCT FROM`). Other dialects need small changes; contributions welcome.
- Relationships are **many-to-one**. Many-to-many needs a bridge table and is refused rather than guessed.
- Measures are additive at their own table. Ratios (`revenue / orders`) and time comparisons (this month vs last) are on the roadmap.
- Allocating a measure down to a finer level (cash by product) is deliberately not done. That needs a business rule, not an engine.

These are the same problems tools such as Looker (symmetric aggregates), dbt's semantic layer and Cube solve inside larger products. qiyas is the idea in a few hundred lines you can read in one sitting, plus reports that work in Arabic.

## Related

Part of a set of open tools for data work in Saudi Arabia and the GCC:

- [arabic-name-match](https://github.com/usmanbilytica/arabic-name-match): match person names across Arabic and English spellings
- [gulf-date-dim](https://github.com/usmanbilytica/gulf-date-dim): a Gulf date dimension with Hijri months, weekends and holidays, a natural `time` table for qiyas
- [gulf-pii-scanner](https://github.com/usmanbilytica/gulf-pii-scanner): find Saudi and UAE personal data in your tables
- [zatca-qr-lint](https://github.com/usmanbilytica/zatca-qr-lint): check ZATCA e-invoice QR codes for the mistakes that make them fail

## License

MIT
