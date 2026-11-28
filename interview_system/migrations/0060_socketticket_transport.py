from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('interview_system', '0059_resume_upload_hash')]
    operations = [migrations.AddField(
        model_name='socketticket', name='transport',
        field=models.CharField(max_length=7, default='browser',
            choices=[('browser', 'Browser'), ('android', 'Android')]),
    )]
