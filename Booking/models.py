from decimal import Decimal
from uuid import uuid4

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone


def student_id_upload_path(instance, filename):
    extension = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    return f'student_ids/{uuid4().hex}.{extension}' if extension else f'student_ids/{uuid4().hex}'


def owner_hostel_photo_upload_path(instance, filename):
    extension = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    return f'hostel_photos/{uuid4().hex}.{extension}' if extension else f'hostel_photos/{uuid4().hex}'


class UserProfile(models.Model):
    ROLE_CHOICES = (
        ('student', 'Student'),
        ('hostel_owner', 'Hostel owner'),
        ('system_admin', 'System administrator'),
        ('caretaker', 'Hostel caretaker'),
        ('finance_officer', 'Finance officer'),
    )
    STUDENT_VERIFICATION_CHOICES = (
        ('pending', 'Pending review'),
        ('approved', 'Approved'),
        ('rejected', 'Needs resubmission'),
    )
    GENDER_CHOICES = (
        ('female', 'Female'),
        ('male', 'Male'),
        ('other', 'Other'),
        ('prefer_not_to_say', 'Prefer not to say'),
    )
    STUDENT_VERIFICATION_METHOD_CHOICES = (
        ('student_id', 'Student ID'),
        ('registration_email', 'School registration confirmation email'),
    )

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='booking_profile',
    )
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='student')
    is_seeded_owner = models.BooleanField(default=False)
    is_seeded_admin = models.BooleanField(default=False)
    full_name = models.CharField(max_length=180, blank=True, default='')
    registration_number = models.CharField(max_length=80, null=True, blank=True)
    university = models.CharField(max_length=180, blank=True, default='')
    course = models.CharField(max_length=180, blank=True, default='')
    year_of_study = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=(MinValueValidator(1), MaxValueValidator(10)),
    )
    phone_number = models.CharField(max_length=30, blank=True, default='')
    gender = models.CharField(max_length=20, choices=GENDER_CHOICES, blank=True, default='')
    student_verification_document = models.FileField(
        upload_to=student_id_upload_path,
        blank=True,
    )
    student_verification_method = models.CharField(
        max_length=20,
        choices=STUDENT_VERIFICATION_METHOD_CHOICES,
        default='student_id',
    )
    student_verification_status = models.CharField(
        max_length=10,
        choices=STUDENT_VERIFICATION_CHOICES,
        default='approved',
    )
    student_verification_note = models.CharField(max_length=500, blank=True, default='')
    student_verification_reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                Lower('university'),
                Lower('registration_number'),
                condition=Q(registration_number__isnull=False),
                name='unique_student_registration_per_university',
            ),
        )

    def __str__(self):
        return f'{self.user} ({self.role})'


