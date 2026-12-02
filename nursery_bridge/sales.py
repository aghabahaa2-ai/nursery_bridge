"""Post native Sales Orders, Sales Invoices, POS settlements, cancellations and price-correction notes."""
from decimal import Decimal, InvalidOperation
from uuid import UUID

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from erpnext.accounts.utils import unlink_ref_doc_from_payment_entries
from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from nursery_bridge.command import execute
from nursery_bridge.master import ensure_uom


def _drop_unique_index(doctype, fieldname):
    cf_name = f"{doctype}-{fieldname}"
    if frappe.db.exists("Custom Field", cf_name):
        frappe.db.set_value("Custom Field", cf_name, "unique", 0)
    table = f"tab{doctype}"
    try:
        indexes = frappe.db.sql(
            f"SHOW INDEX FROM `{table}` WHERE Column_name = %s AND Non_unique = 0 AND Key_name != 'PRIMARY'",
            (fieldname,),
            as_dict=True,
        )
        for idx in indexes:
            frappe.db.sql(f"ALTER TABLE `{table}` DROP INDEX `{idx['Key_name']}`")
    except Exception:
        pass


def install():
    create_custom_fields({
        "Sales Order": [{"fieldname": "custom_nursery_order", "fieldtype": "Data",
                         "label": "Nursery order ID", "read_only": 1, "no_copy": 1, "unique": 1}],
        "Sales Invoice": [
            {"fieldname": "custom_nursery_order", "fieldtype": "Data",
             "label": "Nursery order ID", "read_only": 1, "no_copy": 1, "unique": 0, "search_index": 1},
            {"fieldname": "custom_nursery_adjustment_of", "fieldtype": "Data",
             "label": "Adjustment of Sales Invoice", "read_only": 1, "no_copy": 1, "search_index": 1},
            {"fieldname": "custom_nursery_adjustment_cmd", "fieldtype": "Data",
             "label": "Adjustment command key", "read_only": 1, "no_copy": 1, "search_index": 1},
        ],
        "Payment Entry": [
            {"fieldname": "custom_nursery_order", "fieldtype": "Data",
             "label": "Nursery order ID", "read_only": 1, "no_copy": 1, "unique": 0, "search_index": 1},
        ],
        "Sales Order Item": [{"fieldname": "custom_nursery_line", "fieldtype": "Data",
                              "label": "Nursery order line ID", "read_only": 1, "no_copy": 1}],
    })
    _drop_unique_index("Sales Invoice", "custom_nursery_order")
    _drop_unique_index("Payment Entry", "custom_nursery_order")
    for dt in ("Sales Order Item", "Sales Invoice Item"):
        for field in ("rate", "price_list_rate"):
            if not frappe.db.exists("Property Setter", {"doc_type": dt, "field_name": field, "property": "precision"}):
                frappe.make_property_setter({"doctype": dt, "fieldname": field,
                                             "property": "precision", "value": "4", "property_type": "Select"})
    if frappe.db.exists("DocType", "Accounts Settings"):
        frappe.db.set_single_value(
            "Accounts Settings", "allow_multi_currency_invoices_against_single_party_account", 1
        )


def protect(doc, method=None, *args, **kwargs):
    if frappe.flags.nursery_sales_write:
        return
    previous = doc.get_doc_before_save()
    if (doc.get("custom_nursery_order") or doc.get("custom_nursery_adjustment_of")
            or (previous and (previous.get("custom_nursery_order") or previous.get("custom_nursery_adjustment_of")))):
        frappe.throw("Change this sales document through Nursery Admin.", frappe.PermissionError)


def linked(doctype, identity, fallback):
    if not identity:
        if fallback:
            return fallback
        frappe.throw(f"Configure a default {doctype} for this sale.")
    name = frappe.db.get_value(doctype, {"custom_nursery_id": str(UUID(identity)), "disabled": 0}, "name")
    if not name:
        frappe.throw(f"Active linked {doctype} is required.")
    return name


def check_total(doc, expected):
    if Decimal(str(doc.grand_total)).quantize(Decimal("0.01")) != Decimal(str(expected)).quantize(Decimal("0.01")):
        frappe.throw(f"ERPNext calculated a different sales total ({doc.grand_total} != {expected}).")


def _dec(v, default=0):
    try:
        return Decimal(str(default if v is None else v))
    except (ValueError, InvalidOperation):
        frappe.throw("Invalid monetary amount or quantity.")


