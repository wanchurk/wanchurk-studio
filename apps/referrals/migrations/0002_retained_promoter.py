from django.db import migrations, models


# Restore only evidenced UUIDs. Rollout observes that an orphan is already
# closed, not when it closed; that upper bound must never authorize a reward.
BACKFILL = """
UPDATE referrals_referral SET referrer_subject_id = referrer_id,
    referrer_closure_observed_at = CASE WHEN referrer_id IS NULL THEN statement_timestamp() END;

WITH evidence AS (
    SELECT r.referral_record_id, MIN(r.referrer_subject_id::text)::uuid AS subject_id
      FROM member_finance_receipt r
      JOIN referrals_referral link ON link.id = r.referral_record_id
     WHERE link.referrer_id IS NULL AND r.referrer_subject_id IS NOT NULL
     GROUP BY r.referral_record_id
    HAVING COUNT(DISTINCT r.referrer_subject_id) = 1
       AND COUNT(DISTINCT r.member_subject_id) = 1
       AND BOOL_AND(link.member_id IS NULL OR link.member_id = r.member_subject_id)
)
UPDATE referrals_referral link SET referrer_subject_id = evidence.subject_id
  FROM evidence WHERE link.id = evidence.referral_record_id;
SET CONSTRAINTS ALL IMMEDIATE;
"""


# Django's SET_NULL runs during both single and bulk account deletion. Store the
# cutoff in that same UPDATE, not in a later signal or at migration/import time.
PIN_PROMOTER = """
CREATE FUNCTION referrals_pin_promoter() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.referrer_closed_at IS NOT NULL OR NEW.referrer_closure_observed_at IS NOT NULL OR (NEW.referrer_subject_id IS NOT NULL
           AND NEW.referrer_subject_id IS DISTINCT FROM NEW.referrer_id) THEN
            RAISE EXCEPTION 'A new referral must match its live promoter' USING ERRCODE = '23514';
        END IF;
        NEW.referrer_subject_id := NEW.referrer_id;
    ELSE
        IF NEW.referrer_subject_id IS DISTINCT FROM OLD.referrer_subject_id OR
           NEW.referrer_closed_at IS DISTINCT FROM OLD.referrer_closed_at OR
           NEW.referrer_closure_observed_at IS DISTINCT FROM OLD.referrer_closure_observed_at OR
           (NEW.referrer_id IS NOT NULL AND NEW.referrer_id IS DISTINCT FROM OLD.referrer_id) THEN
            RAISE EXCEPTION 'A referral cannot be assigned a different promoter or cutoff' USING ERRCODE = '23514';
        END IF;
        IF OLD.referrer_id IS NOT NULL AND NEW.referrer_id IS NULL THEN
            NEW.referrer_closed_at := statement_timestamp();
        END IF;
    END IF;
    RETURN NEW;
END; $$;
CREATE TRIGGER referrals_pin_promoter BEFORE INSERT OR UPDATE OF referrer_id, referrer_subject_id, referrer_closed_at, referrer_closure_observed_at
    ON referrals_referral FOR EACH ROW EXECUTE FUNCTION referrals_pin_promoter();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("referrals", "0001_initial"),
        ("member_finance", "0007_closed_subject_refunds"),
    ]
    operations = [
        migrations.AddField("referral", "referrer_subject_id", models.UUIDField(null=True, db_index=True, editable=False)),
        migrations.AddField("referral", "referrer_closed_at", models.DateTimeField(null=True, editable=False)),
        migrations.AddField("referral", "referrer_closure_observed_at", models.DateTimeField(null=True, editable=False)),
        migrations.RunSQL(BACKFILL, reverse_sql=migrations.RunSQL.noop),
        migrations.RunSQL(
            PIN_PROMOTER,
            reverse_sql="DROP TRIGGER referrals_pin_promoter ON referrals_referral; DROP FUNCTION referrals_pin_promoter();",
        ),
    ]
