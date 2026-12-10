"""Close the core dMRV tables to every database role except the owner and the runtime role.

Same pattern as 0051/0063 for the integrity tables: SaveGeo checks project membership
in the API, so the database layer only has to stop direct access (for example through
Supabase's Data API). This is NOT per-project isolation: ``savegeo_runtime`` still sees
every project, and isolation between projects stays in application code.

A deployment whose API connects as a role that is neither the table owner nor
``savegeo_runtime`` loses access to these tables after this migration.
"""

from alembic import op


revision = "0075_dmrv_core_rls"
down_revision = "0074_signed_model_manifest"
branch_labels = None
depends_on = None


TABLES = (
    "dmrv_projects",
    "dmrv_project_members",
    "dmrv_boundary_versions",
    "dmrv_monitoring_periods",
    "dmrv_import_batches",
    "dmrv_survey_plots",
    "dmrv_survey_visits",
    "dmrv_tree_measurements",
    "dmrv_jobs",
    "dmrv_snapshots",
    "dmrv_evidence_packages",
    "dmrv_submissions",
    "dmrv_review_findings",
    "dmrv_audit_events",
    "dmrv_idempotency_keys",
)


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    for table in TABLES:
        op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"REVOKE ALL ON public.{table} FROM PUBLIC")
        for role in ("anon", "authenticated"):
            op.execute(
                f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') "
                f"THEN REVOKE ALL ON public.{table} FROM {role}; END IF; END $$"
            )
        op.execute(
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE schemaname = 'public' "
            f"AND tablename = '{table}' AND policyname = 'savegeo_runtime_access') THEN "
            f"EXECUTE 'CREATE POLICY savegeo_runtime_access ON public.{table} FOR ALL TO PUBLIC "
            "USING (current_user = ''savegeo_runtime'') "
            "WITH CHECK (current_user = ''savegeo_runtime'')'; END IF; END $$"
        )


def downgrade():
    # Revoked grants are not restored: re-granting would reopen the tables to roles
    # this migration cannot know were meant to have access.
    if op.get_bind().dialect.name != "postgresql":
        return
    for table in reversed(TABLES):
        op.execute(f"DROP POLICY IF EXISTS savegeo_runtime_access ON public.{table}")
        op.execute(f"ALTER TABLE public.{table} DISABLE ROW LEVEL SECURITY")
