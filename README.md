# Nursery Bridge (`nursery_bridge`)

Frappe / ERPNext v16 integration app for **Nursery Admin** (`aghabahaa2-ai/nursery-admin`).

Covers all 9 ERPNext-backed domains:
- Suppliers (`supplier.py`)
- Customers, Contacts, Addresses, Items & Item Prices (`master.py`)
- Native Batch Inventory & Bin Balances (`inventory.py`)
- Purchasing (`Purchase Invoice` + atomic `Batch` stock receipt) (`purchasing.py`)
- Orders, Quotes, POS (`is_pos=1`), Cancellations & Locked Credit/Debit Notes (`sales.py`)
- Payments, Split Allocations, Unallocated Credit, Reversals, Refunds & GL Balances (`payment.py`)
- Expenses (`Journal Entry` accrual & settlement) (`expense.py`)
