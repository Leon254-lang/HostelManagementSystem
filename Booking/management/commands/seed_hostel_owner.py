import os

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction

from Booking.models import UserProfile


class Command(BaseCommand):
    help = 'Create the private hostel-owner account from HOSTEL_OWNER_* environment variables.'

    def handle(self, *args, **options):
        username = os.environ.get('HOSTEL_OWNER_USERNAME', '').strip()
        email = os.environ.get('HOSTEL_OWNER_EMAIL', '').strip()
        password = os.environ.get('HOSTEL_OWNER_PASSWORD', '')
        if not username or not email or not password:
            raise CommandError(
                'Set HOSTEL_OWNER_USERNAME, HOSTEL_OWNER_EMAIL, and '
                'HOSTEL_OWNER_PASSWORD before running this command.'
            )

        User = get_user_model()
        try:
            User._meta.get_field('username').clean(username, None)
            validate_email(email)
        except ValidationError as error:
            raise CommandError('Enter a valid owner username and email address.') from error

        existing_user = User.objects.filter(username=username).first()
        if existing_user and (existing_user.is_staff or existing_user.is_superuser):
            raise CommandError('A privileged account cannot be reused as a hostel owner.')
        if existing_user and UserProfile.objects.filter(
            user=existing_user,
            role='system_admin',
            is_seeded_admin=True,
        ).exists():
            raise CommandError('A seeded system-administrator account cannot be reused as owner.')
        seeded_owners = UserProfile.objects.filter(
            role='hostel_owner',
            is_seeded_owner=True,
        ).exclude(user=existing_user)
        if seeded_owners.exists():
            raise CommandError(
                'A different seeded hostel-owner account already exists. '
                'Remove or update it before provisioning another owner.'
            )

        candidate = existing_user or User(username=username, email=email)
        created = existing_user is None
        try:
            validate_password(password, user=candidate)
        except ValidationError as error:
            raise CommandError('The configured owner password does not meet password requirements.') from error

        try:
            with transaction.atomic():
                if existing_user:
                    user = existing_user
                    user.email = email
                    user.set_password(password)
                    user.save(update_fields=('email', 'password'))
                    profile, _ = UserProfile.objects.get_or_create(user=user)
                    profile.role = 'hostel_owner'
                    profile.is_seeded_owner = True
                    profile.is_seeded_admin = False
                    profile.save(update_fields=('role', 'is_seeded_owner', 'is_seeded_admin'))
                else:
                    user = User.objects.create_user(
                        username=username,
                        email=email,
                        password=password,
                    )
                    UserProfile.objects.create(
                        user=user,
                        role='hostel_owner',
                        is_seeded_owner=True,
                    )
        except IntegrityError as error:
            raise CommandError('Could not create the configured owner account.') from error

        message = (
            'Private hostel-owner account created.'
            if created
            else 'Private hostel-owner credentials updated.'
        )
        call_command(
            'migrate_campus_hostels',
            verbosity=options.get('verbosity', 1),
        )
        self.stdout.write(self.style.SUCCESS(message))