def _populate_lines_and_totals(order, totals, delivery_date, config):
    order.set("items", [])
    order.set("taxes", [])
    line_discounts = Decimal(0)
    for line in totals["lines"]:
        item = linked("Item", line.get("product_id"), config.get("service_item"))
        qty = _dec(line.get("quantity"))
        if qty <= 0:
            frappe.throw("Line quantity must be positive.")
        gross = _dec(line.get("unit_price"))
        discount = _dec(line.get("discount_amount"), 0)
        line_discounts += discount
        uom_raw = line.get("unit_code") or "Nos"
        uom = ensure_uom("seedlings" if str(uom_raw).startswith("service-") else str(uom_raw))
        per_unit_disc = (discount / qty).quantize(Decimal("0.0001")) if discount else Decimal(0)
        rate = max(Decimal(0), gross - per_unit_disc)
        order.append("items", {
            "item_code": item,
            "description": line.get("description") or item,
            "qty": float(qty),
            "price_list_rate": float(gross),
            "rate": float(rate),
            "uom": uom,
            "delivery_date": delivery_date,
            "custom_nursery_line": line["id"],
        })
    order_discount = _dec(totals.get("discount_amount"), 0) - line_discounts
    price_adj = _dec(totals.get("price_adjustment"), 0)
    tax_amount = _dec(totals.get("tax_amount"), 0)
    if tax_amount:
        tax_acc = config.get("sales_tax_account")
        if not tax_acc:
            frappe.throw("Configure sales_tax_account for taxed sales.")
        order.append("taxes", {"charge_type": "Actual", "account_head": tax_acc,
                               "tax_amount": float(tax_amount), "description": "Sales tax"})
    if price_adj > 0:
        adj_acc = config.get("price_adjustment_account") or config.get("sales_tax_account")
        if not adj_acc:
            frappe.throw("Configure price_adjustment_account for positive price adjustments.")
        order.append("taxes", {"charge_type": "Actual", "account_head": adj_acc,
                               "tax_amount": float(price_adj), "description": "Price adjustment"})
    if price_adj < 0:
        order.apply_discount_on = "Grand Total"
        order.discount_amount = float(max(Decimal(0), order_discount + abs(price_adj)))
    else:
        order.apply_discount_on = "Net Total"
        order.discount_amount = float(max(Decimal(0), order_discount))
    # Reconcile any sub-cent residual from non-divisible per-line discounts so grand_total is exact.
    order.calculate_taxes_and_totals()
    expected = _dec(totals["total"]).quantize(Decimal("0.01"))
    actual = _dec(order.grand_total).quantize(Decimal("0.01"))
    residual = actual - expected
    if residual != 0 and abs(residual) <= Decimal("0.05"):
        if residual > 0:
            order.apply_discount_on = "Grand Total"
            order.discount_amount = float(_dec(order.discount_amount) + residual)
            order.calculate_taxes_and_totals()
        elif _dec(order.discount_amount) >= abs(residual):
            order.discount_amount = float(_dec(order.discount_amount) - abs(residual))
            order.calculate_taxes_and_totals()


def order_doc(identity, values, config):
    totals = values["totals"]
    company = config.get("company")
    price_list = config.get("price_list")
    if not company or not price_list:
        frappe.throw("Configure company and price_list for sales postings.")
    party = linked("Customer", values.get("billing_customer_id") or values.get("customer_id"), config.get("walk_in_customer"))
    currency = (values.get("currency") or "USD").upper()
    company_currency = frappe.db.get_value("Company", company, "default_currency") or "USD"
    conv_rate = Decimal(1) if currency == company_currency else _dec(values.get("conversion_rate"))
    if conv_rate <= 0:
        frappe.throw("A positive currency conversion rate is required.")
    order = frappe.new_doc("Sales Order")
    order.update({
        "customer": party,
        "company": company,
        "transaction_date": values["order_date"],
        "delivery_date": values["delivery_date"],
        "currency": currency,
        "conversion_rate": float(conv_rate),
        "selling_price_list": price_list,
        "custom_nursery_order": identity,
        "ignore_pricing_rule": 1,
        "disable_rounded_total": 1,
    })
    _populate_lines_and_totals(order, totals, values["delivery_date"], config)
    order.insert()
    check_total(order, totals["total"])
    return order


