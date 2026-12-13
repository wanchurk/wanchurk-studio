from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("member_finance", "0005_rate_and_attribution")]
    operations = [
        migrations.RunSQL(
            """
            CREATE FUNCTION member_finance_rate_version() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                LOCK TABLE member_finance_receipt IN SHARE ROW EXCLUSIVE MODE;
                IF NEW.actor_id IS NULL OR (NEW.actor_subject_id IS NOT NULL AND NEW.actor_subject_id IS DISTINCT FROM NEW.actor_id) THEN
                    RAISE EXCEPTION 'A rate needs its original audit actor' USING ERRCODE = '23514';
                END IF;
                NEW.actor_subject_id := NEW.actor_id;
                IF NEW.effective_at > statement_timestamp() THEN
                    RAISE EXCEPTION 'Rate effective time is in the future' USING ERRCODE = '23514';
                END IF;
                -- Only receipts in [new version, next version) would change basis.
                -- With no earlier version they were pending, not accrued at zero.
                IF EXISTS (SELECT 1 FROM member_finance_referralrate WHERE effective_at < NEW.effective_at)
                   AND EXISTS (
                       SELECT 1 FROM member_finance_receipt r
                       WHERE r.counts_as_conversion AND r.referrer_subject_id IS NOT NULL
                         AND r.paid_at >= NEW.effective_at
                         AND NOT EXISTS (
                             SELECT 1 FROM member_finance_referralrate later
                             WHERE later.effective_at > NEW.effective_at AND later.effective_at <= r.paid_at
                         )
                   ) THEN
                    RAISE EXCEPTION 'New rate would revise a previously accrued receipt'
                        USING ERRCODE = '23514', CONSTRAINT = 'finance_no_rerate';
                END IF;
                RETURN NEW;
            END; $$;
            CREATE TRIGGER finance_rate_version BEFORE INSERT ON member_finance_referralrate
                FOR EACH ROW EXECUTE FUNCTION member_finance_rate_version();
            CREATE TRIGGER finance_rate_append_only BEFORE UPDATE OR DELETE ON member_finance_referralrate
                FOR EACH ROW EXECUTE FUNCTION member_finance_allow_detach('actor_id');
            """,
            reverse_sql="""
            DROP TRIGGER finance_rate_append_only ON member_finance_referralrate;
            DROP TRIGGER finance_rate_version ON member_finance_referralrate;
            DROP FUNCTION member_finance_rate_version();
            """,
        ),
    ]
