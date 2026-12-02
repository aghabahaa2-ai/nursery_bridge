"""Post and amend the two balanced journal entries behind the USD expense form."""
from decimal import Decimal
from uuid import UUID

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import getdate
from nursery_bridge.command import execute


def install():
    create_custom_fields({"Journal Entry": [
        {"fieldname": "custom_nursery_expense", "fieldtype": "Data", "label": "Nursery expense ID",
         "read_only": 1, "no_copy": 1, "search_index": 1},
        {"fieldname": "custom_nursery_expense_part", "fieldtype": "Data", "label": "Nursery expense posting",
         "read_only": 1, "no_copy": 1},
    ]})


def protect(doc, method=None, *args, **kwargs):
    if frappe.flags.nursery_expense_write:
        return
    previous = doc.get_doc_before_save()
    if doc.get("custom_nursery_expense") or (previous and previous.get("custom_nursery_expense")):
        frappe.throw("Change this expense through Nursery Admin.", frappe.PermissionError)


def post_part(identity, part, company, date, amount, accounts, description):
    name = frappe.db.get_value("Journal Entry", {"custom_nursery_expense": identity,
                               "custom_nursery_expense_part": part, "docstatus": 1}, "name", for_update=True)
    prior = frappe.get_doc("Journal Entry", name) if name else None
    if prior:
        if accounts and prior.company == company and getdate(prior.posting_date) == date:
            rows = [(r.account, Decimal(str(r.debit_in_account_currency)), Decimal(str(r.credit_in_account_currency)))
                    for r in prior.accounts]
            if rows == [(accounts[0], amount, 0), (accounts[1], 0, amount)]:
                return name
        prior.cancel()
    if not accounts:
        return None
    doc = frappe.new_doc("Journal Entry")
    doc.update({"company": company, "posting_date": date, "voucher_type": "Journal Entry",
                "user_remark": description, "amended_from": name, "custom_nursery_expense": identity,
                "custom_nursery_expense_part": part})
    for account, field in zip(accounts, ("debit_in_account_currency", "credit_in_account_currency"), strict=True):
        doc.append("accounts", {"account": account, field: amount,
                                "cost_center": frappe.get_cached_value("Company", company, "cost_center")})
    doc.insert()
    doc.submit()
    return doc.name


@frappe.whitelist(methods=["POST"])
def apply(command, operation, application_id, payload, settings):
    frappe.only_for("Nursery Integration")
    if operation not in ("create_expense", "save_expense"):
        frappe.throw("Unknown expense operation.")
    identity = str(UUID(application_id))
    values, config = frappe.parse_json(payload), frappe.parse_json(settings)

    def write():
        company = config.get("company")
        if not company or frappe.db.get_value("Company", company, "default_currency") != "USD":
            frappe.throw("The USD expense form requires a USD company.")
        mapping = config.get("expense_accounts") or {}
        category = values.get("category")
        expense = (mapping.get("categories") or {}).get(category)
        liability = mapping.get("accrual")
        paid = bool(values.get("paid"))
        cash = (mapping.get("methods") or {}).get(values.get("payment_method")) if paid else None
        required = [(expense, "Expense"), (liability, "Liability")]
        if paid:
            required.append((cash, "Asset"))
        for name, root in required:
            account = frappe.db.get_value("Account", {"name": name, "company": company, "root_type": root,
                                           "is_group": 0, "disabled": 0}, ["account_currency", "account_type"], as_dict=True) if name else None
            if not account or account.account_currency != "USD" or account.account_type in ("Payable", "Receivable"):
                frappe.throw("Configure a USD posting account for the category, liability or payment method.")
        amount = Decimal(str(values.get("amount")))
        if not amount.is_finite() or amount <= 0 or amount != amount.quantize(Decimal("0.01")):
            frappe.throw("Expense amount must be positive and expressed to the nearest cent.")
        date = getdate(values.get("expense_date"))
        description = values.get("description") or category or "Expense"
        frappe.flags.nursery_expense_write = True
        try:
            charge = post_part(identity, "charge", company, date, amount, (expense, liability), description)
            post_part(identity, "settlement", company, date, amount, (liability, cash) if cash else None, description)
            return charge
        finally:
            frappe.flags.nursery_expense_write = False

    return execute("Nursery Master Command", "reference", command, operation, identity,
                   {"values": values, "settings": config}, write)
