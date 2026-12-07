import decimal

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('Booking', '0020_booking_bed_confirmed_at_and_more'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='CheckoutRequest',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('status', models.CharField(choices=[('submitted', 'Submitted'), ('awaiting_student', 'Awaiting student response'), ('disputed', 'Disputed'), ('finalized', 'Checked out')], default='submitted', max_length=20)),
                ('student_decision', models.CharField(choices=[('pending', 'Pending'), ('accepted', 'Accepted'), ('disputed', 'Disputed')], default='pending', max_length=10)),
                ('inspection_notes', models.TextField(blank=True, max_length=5000)),
                ('student_response', models.TextField(blank=True, max_length=2000)),
                ('outstanding_rent', models.DecimalField(decimal_places=2, default=decimal.Decimal('0.00'), max_digits=10)),
                ('other_charges', models.DecimalField(decimal_places=2, default=decimal.Decimal('0.00'), max_digits=10)),
                ('deposit_deductions', models.DecimalField(decimal_places=2, default=decimal.Decimal('0.00'), max_digits=10)),
                ('deposit_paid', models.DecimalField(decimal_places=2, default=decimal.Decimal('0.00'), max_digits=10)),
                ('settlement_due', models.DecimalField(decimal_places=2, default=decimal.Decimal('0.00'), max_digits=10)),
                ('settlement_direction', models.CharField(choices=[('student_pays', 'Student pays'), ('student_refund', 'Refund to student'), ('settled', 'No balance')], default='settled', max_length=20)),
                ('settlement_amount', models.DecimalField(decimal_places=2, default=decimal.Decimal('0.00'), max_digits=10)),
                ('requested_at', models.DateTimeField(auto_now_add=True)),
                ('reviewed_at', models.DateTimeField(blank=True, null=True)),
                ('student_responded_at', models.DateTimeField(blank=True, null=True)),
                ('settlement_method', models.CharField(blank=True, max_length=10)),
                ('settlement_reference', models.CharField(blank=True, max_length=120)),
                ('settlement_recorded_at', models.DateTimeField(blank=True, null=True)),
                ('bed_prepared_at', models.DateTimeField(blank=True, null=True)),
                ('finalized_at', models.DateTimeField(blank=True, null=True)),
                ('bed_prepared_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='checkout_beds_prepared', to=settings.AUTH_USER_MODEL)),
                ('booking', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='checkout_request', to='Booking.ownerbooking')),
                ('reviewed_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='checkout_requests_reviewed', to=settings.AUTH_USER_MODEL)),
                ('settlement_recorded_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='checkout_settlements_recorded', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ('-requested_at',),
            },
        ),
        migrations.CreateModel(
            name='CheckoutLineItem',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('kind', models.CharField(choices=[('charge', 'Other charge'), ('deduction', 'Deposit deduction')], max_length=10)),
                ('reason', models.CharField(max_length=300)),
                ('amount', models.DecimalField(decimal_places=2, max_digits=10)),
                ('checkout_request', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='items', to='Booking.checkoutrequest')),
            ],
            options={
                'ordering': ('pk',),
            },
        ),
    ]