def _submit_invoice_from_order(order, identity, expected_total, values, config):
    invoice = make_sales_invoice(order.name)
    invoice.custom_nursery_order = identity
    invoice.update_stock = 0
    invoice.set_posting_time = 1
    invoice.posting_date = order.transaction_date
    invoice.due_date = order.transaction_date
    invoice.disable_rounded_total = 1
    # POS mode uses Sales Invoice (is_pos=1) when POS Profile matches currency & paid_amount > 0.
    pos_profile = config.get("pos_profile") if values.get("pos_sale") else None
    paid_amount = _dec(values.get("paid_amount"), 0)
    use_pos = False
    if pos_profile and paid_amount > 0 and frappe.db.exists("POS Profile", pos_profile):
        profile_currency = frappe.db.get_value("POS Profile", pos_profile, "currency")
        if profile_currency == invoice.currency:
            mode = (config.get("pos_modes") or {}).get(values.get("payment_method") or "cash") or "Cash"
            if frappe.db.exists("Mode of Payment", mode):
                invoice.is_pos = 1
                invoice.pos_profile = pos_profile
                invoice.set("payments", [{"mode_of_payment": mode, "amount": float(paid_amount)}])
                use_pos = True
    invoice.insert()
    check_total(invoice, expected_total)
    invoice.submit()
    return invoice, use_pos


def collect_payment(invoice, amount, method, config, payment_key=None):
    accounts = config.get("payment_accounts") or {}
    account = accounts.get(method)
    if not account:
        frappe.throw("Configure the payment account for this method.")
    payment = get_payment_entry("Sales Invoice", invoice.name, bank_account=account)
    if payment.paid_from_account_currency != payment.paid_to_account_currency:
        frappe.throw("Configure a settlement account in the invoice party currency.")
    pay_amt = _dec(amount)
    if payment.paid_from_account_currency != invoice.currency:
        # Invoice is in foreign currency (e.g. LBP) while party/cash accounts are company currency (USD).
        pay_amt = (pay_amt * _dec(invoice.conversion_rate)).quantize(Decimal("0.01"))
    payment.posting_date = payment.reference_date = invoice.posting_date
    payment.reference_no = invoice.name
    payment.custom_nursery_order = invoice.custom_nursery_order
    if payment_key:
        payment.custom_nursery_payment = payment_key
    payment.paid_amount = payment.received_amount = float(pay_amt)
    for row in payment.references:
        alloc = min(float(pay_amt), float(row.outstanding_amount))
        row.allocated_amount = alloc
    payment.insert()
    payment.submit()
    return payment.name


def _post_adjustment_invoice(orig_invoice, delta, values, config, command):
    service_item = config.get("service_item")
    if not service_item:
        frappe.throw("Configure service_item for locked-order price corrections.")
    adj = frappe.new_doc("Sales Invoice")
    is_credit = delta < 0
    adj.update({
        "customer": orig_invoice.customer,
        "company": orig_invoice.company,
        "posting_date": values.get("posting_date") or orig_invoice.posting_date,
        "due_date": values.get("posting_date") or orig_invoice.posting_date,
        "set_posting_time": 1,
        "currency": orig_invoice.currency,
        "conversion_rate": orig_invoice.conversion_rate,
        "selling_price_list": orig_invoice.selling_price_list,
        "update_stock": 0,
        "disable_rounded_total": 1,
        "is_return": int(is_credit),
        "custom_nursery_adjustment_of": orig_invoice.name,
        "custom_nursery_adjustment_cmd": command,
        "remarks": values.get("notes") or ("Price credit adjustment" if is_credit else "Price debit adjustment"),
    })
    service_uom = frappe.db.get_value("Item", service_item, "stock_uom") or ensure_uom("Nos")
    adj.append("items", {
        "item_code": service_item,
        "description": "Locked order price correction",
        "qty": -1 if is_credit else 1,
        "rate": float(abs(delta)),
        "uom": service_uom,
        "conversion_factor": 1,
    })
    adj.insert()
    adj.submit()
    return adj.name


