"""Native writes for customer and catalog master data."""

from uuid import UUID

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from nursery_bridge.command import execute


def ensure_uom(unit):
    if not unit or not isinstance(unit, str):
        frappe.throw("A valid stock unit is required.")
    unit = unit.strip()
    if not unit:
        frappe.throw("A valid stock unit is required.")
    if not frappe.db.exists("UOM", unit):
        frappe.get_doc({"doctype": "UOM", "uom_name": unit}).insert(ignore_permissions=True)
    return unit


def install():
    fields = [{"fieldname": "custom_nursery_id", "label": "Nursery record ID",
               "fieldtype": "Data", "unique": 1, "read_only": 1, "no_copy": 1}]
    create_custom_fields({"Customer": fields, "Item": fields, "Item Price": fields})
    for unit in ("seeds", "seedlings", "packets", "Nos"):
        ensure_uom(unit)


def protect_link(doc, method=None, *args, **kwargs):
    if frappe.flags.nursery_master_write:
        return
    previous = doc.get_doc_before_save()
    if doc.get("custom_nursery_id") or (previous and previous.get("custom_nursery_id")):
        frappe.throw("Edit linked records through Nursery Admin.", frappe.PermissionError)


def customer(doc, values, settings):
    name = values.get("name")
    if not name:
        frappe.throw("Customer name is required.")
    doc.customer_name = name
    doc.tax_id = values.get("tax_id")
    doc.customer_details = values.get("notes")
    company = settings.get("company")
    if values.get("credit_limit") and not company:
        frappe.throw("A company is required for customer credit limits.")
    if company:
        limit = next((row for row in doc.credit_limits if row.company == company), None)
        if not limit:
            limit = doc.append("credit_limits", {"company": company})
        limit.credit_limit = values.get("credit_limit") or 0
    doc.save()
    for doctype, link_field, value in (
        ("Contact", "customer_primary_contact", values.get("phone")),
        ("Address", "customer_primary_address", values.get("address")),
    ):
        current = doc.get(link_field)
        detail = frappe.get_doc(doctype, current) if current else None
        if detail and any(link.link_doctype != "Customer" or link.link_name != doc.name
                          for link in detail.links):
            # Other customers and suppliers retain their original contact or address.
            doc.set(link_field, None)
            doc.save()
            detail.set("links", [link for link in detail.links
                                 if (link.link_doctype, link.link_name) != ("Customer", doc.name)])
            detail.save()
            detail = None
            current = None
        if not value:
            if current:
                doc.set(link_field, None)
                doc.save()
                frappe.delete_doc(doctype, current)
            continue
        detail = detail or frappe.new_doc(doctype)
        if not current:
            detail.append("links", {"link_doctype": "Customer", "link_name": doc.name})
        if doctype == "Contact":
            detail.first_name = name
            detail.set("phone_nos", [{"phone": value, "is_primary_phone": 1}])
        else:
            detail.address_title = name
            detail.address_type = "Billing"
            detail.address_line1 = value
            detail.city = detail.city or settings.get("city")
            detail.country = detail.country or settings.get("country")
        detail.save()
        if not current:
            doc.set(link_field, detail.name)
            doc.save()


def product(doc, values, settings):
    item_group = settings.get("item_group")
    price_list = settings.get("price_list")
    if not item_group or not price_list:
        frappe.throw("Configure item_group and price_list before managing catalog items.")
    crop = values.get("crop")
    if not crop:
        frappe.throw("Item crop/name is required.")
    unit = ensure_uom(values.get("unit") or "Nos")
    doc.item_code = doc.item_code or doc.custom_nursery_id
    doc.item_name = " ".join(filter(None, (crop, values.get("variety"))))
    doc.item_group = item_group
    doc.stock_uom = unit
    doc.is_stock_item = values.get("product_type") != "service"
    if doc.is_stock_item and settings.get("batch_inventory") and not doc.has_batch_no:
        if doc.is_new() or not frappe.db.exists("Stock Ledger Entry", {"item_code": doc.name, "is_cancelled": 0}):
            doc.has_batch_no = 1
    doc.set("barcodes", [{"barcode": values["barcode"]}] if values.get("barcode") else [])
    doc.save()
    filters = {"item_code": doc.name, "price_list": price_list}
    reference = frappe.db.get_value("Item Price", {"custom_nursery_id": doc.custom_nursery_id}, "name", for_update=True)
    rate = values.get("default_price")
    if rate is None:
        if reference:
            frappe.delete_doc("Item Price", reference)
        return
    currency = settings.get("currency") or frappe.db.get_value("Price List", price_list, "currency") or "USD"
    price = frappe.get_doc("Item Price", reference) if reference else frappe.new_doc("Item Price")
    price.update({**filters, "custom_nursery_id": doc.custom_nursery_id, "uom": doc.stock_uom,
                  "price_list_rate": rate, "selling": 1, "currency": currency})
    price.save()


def remove_customer(doc, values, settings):
    disposition = values.get("disposition")
    if disposition == "archive":
        doc.disabled = 1
        doc.save()
    elif disposition == "delete":
        frappe.delete_doc("Customer", doc.name)
    else:
        frappe.throw("Unknown customer disposition.")


OPERATIONS = {
    "create_customer": ("Customer", customer), "save_customer": ("Customer", customer),
    "delete_customer": ("Customer", remove_customer),
    "upsert_pos_product": ("Item", product), "create_product": ("Item", product), "save_product": ("Item", product),
}


@frappe.whitelist(methods=["POST"])
def apply(command, operation, application_id, payload, settings=None):
    frappe.only_for("Nursery Integration")
    if operation not in OPERATIONS:
        frappe.throw("Unknown master operation.")
    application_id = str(UUID(application_id))
    values = frappe.parse_json(payload)
    settings = frappe.parse_json(settings) if settings else {}
    doctype, save = OPERATIONS[operation]

    def write():
        if operation.startswith("create_") or (operation == "upsert_pos_product" and not values.get("pos_update")):
            doc = frappe.new_doc(doctype)
            doc.custom_nursery_id = application_id
        else:
            name = frappe.db.get_value(doctype, {"custom_nursery_id": application_id}, "name", for_update=True)
            if not name:
                frappe.throw("Master record not found.", frappe.DoesNotExistError)
            doc = frappe.get_doc(doctype, name)
        doc.disabled = int(not values.get("active", True))
        frappe.flags.nursery_master_write = True
        try:
            save(doc, values, settings)
        finally:
            frappe.flags.nursery_master_write = False
        return doc.name

    return execute("Nursery Master Command", "reference", command, operation, application_id,
                   {"values": values, "settings": settings}, write)
