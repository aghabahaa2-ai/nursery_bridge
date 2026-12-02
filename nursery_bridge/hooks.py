app_name = "nursery_bridge"
app_title = "Nursery Bridge"
app_publisher = "Nursery Admin"
app_description = "ERPNext integration bridge for Nursery Admin"
app_email = "support@localhost"
app_license = "Proprietary"
required_apps = ["erpnext"]
_INSTALLERS = [
    "nursery_bridge.supplier.install",
    "nursery_bridge.master.install",
    "nursery_bridge.expense.install",
    "nursery_bridge.inventory.install",
    "nursery_bridge.purchasing.install",
    "nursery_bridge.sales.install",
    "nursery_bridge.payment.install",
]
after_install = _INSTALLERS
after_migrate = _INSTALLERS

_PROTECT_EVENTS = ("validate", "before_cancel", "before_update_after_submit", "on_trash", "before_rename")

doc_events = {
    "Journal Entry": {event: "nursery_bridge.expense.protect" for event in _PROTECT_EVENTS},
    "Stock Entry": {event: "nursery_bridge.inventory.protect" for event in _PROTECT_EVENTS},
    "Purchase Invoice": {event: "nursery_bridge.purchasing.protect" for event in _PROTECT_EVENTS},
    "Sales Order": {event: "nursery_bridge.sales.protect" for event in _PROTECT_EVENTS},
    "Sales Invoice": {event: "nursery_bridge.sales.protect" for event in _PROTECT_EVENTS},
    "Payment Entry": {event: "nursery_bridge.payment.protect" for event in _PROTECT_EVENTS},
    "Supplier": {
        "validate": "nursery_bridge.supplier.protect_link",
        "on_trash": "nursery_bridge.supplier.protect_link",
        "before_rename": "nursery_bridge.supplier.protect_link",
    },
}

for doctype in ("Customer", "Item", "Item Price"):
    doc_events[doctype] = {event: "nursery_bridge.master.protect_link"
                           for event in ("validate", "on_trash", "before_rename")}
