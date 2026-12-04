"""First-use help policy. Only memory snapshots; never probes files, accounts or downloads."""
from __future__ import annotations


def should_offer_help(settings, *, task_count: int = 0, subscription_count: int = 0,
                      bulk_pending: int = 0, recovery_pending: bool = False) -> bool:
    return bool(
        getattr(settings, "onboarding_state", "") == "pending"
        and not getattr(settings, "read_only", False)
        and not getattr(settings, "_reset_pending", False)
        and not getattr(settings, "_unpreserved_damage", False)
        and not getattr(settings, "load_recovered", None)
        and not getattr(settings, "load_errors", ())
        and not recovery_pending
        and not task_count and not subscription_count and not bulk_pending
    )
