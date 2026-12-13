from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("member_finance", "0006_immutable_rate_history")]
    operations = [
        migrations.RunSQL(
            """
            CREATE OR REPLACE FUNCTION member_finance_receipt_subjects() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.member_id IS NULL THEN
                    -- A closed payer has no reusable identity, but their original
                    -- receipt is sufficient evidence for its own monetary refund.
                    IF NEW.kind <> 'refund' OR NOT EXISTS (
                        SELECT 1 FROM member_finance_receipt original
                        WHERE original.transaction_id = NEW.original_transaction_id
                          AND original.kind IN ('first_payment', 'renewal') AND original.member_id IS NULL
                          AND original.member_subject_id = NEW.member_subject_id
                          AND original.currency = NEW.currency AND original.paid_at <= NEW.paid_at
                          AND original.referrer_subject_id IS NOT DISTINCT FROM NEW.referrer_subject_id
                          AND original.referral_record_id IS NOT DISTINCT FROM NEW.referral_record_id
                          AND original.referred_at IS NOT DISTINCT FROM NEW.referred_at
                    ) THEN
                        RAISE EXCEPTION 'Closed subject requires its matching original charge' USING ERRCODE = '23514';
                    END IF;
                ELSE
                    IF NEW.member_subject_id IS NOT NULL AND NEW.member_id IS DISTINCT FROM NEW.member_subject_id THEN
                        RAISE EXCEPTION 'Receipt member does not match its subject' USING ERRCODE = '23514';
                    END IF;
                    NEW.member_subject_id := NEW.member_id;
                END IF;
                IF NEW.imported_by_subject_id IS NOT NULL AND NEW.imported_by_subject_id IS DISTINCT FROM NEW.imported_by_id THEN
                    RAISE EXCEPTION 'Receipt actor does not match its subject' USING ERRCODE = '23514';
                END IF;
                NEW.imported_by_subject_id := NEW.imported_by_id;
                RETURN NEW;
            END; $$;
            """,
        ),
    ]
