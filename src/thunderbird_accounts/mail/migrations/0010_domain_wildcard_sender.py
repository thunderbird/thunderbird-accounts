from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('mail', '0009_account_verified_archive_folder'),
    ]

    operations = [
        migrations.AddField(
            model_name='domain',
            name='wildcard_sender_key',
            field=models.TextField(blank=True, editable=False, help_text="Key in Stalwart's wildcard senders lookup, present while a catch-all is set on this domain.", null=True),
        ),
        migrations.AddField(
            model_name='domain',
            name='wildcard_sender_stalwart_id',
            field=models.CharField(blank=True, editable=False, help_text='The Stalwart ID of the wildcard senders lookup key.', null=True),
        ),
    ]
