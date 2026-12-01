"""Build a small sample PBIP for the manual Power BI Desktop check (Task 7 manual gate).

Usage: ``.venv/bin/python scripts/build_sample_pbip.py [out_dir]`` (default: ``sample_output/`` at the repo root, git-ignored).
Prints the path of the generated ``.pbip``. The MySQL source is deliberately fake
(``example.invalid`` / ``sample_datamart``), so Desktop opens the report and model but the
data refresh fails. That failure is expected: this check is about the file format.
"""
from __future__ import annotations

import sys
from pathlib import Path

from mstr2pbi.compile.pbip import compile_pbip
from mstr2pbi.models import (
    Box, ColumnSpec, MeasureSpec, PageSpec, RelationshipSpec, ReportSpec, TableSpec, VisualSpec,
    col_ref, measure_ref,
)


def sample_spec() -> ReportSpec:
    flat = TableSpec(name="Store Snapshot", role="flat", columns=[
        ColumnSpec(name="Store Name", data_type="varchar(100)", source_column="store_name"),
        ColumnSpec(name="Opened On", data_type="date", source_column="opened_on"),
        ColumnSpec(name="Floor Area", data_type="decimal(10,2)", source_column="floor_area"),
        ColumnSpec(name="Is Open", data_type="tinyint(1)", source_column="is_open"),
        ColumnSpec(name="Staff Count", data_type="int", source_column="staff_count"),
    ])
    customer = TableSpec(name="Customer", role="dimension", columns=[
        ColumnSpec(name="Customer ID", data_type="int", source_column="customer_id"),
        ColumnSpec(name="Customer Name", data_type="varchar(100)", source_column="customer_name"),
        ColumnSpec(name="Région", data_type="varchar(50)", source_column="region"),
    ])
    sales = TableSpec(name="Sales", role="fact", columns=[
        ColumnSpec(name="Order ID", data_type="bigint", source_column="order_id"),
        ColumnSpec(name="Customer ID", data_type="int", source_column="customer_id"),
        ColumnSpec(name="Order Date", data_type="datetime", source_column="order_date"),
        ColumnSpec(name="Amount", data_type="decimal(12,2)", source_column="amount"),
    ])
    total = MeasureSpec(name="Total Amount", table="Sales", dax=f"SUM({col_ref('Sales', 'Amount')})")
    region = col_ref("Customer", "Région")

    def box(x, y, w, h):
        return Box(x=x, y=y, width=w, height=h)

    visuals = [
        VisualSpec(key="slicer", kind="slicer", title="Region", position=box(20, 20, 260, 200),
                   bindings={"values": [region]}),
        VisualSpec(key="card", kind="card", title="Total amount", position=box(300, 20, 260, 120),
                   bindings={"values": [measure_ref("Total Amount")]}),
        VisualSpec(key="bar", kind="bar", title="Amount by region", position=box(580, 20, 680, 320),
                   bindings={"category": [region], "values": [measure_ref("Total Amount")]}),
        VisualSpec(key="table", kind="table", title="Customers", position=box(20, 360, 620, 340),
                   bindings={"values": [col_ref("Customer", "Customer Name"), region,
                                        measure_ref("Total Amount")]}),
        VisualSpec(key="sankey", kind="sankey_diagram", title="Order flow",
                   position=box(660, 360, 600, 340), placeholder=True),
    ]
    stores = [VisualSpec(key="stores", kind="table", title="Stores", position=box(20, 20, 900, 400),
                         bindings={"values": [col_ref("Store Snapshot", c.name) for c in flat.columns]})]
    return ReportSpec(
        name="MSTR2PBI Sample", mysql_host="example.invalid", mysql_database="sample_datamart",
        tables=[flat, customer, sales],
        relationships=[RelationshipSpec(from_table="Sales", from_column="Customer ID",
                                        to_table="Customer", to_column="Customer ID")],
        measures=[total],
        pages=[PageSpec(key="overview", name="Overview", visuals=visuals),
               PageSpec(key="stores", name="Stores", visuals=stores)],
    )


def main() -> None:
    default = Path(__file__).resolve().parents[1] / "sample_output"
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else default
    print(compile_pbip(sample_spec(), out).resolve())


if __name__ == "__main__":
    main()