class OwnerHostel(models.Model):
    STATUS_CHOICES = (
        ('pending', 'Pending verification'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    )
    GENDER_POLICY_CHOICES = (
        ('male', 'Male accommodation'),
        ('female', 'Female accommodation'),
        ('mixed', 'Mixed accommodation'),
    )
    AVAILABILITY_CHOICES = (
        ('available', 'Available'),
        ('unavailable', 'Unavailable'),
        ('not_provided', 'Not provided'),
    )
    PAYMENT_FREQUENCY_CHOICES = (
        ('monthly', 'Monthly'),
        ('semester', 'Semester'),
    )
    PAYMENT_TIMING_CHOICES = (
        ('full_upfront', 'Full payment before allocation'),
        ('deposit_first', 'Deposit and first rent installment first'),
    )

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='managed_hostels',
    )
    legacy_hostel_slug = models.SlugField(
        max_length=80,
        unique=True,
        null=True,
        blank=True,
    )
    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=140, unique=True)
    university = models.CharField(max_length=180, blank=True, default='')
    location = models.CharField(max_length=200)
    full_address = models.CharField(max_length=350, blank=True, default='')
    description = models.TextField(blank=True)
    rent_amount = models.DecimalField(max_digits=10, decimal_places=2)
    monthly_rent = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )
    deposit_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    payment_frequency = models.CharField(
        max_length=10,
        choices=PAYMENT_FREQUENCY_CHOICES,
        default='monthly',
    )
    payment_timing = models.CharField(
        max_length=16,
        choices=PAYMENT_TIMING_CHOICES,
        default='full_upfront',
    )
    payment_terms = models.TextField()
    distance_to_university_km = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True,
    )
    facilities = models.TextField(blank=True, default='')
    deposit_requirements = models.CharField(max_length=1000, blank=True, default='')
    water_availability = models.CharField(
        max_length=20,
        choices=AVAILABILITY_CHOICES,
        default='not_provided',
    )
    electricity_availability = models.CharField(
        max_length=20,
        choices=AVAILABILITY_CHOICES,
        default='not_provided',
    )
    internet_availability = models.CharField(
        max_length=20,
        choices=AVAILABILITY_CHOICES,
        default='not_provided',
    )
    security_arrangements = models.TextField(blank=True, default='')
    laundry_facilities = models.TextField(blank=True, default='')
    kitchen_facilities = models.TextField(blank=True, default='')
    rules_and_regulations = models.TextField(blank=True, default='')
    gender_policy = models.CharField(
        max_length=10,
        choices=GENDER_POLICY_CHOICES,
        blank=True,
        default='',
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    admin_note = models.CharField(max_length=500, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('name',)

    def __str__(self):
        return self.name


class OwnerHostelPhoto(models.Model):
    hostel = models.ForeignKey(
        OwnerHostel,
        on_delete=models.CASCADE,
        related_name='photos',
    )
    image = models.FileField(upload_to=owner_hostel_photo_upload_path)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('created_at', 'pk')

    def __str__(self):
        return f'{self.hostel.name} photo {self.pk}'


class HostelReview(models.Model):
    HOSTEL_KIND_CHOICES = (
        ('campus', 'Campus hostel'),
        ('managed', 'Owner-managed hostel'),
    )

    student = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='hostel_reviews',
    )
    hostel_kind = models.CharField(max_length=10, choices=HOSTEL_KIND_CHOICES)
    owner_hostel = models.ForeignKey(
        OwnerHostel,
        on_delete=models.CASCADE,
        related_name='reviews',
        null=True,
        blank=True,
    )
    campus_hostel_slug = models.SlugField(max_length=80, null=True, blank=True)
    rating = models.PositiveSmallIntegerField(
        validators=(MinValueValidator(1), MaxValueValidator(5)),
    )
    comment = models.TextField(max_length=2000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-created_at',)
        constraints = (
            models.CheckConstraint(
                condition=(
                    models.Q(owner_hostel__isnull=False, campus_hostel_slug__isnull=True)
                    | models.Q(owner_hostel__isnull=True, campus_hostel_slug__isnull=False)
                ),
                name='hostel_review_one_target',
            ),
            models.UniqueConstraint(
                fields=('student', 'owner_hostel'),
                condition=models.Q(owner_hostel__isnull=False),
                name='unique_student_review_per_owner_hostel',
            ),
            models.UniqueConstraint(
                fields=('student', 'campus_hostel_slug'),
                condition=models.Q(campus_hostel_slug__isnull=False),
                name='unique_student_review_per_campus_hostel',
            ),
        )

    def __str__(self):
        return f'{self.rating}/5 review for {self.owner_hostel or self.campus_hostel_slug}'


class CaretakerHostelAssignment(models.Model):
    caretaker = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='caretaker_hostel_assignments',
    )
    owner_hostel = models.ForeignKey(
        OwnerHostel,
        on_delete=models.CASCADE,
        related_name='caretaker_assignments',
        null=True,
        blank=True,
    )
    campus_hostel_slug = models.SlugField(max_length=80, null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(owner_hostel__isnull=False, campus_hostel_slug__isnull=True)
                    | models.Q(owner_hostel__isnull=True, campus_hostel_slug__isnull=False)
                ),
                name='caretaker_assignment_one_hostel_type',
            ),
            models.UniqueConstraint(
                fields=('caretaker', 'owner_hostel'),
                condition=models.Q(owner_hostel__isnull=False),
                name='unique_caretaker_owner_hostel',
            ),
            models.UniqueConstraint(
                fields=('caretaker', 'campus_hostel_slug'),
                condition=models.Q(campus_hostel_slug__isnull=False),
                name='unique_caretaker_campus_hostel',
            ),
        ]