@frappe.whitelist(methods=["POST"])
def apply(command, operation, application_id, payload, settings):
    frappe.only_for("Nursery Integration")
    if operation not in ("create_generic_order", "create_nursery_order", "convert_quote", "cancel_order", "save_order_erp"):
        frappe.throw("Unknown sales operation.")
    identity = str(UUID(application_id))
    values, config = frappe.parse_json(payload), frappe.parse_json(settings)
    extra = {}

    def write():
        frappe.flags.nursery_sales_write = True
        try:
            if operation in ("create_generic_order", "create_nursery_order"):
                order = order_doc(identity, values, config)
                if values.get("order_type") != "QUOTE":
                    order.submit()
                    invoice, used_pos = _submit_invoice_from_order(order, identity, values["totals"]["total"], values, config)
                    extra["invoice"] = invoice.name
                    if not used_pos and _dec(values.get("paid_amount"), 0) > 0:
                        extra["payment"] = collect_payment(invoice, values["paid_amount"], values.get("payment_method") or "cash", config, payment_key=command)
                return order.name

            order_name = frappe.db.get_value("Sales Order", {"custom_nursery_order": identity}, "name", for_update=True)
            if not order_name:
                frappe.throw("Linked Sales Order not found.", frappe.DoesNotExistError)
            order = frappe.get_doc("Sales Order", order_name)

            if operation == "convert_quote":
                if order.docstatus == 0:
                    order.submit()
                invoice = frappe.db.get_value("Sales Invoice", {"custom_nursery_order": identity, "docstatus": 1}, "name")
                if not invoice:
                    inv_doc, _ = _submit_invoice_from_order(order, identity, values["totals"]["total"], values, config)
                    invoice = inv_doc.name
                else:
                    inv_doc = frappe.get_doc("Sales Invoice", invoice)
                extra["invoice"] = invoice
                if _dec(values.get("paid_amount"), 0) > 0:
                    extra["payment"] = collect_payment(inv_doc, values["paid_amount"], values.get("payment_method") or "cash", config, payment_key=command)
                return order.name

            if operation == "cancel_order":
                main_inv_name = frappe.db.get_value("Sales Invoice", {"custom_nursery_order": identity, "docstatus": 1}, "name")
                if main_inv_name:
                    adj_names = frappe.get_all("Sales Invoice",
                                               filters={"custom_nursery_adjustment_of": main_inv_name, "docstatus": 1},
                                               pluck="name")
                    for adj_name in adj_names:
                        adj_doc = frappe.get_doc("Sales Invoice", adj_name)
                        unlink_ref_doc_from_payment_entries(adj_doc)
                        adj_doc.reload()
                        adj_doc.cancel()
                    inv_doc = frappe.get_doc("Sales Invoice", main_inv_name)
                    unlink_ref_doc_from_payment_entries(inv_doc)
                    inv_doc.reload()
                    inv_doc.cancel()
                order.reload()
                if order.docstatus == 1:
                    order.cancel()
                elif order.docstatus == 0:
                    frappe.delete_doc("Sales Order", order.name)
                return order.name

            if operation == "save_order_erp":
                if order.docstatus == 0:
                    # Draft quote: update lines directly.
                    order.transaction_date = values.get("order_date") or order.transaction_date
                    order.delivery_date = values.get("delivery_date") or order.delivery_date
                    _populate_lines_and_totals(order, values["totals"], order.delivery_date, config)
                    order.save()
                    check_total(order, values["totals"]["total"])
                    return order.name
                # Submitted order: preserve original invoice & payment allocations; post linked Credit/Debit Note for delta.
                main_inv_name = frappe.db.get_value("Sales Invoice", {"custom_nursery_order": identity, "docstatus": 1}, "name")
                if not main_inv_name:
                    frappe.throw("Submitted Sales Invoice not found for price correction.", frappe.DoesNotExistError)
                orig_inv = frappe.get_doc("Sales Invoice", main_inv_name)
                adj_sum = frappe.db.sql(
                    "SELECT COALESCE(SUM(grand_total), 0) FROM `tabSales Invoice` WHERE custom_nursery_adjustment_of=%s AND docstatus=1",
                    (main_inv_name,),
                )[0][0]
                current_effective = (_dec(orig_inv.grand_total) + _dec(adj_sum)).quantize(Decimal("0.01"))
                new_total = _dec(values["totals"]["total"]).quantize(Decimal("0.01"))
                delta = (new_total - current_effective).quantize(Decimal("0.01"))
                if delta != 0:
                    extra["adjustment_invoice"] = _post_adjustment_invoice(orig_inv, delta, values, config, command)
                return order.name
        finally:
            frappe.flags.nursery_sales_write = False

    result = execute("Nursery Master Command", "reference", command, operation, identity,
                   {"values": values, "settings": config}, write)
    if operation != "cancel_order" and frappe.db.exists("Sales Order", result["ref"]):
        order = frappe.get_doc("Sales Order", result["ref"])
        order.check_permission("read")
        result["lines"] = {row.custom_nursery_line: row.name for row in order.items}
    invoice = extra.get("invoice") or frappe.db.get_value("Sales Invoice", {"custom_nursery_order": identity, "docstatus": 1}, "name")
    result["invoice"] = invoice
    adj_inv = extra.get("adjustment_invoice")
    if not adj_inv and operation == "save_order_erp":
        adj_inv = frappe.db.get_value("Sales Invoice", {"custom_nursery_adjustment_cmd": command, "docstatus": 1}, "name")
    if adj_inv:
        result["adjustment_invoice"] = adj_inv
    if extra.get("payment"):
        result["payment"] = extra["payment"]
    elif invoice and _dec(values.get("paid_amount"), 0) > 0 and operation in ("create_generic_order", "create_nursery_order", "convert_quote"):
        result["payment"] = frappe.db.get_value("Payment Entry", {"custom_nursery_order": identity, "docstatus": 1}, "name", order_by="creation desc")
    return result
