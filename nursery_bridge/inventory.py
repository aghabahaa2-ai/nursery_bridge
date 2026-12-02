"""Post physical nursery movements through the ERPNext stock controller."""

from decimal import Decimal, InvalidOperation
from uuid import UUID

import frappe
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from nursery_bridge.command import execute


def install():
    create_custom_fields({"Stock Entry": [
        {"fieldname": "custom_nursery_movement", "fieldtype": "Data", "label": "Nursery movement command",
         "read_only": 1, "no_copy": 1, "unique": 1},
        {"fieldname": "custom_nursery_batch", "fieldtype": "Data", "label": "Nursery production batch ID",
         "read_only": 1, "no_copy": 1},
        {"fieldname": "custom_nursery_order_line", "fieldtype": "Data", "label": "Nursery order line ID",
         "read_only": 1, "no_copy": 1},
    ]})


def protect(doc, method=None, *args, **kwargs):
    if frappe.flags.nursery_inventory_write:
        return
    previous = doc.get_doc_before_save()
    if doc.get("custom_nursery_movement") or (previous and previous.get("custom_nursery_movement")):
        frappe.throw("Change this stock entry through Nursery Admin.", frappe.PermissionError)


def number(value, *, positive=False):
    try:
        amount = Decimal(str(value))
    except (ValueError, InvalidOperation):
        frappe.throw("Invalid stock quantity or valuation rate.")
    if not amount.is_finite() or amount < 0 or (positive and not amount):
        frappe.throw("Invalid stock quantity or valuation rate.")
    return amount


@frappe.whitelist(methods=["POST"])
def apply(command, operation, application_id, payload, settings):
    frappe.only_for("Nursery Integration")
    if operation not in ("receipt", "issue", "transfer"):
        frappe.throw("Unknown inventory movement.")
    lot = str(UUID(application_id))
    values, config = frappe.parse_json(payload), frappe.parse_json(settings)

    def write():
        product_id = values.get("product_id")
        if not product_id:
            frappe.throw("Product ID is required for stock movement.")
        item = frappe.db.get_value("Item", {"custom_nursery_id": str(UUID(product_id))},
                                   ["name", "stock_uom", "has_batch_no", "is_stock_item", "disabled"], as_dict=True)
        if (item and not item.disabled and item.is_stock_item and not item.has_batch_no
                and item.stock_uom == values.get("unit")
                and not frappe.db.exists("Stock Ledger Entry", {"item_code": item.name, "is_cancelled": 0})):
            frappe.flags.nursery_master_write = True
            try:
                item_doc = frappe.get_doc("Item", item.name)
                item_doc.has_batch_no = 1
                item_doc.save()
                item.has_batch_no = 1
            finally:
                frappe.flags.nursery_master_write = False
        if not item or item.disabled or not item.has_batch_no or item.stock_uom != values.get("unit"):
            frappe.throw("Choose an active batch-tracked item with the matching stock unit.")
        qty = number(values.get("quantity"), positive=True)
        warehouses = config.get("warehouses") or {}
        source = warehouses.get(values.get("source")) if operation != "receipt" else None
        target = warehouses.get(values.get("target")) if operation != "issue" else None
        if (operation != "receipt" and not source) or (operation != "issue" and not target) or source == target:
            frappe.throw("Warehouse configuration does not match the movement.")
        company = config.get("company")
        if not company:
            frappe.throw("Configure default_company for inventory postings.")
        for warehouse in filter(None, (source, target)):
            if not frappe.db.exists("Warehouse", {"name": warehouse, "company": company, "is_group": 0, "disabled": 0}):
                frappe.throw("Warehouse does not belong to the configured company.")
        batch = "NUR-" + lot
        batch_item = frappe.db.get_value("Batch", batch, "item")
        if not batch_item and operation == "receipt":
            frappe.get_doc({"doctype": "Batch", "batch_id": batch, "item": item.name}).insert()
        elif batch_item != item.name:
            frappe.throw("Lot does not belong to the selected item.")
        raw_rate = values.get("rate")
        rate = number(raw_rate) if (operation == "receipt" and raw_rate is not None) else (Decimal(0) if operation == "receipt" else None)
        entry = make_stock_entry(item_code=item.name, qty=float(qty), company=company,
                                from_warehouse=source, to_warehouse=target,
                                rate=float(rate) if rate is not None else None,
                                batch_no=batch, posting_date=values.get("date"), do_not_save=True)
        entry.custom_nursery_movement = command
        if values.get("batch_id"):
            entry.custom_nursery_batch = str(values["batch_id"])
        if values.get("line_id"):
            entry.custom_nursery_order_line = str(values["line_id"])
        if rate is not None:
            entry.items[0].allow_zero_valuation_rate = int(rate == 0)
            entry.items[0].set_basic_rate_manually = 1
            entry.items[0].basic_rate = float(rate)
        frappe.flags.nursery_inventory_write = True
        try:
            entry.insert()
            entry.submit()
            return entry.name
        finally:
            frappe.flags.nursery_inventory_write = False

    return execute("Nursery Master Command", "reference", command, operation, lot,
                   {"values": values, "settings": config}, write)


@frappe.whitelist(methods=["GET", "POST"])
def batch_balances():
    """Return authoritative Bin and Batch balances for ERP-linked items in one round-trip."""
    frappe.only_for("Nursery Integration")
    items = frappe.get_all("Item", filters=[["custom_nursery_id", "is", "set"]],
                           fields=["name", "custom_nursery_id", "stock_uom"], limit_page_length=0)
    by_code = {row["name"]: row for row in items}
    if not by_code:
        return {"bins": [], "batches": []}
    item_codes = list(by_code.keys())
    bins = frappe.get_all("Bin", filters=[["item_code", "in", item_codes]],
                          fields=["item_code", "warehouse", "actual_qty", "projected_qty"], limit_page_length=0)
    batches = frappe.get_all("Batch", filters=[["item", "in", item_codes], ["name", "like", "NUR-%"]],
                             fields=["name", "item", "batch_qty"], limit_page_length=0)
    return {
        "bins": [{
            "product_id": by_code[b["item_code"]]["custom_nursery_id"],
            "item_code": b["item_code"],
            "warehouse": b["warehouse"],
            "actual_qty": float(b["actual_qty"] or 0),
            "stock_uom": by_code[b["item_code"]]["stock_uom"],
        } for b in bins if b["item_code"] in by_code],
        "batches": [{
            "lot_id": b["name"][4:],
            "product_id": by_code[b["item"]]["custom_nursery_id"],
            "batch": b["name"],
            "batch_qty": float(b["batch_qty"] or 0),
            "stock_uom": by_code[b["item"]]["stock_uom"],
        } for b in batches if b["item"] in by_code],
    }
