import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('Booking', '0021_checkout_request'),
    ]

    operations = [
        migrations.CreateModel(
            name='OwnerMpesaPayment',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('status', models.CharField(choices=[('pending', 'Pending'), ('paid', 'Paid'), ('failed', 'Failed')], default='pending', max_length=10)),
                ('amount', models.PositiveIntegerField()),
                ('phone_number', models.CharField(max_length=12)),
                ('merchant_request_id', models.CharField(blank=True, max_length=128)),
                ('checkout_request_id', models.CharField(blank=True, max_length=128, null=True, unique=True)),
                ('receipt_number', models.CharField(blank=True, max_length=32)),
                ('result_description', models.CharField(blank=True, max_length=500)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('paid_at', models.DateTimeField(blank=True, null=True)),
                ('booking', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='mpesa_payments', to='Booking.ownerbooking')),
            ],
            options={
                'ordering': ('-created_at',),
            },
        ),
    ]