class CaretakerNotification(models.Model):
    caretaker = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='caretaker_notifications',
    )
    booking_type = models.CharField(max_length=10)
    booking_id = models.PositiveIntegerField()
    details = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-created_at',)
        constraints = [
            models.UniqueConstraint(
                fields=('caretaker', 'booking_type', 'booking_id'),
                name='unique_caretaker_payment_notification',
            ),
        ]


class CaretakerHostelRecord(models.Model):
    caretaker = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='+',
        null=True,
        blank=True,
    )
    owner_hostel = models.ForeignKey(
        OwnerHostel,
        on_delete=models.CASCADE,
        related_name='+',
        null=True,
        blank=True,
    )
    campus_hostel_slug = models.SlugField(max_length=80, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class CaretakerVisitorLog(CaretakerHostelRecord):
    visitor_name = models.CharField(max_length=120)
    resident_name = models.CharField(max_length=180)
    purpose = models.CharField(max_length=500)
    arrived_at = models.DateTimeField(default=timezone.now)
    departed_at = models.DateTimeField(null=True, blank=True)
    departed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='+',
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ('-arrived_at',)
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(owner_hostel__isnull=False, campus_hostel_slug__isnull=True)
                    | models.Q(owner_hostel__isnull=True, campus_hostel_slug__isnull=False)
                ),
                name='visitor_log_one_hostel_type',
            ),
        ]


class CaretakerIncidentReport(CaretakerHostelRecord):
    CATEGORY_CHOICES = (
        ('safety', 'Safety'),
        ('security', 'Security'),
        ('property', 'Property damage'),
        ('medical', 'Medical'),
        ('other', 'Other'),
    )
    SEVERITY_CHOICES = (
        ('low', 'Low'),
        ('medium', 'Medium'),
        ('high', 'High'),
        ('critical', 'Critical'),
    )
    STATUS_CHOICES = (
        ('reported', 'Reported'),
        ('in_progress', 'In progress'),
        ('resolved', 'Resolved'),
    )

    category = models.CharField(max_length=12, choices=CATEGORY_CHOICES)
    severity = models.CharField(max_length=10, choices=SEVERITY_CHOICES)
    subject = models.CharField(max_length=180)
    description = models.TextField(max_length=5000)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='reported')
    admin_note = models.TextField(max_length=5000, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='+',
        null=True,
        blank=True,
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ('-created_at',)
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(owner_hostel__isnull=False, campus_hostel_slug__isnull=True)
                    | models.Q(owner_hostel__isnull=True, campus_hostel_slug__isnull=False)
                ),
                name='incident_report_one_hostel_type',
            ),
        ]


class CaretakerRoomInspection(CaretakerHostelRecord):
    RESULT_CHOICES = (
        ('passed', 'Passed'),
        ('attention_required', 'Attention required'),
    )

    inspection_date = models.DateField(default=timezone.localdate)
    checklist = models.JSONField(default=dict)
    findings = models.TextField(max_length=5000, blank=True)
    result = models.CharField(
        max_length=20,
        choices=RESULT_CHOICES,
        default='passed',
    )

    class Meta:
        ordering = ('-inspection_date', '-created_at')
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(owner_hostel__isnull=False, campus_hostel_slug__isnull=True)
                    | models.Q(owner_hostel__isnull=True, campus_hostel_slug__isnull=False)
                ),
                name='room_inspection_one_hostel_type',
            ),
        ]


class CaretakerInventoryItem(CaretakerHostelRecord):
    CONDITION_CHOICES = (
        ('good', 'Good'),
        ('needs_repair', 'Needs repair'),
        ('missing', 'Missing'),
    )

    name = models.CharField(max_length=160)
    quantity = models.PositiveIntegerField(default=1)
    condition = models.CharField(max_length=12, choices=CONDITION_CHOICES, default='good')
    location = models.CharField(max_length=120, blank=True)
    notes = models.TextField(max_length=2000, blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='+',
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ('name',)
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(owner_hostel__isnull=False, campus_hostel_slug__isnull=True)
                    | models.Q(owner_hostel__isnull=True, campus_hostel_slug__isnull=False)
                ),
                name='inventory_item_one_hostel_type',
            ),
        ]


