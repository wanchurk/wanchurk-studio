from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("member_finance", "0002_receipt_integrity")]

    operations = [
        migrations.RunSQL(
            """
            CREATE FUNCTION member_finance_reject_mutation() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION '% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP
                    USING ERRCODE = '23514';
            END;
            $$;
            CREATE TRIGGER finance_receipt_append_only BEFORE UPDATE OR DELETE ON member_finance_receipt
                FOR EACH ROW EXECUTE FUNCTION member_finance_reject_mutation();
            """,
            reverse_sql="""
            DROP TRIGGER finance_receipt_append_only ON member_finance_receipt;
            DROP FUNCTION member_finance_reject_mutation();
            """,
        )
    ]
