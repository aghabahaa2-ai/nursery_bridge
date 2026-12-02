from uuid import uuid4

import frappe
from frappe.tests import IntegrationTestCase

from nursery_bridge.supplier import apply


class TestNurserySupplierCommand(IntegrationTestCase):
    def test_retries_keep_one_supplier_and_one_receipt_per_command(self):
        application_id = str(uuid4())
        key = str(uuid4())
        name = "Nursery test " + application_id
        payload = {"name": name, "company_name": name, "active": True}
        first = apply(key, "create_supplier", application_id, payload)
        self.assertEqual(apply(key, "create_supplier", application_id, payload), first)
        self.assertEqual(frappe.db.count("Supplier", {"custom_nursery_id": application_id}), 1)
        with self.assertRaises(frappe.ValidationError):
            apply(key, "create_supplier", application_id, {**payload, "notes": "different"})
        update_key = str(uuid4())
        edited = {**payload, "active": False}
        self.assertEqual(apply(update_key, "save_supplier", application_id, edited), first)
        self.assertEqual(apply(update_key, "save_supplier", application_id, edited), first)
        self.assertEqual(frappe.db.get_value("Supplier", first["ref"], "disabled"), 1)
        self.assertEqual(frappe.db.count("Nursery Supplier Command", {"supplier": first["ref"]}), 2)