class CaretakerAnnouncement(CaretakerHostelRecord):
    title = models.CharField(max_length=160)
    message = models.TextField(max_length=5000)
    published_at = models.DateTimeField(default=timezone.now)
    expires_on = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ('-published_at',)
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(owner_hostel__isnull=False, campus_hostel_slug__isnull=True)
                    | models.Q(owner_hostel__isnull=True, campus_hostel_slug__isnull=False)
                ),
                name='caretaker_announcement_one_hostel_type',
            ),
        ]


class OwnerBuilding(models.Model):
    hostel = models.ForeignKey(
        OwnerHostel,
        on_delete=models.CASCADE,
        related_name='buildings',
    )
    name = models.CharField(max_length=120)

    class Meta:
        ordering = ('name',)
        constraints = [
            models.UniqueConstraint(
                fields=('hostel', 'name'),
                name='unique_building_per_owner_hostel',
            ),
        ]

    def __str__(self):
        return f'{self.hostel.name} - {self.name}'


class OwnerRoom(models.Model):
    building = models.ForeignKey(
        OwnerBuilding,
        on_delete=models.CASCADE,
        related_name='rooms',
    )
    legacy_room = models.OneToOneField(
        'Booking.Room',
        on_delete=models.SET_NULL,
        related_name='managed_room',
        null=True,
        blank=True,
    )
    code = models.CharField(max_length=20)

    class Meta:
        ordering = ('building', 'code')
        constraints = [
            models.UniqueConstraint(
                fields=('building', 'code'),
                name='unique_owner_room_per_building',
            ),
        ]

    def __str__(self):
        return f'{self.building.name} - {self.code}'


class OwnerBed(models.Model):
    room = models.ForeignKey(
        OwnerRoom,
        on_delete=models.CASCADE,
        related_name='beds',
    )
    legacy_bed = models.OneToOneField(
        'Booking.CampusBed',
        on_delete=models.SET_NULL,
        related_name='managed_bed',
        null=True,
        blank=True,
    )
    code = models.CharField(max_length=20)
    is_available = models.BooleanField(default=True)

    class Meta:
        ordering = ('room', 'code')
        constraints = [
            models.UniqueConstraint(
                fields=('room', 'code'),
                name='unique_owner_bed_per_room',
            ),
        ]

    def __str__(self):
        return f'{self.room} - {self.code}'


class OwnerBooking(models.Model):
    STATUS_CHOICES = (
        ('pending', 'Pending review'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('cancelled', 'Cancelled'),
        ('expired', 'Expired'),
    )

    student = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='owner_hostel_bookings',
    )
    bed = models.ForeignKey(
        OwnerBed,
        on_delete=models.PROTECT,
        related_name='bookings',
    )
    legacy_booking = models.OneToOneField(
        'Booking.Booking',
        on_delete=models.SET_NULL,
        related_name='managed_booking',
        null=True,
        blank=True,
    )
    check_in = models.DateField()
    check_out = models.DateField()
    accommodation_period_months = models.PositiveSmallIntegerField(default=1)
    emergency_contact_name = models.CharField(max_length=120, blank=True, default='')
    emergency_contact_phone = models.CharField(max_length=30, blank=True, default='')
    special_requests = models.TextField(max_length=2000, blank=True, default='')
    hold_expires_at = models.DateTimeField(null=True, blank=True)
    rent_due_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    deposit_due_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    initial_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='pending')
    owner_note = models.CharField(max_length=500, blank=True)
    arrival_confirmed_at = models.DateTimeField(null=True, blank=True)
    arrival_confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='managed_arrivals_confirmed',
        null=True,
        blank=True,
    )
    identity_verified_at = models.DateTimeField(null=True, blank=True)
    payment_confirmed_at = models.DateTimeField(null=True, blank=True)
    bed_confirmed_at = models.DateTimeField(null=True, blank=True)
    rules_acknowledged_at = models.DateTimeField(null=True, blank=True)
    move_in_date = models.DateField(null=True, blank=True)
    student_check_in_requested_at = models.DateTimeField(null=True, blank=True)
    departure_recorded_at = models.DateTimeField(null=True, blank=True)
    departure_recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='managed_departures_recorded',
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('-created_at',)

    def __str__(self):
        return f'{self.student} - {self.bed} ({self.status})'


