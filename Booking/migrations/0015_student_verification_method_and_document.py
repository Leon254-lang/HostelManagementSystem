from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('Booking', '0014_userprofile_course_userprofile_full_name_and_more'),
    ]

    operations = [
        migrations.RenameField(
            model_name='userprofile',
            old_name='student_id_document',
            new_name='student_verification_document',
        ),
        migrations.AddField(
            model_name='userprofile',
            name='student_verification_method',
            field=models.CharField(
                choices=[
                    ('student_id', 'Student ID'),
                    ('registration_email', 'School registration confirmation email'),
                ],
                default='student_id',
                max_length=20,
            ),
        ),
    ]
