from django.conf import settings
from django.db import migrations, models


# Never substitute a newly registered user for a closed one. Only live pointers
# may be cleared; the immutable UUIDs contain neither name nor email.
RETAIN_SUBJECTS = """
DROP TRIGGER finance_receipt_append_only ON member_finance_receipt;
UPDATE member_finance_receipt SET member_subject_id = member_id, imported_by_subject_id = imported_by_id;
SET CONSTRAINTS ALL IMMEDIATE;

CREATE FUNCTION member_finance_allow_detach() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    before_row jsonb := to_jsonb(OLD);
    after_row jsonb := to_jsonb(NEW);
    col text;
BEGIN
    IF TG_OP = 'UPDATE' AND before_row <> after_row AND (before_row - TG_ARGV) = (after_row - TG_ARGV) THEN
        FOREACH col IN ARRAY TG_ARGV LOOP
            IF after_row ->> col IS NOT NULL AND (after_row ->> col) IS DISTINCT FROM (before_row ->> col) THEN
                RAISE EXCEPTION '%: cannot reassign %', TG_TABLE_NAME, col USING ERRCODE = '23514';
            END IF;
        END LOOP;
        RETURN NEW;
    END IF;
    RAISE EXCEPTION '% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP USING ERRCODE = '23514';
END; $$;

CREATE FUNCTION member_finance_receipt_subjects() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.member_id IS NULL
       OR (NEW.member_subject_id IS NOT NULL AND NEW.member_subject_id IS DISTINCT FROM NEW.member_id)
       OR (NEW.imported_by_subject_id IS NOT NULL AND NEW.imported_by_subject_id IS DISTINCT FROM NEW.imported_by_id) THEN
        RAISE EXCEPTION 'Receipt does not match a live member or audit actor' USING ERRCODE = '23514';
    END IF;
    NEW.member_subject_id := NEW.member_id;
    NEW.imported_by_subject_id := NEW.imported_by_id;
    RETURN NEW;
END; $$;
CREATE TRIGGER finance_receipt_subjects BEFORE INSERT ON member_finance_receipt
    FOR EACH ROW EXECUTE FUNCTION member_finance_receipt_subjects();
CREATE TRIGGER finance_receipt_append_only BEFORE UPDATE OR DELETE ON member_finance_receipt
    FOR EACH ROW EXECUTE FUNCTION member_finance_allow_detach('member_id', 'imported_by_id');
"""


class Migration(migrations.Migration):
    dependencies = [("member_finance", "0003_immutable_receipts")]
    operations = [
        migrations.AddField("receipt", "member_subject_id", models.UUIDField(null=True, editable=False)),
        migrations.AddField("receipt", "imported_by_subject_id", models.UUIDField(null=True, editable=False)),
        migrations.AlterField("receipt", "member", models.ForeignKey(to=settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="verified_receipts")),
        migrations.AlterField("receipt", "imported_by", models.ForeignKey(to=settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")),
        migrations.RunSQL(RETAIN_SUBJECTS),  # Cleared personal identities cannot be reconstructed in reverse.
        migrations.AlterField("receipt", "member_subject_id", models.UUIDField(editable=False)),
        migrations.RemoveConstraint("receipt", "finance_one_first"),
        migrations.AddConstraint("receipt", models.UniqueConstraint(fields=["member_subject_id"], condition=models.Q(kind="first_payment"), name="finance_one_first")),
        migrations.RemoveIndex("receipt", "finance_member_history"),
        migrations.AddIndex("receipt", models.Index(fields=["member_subject_id", "kind", "paid_at"], name="finance_member_history")),
    ]
