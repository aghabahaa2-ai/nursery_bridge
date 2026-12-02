"""Write a Supplier and its retry receipt in one Frappe request transaction."""

from uuid import UUID

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


from nursery_bridge.command import execute


def install():
    create_custom_fields({
        "Supplier": [{
            "fieldname": "custom_nursery_id", "label": "Nursery record ID",
            "fieldtype": "Data", "unique": 1, "read_only": 1, "no_copy": 1,
        }]
    })
    if not frappe.db.exists("Role", "Nursery Integration"):
        frappe.get_doc({"doctype": "Role", "role_name": "Nursery Integration"}).insert()


def protect_link(doc, method=None, *args, **kwargs):
    if frappe.flags.nursery_supplier_write:
        return
    old = doc.get_doc_before_save()
    if doc.get("custom_nursery_id") or (old and old.get("custom_nursery_id")):
        frappe.throw("Edit linked suppliers through Nursery Admin.", frappe.PermissionError)


@frappe.whitelist(methods=["POST"])
def apply(command, operation, application_id, supplier):
    frappe.only_for("Nursery Integration")
    if operation not in ("create_supplier", "save_supplier"):
        frappe.throw("Invalid supplier operation")
    application_id = str(UUID(application_id))
    values = frappe.parse_json(supplier)
    if not isinstance(values, dict) or not values.get("name"):
        frappe.throw("A supplier name is required")
    return execute("Nursery Supplier Command", "supplier", command, operation, application_id, values,
                   lambda: write_supplier(operation, application_id, values))


def write_supplier(operation, application_id, values):
    if operation == "create_supplier":
        doc = frappe.new_doc("Supplier")
        doc.custom_nursery_id = application_id
    else:
        ref = frappe.db.get_value("Supplier", {"custom_nursery_id": application_id}, "name", for_update=True)
        if not ref:
            frappe.throw("Supplier not found", frappe.DoesNotExistError)
        doc = frappe.get_doc("Supplier", ref)
    doc.supplier_name = values["name"]
    doc.supplier_type = "Company" if values.get("company_name") else "Individual"
    doc.supplier_details = values.get("notes")
    doc.disabled = int(not values.get("active", True))
    frappe.flags.nursery_supplier_write = True
    try:
        doc.save()
    finally:
        frappe.flags.nursery_supplier_write = False
    return doc.name
