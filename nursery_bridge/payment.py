"""Post Payment Entries (customer receipts, splits, supplier payouts, reversals, refunds) and authoritative balances."""
from decimal import Decimal, InvalidOperation
from uuid import UUID

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from nursery_bridge.command import execute


def install():
    create_custom_fields({"Payment Entry": [
        {"fieldname": "custom_nursery_payment", "fieldtype": "Data", "label": "Nursery payment ID",
         "read_only": 1, "no_copy": 1, "unique": 1},
    ]})


def protect(doc, method=None, *args, **kwargs):
    if frappe.flags.nursery_payment_write or frappe.flags.nursery_sales_write:
        return
    previous = doc.get_doc_before_save()
    for field in ("custom_nursery_payment", "custom_nursery_order"):
        if doc.get(field) or (previous and previous.get(field)):
            frappe.throw("Change this payment entry through Nursery Admin.", frappe.PermissionError)


def _dec(v, *, positive=False):
    try:
        amount = Decimal(str(v))
    except (ValueError, InvalidOperation):
        frappe.throw("Invalid payment amount.")
    if not amount.is_finite() or amount < 0 or (positive and amount <= 0):
        frappe.throw("Invalid payment amount.")
    return amount


def _company_party_account(company, party_type):
    field = "default_receivable_account" if party_type == "Customer" else "default_payable_account"
    account = frappe.db.get_value("Company", company, field)
    if not account:
        frappe.throw(f"Configure {field} on {company}.")
    return account


def _settlement_account(config, method):
    accounts = config.get("payment_accounts") or {}
    account = accounts.get(method or "cash") or accounts.get("cash")
    if not account:
        frappe.throw("Configure the payment account for this method.")
    return account


def _create_pe(company, payment_type, party_type, party, amount_usd, date, method, config,
               custom_id, references=None, remarks=None):
    bank_account = _settlement_account(config, method)
    party_account = _company_party_account(company, party_type)
    company_currency = frappe.db.get_value("Company", company, "default_currency") or "USD"
    pe = frappe.new_doc("Payment Entry")
    pe.update({
        "company": company,
        "payment_type": payment_type,
        "party_type": party_type,
        "party": party,
        "posting_date": date,
        "reference_date": date,
        "reference_no": custom_id[:40],
        "paid_from": party_account if payment_type == "Receive" else bank_account,
        "paid_to": bank_account if payment_type == "Receive" else party_account,
        "paid_amount": float(amount_usd),
        "received_amount": float(amount_usd),
        "source_exchange_rate": 1,
        "target_exchange_rate": 1,
        "custom_nursery_payment": custom_id,
    })
    if remarks:
        pe.remarks = remarks
    remaining = Decimal(str(amount_usd)).quantize(Decimal("0.01"))
    for ref in (references or []):
        if remaining <= 0:
            break
        ref_dt = ref["doctype"]
        ref_name = ref["name"]
        row_info = frappe.db.get_value(
            ref_dt, ref_name, ["outstanding_amount", "conversion_rate", "party_account_currency"], as_dict=True
        )
        if not row_info:
            continue
        outstanding = _dec(row_info.get("outstanding_amount") or 0)
        conv = _dec(row_info.get("conversion_rate") or 1)
        party_cur = row_info.get("party_account_currency") or company_currency
        # ERPNext stores outstanding_amount in party_account_currency (already company USD for USD receivable/payable accounts).
        outstanding_usd = (outstanding if party_cur == company_currency else outstanding * conv).quantize(Decimal("0.01"))
        want_usd = min(_dec(ref.get("amount_usd", remaining)), outstanding_usd, remaining).quantize(Decimal("0.01"))
        if want_usd <= 0:
            continue
        pe.append("references", {
            "reference_doctype": ref_dt,
            "reference_name": ref_name,
            "allocated_amount": float(want_usd),
        })
        remaining = (remaining - want_usd).quantize(Decimal("0.01"))
    pe.insert()
    pe.submit()
    return pe.name


