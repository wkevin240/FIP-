"""Remove PUBLIC EXECUTE defaults and explicitly grant trigger helpers to runtime.

Revision ID: 20261201_0059
Revises: 20261201_0058

This is a monotonic security migration. Downgrade deliberately preserves the
least-privilege function ACLs instead of restoring PUBLIC EXECUTE.
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20261201_0059"
down_revision: Union[str, None] = "20261201_0058"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# These non-trigger helpers are called from invoker-context trigger functions.
# PostgreSQL checks EXECUTE for nested function calls under the effective
# invoker. The trigger entry points themselves are not part of this allowlist.
_RUNTIME_TRIGGER_HELPERS = (
    "public.fip_assert_active_organization_actor(character varying, character varying)",
    "public.fip_assert_ap_coding_subtotal(text, text)",
    "public.fip_lock_open_periods_for_dates(text, date[])",
    "public.fip_touch_fiscal_period_source_revisions(text, text[])",
    "public.fip_period_ledger_gate_passed(text, text)",
    "public.fip_assert_journal_reversal_pair_integrity(text, text)",
    "public.fip_assert_journal_ledger_postings_match(text, text)",
)


def _apply_function_acl_policy() -> None:
    # With no FOR ROLE clause, PostgreSQL applies this default-ACL change to
    # the current migration role. It must therefore run as the dedicated
    # migration login, not as the API runtime role.
    op.execute(
        "ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC"
    )

    for signature in _RUNTIME_TRIGGER_HELPERS:
        op.execute(f"REVOKE EXECUTE ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO fip_user")


def upgrade() -> None:
    _apply_function_acl_policy()


def downgrade() -> None:
    # Do not reintroduce PUBLIC EXECUTE during rollback. Older application
    # versions still use the same trigger helpers, so their explicit runtime
    # grants must remain in place as well.
    _apply_function_acl_policy()
