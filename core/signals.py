"""
SIGNAL REGISTRY (core/signals.py)

Synchronous post_save auto-resume receivers on Inventory, ProcurementOrder, and
ProductionOrder were removed in Gate 2 Step 2.1.10 (CON-02) to eliminate recursive
MRP evaluation storms inside active write transactions. Post-commit resumption is
scheduled explicitly via transaction.on_commit(core.services.stock.resume_held_orders).

`check_and_auto_resume_on_hold_orders` remains importable here for backwards-compatible
service access and verification hooks.
"""

from .services import check_and_auto_resume_on_hold_orders

__all__ = ['check_and_auto_resume_on_hold_orders']