@frappe.whitelist(methods=["POST"])
def apply(command, operation, application_id, payload, settings):
    frappe.only_for("Nursery Integration")
    if operation not in ("create_payment", "reverse_payment", "refund_cancelled_order"):
        frappe.throw("Unknown payment operation.")
    identity = str(UUID(application_id))
    values, config = frappe.parse_json(payload), frappe.parse_json(settings)

    def write():
        company = config.get("company")
        if not company:
            frappe.throw("Configure default_company for payment postings.")
        frappe.flags.nursery_payment_write = True
        try:
            if operation == "create_payment":
                amount_usd = _dec(values.get("amount_in_usd"), positive=True).quantize(Decimal("0.01"))
                date = values.get("payment_date")
                method = values.get("method") or "cash"
                remarks = values.get("notes") or values.get("reference")
                if values.get("supplier_id"):
                    supplier = frappe.db.get_value("Supplier", {"custom_nursery_id": str(UUID(values["supplier_id"])), "disabled": 0}, "name")
                    if not supplier:
                        frappe.throw("Active linked Supplier is required.")
                    refs = []
                    if values.get("purchase_invoice_ref"):
                        refs.append({"doctype": "Purchase Invoice", "name": values["purchase_invoice_ref"], "amount_usd": amount_usd})
                    return _create_pe(company, "Pay", "Supplier", supplier, amount_usd, date, method, config, identity, refs, remarks)
                customer_id = values.get("customer_id")
                if not customer_id:
                    party = config.get("walk_in_customer")
                    if not party:
                        frappe.throw("Configure walk_in_customer or select a customer.")
                else:
                    party = frappe.db.get_value("Customer", {"custom_nursery_id": str(UUID(customer_id)), "disabled": 0}, "name")
                    if not party:
                        frappe.throw("Active linked Customer is required.")
                refs = []
                for alloc in (values.get("allocations") or []):
                    inv_ref = alloc.get("invoice_ref")
                    if inv_ref:
                        refs.append({"doctype": "Sales Invoice", "name": inv_ref, "amount_usd": alloc["amount_usd"]})
                        # Also allocate against any positive Debit Note adjustments attached to this order's invoice.
                        debit_adjs = frappe.get_all(
                            "Sales Invoice",
                            filters={"custom_nursery_adjustment_of": inv_ref, "docstatus": 1, "is_return": 0, "outstanding_amount": [">", 0]},
                            order_by="creation asc",
                            pluck="name",
                        )
                        for adj_name in debit_adjs:
                            refs.append({"doctype": "Sales Invoice", "name": adj_name, "amount_usd": alloc["amount_usd"]})
                return _create_pe(company, "Receive", "Customer", party, amount_usd, date, method, config, identity, refs, remarks)

            if operation == "reverse_payment":
                orig_ref = values.get("original_erpnext_ref_id")
                reason = values.get("reason") or "Payment reversed"
                is_split_slice = bool(values.get("is_split_slice"))
                if not orig_ref:
                    frappe.throw("Original Payment Entry not found.", frappe.DoesNotExistError)
                if frappe.db.exists("Payment Entry", orig_ref):
                    orig = frappe.get_doc("Payment Entry", orig_ref)
                    if not is_split_slice and orig.docstatus == 1:
                        orig.add_comment("Comment", f"Reversed: {reason}")
                        orig.cancel()
                        return orig.name
                    # Compensating entry for reversing one slice of a multi-order split payment.
                    opp_type = "Pay" if orig.payment_type == "Receive" else "Receive"
                    amount_usd = _dec(values.get("amount_in_usd"), positive=True).quantize(Decimal("0.01"))
                    return _create_pe(company, opp_type, orig.party_type, orig.party, amount_usd,
                                      values.get("payment_date") or orig.posting_date, values.get("method") or "cash",
                                      config, identity, [], f"Reversal of {orig.name}: {reason}")
                # POS is_pos=1 invoices store the Sales Invoice name on payments.erpnext_ref_id.
                if frappe.db.exists("Sales Invoice", orig_ref):
                    inv = frappe.get_doc("Sales Invoice", orig_ref)
                    if inv.docstatus != 1 or not inv.is_pos:
                        frappe.throw("Original Payment Entry not found.", frappe.DoesNotExistError)
                    amount_usd = _dec(values.get("amount_in_usd"), positive=True).quantize(Decimal("0.01"))
                    return _create_pe(company, "Pay", "Customer", inv.customer, amount_usd,
                                      values.get("payment_date") or inv.posting_date, values.get("method") or "cash",
                                      config, identity, [], f"POS payment reversal of {inv.name}: {reason}")
                frappe.throw("Original Payment Entry not found.", frappe.DoesNotExistError)

            if operation == "refund_cancelled_order":
                customer_id = values.get("customer_id")
                if customer_id:
                    party = frappe.db.get_value("Customer", {"custom_nursery_id": str(UUID(customer_id))}, "name")
                else:
                    party = config.get("walk_in_customer")
                if not party:
                    frappe.throw("Linked Customer not found.", frappe.DoesNotExistError)
                amount_usd = _dec(values.get("amount_in_usd"), positive=True).quantize(Decimal("0.01"))
                return _create_pe(company, "Pay", "Customer", party, amount_usd,
                                  values.get("payment_date"), values.get("method") or "cash",
                                  config, identity, [], values.get("reason") or "Cancelled order refund")
        finally:
            frappe.flags.nursery_payment_write = False

    return execute("Nursery Master Command", "reference", command, operation, identity,
                   {"values": values, "settings": config}, write)