class MaintenanceIssue(models.Model):
    STATUS_CHOICES = (
        ('reported', 'Reported'),
        ('in_progress', 'In progress'),
        ('resolved', 'Resolved'),
    )

    caretaker = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='reported_maintenance_issues',
        null=True,
        blank=True,
    )
    owner_hostel = models.ForeignKey(
        OwnerHostel,
        on_delete=models.CASCADE,
        related_name='maintenance_issues',
        null=True,
        blank=True,
    )
    campus_hostel_slug = models.SlugField(max_length=80, null=True, blank=True)
    room_or_area = models.CharField(max_length=120, blank=True)
    subject = models.CharField(max_length=180)
    description = models.TextField(max_length=10000)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default='reported')
    admin_note = models.TextField(max_length=5000, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('-created_at',)
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(owner_hostel__isnull=False, campus_hostel_slug__isnull=True)
                    | models.Q(owner_hostel__isnull=True, campus_hostel_slug__isnull=False)
                ),
                name='maintenance_issue_one_hostel_type',
            ),
        ]

    def __str__(self):
        return f'{self.subject} ({self.status})'


class OwnerRentPayment(models.Model):
    METHOD_CHOICES = (
        ('mpesa', 'M-Pesa'),
        ('cash', 'Cash'),
        ('bank', 'Bank transfer'),
        ('other', 'Other'),
    )
    PAYMENT_TYPE_CHOICES = (
        ('rent', 'Rent'),
        ('deposit', 'Security deposit'),
    )

    booking = models.ForeignKey(
        OwnerBooking,
        on_delete=models.CASCADE,
        related_name='rent_payments',
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    payment_type = models.CharField(
        max_length=10,
        choices=PAYMENT_TYPE_CHOICES,
        default='rent',
    )
    method = models.CharField(max_length=10, choices=METHOD_CHOICES)
    reference = models.CharField(max_length=120, blank=True)
    paid_at = models.DateTimeField(default=timezone.now)
    finance_verified_at = models.DateTimeField(null=True, blank=True)
    finance_verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='verified_owner_rent_payments',
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ('-paid_at',)

    def __str__(self):
        return f'KES {self.amount} for owner booking {self.booking_id}'


class OwnerMpesaPayment(models.Model):
    STATUS_CHOICES = (
        ('pending', 'Pending'),
        ('paid', 'Paid'),
        ('failed', 'Failed'),
    )

    booking = models.ForeignKey(
        OwnerBooking,
        on_delete=models.CASCADE,
        related_name='mpesa_payments',
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    amount = models.PositiveIntegerField()
    phone_number = models.CharField(max_length=12)
    merchant_request_id = models.CharField(max_length=128, blank=True)
    checkout_request_id = models.CharField(
        max_length=128,
        blank=True,
        null=True,
        unique=True,
    )
    receipt_number = models.CharField(max_length=32, blank=True)
    result_description = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ('-created_at',)


class CheckoutRequest(models.Model):
    STATUS_CHOICES = (
        ('submitted', 'Submitted'),
        ('awaiting_student', 'Awaiting student response'),
        ('disputed', 'Disputed'),
        ('finalized', 'Checked out'),
    )
    DECISION_CHOICES = (
        ('pending', 'Pending'),
        ('accepted', 'Accepted'),
        ('disputed', 'Disputed'),
    )
    SETTLEMENT_DIRECTION_CHOICES = (
        ('student_pays', 'Student pays'),
        ('student_refund', 'Refund to student'),
        ('settled', 'No balance'),
    )

    booking = models.OneToOneField(
        OwnerBooking,
        on_delete=models.CASCADE,
        related_name='checkout_request',
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='submitted')
    student_decision = models.CharField(
        max_length=10,
        choices=DECISION_CHOICES,
        default='pending',
    )
    inspection_notes = models.TextField(max_length=5000, blank=True)
    student_response = models.TextField(max_length=2000, blank=True)
    outstanding_rent = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    other_charges = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    deposit_deductions = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    deposit_paid = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    settlement_due = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    settlement_direction = models.CharField(
        max_length=20,
        choices=SETTLEMENT_DIRECTION_CHOICES,
        default='settled',
    )
    settlement_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    requested_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='checkout_requests_reviewed',
        null=True,
        blank=True,
    )
    student_responded_at = models.DateTimeField(null=True, blank=True)
    settlement_method = models.CharField(max_length=10, blank=True)
    settlement_reference = models.CharField(max_length=120, blank=True)
    settlement_recorded_at = models.DateTimeField(null=True, blank=True)
    settlement_recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='checkout_settlements_recorded',
        null=True,
        blank=True,
    )
    bed_prepared_at = models.DateTimeField(null=True, blank=True)
    bed_prepared_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='checkout_beds_prepared',
        null=True,
        blank=True,
    )
    finalized_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ('-requested_at',)


