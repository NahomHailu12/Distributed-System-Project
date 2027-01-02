"""Replace Django's deferred NO ACTION FK on bids.load_id with ON DELETE RESTRICT.

Django emits CREATE TABLE foreign keys as deferred SQL when exiting the migration's
schema_editor, so replacing the constraint must run in a subsequent migration after
the initial FK actually exists.
"""

from django.db import migrations

ENFORCE_BIDS_LOAD_ON_DELETE_RESTRICT = """
DO $$
DECLARE
    fk record;
BEGIN
    FOR fk IN
        SELECT c.conname
        FROM pg_constraint c
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
        WHERE c.conrelid = 'bids'::regclass
          AND c.confrelid = 'loads'::regclass
          AND c.contype = 'f'
          AND a.attname = 'load_id'
    LOOP
        EXECUTE format('ALTER TABLE bids DROP CONSTRAINT %I', fk.conname);
    END LOOP;
    ALTER TABLE bids
        ADD CONSTRAINT bids_load_id_fk
        FOREIGN KEY (load_id) REFERENCES loads (id)
        ON DELETE RESTRICT;
END $$;
"""


class Migration(migrations.Migration):
    dependencies = [("freight_matching", "0001_initial")]

    operations = [
        migrations.RunSQL(
            sql=ENFORCE_BIDS_LOAD_ON_DELETE_RESTRICT,
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
