from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("care", "0012_trial_account")]

    operations = [
        migrations.AddField(
            model_name="invitation",
            name="issuance_slot",
            field=models.BooleanField(default=False),
        ),
        migrations.AddConstraint(
            model_name="invitation",
            constraint=models.UniqueConstraint(
                fields=["room"], condition=models.Q(issuance_slot=True), name="one_current_invite_per_room",
            ),
        ),
    ]
