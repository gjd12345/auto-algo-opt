"""External knowledge-base bilevel optimization engine."""

from .budget_ledger import BilevelBudgetLedger
from .kb_adapter import BilevelKBAdapter
from .outer_orchestrator import load_dev_suite, run_bilevel_v3
from .solver_spaces import SolverConfig

__all__ = ["BilevelBudgetLedger", "BilevelKBAdapter", "SolverConfig", "load_dev_suite", "run_bilevel_v3"]

def run_policy_design(task, folder, **limits):
    """Offline, zero-request policy search sharing the configured solver space."""
    from joint.search import Study
    return Study(task, folder, **limits).search()

__all__.append('run_policy_design')
