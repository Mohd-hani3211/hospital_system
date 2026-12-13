from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0021_rename_accounts_us_user_id_52f852_idx_accounts_us_user_id_6edbcb_idx'),
    ]

    operations = [
        migrations.AddField(
            model_name='jobtitlepermission',
            name='can_register_spare_part_available',
            field=models.BooleanField(default=False, verbose_name='تسجيل توفر القطعة'),
        ),
    ]
