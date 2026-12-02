"""Reserve and complete an integration command inside its document transaction."""

import hashlib
import json

import frappe


class NurseryCommandConflictError(frappe.ValidationError):
    http_status_code = 409


def execute(receipt_type, reference_field, command, operation, application_id, payload, write):
    key = "nursery-" + hashlib.sha256(command.encode()).hexdigest()
    content = json.dumps([operation, application_id, payload], sort_keys=True, separators=(",", ":"))
    fingerprint = hashlib.sha256(content.encode()).hexdigest()
    receipt = frappe.get_doc({"doctype": receipt_type, "fingerprint": fingerprint})
    frappe.db.savepoint("nursery_command")
    try:
        receipt.insert(ignore_permissions=True, set_name=key)
    except frappe.DuplicateEntryError:
        frappe.db.rollback(save_point="nursery_command")
        previous = frappe.db.get_value(receipt_type, key, ["fingerprint", reference_field],
                                       as_dict=True, for_update=True)
        if not previous or previous.fingerprint != fingerprint or not previous[reference_field]:
            frappe.throw("Integration command conflict", NurseryCommandConflictError)
        return {"ref": previous[reference_field]}
    reference = write()
    receipt.db_set(reference_field, reference)
    return {"ref": reference}
