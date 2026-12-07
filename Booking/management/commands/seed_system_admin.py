import os

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction

from Booking.models import UserProfile


class Command(BaseCommand):
    help = 'Create the private system-administrator account from SYSTEM_ADMIN_* environment variables.'

    def handle(self, *args, **options):
        username = os.environ.get('SYSTEM_ADMIN_USERNAME', '').strip()
        email = os.environ.get('SYSTEM_ADMIN_EMAIL', '').strip()
        password = os.environ.get('SYSTEM_ADMIN_PASSWORD', '')
        if not username or not email or not password:
            raise CommandError(
                'Set SYSTEM_ADMIN_USERNAME, SYSTEM_ADMIN_EMAIL, and '
                'SYSTEM_ADMIN_PASSWORD before running this command.'
            )

        User = get_user_model()
        try:
            User._meta.get_field('username').clean(username, None)
            validate_email(email)
        except ValidationError as error:
            raise CommandError('Enter a valid administrator username and email address.') from error

        existing_user = User.objects.filter(username=username).first()
        seeded_admins = UserProfile.objects.filter(
            role='system_admin',
            is_seeded_admin=True,
        ).exclude(user=existing_user)
        if seeded_admins.exists():
            raise CommandError(
                'A different seeded system-administrator account already exists. '
                'Remove or update it before provisioning another administrator.'
            )
        if existing_user:
            existing_profile = UserProfile.objects.filter(user=existing_user).first()
            if existing_profile and existing_profile.is_seeded_owner:
                raise CommandError('A seeded hostel-owner account cannot be reused as administrator.')

        candidate = existing_user or User(username=username, email=email)
        try:
            validate_password(password, user=candidate)
        except ValidationError as error:
            raise CommandError(
                'The configured administrator password does not meet password requirements.'
            ) from error

        try:
            with transaction.atomic():
                if existing_user:
                    user = existing_user
                    user.email = email
                    user.set_password(password)
                    user.is_active = True
                    user.is_staff = True
                    user.is_superuser = True
                    user.save(update_fields=(
                        'email',
                        'password',
                        'is_active',
                        'is_staff',
                        'is_superuser',
                    ))
                    profile, _ = UserProfile.objects.get_or_create(user=user)
                    profile.role = 'system_admin'
                    profile.is_seeded_owner = False
                    profile.is_seeded_admin = True
                    profile.save(update_fields=('role', 'is_seeded_owner', 'is_seeded_admin'))
                else:
                    user = User.objects.create_superuser(
                        username=username,
                        email=email,
                        password=password,
                    )
                    UserProfile.objects.create(
                        user=user,
                        role='system_admin',
                        is_seeded_admin=True,
                    )
        except IntegrityError as error:
            raise CommandError('Could not create the configured administrator account.') from error

        message = (
            'Private system-administrator account created.'
            if existing_user is None
            else 'Private system-administrator credentials updated.'
        )
        self.stdout.write(self.style.SUCCESS(message))