@frappe.whitelist(methods=["GET", "POST"])
def customer_balances():
    """Return authoritative company-currency customer balances from ERPNext GL documents."""
    frappe.only_for("Nursery Integration")
    customers = frappe.get_all("Customer", filters=[["custom_nursery_id", "is", "set"]],
                               fields=["name", "custom_nursery_id"], limit_page_length=0)
    by_name = {c["name"]: c["custom_nursery_id"] for c in customers}
    if not by_name:
        return []

    inv_rows = frappe.db.sql(
        """SELECT si.customer,
                  COALESCE(SUM(si.base_grand_total), 0) AS invoiced,
                  COALESCE(SUM(CASE WHEN si.is_pos = 1 THEN si.base_paid_amount ELSE 0 END), 0) AS pos_paid,
                  COALESCE(SUM(CASE WHEN si.party_account_currency = c.default_currency
                                    THEN si.outstanding_amount
                                    ELSE si.outstanding_amount * si.conversion_rate END), 0) AS outstanding
           FROM `tabSales Invoice` si
           JOIN `tabCompany` c ON c.name = si.company
           WHERE si.docstatus = 1
           GROUP BY si.customer""",
        as_dict=True,
    )
    pe_rows = frappe.db.sql(
        """SELECT party AS customer,
                  COALESCE(SUM(CASE WHEN payment_type = 'Receive' THEN base_paid_amount ELSE -base_paid_amount END), 0) AS net_paid,
                  COALESCE(SUM(CASE WHEN payment_type = 'Receive' THEN total_allocated_amount ELSE 0 END), 0) AS allocated_paid,
                  COALESCE(SUM(CASE WHEN payment_type = 'Receive' THEN unallocated_amount ELSE -unallocated_amount END), 0) AS unallocated
           FROM `tabPayment Entry`
           WHERE docstatus = 1 AND party_type = 'Customer'
           GROUP BY party""",
        as_dict=True,
    )
    inv_map = {r["customer"]: r for r in inv_rows}
    pe_map = {r["customer"]: r for r in pe_rows}

    out = []
    for cust_name, cid in by_name.items():
        iv = inv_map.get(cust_name) or {}
        pe = pe_map.get(cust_name) or {}
        invoiced = Decimal(str(iv.get("invoiced") or 0)).quantize(Decimal("0.01"))
        pos_paid = Decimal(str(iv.get("pos_paid") or 0)).quantize(Decimal("0.01"))
        net_pe = Decimal(str(pe.get("net_paid") or 0)).quantize(Decimal("0.01"))
        allocated_pe = Decimal(str(pe.get("allocated_paid") or 0)).quantize(Decimal("0.01"))
        unallocated = max(Decimal(0), Decimal(str(pe.get("unallocated") or 0)).quantize(Decimal("0.01")))
        paid = (net_pe + pos_paid).quantize(Decimal("0.01"))
        allocated_paid = (allocated_pe + pos_paid).quantize(Decimal("0.01"))
        outstanding = max(Decimal(0), Decimal(str(iv.get("outstanding") or 0)).quantize(Decimal("0.01")))
        balance = (invoiced - paid).quantize(Decimal("0.01"))
        out.append({
            "customer_id": cid,
            "invoiced": float(invoiced),
            "paid": float(paid),
            "allocated_paid": float(allocated_paid),
            "unallocated_credit": float(unallocated),
            "outstanding_balance": float(outstanding),
            "balance": float(balance),
        })
    return out