class CheckoutLineItem(models.Model):
    KIND_CHOICES = (
        ('charge', 'Other charge'),
        ('deduction', 'Deposit deduction'),
    )

    checkout_request = models.ForeignKey(
        CheckoutRequest,
        on_delete=models.CASCADE,
        related_name='items',
    )
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    reason = models.CharField(max_length=300)
    amount = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        ordering = ('pk',)


BOOKING_STATUS_CHOICES = [
    ('pending_payment', 'Pending payment'),
    ('confirmed', 'Confirmed'),
    ('cancelled', 'Cancelled'),
]


class Room(models.Model):
    hostel_slug = models.SlugField(max_length=80)
    hostel_name = models.CharField(max_length=120)
    code = models.CharField(max_length=8)
    capacity = models.PositiveSmallIntegerField(default=3)

    class Meta:
        ordering = ('hostel_slug', 'code')
        constraints = [
            models.UniqueConstraint(
                fields=('hostel_slug', 'code'),
                name='unique_room_code_per_hostel',
            ),
        ]

    def __str__(self):
        return f'{self.hostel_name} - {self.code}'


class CampusBed(models.Model):
    room = models.ForeignKey(
        Room,
        on_delete=models.CASCADE,
        related_name='beds',
    )
    code = models.CharField(max_length=20)

    class Meta:
        ordering = ('room', 'code')
        constraints = [
            models.UniqueConstraint(
                fields=('room', 'code'),
                name='unique_campus_bed_per_room',
            ),
        ]

    def __str__(self):
        return f'{self.room} - {self.code}'


class Booking(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='hostel_bookings',
        null=True,
        blank=True,
    )
    guest_name = models.CharField(max_length=120)
    guest_email = models.EmailField()
    hostel_slug = models.SlugField(max_length=80)
    hostel_name = models.CharField(max_length=120)
    room = models.ForeignKey(
        Room,
        on_delete=models.PROTECT,
        related_name='bookings',
        null=True,
        blank=True,
    )
    bed = models.ForeignKey(
        CampusBed,
        on_delete=models.PROTECT,
        related_name='bookings',
        null=True,
        blank=True,
    )
    check_in = models.DateField()
    check_out = models.DateField()
    accommodation_period_months = models.PositiveSmallIntegerField(default=1)
    emergency_contact_name = models.CharField(max_length=120, blank=True, default='')
    emergency_contact_phone = models.CharField(max_length=30, blank=True, default='')
    special_requests = models.TextField(max_length=2000, blank=True, default='')
    amount_due = models.PositiveIntegerField(default=0)
    guests = models.PositiveSmallIntegerField(
        validators=(MinValueValidator(1), MaxValueValidator(3)),
    )
    status = models.CharField(
        max_length=20,
        choices=BOOKING_STATUS_CHOICES,
        default='confirmed',
    )
    arrival_confirmed_at = models.DateTimeField(null=True, blank=True)
    arrival_confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='campus_arrivals_confirmed',
        null=True,
        blank=True,
    )
    identity_verified_at = models.DateTimeField(null=True, blank=True)
    payment_confirmed_at = models.DateTimeField(null=True, blank=True)
    bed_confirmed_at = models.DateTimeField(null=True, blank=True)
    rules_acknowledged_at = models.DateTimeField(null=True, blank=True)
    move_in_date = models.DateField(null=True, blank=True)
    student_check_in_requested_at = models.DateTimeField(null=True, blank=True)
    departure_recorded_at = models.DateTimeField(null=True, blank=True)
    departure_recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='campus_departures_recorded',
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(guests__gte=1, guests__lte=3),
                name='booking_guest_count_1_to_3',
            ),
        ]

    def __str__(self):
        return f'{self.guest_name} - {self.hostel_name}'


