from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("care", "0009_automatic_records")]
    operations = [
        migrations.AddField(model_name="membership", name="muted_notice_types",
                            field=models.JSONField(blank=True, default=list)),
    ]
