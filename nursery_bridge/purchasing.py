"""Post supplier purchase invoices and atomic stock receipts in ERPNext."""
from decimal import Decimal, InvalidOperation
from uuid import UUID

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from nursery_bridge.command import execute
from nursery_bridge.master import ensure_uom


def install():
    create_custom_fields({"Purchase Invoice": [
        {"fieldname": "custom_nursery_po", "fieldtype": "Data", "label": "Nursery purchase command ID",
         "read_only": 1, "no_copy": 1, "unique": 1},
        {"fieldname": "custom_nursery_po_parent", "fieldtype": "Data", "label": "Nursery purchase order ID",
         "read_only": 1, "no_copy": 1, "search_index": 1},
    ]})
    for field in ("rate", "price_list_rate"):
        if not frappe.db.exists("Property Setter", {"doc_type": "Purchase Invoice Item", "field_name": field, "property": "precision"}):
            frappe.make_property_setter({"doctype": "Purchase Invoice Item", "fieldname": field,
                                         "property": "precision", "value": "4", "property_type": "Select"})


def protect(doc, method=None, *args, **kwargs):
    if frappe.flags.nursery_purchasing_write:
        return
    previous = doc.get_doc_before_save()
    if doc.get("custom_nursery_po") or (previous and previous.get("custom_nursery_po")):
        frappe.throw("Change this purchase invoice through Nursery Admin.", frappe.PermissionError)


def dec(value, *, positive=False, allow_none=False):
    if value is None and allow_none:
        return None
    try:
        amount = Decimal(str(value))
    except (ValueError, InvalidOperation):
        frappe.throw("Invalid purchase quantity or cost.")
    if not amount.is_finite() or amount < 0 or (positive and amount <= 0):
        frappe.throw("Invalid purchase quantity or cost.")
    return amount


@frappe.whitelist(methods=["POST"])
def apply(command, operation, application_id, payload, settings):
    frappe.only_for("Nursery Integration")
    if operation not in ("create_purchase_order", "receive_purchase_order"):
        frappe.throw("Unknown purchasing operation.")
    identity = str(UUID(application_id))
    values, config = frappe.parse_json(payload), frappe.parse_json(settings)

    def write():
        company = config.get("company")
        if not company:
            frappe.throw("Configure default_company for purchasing postings.")
        supplier_id = values.get("supplier_id")
        if not supplier_id:
            frappe.throw("Active linked Supplier is required.")
        supplier = frappe.db.get_value("Supplier", {"custom_nursery_id": str(UUID(supplier_id)), "disabled": 0}, "name")
        if not supplier:
            frappe.throw("Active linked Supplier is required.")
        lines = values.get("lines") or []
        if not lines:
            frappe.throw("At least one purchase line is required.")
        currency = (values.get("currency") or "USD").upper()
        company_currency = frappe.db.get_value("Company", company, "default_currency") or "USD"
        raw_rate = values.get("conversion_rate")
        if currency == company_currency:
            conversion_rate = Decimal(1)
        else:
            conversion_rate = dec(raw_rate, positive=True)
        update_stock = int(bool(values.get("update_stock")))
        warehouses = (config.get("inventory") or {}).get("warehouses") or (config.get("production_stock") or {}).get("warehouses") or {}
        ready_wh = warehouses.get("ready")
        stock_wh = warehouses.get("stock") or ready_wh
        if update_stock:
            for wh_name in {w for w in (ready_wh, stock_wh) if w}:
                if not frappe.db.exists("Warehouse", {"name": wh_name, "company": company, "is_group": 0, "disabled": 0}):
                    frappe.throw("Configure a valid stock warehouse for purchasing receipts.")

        inv = frappe.new_doc("Purchase Invoice")
        inv.update({
            "supplier": supplier,
            "company": company,
            "posting_date": values.get("purchase_date"),
            "due_date": values.get("purchase_date"),
            "set_posting_time": 1,
            "currency": currency,
            "conversion_rate": float(conversion_rate),
            "update_stock": update_stock,
            "disable_rounded_total": 1,
            "custom_nursery_po": identity,
            "custom_nursery_po_parent": str(UUID(values.get("purchase_order_id") or identity)),
        })
        if values.get("notes"):
            inv.remarks = values["notes"]

        for line in lines:
            product_id = line.get("product_id")
            if not product_id:
                frappe.throw("Each purchase line requires a linked product.")
            item = frappe.db.get_value("Item", {"custom_nursery_id": str(UUID(product_id))},
                                       ["name", "stock_uom", "has_batch_no", "is_stock_item", "disabled"], as_dict=True)
            if not item or item.disabled:
                frappe.throw("Active linked Item is required.")
            qty = dec(line.get("quantity"), positive=True)
            unit_cost = dec(line.get("unit_cost"), allow_none=True)
            rate = Decimal(0) if unit_cost is None else unit_cost
            uom = ensure_uom(line.get("uom") or "packets")
            packet_size = int(line.get("packet_size") or 1)
            if item.stock_uom == "seeds" and uom == "packets":
                conversion_factor = float(packet_size)
            elif item.stock_uom == "packets" and uom == "seeds":
                conversion_factor = 1.0 / float(packet_size)
            else:
                conversion_factor = 1.0
                uom = item.stock_uom
            row = {
                "item_code": item.name,
                "qty": float(qty),
                "uom": uom,
                "conversion_factor": conversion_factor,
                "rate": float(rate),
                "allow_zero_valuation_rate": int(rate == 0),
            }
            if update_stock:
                line_wh = ready_wh if (item.stock_uom == "seedlings" or line.get("uom") == "seedlings") else stock_wh
                if not line_wh:
                    frappe.throw("Configure a valid stock warehouse for purchasing receipts.")
                row["warehouse"] = line_wh
                lot_id = line.get("lot_id")
                if (not item.has_batch_no and item.is_stock_item and lot_id and config.get("batch_inventory")
                        and not frappe.db.exists("Stock Ledger Entry", {"item_code": item.name, "is_cancelled": 0})):
                    frappe.flags.nursery_master_write = True
                    try:
                        item_doc = frappe.get_doc("Item", item.name)
                        item_doc.has_batch_no = 1
                        item_doc.save()
                        item.has_batch_no = 1
                    finally:
                        frappe.flags.nursery_master_write = False
                if item.has_batch_no:
                    if not lot_id:
                        frappe.throw("Batch-tracked purchase receipt requires a lot_id.")
                    batch = "NUR-" + str(UUID(lot_id))
                    existing_item = frappe.db.get_value("Batch", batch, "item")
                    if not existing_item:
                        frappe.get_doc({"doctype": "Batch", "batch_id": batch, "item": item.name}).insert()
                    elif existing_item != item.name:
                        frappe.throw("Lot does not belong to the selected item.")
                    row["use_serial_batch_fields"] = 1
                    row["batch_no"] = batch
            inv.append("items", row)

        frappe.flags.nursery_purchasing_write = True
        try:
            inv.insert()
            inv.submit()
            return inv.name
        finally:
            frappe.flags.nursery_purchasing_write = False

    return execute("Nursery Master Command", "reference", command, operation, identity,
                   {"values": values, "settings": config}, write)