class Payment(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('paid', 'Paid'),
        ('failed', 'Failed'),
    ]

    booking = models.OneToOneField(
        Booking,
        on_delete=models.CASCADE,
        related_name='payment',
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    amount = models.PositiveIntegerField()
    phone_number = models.CharField(max_length=12)
    merchant_request_id = models.CharField(max_length=128, blank=True)
    checkout_request_id = models.CharField(
        max_length=128,
        blank=True,
        null=True,
        unique=True,
    )
    receipt_number = models.CharField(max_length=32, blank=True)
    result_description = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    finance_verified_at = models.DateTimeField(null=True, blank=True)
    finance_verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='verified_campus_payments',
        null=True,
        blank=True,
    )

    def __str__(self):
        return f'Payment for booking {self.booking_id} ({self.status})'


class PaymentRefund(models.Model):
    STATUS_CHOICES = (
        ('approved', 'Approved for processing'),
        ('processed', 'Processed externally'),
    )

    campus_payment = models.ForeignKey(
        Payment,
        on_delete=models.CASCADE,
        related_name='refunds',
        null=True,
        blank=True,
    )
    owner_rent_payment = models.ForeignKey(
        OwnerRentPayment,
        on_delete=models.CASCADE,
        related_name='refunds',
        null=True,
        blank=True,
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    reason = models.CharField(max_length=500)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='approved')
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='approved_payment_refunds',
        null=True,
    )
    approved_at = models.DateTimeField(default=timezone.now)
    processed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='processed_payment_refunds',
        null=True,
        blank=True,
    )
    processed_at = models.DateTimeField(null=True, blank=True)
    external_reference = models.CharField(max_length=120, blank=True)

    class Meta:
        ordering = ('-approved_at',)
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(campus_payment__isnull=False, owner_rent_payment__isnull=True)
                    | models.Q(campus_payment__isnull=True, owner_rent_payment__isnull=False)
                ),
                name='payment_refund_one_source',
            ),
            models.CheckConstraint(
                condition=models.Q(amount__gt=0),
                name='payment_refund_positive_amount',
            ),
        ]

    def __str__(self):
        source_id = self.campus_payment_id or self.owner_rent_payment_id
        return f'Refund for payment {source_id} ({self.status})'


class ContactMessage(models.Model):
    name = models.CharField(max_length=120)
    email = models.EmailField()
    subject = models.CharField(max_length=180)
    message = models.TextField(max_length=10000)
    is_reviewed = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-created_at',)

    def __str__(self):
        return f'{self.subject} — {self.name}'


class NewsletterSubscription(models.Model):
    email = models.EmailField(unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-created_at',)

    def __str__(self):
        return self.email


class Complaint(models.Model):
    STATUS_CHOICES = (
        ('open', 'Open'),
        ('investigating', 'Under investigation'),
        ('resolved', 'Resolved'),
        ('dismissed', 'Dismissed'),
    )

    student = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='housing_complaints',
    )
    booking = models.ForeignKey(
        'Booking',
        on_delete=models.SET_NULL,
        related_name='complaints',
        null=True,
        blank=True,
    )
    subject = models.CharField(max_length=180)
    description = models.TextField(max_length=10000)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default='open')
    admin_response = models.TextField(max_length=5000, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('-created_at',)

    def __str__(self):
        return f'{self.subject} ({self.status})'


class PlatformActivity(models.Model):
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name='platform_activities',
        null=True,
        blank=True,
    )
    action = models.CharField(max_length=60)
    summary = models.CharField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-created_at',)

    def __str__(self):
        return f'{self.action}: {self.summary}'
