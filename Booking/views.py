import csv
import os
import json
import logging
import re
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, ROUND_UP
from json import JSONDecodeError
from io import BytesIO
from xml.sax.saxutils import escape

from django.conf import settings
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils.text import slugify
from django.utils.dateparse import parse_date
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_http_methods, require_POST
import reportlab
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from .models import (
    Booking,
    CampusBed,
    CaretakerAnnouncement,
    CaretakerHostelAssignment,
    CaretakerIncidentReport,
    CaretakerInventoryItem,
    CaretakerNotification,
    CaretakerRoomInspection,
    CaretakerVisitorLog,
    CheckoutLineItem,
    CheckoutRequest,
    Complaint,
    ContactMessage,
    HostelReview,
    MaintenanceIssue,
    NewsletterSubscription,
    OwnerBed,
    OwnerBooking,
    OwnerBuilding,
    OwnerHostel,
    OwnerHostelPhoto,
    OwnerMpesaPayment,
    OwnerRentPayment,
    OwnerRoom,
    Payment,
    PaymentRefund,
    PlatformActivity,
    Room,
    UserProfile,
)
from .payments import DarajaError, initiate_stk_push, normalize_phone_number


logger = logging.getLogger(__name__)


def _active_booking_filter():
    payment_cutoff = timezone.now() - timedelta(
        minutes=settings.MPESA_PAYMENT_HOLD_MINUTES
    )
    return Q(
        status='confirmed',
        departure_recorded_at__isnull=True,
    ) | Q(
        status='pending_payment',
        created_at__gte=payment_cutoff,
        departure_recorded_at__isnull=True,
    )


def _add_months(start_date, months):
    month_index = start_date.month - 1 + months
    year = start_date.year + month_index // 12
    month = month_index % 12 + 1
    day = min(start_date.day, monthrange(year, month)[1])
    return date(year, month, day)


def _campus_beds_available(room, check_in, check_out):
    bookings = Booking.objects.filter(
        room=room,
        check_in__lt=check_out,
        check_out__gt=check_in,
    ).filter(_active_booking_filter())
    occupied_bed_ids = set(
        bookings.exclude(bed__isnull=True).values_list('bed_id', flat=True)
    )
    legacy_occupied_count = (
        bookings.filter(bed__isnull=True).aggregate(total=Sum('guests'))['total'] or 0
    )
    additional_group_occupancy = sum(
        max(guests - 1, 0)
        for guests in bookings.exclude(bed__isnull=True).values_list('guests', flat=True)
    )
    available_beds = list(
        CampusBed.objects.filter(room=room).exclude(pk__in=occupied_bed_ids).order_by('code')
    )
    return available_beds[legacy_occupied_count + additional_group_occupancy:]


def _campus_available_bed_count(hostel_slug, check_in, check_out):
    bookings = Booking.objects.filter(
        hostel_slug=hostel_slug,
        check_in__lt=check_out,
        check_out__gt=check_in,
    ).filter(_active_booking_filter())
    legacy_occupied_count = (
        bookings.filter(bed__isnull=True).aggregate(total=Sum('guests'))['total'] or 0
    )
    assigned_occupancy = bookings.exclude(bed__isnull=True).aggregate(
        total_guests=Sum('guests'),
        booking_count=Count('pk'),
        occupied_bed_count=Count('bed_id', distinct=True),
    )
    additional_group_occupancy = (
        (assigned_occupancy['total_guests'] or 0) - (assigned_occupancy['booking_count'] or 0)
    )
    bed_count = CampusBed.objects.filter(room__hostel_slug=hostel_slug).count()
    return max(
        bed_count
        - (assigned_occupancy['occupied_bed_count'] or 0)
        - legacy_occupied_count
        - additional_group_occupancy,
        0,
    )


def _expire_pending_owner_bookings():
    now = timezone.now()
    expired_bookings = OwnerBooking.objects.filter(
        status='pending',
        hold_expires_at__lte=now,
    )
    legacy_booking_ids = list(
        expired_bookings.exclude(legacy_booking_id__isnull=True)
        .values_list('legacy_booking_id', flat=True)
    )
    expired_bookings.update(status='expired')
    if legacy_booking_ids:
        Booking.objects.filter(
            pk__in=legacy_booking_ids,
            status='pending_payment',
        ).update(status='cancelled')


def _owner_booking_amounts(hostel, accommodation_period_months):
    monthly_details = _monthly_rent_details(hostel)
    if monthly_details['price'] is None:
        raise ValueError('This hostel needs a monthly or semester rent before it can accept bookings.')

    monthly_rent = Decimal(monthly_details['price'])
    if hostel.payment_frequency == 'semester':
        semester_count = (accommodation_period_months + 3) // 4
        installment = hostel.rent_amount
        rent_due = installment * semester_count
    else:
        installment = monthly_rent
        rent_due = monthly_rent * accommodation_period_months

    deposit_due = hostel.deposit_amount
    initial_rent_due = (
        rent_due
        if hostel.payment_timing == 'full_upfront'
        else min(installment, rent_due)
    )
    maximum_amount = Decimal('99999999.99')
    initial_amount = initial_rent_due + deposit_due
    if (
        rent_due > maximum_amount
        or deposit_due > maximum_amount
        or initial_amount > maximum_amount
    ):
        raise ValueError('The selected accommodation period exceeds the supported payment amount.')
    return {
        'rent_due_amount': rent_due.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP),
        'deposit_due_amount': deposit_due,
        'initial_amount': initial_amount.quantize(
            Decimal('0.01'),
            rounding=ROUND_HALF_UP,
        ),
    }


def _available_owner_beds(hostel, check_in, check_out, exclude_booking_id=None):
    reserved_bed_ids = OwnerBooking.objects.filter(
        bed__room__building__hostel=hostel,
        check_in__lt=check_out,
        check_out__gt=check_in,
    ).filter(
        Q(status='approved', departure_recorded_at__isnull=True)
        | Q(status='pending', hold_expires_at__gt=timezone.now())
    )
    if exclude_booking_id is not None:
        reserved_bed_ids = reserved_bed_ids.exclude(pk=exclude_booking_id)
    return OwnerBed.objects.filter(
        room__building__hostel=hostel,
        is_available=True,
    ).exclude(pk__in=reserved_bed_ids.values_list('bed_id', flat=True)).select_related(
        'room__building'
    )


def _expire_booking_if_needed(booking):
    payment_cutoff = timezone.now() - timedelta(
        minutes=settings.MPESA_PAYMENT_HOLD_MINUTES
    )
    if booking.status != 'pending_payment' or booking.created_at >= payment_cutoff:
        return

    booking.status = 'cancelled'
    booking.save(update_fields=('status',))
    Payment.objects.filter(booking=booking, status='pending').update(
        status='failed',
        result_description=(
            f'The {settings.MPESA_PAYMENT_HOLD_MINUTES}-minute payment hold expired.'
        ),
        updated_at=timezone.now(),
    )


HOSTELS = [
    {
        'slug': 'hostel-1',
        'name': 'KILIMANJARO',
        'university': 'Kisii University',
        'location': 'University campus',
        'description': 'Student accommodation on the university campus.',
        'room_prefix': 'K',
    },
    {
        'slug': 'hostel-2',
        'name': 'KENDRICK',
        'university': 'Kisii University',
        'location': 'University campus',
        'description': 'Student accommodation on the university campus.',
        'room_prefix': 'L',
    },
    {
        'slug': 'hostel-3',
        'name': 'WAYNE',
        'university': 'Kisii University',
        'location': 'University campus',
        'description': 'Student accommodation on the university campus.',
        'room_prefix': 'M',
    },
    {
        'slug': 'hostel-4',
        'name': 'RIHANNA',
        'university': 'Kisii University',
        'location': 'University campus',
        'description': 'Student accommodation on the university campus.',
        'room_prefix': 'N',
    },
    {
        'slug': 'hostel-5',
        'name': 'KAPITANI',
        'university': 'Kisii University',
        'location': 'University campus',
        'description': 'Student accommodation on the university campus.',
        'room_prefix': 'O',
    },
    {
        'slug': 'hostel-6',
        'name': 'BRANTON',
        'university': 'Kisii University',
        'location': 'University campus',
        'description': 'Student accommodation on the university campus.',
        'room_prefix': 'P',
    },
]
HOSTELS_BY_SLUG = {hostel['slug']: hostel for hostel in HOSTELS}
UNIVERSITY_OPTIONS = (
    'Kisii University',
    'University of Nairobi',
    'Kenyatta University',
    'Jomo Kenyatta University of Agriculture and Technology',
    'Egerton University',
    'Moi University',
    'Maseno University',
    'Masinde Muliro University of Science and Technology',
    'Technical University of Kenya',
    'Technical University of Mombasa',
    'South Eastern Kenya University',
    'University of Eldoret',
    'Pwani University',
    'Mount Kenya University',
    'Strathmore University',
)


def _read_json_object(request):
    try:
        payload = json.loads(request.body)
    except (JSONDecodeError, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _user_payload(user):
    profile = UserProfile.objects.filter(user=user).only(
        'role',
        'full_name',
        'is_seeded_owner',
        'is_seeded_admin',
        'student_verification_status',
        'student_verification_note',
        'student_verification_method',
        'student_verification_document',
    ).first()
    role = _role_from_profile(profile)
    return {
        'username': user.get_username(),
        'email': user.email,
        'full_name': profile.full_name if profile else '',
        'role': role,
        'student_verification_status': (
            profile.student_verification_status
            if profile and profile.role == 'student'
            else 'approved' if role == 'student' else None
        ),
        'student_verification_note': (
            profile.student_verification_note
            if profile and profile.role == 'student'
            else ''
        ),
        'student_verification_method': (
            profile.student_verification_method
            if profile and profile.role == 'student'
            else ''
        ),
        'has_verification_document': bool(
            profile
            and profile.role == 'student'
            and profile.student_verification_document
        ),
    }


def _role_from_profile(profile):
    if profile and profile.role == 'system_admin' and profile.is_seeded_admin:
        return 'system_admin'
    if profile and profile.role == 'hostel_owner' and profile.is_seeded_owner:
        return 'hostel_owner'
    if profile and profile.role == 'caretaker':
        return 'caretaker'
    if profile and profile.role == 'finance_officer':
        return 'finance_officer'
    return 'student'


def _user_role(user):
    profile = UserProfile.objects.filter(user=user).only(
        'role',
        'is_seeded_owner',
        'is_seeded_admin',
    ).first()
    return _role_from_profile(profile)


def _owner_required(request):
    if not request.user.is_authenticated:
        return _auth_required()
    if _user_role(request.user) != 'hostel_owner':
        return JsonResponse({'error': 'A hostel owner account is required.'}, status=403)
    return None


def _student_required(request):
    if not request.user.is_authenticated:
        return _auth_required()
    profile = UserProfile.objects.filter(user=request.user).first()
    if _role_from_profile(profile) != 'student':
        return JsonResponse(
            {'error': 'Student accounts are required to make hostel bookings.'},
            status=403,
        )
    if profile and profile.student_verification_status != 'approved':
        return JsonResponse(
            {'error': 'Student verification is pending. This action is available after administrator approval.'},
            status=403,
        )
    return None


def _admin_required(request):
    if not request.user.is_authenticated:
        return _auth_required()
    if _user_role(request.user) != 'system_admin':
        return JsonResponse({'error': 'A system administrator account is required.'}, status=403)
    return None


def _caretaker_required(request):
    if not request.user.is_authenticated:
        return _auth_required()
    if _user_role(request.user) != 'caretaker':
        return JsonResponse({'error': 'A hostel caretaker account is required.'}, status=403)
    return None


def _finance_required(request):
    if not request.user.is_authenticated:
        return _auth_required()
    if _user_role(request.user) != 'finance_officer':
        return JsonResponse({'error': 'A finance officer account is required.'}, status=403)
    return None


def _record_activity(actor, action, summary):
    PlatformActivity.objects.create(actor=actor, action=action, summary=summary[:500])


def _parse_caretaker_assignments(values):
    if not isinstance(values, list) or not values:
        raise ValueError('Assign the caretaker to at least one hostel.')

    assignments = []
    seen = set()
    for value in values:
        if not isinstance(value, dict):
            raise ValueError('Each hostel assignment must be an object.')
        kind = value.get('kind')
        if kind == 'campus':
            slug = value.get('slug')
            if not isinstance(slug, str) or slug not in HOSTELS_BY_SLUG:
                raise ValueError('Choose a valid campus hostel.')
            if OwnerHostel.objects.filter(legacy_hostel_slug=slug).exists():
                raise ValueError('This campus hostel is imported; assign its owner-managed listing.')
            key = ('campus', slug)
            assignment = CaretakerHostelAssignment(campus_hostel_slug=slug)
        elif kind == 'managed':
            hostel_id = value.get('id')
            if isinstance(hostel_id, bool):
                raise ValueError('Choose a valid owner-managed hostel.')
            try:
                hostel_id = int(hostel_id)
            except (TypeError, ValueError):
                raise ValueError('Choose a valid owner-managed hostel.') from None
            hostel = OwnerHostel.objects.filter(pk=hostel_id, status='approved').first()
            if hostel is None:
                raise ValueError('Choose an approved owner-managed hostel.')
            key = ('managed', hostel.pk)
            assignment = CaretakerHostelAssignment(owner_hostel=hostel)
        else:
            raise ValueError('Choose a valid hostel type.')
        if key in seen:
            raise ValueError('A hostel can only be assigned once to a caretaker.')
        seen.add(key)
        assignments.append(assignment)
    return assignments


def _replace_caretaker_assignments(caretaker, values):
    assignments = _parse_caretaker_assignments(values)
    CaretakerHostelAssignment.objects.filter(caretaker=caretaker).delete()
    CaretakerHostelAssignment.objects.bulk_create(
        CaretakerHostelAssignment(caretaker=caretaker, owner_hostel=item.owner_hostel,
                                  campus_hostel_slug=item.campus_hostel_slug)
        for item in assignments
    )


def _caretaker_assignment_payload(caretaker):
    assignments = CaretakerHostelAssignment.objects.filter(
        caretaker=caretaker,
    ).select_related('owner_hostel')
    return [
        {
            'kind': 'managed',
            'id': assignment.owner_hostel_id,
            'name': assignment.owner_hostel.name,
        }
        if assignment.owner_hostel_id
        else {
            'kind': 'campus',
            'slug': assignment.campus_hostel_slug,
            'name': HOSTELS_BY_SLUG[assignment.campus_hostel_slug]['name'],
        }
        for assignment in assignments
    ]


@require_POST
def submit_contact_message(request):
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)

    name = payload.get('name')
    email = payload.get('email')
    subject = payload.get('subject')
    message = payload.get('message')
    if not all(isinstance(value, str) and value.strip() for value in (name, email, subject, message)):
        return JsonResponse(
            {'error': 'Name, email, subject, and message are required.'},
            status=400,
        )

    name, email, subject, message = (
        name.strip(),
        email.strip().lower(),
        subject.strip(),
        message.strip(),
    )
    try:
        validate_email(email)
    except ValidationError:
        return JsonResponse({'error': 'Enter a valid email address.'}, status=400)
    if len(name) > 120 or len(subject) > 180 or len(message) > 10000:
        return JsonResponse(
            {'error': 'Name, subject, or message exceeds the allowed length.'},
            status=400,
        )

    ContactMessage.objects.create(
        name=name,
        email=email,
        subject=subject,
        message=message,
    )
    _record_activity(
        request.user if request.user.is_authenticated else None,
        'contact_message_submitted',
        f'A contact message was submitted: {subject}.',
    )
    return JsonResponse(
        {'message': 'Your message has been received by the Student Housing Office.'},
        status=201,
    )


@require_POST
def subscribe_newsletter(request):
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)

    email = payload.get('email')
    if not isinstance(email, str) or not email.strip():
        return JsonResponse({'error': 'Email address is required.'}, status=400)
    email = email.strip().lower()
    try:
        validate_email(email)
    except ValidationError:
        return JsonResponse({'error': 'Enter a valid email address.'}, status=400)

    _, created = NewsletterSubscription.objects.get_or_create(email=email)
    return JsonResponse(
        {
            'message': (
                'You are subscribed to university updates.'
                if created
                else 'This email is already subscribed.'
            )
        },
        status=201 if created else 200,
    )


def _auth_required():
    return JsonResponse({'error': 'Log in to continue.'}, status=401)


@require_GET
@ensure_csrf_cookie
def auth_session(request):
    user = request.user
    return JsonResponse(
        {'user': _user_payload(user) if user.is_authenticated else None}
    )


def _validate_student_verification_document(upload):
    if upload is None:
        return 'Upload a student ID or school registration confirmation email.'
    if upload.size > 5 * 1024 * 1024:
        return 'The verification document must be 5 MB or smaller.'

    extension = upload.name.rsplit('.', 1)[-1].lower() if '.' in upload.name else ''
    header = upload.read(8)
    upload.seek(0)
    valid_document = (
        extension == 'pdf' and header.startswith(b'%PDF-')
    ) or (
        extension == 'png' and header.startswith(b'\x89PNG\r\n\x1a\n')
    ) or (
        extension in ('jpg', 'jpeg') and header.startswith(b'\xff\xd8\xff')
    )
    if not valid_document:
        return 'Upload a valid PDF, PNG, or JPEG verification document.'
    return ''


def _register_user(request):
    payload = (
        request.POST.dict()
        if request.content_type.startswith('multipart/form-data')
        else _read_json_object(request)
    )
    if payload is None:
        return JsonResponse({'error': 'Submit the registration form with student details.'}, status=400)

    username = payload.get('username')
    email = payload.get('email')
    password = payload.get('password')
    full_name = payload.get('full_name')
    registration_number = payload.get('registration_number')
    university = payload.get('university')
    course = payload.get('course')
    year_of_study = payload.get('year_of_study')
    phone_number = payload.get('phone_number')
    gender = payload.get('gender', '')
    verification_method = payload.get('student_verification_method') or 'student_id'
    verification_document = request.FILES.get('student_verification_document')
    if not all(
        isinstance(value, str) and value.strip()
        for value in (
            username,
            email,
            password,
            full_name,
            registration_number,
            university,
            course,
            year_of_study,
            phone_number,
        )
    ):
        return JsonResponse(
            {'error': 'Complete all required student and account fields.'},
            status=400,
        )

    username = username.strip()
    email = email.strip().lower()
    full_name = full_name.strip()
    registration_number = registration_number.strip().upper()
    university = university.strip()
    course = course.strip()
    phone_number = re.sub(r'[\s()-]', '', phone_number.strip())
    gender = gender.strip().lower()
    try:
        year_of_study = int(year_of_study)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Enter a valid year of study.'}, status=400)

    if (
        len(full_name) > 180
        or len(registration_number) > 80
        or len(university) > 180
        or len(course) > 180
    ):
        return JsonResponse({'error': 'One or more student details exceed the allowed length.'}, status=400)
    if not 1 <= year_of_study <= 10:
        return JsonResponse({'error': 'Year of study must be between 1 and 10.'}, status=400)
    if not re.fullmatch(r'\+?\d{8,15}', phone_number):
        return JsonResponse({'error': 'Enter a valid phone number.'}, status=400)
    if gender and gender not in dict(UserProfile.GENDER_CHOICES):
        return JsonResponse({'error': 'Choose a valid gender option or leave it blank.'}, status=400)
    if verification_method not in dict(UserProfile.STUDENT_VERIFICATION_METHOD_CHOICES):
        return JsonResponse({'error': 'Choose a valid student verification document type.'}, status=400)
    if verification_document:
        upload_error = _validate_student_verification_document(verification_document)
        if upload_error:
            return JsonResponse({'error': upload_error}, status=400)

    User = get_user_model()
    if User.objects.filter(username=username).exists():
        return JsonResponse({'error': 'That username is already in use.'}, status=409)
    try:
        User._meta.get_field('username').clean(username, None)
        validate_email(email)
    except ValidationError:
        return JsonResponse(
            {'error': 'Enter a valid username and email address.'},
            status=400,
        )
    if UserProfile.objects.filter(
        university__iexact=university,
        registration_number__iexact=registration_number,
    ).exists():
        return JsonResponse(
            {'error': 'That registration number is already registered for this university.'},
            status=409,
        )

    candidate = User(username=username, email=email)
    try:
        validate_password(password, user=candidate)
    except ValidationError as error:
        return JsonResponse({'error': ' '.join(error.messages)}, status=400)

    try:
        with transaction.atomic():
            user = User.objects.create_user(
                username=username,
                email=email,
                password=password,
            )
            UserProfile.objects.create(
                user=user,
                role='student',
                full_name=full_name,
                registration_number=registration_number,
                university=university,
                course=course,
                year_of_study=year_of_study,
                phone_number=phone_number,
                gender=gender,
                student_verification_document=verification_document,
                student_verification_method=verification_method,
                student_verification_status='pending',
            )
            _record_activity(
                user,
                'account_registered',
                f'{username} registered a student account awaiting verification.',
            )
    except IntegrityError:
        return JsonResponse(
            {'error': 'That username or university registration number is already in use.'},
            status=409,
        )

    return JsonResponse(
        {
            'message': (
                'Your student account is registered. Log in with your username and password, '
                'then submit your student verification proof for administrator review. '
                'Bookings become available after approval.'
            ),
            'role': 'student',
            'student_verification_status': 'pending',
        },
        status=201,
    )


@require_POST
def register(request):
    return _register_user(request)


@require_POST
def student_verification_resubmit(request):
    if not request.user.is_authenticated:
        return _auth_required()
    profile = get_object_or_404(
        UserProfile,
        user=request.user,
        role='student',
    )
    is_initial_submission = (
        profile.student_verification_status == 'pending'
        and not profile.student_verification_document
    )
    if profile.student_verification_status != 'rejected' and not is_initial_submission:
        return JsonResponse(
            {'error': 'Your student verification application cannot be updated at this time.'},
            status=409,
        )

    verification_method = request.POST.get('student_verification_method')
    if verification_method not in dict(UserProfile.STUDENT_VERIFICATION_METHOD_CHOICES):
        return JsonResponse({'error': 'Choose a valid student verification document type.'}, status=400)
    upload = request.FILES.get('student_verification_document')
    upload_error = _validate_student_verification_document(upload)
    if upload_error:
        return JsonResponse({'error': upload_error}, status=400)

    previous_name = profile.student_verification_document.name
    profile.student_verification_document = upload
    profile.student_verification_method = verification_method
    profile.student_verification_status = 'pending'
    profile.student_verification_note = ''
    profile.student_verification_reviewed_at = None
    profile.save(update_fields=(
        'student_verification_document',
        'student_verification_method',
        'student_verification_status',
        'student_verification_note',
        'student_verification_reviewed_at',
    ))
    if previous_name:
        profile.student_verification_document.storage.delete(previous_name)
    activity_type = (
        'student_verification_submitted'
        if is_initial_submission
        else 'student_verification_resubmitted'
    )
    activity_description = (
        f'{request.user.get_username()} submitted student verification documents.'
        if is_initial_submission
        else f'{request.user.get_username()} resubmitted student verification documents.'
    )
    _record_activity(request.user, activity_type, activity_description)
    return JsonResponse({
        'message': (
            'Your verification document was submitted for administrator review.'
            if is_initial_submission
            else 'Your updated verification document was submitted for administrator review.'
        ),
        'student_verification_status': 'pending',
    })


@require_POST
def log_in(request):
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)

    username = payload.get('username')
    password = payload.get('password')
    account_type = payload.get('account_type', 'student')
    if account_type not in (
        'student',
        'hostel_owner',
        'system_admin',
        'caretaker',
        'finance_officer',
    ):
        return JsonResponse({'error': 'Choose a valid account type.'}, status=400)
    if not all(
        isinstance(value, str) and value
        for value in (username, password)
    ):
        return JsonResponse({'error': 'Username and password are required.'}, status=400)

    user = authenticate(request, username=username, password=password)
    if user is None:
        return JsonResponse({'error': 'Username or password is incorrect.'}, status=401)
    if _user_role(user) != account_type:
        return JsonResponse(
            {
                'error': (
                    'Use the system administrator login page for this account.'
                    if _user_role(user) == 'system_admin'
                    else 'Use the hostel owner login page for this account.'
                    if _user_role(user) == 'hostel_owner'
                    else 'Use the hostel caretaker login page for this account.'
                    if _user_role(user) == 'caretaker'
                    else 'Use the finance officer login page for this account.'
                    if _user_role(user) == 'finance_officer'
                    else 'This is not an account of the selected type.'
                ),
            },
            status=403,
        )

    login(request, user)
    _record_activity(user, 'login', f'{user.get_username()} signed in.')
    return JsonResponse({'user': _user_payload(user)})


@require_POST
def log_out(request):
    if not request.user.is_authenticated:
        return _auth_required()
    logout(request)
    return JsonResponse({'user': None})


def _owner_hostels_for(user):
    if UserProfile.objects.filter(
        user=user,
        role='hostel_owner',
        is_seeded_owner=True,
    ).exists():
        return OwnerHostel.objects.all()
    return OwnerHostel.objects.filter(owner=user)


def _owner_bookings_for(user):
    return OwnerBooking.objects.filter(
        bed__room__building__hostel__in=_owner_hostels_for(user),
    )


def _net_rent_payments(payments, payment_type='rent'):
    return sum(
        (
            payment.amount - sum(
                (
                    refund.amount
                    for refund in payment.refunds.all()
                    if refund.status == 'processed'
                ),
                Decimal('0.00'),
            )
            for payment in payments
            if payment.payment_type == payment_type
        ),
        Decimal('0.00'),
    )


def _owner_net_rent_paid(booking):
    return _net_rent_payments(booking.rent_payments.all())


def _owner_booking_payload(booking):
    hostel = booking.bed.room.building.hostel
    payments = list(booking.rent_payments.all())
    rent_paid = _net_rent_payments(payments, 'rent')
    deposit_paid = _net_rent_payments(payments, 'deposit')
    rent_due = booking.rent_due_amount or hostel.rent_amount
    deposit_due = booking.deposit_due_amount
    today = timezone.localdate()
    move_in_date = booking.move_in_date or booking.check_in
    return {
        'id': booking.pk,
        'student': booking.student.get_username(),
        'student_email': booking.student.email,
        'hostel_id': hostel.pk,
        'hostel_name': hostel.name,
        'building': booking.bed.room.building.name,
        'room': booking.bed.room.code,
        'bed': booking.bed.code,
        'check_in': booking.check_in.isoformat(),
        'check_out': booking.check_out.isoformat(),
        'move_in_date': (
            booking.move_in_date.isoformat()
            if booking.move_in_date else None
        ),
        'is_occupying': bool(
            booking.arrival_confirmed_at
            and not booking.departure_recorded_at
            and move_in_date <= today < booking.check_out
        ),
        'arrival_confirmed_at': (
            booking.arrival_confirmed_at.isoformat()
            if booking.arrival_confirmed_at else None
        ),
        'student_check_in_requested_at': (
            booking.student_check_in_requested_at.isoformat()
            if booking.student_check_in_requested_at else None
        ),
        'departure_recorded_at': (
            booking.departure_recorded_at.isoformat()
            if booking.departure_recorded_at else None
        ),
        'accommodation_period_months': booking.accommodation_period_months,
        'emergency_contact_name': booking.emergency_contact_name,
        'emergency_contact_phone': booking.emergency_contact_phone,
        'special_requests': booking.special_requests,
        'hold_expires_at': (
            booking.hold_expires_at.isoformat()
            if booking.hold_expires_at else None
        ),
        'status': booking.status,
        'accommodation_status_label': (
            'Checked Out' if booking.departure_recorded_at
            else booking.get_status_display()
        ),
        'owner_note': booking.owner_note,
        'rent_due': str(rent_due),
        'rent_paid': str(rent_paid),
        'rent_balance': str(max(rent_due - rent_paid, Decimal('0.00'))),
        'deposit_due': str(deposit_due),
        'deposit_paid': str(deposit_paid),
        'deposit_balance': str(max(deposit_due - deposit_paid, Decimal('0.00'))),
        'initial_amount': str(booking.initial_amount),
        'amount_paid': str(rent_paid + deposit_paid),
        'created_at': booking.created_at.isoformat(),
        'payments': [
            {
                'amount': str(payment.amount),
                'payment_type': payment.payment_type,
                'refunded_amount': str(sum(
                    (
                        refund.amount
                        for refund in payment.refunds.all()
                        if refund.status == 'processed'
                    ),
                    Decimal('0.00'),
                )),
                'method': payment.method,
                'reference': payment.reference,
                'paid_at': payment.paid_at.isoformat(),
                'finance_verified_at': (
                    payment.finance_verified_at.isoformat()
                    if payment.finance_verified_at else ''
                ),
                'finance_verified_by': (
                    payment.finance_verified_by.get_username()
                    if payment.finance_verified_by else ''
                ),
            }
            for payment in payments
        ],
    }


def _sync_legacy_booking_status(booking):
    if not booking.legacy_booking_id:
        return
    legacy_booking = booking.legacy_booking
    legacy_status = {
        'approved': 'confirmed',
        'pending': 'pending_payment',
        'expired': 'cancelled',
        'rejected': 'cancelled',
        'cancelled': 'cancelled',
    }.get(booking.status)
    if legacy_status and legacy_booking.status != legacy_status:
        legacy_booking.status = legacy_status
        legacy_booking.save(update_fields=('status',))


def _checkout_balance(booking, items):
    payments = list(booking.rent_payments.all())
    rent_paid = _net_rent_payments(payments, 'rent')
    deposit_paid = max(_net_rent_payments(payments, 'deposit'), Decimal('0.00'))
    rent_due = booking.rent_due_amount or booking.bed.room.building.hostel.rent_amount
    rent_balance = max(rent_due - rent_paid, Decimal('0.00'))
    other_charges = sum(
        (
            item['amount'] if isinstance(item, dict) else item.amount
            for item in items
            if (item['kind'] if isinstance(item, dict) else item.kind) == 'charge'
        ),
        Decimal('0.00'),
    )
    deposit_deductions = sum(
        (
            item['amount'] if isinstance(item, dict) else item.amount
            for item in items
            if (item['kind'] if isinstance(item, dict) else item.kind) == 'deduction'
        ),
        Decimal('0.00'),
    )
    settlement_due = rent_balance + other_charges + deposit_deductions - deposit_paid
    direction = (
        'student_pays' if settlement_due > 0
        else 'student_refund' if settlement_due < 0
        else 'settled'
    )
    return {
        'outstanding_rent': rent_balance,
        'other_charges': other_charges,
        'deposit_deductions': deposit_deductions,
        'deposit_paid': deposit_paid,
        'settlement_due': settlement_due,
        'settlement_direction': direction,
    }


def _checkout_payload(checkout):
    booking = checkout.booking
    return {
        'id': checkout.pk,
        'booking_id': booking.pk,
        'student': booking.student.get_username(),
        'hostel': booking.bed.room.building.hostel.name,
        'building': booking.bed.room.building.name,
        'room': booking.bed.room.code,
        'bed': booking.bed.code,
        'check_in': booking.check_in.isoformat(),
        'check_out': booking.check_out.isoformat(),
        'status': checkout.status,
        'student_decision': checkout.student_decision,
        'student_response': checkout.student_response,
        'inspection_notes': checkout.inspection_notes,
        'outstanding_rent': str(checkout.outstanding_rent),
        'other_charges': str(checkout.other_charges),
        'deposit_deductions': str(checkout.deposit_deductions),
        'deposit_paid': str(checkout.deposit_paid),
        'settlement_due': str(checkout.settlement_due),
        'settlement_direction': checkout.settlement_direction,
        'settlement_amount': str(checkout.settlement_amount),
        'settlement_method': checkout.settlement_method,
        'settlement_reference': checkout.settlement_reference,
        'items': [{
            'kind': item.kind,
            'reason': item.reason,
            'amount': str(item.amount),
        } for item in checkout.items.all()],
        'requested_at': checkout.requested_at.isoformat(),
        'reviewed_at': checkout.reviewed_at.isoformat() if checkout.reviewed_at else None,
        'finalized_at': checkout.finalized_at.isoformat() if checkout.finalized_at else None,
    }


def _checkout_reviewer_queryset(user):
    queryset = CheckoutRequest.objects.select_related(
        'booking__student',
        'booking__bed__room__building__hostel',
    ).prefetch_related('items', 'booking__rent_payments__refunds')
    role = _user_role(user)
    if role == 'hostel_owner':
        return queryset.filter(
            booking__bed__room__building__hostel__in=_owner_hostels_for(user),
        )
    if role == 'caretaker':
        hostel_ids = CaretakerHostelAssignment.objects.filter(
            caretaker=user,
            owner_hostel__isnull=False,
        ).values_list('owner_hostel_id', flat=True)
        return queryset.filter(
            booking__bed__room__building__hostel_id__in=hostel_ids,
        )
    return None


@require_POST
def student_request_checkout(request, booking_id):
    student_error = _student_required(request)
    if student_error:
        return student_error
    with transaction.atomic():
        booking = get_object_or_404(
            OwnerBooking.objects.select_for_update(),
            pk=booking_id,
            student=request.user,
        )
        if booking.status != 'approved' or not booking.arrival_confirmed_at:
            return JsonResponse({
                'error': 'Checkout can only be requested for an approved stay after check-in.',
            }, status=409)
        if booking.departure_recorded_at:
            return JsonResponse({'error': 'This booking has already been checked out.'}, status=409)
        if CheckoutRequest.objects.filter(booking=booking).exists():
            return JsonResponse({'error': 'A checkout request already exists for this booking.'}, status=409)
        checkout = CheckoutRequest.objects.create(booking=booking)
    return JsonResponse({'checkout': _checkout_payload(checkout)}, status=201)


@require_POST
def student_checkout_response(request, checkout_id):
    student_error = _student_required(request)
    if student_error:
        return student_error
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Send a valid JSON object.'}, status=400)
    decision = payload.get('decision')
    response_text = payload.get('response', '')
    if decision not in ('accepted', 'disputed'):
        return JsonResponse({'error': 'Choose accept or dispute.'}, status=400)
    if not isinstance(response_text, str) or len(response_text) > 2000:
        return JsonResponse({'error': 'The response must be 2,000 characters or fewer.'}, status=400)
    if decision == 'disputed' and len(response_text.strip()) < 5:
        return JsonResponse({'error': 'Explain the reason for disputing the settlement.'}, status=400)

    with transaction.atomic():
        checkout = get_object_or_404(
            CheckoutRequest.objects.select_for_update().select_related('booking'),
            pk=checkout_id,
            booking__student=request.user,
        )
        if checkout.status != 'awaiting_student':
            return JsonResponse({'error': 'This checkout is not awaiting your response.'}, status=409)
        checkout.student_decision = decision
        if decision == 'disputed':
            checkout.student_response = response_text.strip()
        checkout.student_responded_at = timezone.now()
        if decision == 'disputed':
            checkout.status = 'disputed'
        checkout.save(update_fields=(
            'student_decision',
            'student_response',
            'student_responded_at',
            'status',
        ))
    return JsonResponse({'checkout': _checkout_payload(checkout)})


@require_POST
def initiate_owner_booking_payment(request, booking_id):
    student_error = _student_required(request)
    if student_error:
        return student_error
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)
    try:
        phone_number = normalize_phone_number(payload.get('phone_number'))
    except ValueError as error:
        return JsonResponse({'error': str(error)}, status=400)

    with transaction.atomic():
        booking = get_object_or_404(
            OwnerBooking.objects.select_for_update().select_related(
                'bed__room__building__hostel',
            ),
            pk=booking_id,
            student=request.user,
        )
        if booking.status != 'approved':
            return JsonResponse({'error': 'The hostel must approve this booking before payment.'}, status=409)
        if booking.departure_recorded_at:
            return JsonResponse({'error': 'Payment cannot be made after checkout is finalized.'}, status=409)
        rent_payments = OwnerRentPayment.objects.filter(
            booking=booking,
        ).prefetch_related('refunds')
        rent_paid = _net_rent_payments(rent_payments, 'rent')
        deposit_paid = _net_rent_payments(rent_payments, 'deposit')
        balance = max(
            booking.initial_amount - rent_paid - deposit_paid,
            Decimal('0.00'),
        )
        if balance <= 0:
            return JsonResponse({'error': 'The initial booking amount has already been paid.'}, status=409)

        pending_payment = OwnerMpesaPayment.objects.select_for_update().filter(
            booking=booking,
            status='pending',
        ).first()
        if pending_payment:
            return JsonResponse({
                'payment_status': pending_payment.status,
                'amount': pending_payment.amount,
                'message': 'An M-Pesa payment request is already pending for this booking.',
            }, status=202)

        amount = int(balance.to_integral_value(rounding=ROUND_UP))
        if amount <= 0 or amount > 99999999:
            return JsonResponse({'error': 'The remaining payment is outside the supported M-Pesa amount.'}, status=400)
        payment = OwnerMpesaPayment.objects.create(
            booking=booking,
            amount=amount,
            phone_number=phone_number,
        )

    try:
        request_details = initiate_stk_push(
            phone_number=phone_number,
            amount=payment.amount,
            booking_id=booking.pk,
        )
    except DarajaError as error:
        payment.status = 'failed'
        payment.result_description = str(error)[:500]
        payment.save(update_fields=('status', 'result_description', 'updated_at'))
        logger.warning(
            'M-Pesa payment initiation failed for managed booking %s: %s',
            booking.pk,
            error,
        )
        return JsonResponse({'error': str(error)}, status=503)

    payment.checkout_request_id = request_details['checkout_request_id']
    payment.merchant_request_id = request_details['merchant_request_id']
    payment.save(update_fields=(
        'checkout_request_id',
        'merchant_request_id',
        'updated_at',
    ))
    return JsonResponse({
        'payment_status': payment.status,
        'amount': payment.amount,
        'message': 'An M-Pesa prompt was sent to your phone. Enter your PIN to complete payment.',
    }, status=202)


@require_POST
def student_profile_update(request):
    student_error = _student_required(request)
    if student_error:
        return student_error
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Send a valid JSON object.'}, status=400)

    full_name = payload.get('full_name')
    phone_number = payload.get('phone_number')
    course = payload.get('course')
    year_of_study = payload.get('year_of_study')
    if any(not isinstance(value, str) for value in (full_name, phone_number, course)):
        return JsonResponse({'error': 'Enter a name, phone number, and course.'}, status=400)
    full_name = full_name.strip()
    phone_number = re.sub(r'[\s()-]', '', phone_number.strip())
    course = course.strip()
    if not full_name or len(full_name) > 180 or len(course) > 180:
        return JsonResponse({'error': 'Name and course must be within the allowed lengths.'}, status=400)
    if phone_number and not re.fullmatch(r'\+?\d{8,15}', phone_number):
        return JsonResponse({'error': 'Enter a valid phone number or leave it blank.'}, status=400)
    if year_of_study in ('', None):
        year_of_study = None
    else:
        if isinstance(year_of_study, bool):
            return JsonResponse({'error': 'Enter a valid year of study.'}, status=400)
        try:
            year_of_study = int(year_of_study)
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Enter a valid year of study.'}, status=400)
        if not 1 <= year_of_study <= 10:
            return JsonResponse({'error': 'Year of study must be between 1 and 10.'}, status=400)

    profile, _ = UserProfile.objects.get_or_create(
        user=request.user,
        defaults={'role': 'student'},
    )
    profile.full_name = full_name
    profile.phone_number = phone_number
    profile.course = course
    profile.year_of_study = year_of_study
    profile.save(update_fields=(
        'full_name',
        'phone_number',
        'course',
        'year_of_study',
    ))
    return JsonResponse({
        'profile': {
            'full_name': profile.full_name,
            'phone_number': profile.phone_number,
            'course': profile.course,
            'year_of_study': profile.year_of_study,
        },
    })


@require_GET
def checkout_requests(request):
    if not request.user.is_authenticated:
        return _auth_required()
    queryset = _checkout_reviewer_queryset(request.user)
    if queryset is None:
        return JsonResponse({'error': 'A hostel owner or assigned caretaker account is required.'}, status=403)
    return JsonResponse({
        'checkouts': [_checkout_payload(checkout) for checkout in queryset],
    })


@require_POST
def review_checkout_request(request, checkout_id):
    if not request.user.is_authenticated:
        return _auth_required()
    queryset = _checkout_reviewer_queryset(request.user)
    if queryset is None:
        return JsonResponse({'error': 'A hostel owner or assigned caretaker account is required.'}, status=403)
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Send a valid JSON object.'}, status=400)
    notes = payload.get('inspection_notes')
    items = payload.get('items')
    if not isinstance(notes, str) or not notes.strip() or len(notes) > 5000:
        return JsonResponse({'error': 'Enter inspection notes (up to 5,000 characters).'}, status=400)
    if not isinstance(items, list) or len(items) > 30:
        return JsonResponse({'error': 'Provide up to 30 itemized charges or deductions.'}, status=400)

    validated_items = []
    max_amount = Decimal('100000000')
    for item in items:
        if not isinstance(item, dict):
            return JsonResponse({'error': 'Each settlement item must be an object.'}, status=400)
        kind = item.get('kind')
        reason = item.get('reason')
        try:
            amount = Decimal(str(item.get('amount')))
        except (InvalidOperation, TypeError, ValueError):
            return JsonResponse({'error': 'Each item needs a valid amount.'}, status=400)
        if (
            kind not in ('charge', 'deduction')
            or not isinstance(reason, str)
            or not reason.strip()
            or len(reason) > 300
            or not amount.is_finite()
            or amount <= 0
            or amount >= Decimal('100000000')
            or amount.as_tuple().exponent < -2
        ):
            return JsonResponse({
                'error': 'Items need a valid type, reason, and positive amount with at most two decimals.',
            }, status=400)
        validated_items.append({
            'kind': kind,
            'reason': reason.strip(),
            'amount': amount,
        })

    with transaction.atomic():
        checkout = get_object_or_404(
            queryset.select_for_update(),
            pk=checkout_id,
        )
        if checkout.status not in ('submitted', 'disputed'):
            return JsonResponse({'error': 'This checkout cannot be reviewed in its current state.'}, status=409)
        if checkout.booking.departure_recorded_at:
            return JsonResponse({'error': 'This booking has already been checked out.'}, status=409)
        balance = _checkout_balance(checkout.booking, validated_items)
        if any(
            abs(value) >= max_amount
            for value in balance.values()
            if isinstance(value, Decimal)
        ):
            return JsonResponse({'error': 'The checkout settlement exceeds the supported amount.'}, status=400)
        if balance['deposit_deductions'] > balance['deposit_paid']:
            return JsonResponse({
                'error': 'Deposit deductions cannot exceed the deposit paid. Record any excess as a separate charge.',
            }, status=400)
        checkout.items.all().delete()
        CheckoutLineItem.objects.bulk_create([
            CheckoutLineItem(checkout_request=checkout, **item)
            for item in validated_items
        ])
        checkout.inspection_notes = notes.strip()
        checkout.reviewed_at = timezone.now()
        checkout.reviewed_by = request.user
        checkout.student_decision = 'pending'
        checkout.status = 'awaiting_student'
        for field, value in balance.items():
            setattr(checkout, field, value)
        checkout.save(update_fields=(
            'inspection_notes',
            'reviewed_at',
            'reviewed_by',
            'student_decision',
            'status',
            'outstanding_rent',
            'other_charges',
            'deposit_deductions',
            'deposit_paid',
            'settlement_due',
            'settlement_direction',
        ))
        checkout = CheckoutRequest.objects.select_related(
            'booking__student',
            'booking__bed__room__building__hostel',
        ).prefetch_related('items').get(pk=checkout.pk)
    return JsonResponse({'checkout': _checkout_payload(checkout)})


@require_POST
def finalize_checkout(request, checkout_id):
    if not request.user.is_authenticated:
        return _auth_required()
    queryset = _checkout_reviewer_queryset(request.user)
    if queryset is None:
        return JsonResponse({'error': 'A hostel owner or assigned caretaker account is required.'}, status=403)
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Send a valid JSON object.'}, status=400)
    if payload.get('bed_prepared') is not True:
        return JsonResponse({'error': 'Confirm the room and bed have been inspected and prepared.'}, status=400)

    with transaction.atomic():
        checkout = get_object_or_404(
            queryset.select_for_update(),
            pk=checkout_id,
        )
        booking = OwnerBooking.objects.select_for_update().select_related('bed').get(
            pk=checkout.booking_id,
        )
        if checkout.status != 'awaiting_student' or checkout.student_decision != 'accepted':
            return JsonResponse({
                'error': 'The student must accept the itemized settlement before checkout can be finalized.',
            }, status=409)
        if booking.departure_recorded_at:
            return JsonResponse({'error': 'This booking has already been checked out.'}, status=409)
        if OwnerMpesaPayment.objects.filter(booking=booking, status='pending').exists():
            return JsonResponse({
                'error': 'Wait for the pending M-Pesa payment to finish before finalizing checkout.',
            }, status=409)
        current_balance = _checkout_balance(booking, checkout.items.all())
        if current_balance['settlement_due'] != checkout.settlement_due:
            return JsonResponse({
                'error': 'The payment balance changed after review. Review the checkout again before finalizing.',
            }, status=409)

        expected_amount = abs(checkout.settlement_due)
        try:
            settled_amount = Decimal(str(payload.get('settlement_amount', '0')))
        except (InvalidOperation, TypeError, ValueError):
            return JsonResponse({'error': 'Enter the amount settled.'}, status=400)
        method = payload.get('settlement_method', '')
        reference = payload.get('settlement_reference', '')
        if (
            not settled_amount.is_finite()
            or settled_amount != expected_amount
            or (settled_amount.as_tuple().exponent < -2)
        ):
            return JsonResponse({
                'error': f'Record the exact final settlement amount of KES {expected_amount:.2f}.',
            }, status=400)
        if expected_amount > 0 and method not in ('mpesa', 'cash', 'bank', 'other'):
            return JsonResponse({'error': 'Choose the offline settlement method.'}, status=400)
        if not isinstance(reference, str) or len(reference) > 120:
            return JsonResponse({'error': 'The settlement reference must be 120 characters or fewer.'}, status=400)

        now = timezone.now()
        checkout.settlement_amount = settled_amount
        checkout.settlement_method = method if expected_amount else ''
        checkout.settlement_reference = reference.strip()
        checkout.settlement_recorded_at = now
        checkout.settlement_recorded_by = request.user
        checkout.bed_prepared_at = now
        checkout.bed_prepared_by = request.user
        checkout.finalized_at = now
        checkout.status = 'finalized'
        checkout.save(update_fields=(
            'settlement_amount',
            'settlement_method',
            'settlement_reference',
            'settlement_recorded_at',
            'settlement_recorded_by',
            'bed_prepared_at',
            'bed_prepared_by',
            'finalized_at',
            'status',
        ))
        booking.departure_recorded_at = now
        booking.departure_recorded_by = request.user
        booking.save(update_fields=('departure_recorded_at', 'departure_recorded_by'))
        booking.bed.is_available = True
        booking.bed.save(update_fields=('is_available',))
        _record_activity(
            request.user,
            'checkout_finalized',
            f'{request.user.get_username()} finalized checkout for booking {booking.pk}.',
        )
    return JsonResponse({'checkout': _checkout_payload(checkout)})


@require_POST
def student_check_in_request(request, booking_type, booking_id):
    student_error = _student_required(request)
    if student_error:
        return student_error

    if booking_type not in ('campus', 'managed'):
        return JsonResponse({'error': 'Choose a valid booking type.'}, status=400)

    if booking_type == 'campus':
        booking = get_object_or_404(
            Booking.objects.filter(
                user=request.user,
                status='confirmed',
                departure_recorded_at__isnull=True,
            ),
            pk=booking_id,
        )
    else:
        booking = get_object_or_404(
            OwnerBooking.objects.filter(
                student=request.user,
                status='approved',
                departure_recorded_at__isnull=True,
            ),
            pk=booking_id,
        )

    today = timezone.localdate()
    if today < booking.check_in or today >= booking.check_out:
        return JsonResponse({
            'error': 'Check-in requests can only be submitted during the booked stay.',
        }, status=409)
    if booking.arrival_confirmed_at:
        return JsonResponse({'error': 'Your check-in has already been verified.'}, status=409)

    if not booking.student_check_in_requested_at:
        booking.student_check_in_requested_at = timezone.now()
        booking.save(update_fields=('student_check_in_requested_at',))
    _record_activity(
        request.user,
        'student_check_in_requested',
        f'{request.user.get_username()} requested check-in verification for '
        f'{booking_type} booking {booking.pk}.',
    )
    return JsonResponse({
        'student_check_in_requested_at': booking.student_check_in_requested_at.isoformat(),
    })


@require_GET
def student_dashboard(request):
    student_error = _student_required(request)
    if student_error:
        return student_error

    _expire_pending_owner_bookings()
    campus_bookings = Booking.objects.filter(
        user=request.user,
        status='pending_payment',
    )
    for booking in campus_bookings:
        _expire_booking_if_needed(booking)

    managed_bookings = OwnerBooking.objects.filter(
        student=request.user,
    ).select_related(
        'bed__room__building__hostel',
        'checkout_request',
    ).prefetch_related(
        'rent_payments__refunds',
        'mpesa_payments',
        'checkout_request__items',
    )
    managed_legacy_ids = managed_bookings.exclude(
        legacy_booking_id__isnull=True,
    ).values_list('legacy_booking_id', flat=True)
    campus_bookings = Booking.objects.filter(
        user=request.user,
    ).exclude(pk__in=managed_legacy_ids).select_related('room', 'bed')
    campus_payments = {
        payment.booking_id: payment
        for payment in Payment.objects.filter(booking__user=request.user)
    }
    managed_payment_attempts = {}
    for payment_attempt in OwnerMpesaPayment.objects.filter(
        booking__student=request.user,
    ).order_by('created_at'):
        managed_payment_attempts[payment_attempt.booking_id] = payment_attempt

    applications = []
    for booking in managed_bookings:
        hostel = booking.bed.room.building.hostel
        payments = list(booking.rent_payments.all())
        rent_paid = _net_rent_payments(payments, 'rent')
        deposit_paid = _net_rent_payments(payments, 'deposit')
        payment_balance = max(
            booking.initial_amount - rent_paid - deposit_paid,
            Decimal('0.00'),
        )
        fully_paid = booking.initial_amount > 0 and payment_balance <= 0
        payment_attempt = managed_payment_attempts.get(booking.pk)
        payment_status = (
            'paid' if fully_paid
            else payment_attempt.status if payment_attempt
            else 'recorded' if rent_paid + deposit_paid > 0
            else 'not started'
        )
        applications.append({
            'id': booking.pk,
            'kind': 'managed',
            'hostel_name': hostel.name,
            'building': booking.bed.room.building.name,
            'room': booking.bed.room.code,
            'bed': booking.bed.code,
            'check_in': booking.check_in.isoformat(),
            'check_out': booking.check_out.isoformat(),
            'accommodation_period_months': booking.accommodation_period_months,
            'status': booking.status,
            'status_label': (
                'Checked Out' if booking.departure_recorded_at
                else booking.get_status_display()
            ),
            'payment_status': payment_status,
            'payment_message': (
                payment_attempt.result_description
                if payment_attempt and payment_attempt.status == 'failed'
                else payment_attempt.result_description or 'M-Pesa payment successful.'
                if payment_attempt and payment_attempt.status == 'paid'
                else ''
            ),
            'payment_receipt_url': (
                f'/api/students/managed-mpesa-payments/{payment_attempt.pk}/receipt/'
                if payment_attempt and payment_attempt.status == 'paid'
                else None
            ),
            'arrival_confirmed_at': (
                booking.arrival_confirmed_at.isoformat()
                if booking.arrival_confirmed_at else None
            ),
            'student_check_in_requested_at': (
                booking.student_check_in_requested_at.isoformat()
                if booking.student_check_in_requested_at else None
            ),
            'departure_recorded_at': (
                booking.departure_recorded_at.isoformat()
                if booking.departure_recorded_at else None
            ),
            'amount': str(booking.initial_amount),
            'payment_balance': str(payment_balance),
            'receipt_url': (
                f'/api/students/managed-bookings/{booking.pk}/receipt/'
                if fully_paid else None
            ),
            'rent_due': str(booking.rent_due_amount),
            'rent_paid': str(rent_paid),
            'rent_balance': str(max(booking.rent_due_amount - rent_paid, Decimal('0.00'))),
            'deposit_due': str(booking.deposit_due_amount),
            'deposit_paid': str(deposit_paid),
            'deposit_balance': str(max(booking.deposit_due_amount - deposit_paid, Decimal('0.00'))),
            'hold_expires_at': (
                booking.hold_expires_at.isoformat()
                if booking.hold_expires_at else None
            ),
            'owner_note': booking.owner_note,
            'payments': [{
                'id': payment.pk,
                'amount': str(payment.amount),
                'payment_type': payment.payment_type,
                'reference': payment.reference,
                'method': payment.method,
                'paid_at': payment.paid_at.isoformat(),
                'receipt_url': f'/api/students/managed-payments/{payment.pk}/receipt/',
            } for payment in payments],
            'checkout': (
                _checkout_payload(booking.checkout_request)
                if getattr(booking, 'checkout_request', None)
                else None
            ),
            'created_at': booking.created_at.isoformat(),
        })

    for booking in campus_bookings:
        payment = campus_payments.get(booking.pk)
        amount = (
            payment.amount
            if payment
            else booking.amount_due
            or settings.HOSTEL_SEMESTER_FEES.get(booking.hostel_slug, 0) * booking.guests
        )
        applications.append({
            'id': booking.pk,
            'kind': 'campus',
            'hostel_name': booking.hostel_name,
            'building': '',
            'room': booking.room.code if booking.room else '',
            'bed': booking.bed.code if booking.bed else '',
            'check_in': booking.check_in.isoformat(),
            'check_out': booking.check_out.isoformat(),
            'accommodation_period_months': booking.accommodation_period_months,
            'status': booking.status,
            'status_label': booking.get_status_display(),
            'payment_status': payment.status if payment else 'not started',
            'arrival_confirmed_at': (
                booking.arrival_confirmed_at.isoformat()
                if booking.arrival_confirmed_at else None
            ),
            'student_check_in_requested_at': (
                booking.student_check_in_requested_at.isoformat()
                if booking.student_check_in_requested_at else None
            ),
            'departure_recorded_at': (
                booking.departure_recorded_at.isoformat()
                if booking.departure_recorded_at else None
            ),
            'amount': str(amount),
            'rent_due': str(amount),
            'rent_paid': str(payment.amount if payment and payment.status == 'paid' else 0),
            'rent_balance': str(
                max(amount - payment.amount, 0)
                if payment and payment.status == 'paid'
                else amount
            ),
            'deposit_due': '0.00',
            'deposit_paid': '0.00',
            'deposit_balance': '0.00',
            'hold_expires_at': None,
            'owner_note': '',
            'receipt_url': (
                f'/api/bookings/{booking.pk}/receipt/'
                if payment and payment.status == 'paid'
                else None
            ),
            'payments': [{
                'amount': str(payment.amount),
                'payment_type': 'rent',
                'reference': payment.receipt_number or payment.checkout_request_id or 'Not issued',
                'method': 'M-Pesa',
                'paid_at': payment.paid_at.isoformat() if payment.paid_at else '',
            }] if payment else [],
            'created_at': booking.created_at.isoformat(),
        })

    applications.sort(key=lambda application: application['created_at'], reverse=True)
    profile = UserProfile.objects.filter(user=request.user).first()
    today = timezone.localdate()
    active_campus_hostels = campus_bookings.filter(
        status='confirmed',
        check_out__gte=today,
        departure_recorded_at__isnull=True,
    ).values_list('hostel_slug', flat=True)
    active_managed_hostels = managed_bookings.filter(
        status='approved',
        check_out__gte=today,
        departure_recorded_at__isnull=True,
    ).values_list('bed__room__building__hostel_id', flat=True)
    announcements = CaretakerAnnouncement.objects.filter(
        Q(campus_hostel_slug__in=active_campus_hostels)
        | Q(owner_hostel_id__in=active_managed_hostels),
        published_at__lte=timezone.now(),
    ).filter(
        Q(expires_on__isnull=True) | Q(expires_on__gte=today),
    ).select_related('owner_hostel', 'caretaker').order_by(
        '-published_at',
    )[:30]
    return JsonResponse({
        'profile': {
            'username': request.user.get_username(),
            'email': request.user.email,
            'full_name': profile.full_name if profile else '',
            'phone_number': profile.phone_number if profile else '',
            'university': profile.university if profile else '',
            'course': profile.course if profile else '',
            'year_of_study': profile.year_of_study if profile else None,
            'student_verification_status': (
                profile.student_verification_status if profile else 'approved'
            ),
        },
        'applications': applications,
        'announcements': [{
            'id': announcement.pk,
            'title': announcement.title,
            'message': announcement.message,
            'hostel': announcement.owner_hostel.name if announcement.owner_hostel else HOSTELS_BY_SLUG[
                announcement.campus_hostel_slug
            ]['name'],
            'published_at': announcement.published_at.isoformat(),
            'expires_on': (
                announcement.expires_on.isoformat()
                if announcement.expires_on else None
            ),
            'caretaker': (
                announcement.caretaker.get_username()
                if announcement.caretaker else 'Former caretaker'
            ),
        } for announcement in announcements],
        'complaints': [{
            'id': complaint.pk,
            'subject': complaint.subject,
            'description': complaint.description,
            'status': complaint.status,
            'status_label': complaint.get_status_display(),
            'admin_response': complaint.admin_response,
            'created_at': complaint.created_at.isoformat(),
        } for complaint in Complaint.objects.filter(student=request.user)],
    })


@require_GET
def owner_dashboard(request):
    owner_error = _owner_required(request)
    if owner_error:
        return owner_error

    _expire_pending_owner_bookings()
    hostels = _owner_hostels_for(request.user).prefetch_related(
        'buildings__rooms__beds',
        'photos',
    )
    hostel_payloads = []
    for hostel in hostels:
        hostel_bookings = OwnerBooking.objects.filter(
            bed__room__building__hostel=hostel,
        ).select_related('student', 'bed__room__building__hostel').prefetch_related(
            'rent_payments__refunds'
        )
        active_bookings = hostel_bookings.filter(
            status='approved',
            check_in__lte=timezone.localdate(),
            check_out__gt=timezone.localdate(),
            departure_recorded_at__isnull=True,
        )
        occupied_bed_ids = set(
            active_bookings.filter(
                arrival_confirmed_at__isnull=False,
            ).filter(
                Q(move_in_date__lte=timezone.localdate())
                | Q(move_in_date__isnull=True, check_in__lte=timezone.localdate())
            ).values_list('bed_id', flat=True)
        )
        reserved_bed_ids = set(
            active_bookings.exclude(
                bed_id__in=occupied_bed_ids,
            ).values_list('bed_id', flat=True)
        )
        held_bed_ids = set(
            hostel_bookings.filter(
                status='pending',
                hold_expires_at__gt=timezone.now(),
            ).values_list('bed_id', flat=True)
        ) - occupied_bed_ids - reserved_bed_ids
        buildings = []
        beds = []
        for building in hostel.buildings.all():
            rooms = []
            for room in building.rooms.all():
                room_beds = list(room.beds.all())
                beds.extend(room_beds)
                rooms.append({
                    'id': room.pk,
                    'code': room.code,
                    'beds': [
                        {
                            'id': bed.pk,
                            'code': bed.code,
                            'is_available': bed.is_available
                                and bed.pk not in occupied_bed_ids
                                and bed.pk not in reserved_bed_ids
                                and bed.pk not in held_bed_ids,
                            'status': (
                                'Occupied' if bed.pk in occupied_bed_ids
                                else 'Reserved' if bed.pk in reserved_bed_ids
                                else 'Pending hold' if bed.pk in held_bed_ids
                                else 'Available' if bed.is_available
                                else 'Unavailable'
                            ),
                            'is_held': bed.pk in held_bed_ids,
                        }
                        for bed in room_beds
                    ],
                })
            buildings.append({
                'id': building.pk,
                'name': building.name,
                'rooms': rooms,
            })

        total_beds = len(beds)
        hostel_payloads.append({
            'id': hostel.pk,
            'name': hostel.name,
            'slug': hostel.slug,
            'university': hostel.university,
            'location': hostel.location,
            'description': hostel.description,
            'full_address': hostel.full_address,
            'rent_amount': str(hostel.rent_amount),
            'monthly_rent': (
                str(hostel.monthly_rent)
                if hostel.monthly_rent is not None
                else ''
            ),
            'deposit_amount': str(hostel.deposit_amount),
            'payment_frequency': hostel.payment_frequency,
            'payment_timing': hostel.payment_timing,
            'payment_terms': hostel.payment_terms,
            'distance_to_university_km': (
                str(hostel.distance_to_university_km)
                if hostel.distance_to_university_km is not None
                else ''
            ),
            'facilities': hostel.facilities,
            'deposit_requirements': hostel.deposit_requirements,
            'water_availability': hostel.water_availability,
            'electricity_availability': hostel.electricity_availability,
            'internet_availability': hostel.internet_availability,
            'security_arrangements': hostel.security_arrangements,
            'laundry_facilities': hostel.laundry_facilities,
            'kitchen_facilities': hostel.kitchen_facilities,
            'rules_and_regulations': hostel.rules_and_regulations,
            'gender_policy': hostel.gender_policy,
            'photo_count': len(hostel.photos.all()),
            'status': hostel.status,
            'admin_note': hostel.admin_note,
            'building_count': len(buildings),
            'room_count': sum(len(building['rooms']) for building in buildings),
            'bed_count': total_beds,
            'occupied_bed_count': len(occupied_bed_ids),
            'reserved_bed_count': len(reserved_bed_ids),
            'held_bed_count': len(held_bed_ids),
            'available_bed_count': sum(
                1 for bed in beds
                if bed.is_available
                and bed.pk not in occupied_bed_ids
                and bed.pk not in reserved_bed_ids
                and bed.pk not in held_bed_ids
            ),
            'buildings': buildings,
        })

    bookings = _owner_bookings_for(request.user).select_related(
        'student',
        'bed__room__building__hostel',
    ).prefetch_related(
        'rent_payments__refunds',
        'rent_payments__finance_verified_by',
    )
    return JsonResponse({
        'hostels': hostel_payloads,
        'bookings': [_owner_booking_payload(booking) for booking in bookings],
    })


@require_POST
def create_owner_hostel(request):
    owner_error = _owner_required(request)
    if owner_error:
        return owner_error
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)

    name = payload.get('name')
    university = payload.get('university', '')
    location = payload.get('location')
    description = payload.get('description', '')
    payment_terms = payload.get('payment_terms')
    rent_value = payload.get('rent_amount')
    monthly_rent_value = payload.get('monthly_rent')
    deposit_value = payload.get('deposit_amount', '0')
    payment_frequency = payload.get('payment_frequency', 'monthly')
    payment_timing = payload.get('payment_timing', 'full_upfront')
    distance_value = payload.get('distance_to_university_km', '')
    facilities = payload.get('facilities', '')
    gender_policy = payload.get('gender_policy', '')
    hostel_details = {
        'full_address': payload.get('full_address', ''),
        'deposit_requirements': payload.get('deposit_requirements', ''),
        'water_availability': payload.get('water_availability', 'not_provided'),
        'electricity_availability': payload.get('electricity_availability', 'not_provided'),
        'internet_availability': payload.get('internet_availability', 'not_provided'),
        'security_arrangements': payload.get('security_arrangements', ''),
        'laundry_facilities': payload.get('laundry_facilities', ''),
        'kitchen_facilities': payload.get('kitchen_facilities', ''),
        'rules_and_regulations': payload.get('rules_and_regulations', ''),
    }
    if not all(
        isinstance(value, str) and value.strip()
        for value in (name, location, payment_terms, monthly_rent_value)
    ):
        return JsonResponse(
            {'error': 'Hostel name, location, rent amount, and payment terms are required.'},
            status=400,
        )
    if not isinstance(university, str) or len(university.strip()) > 180:
        return JsonResponse({'error': 'Choose a university name of 180 characters or fewer.'}, status=400)
    try:
        rent_amount = Decimal(str(rent_value))
    except (InvalidOperation, TypeError, ValueError):
        return JsonResponse({'error': 'Enter a valid rent amount in KES.'}, status=400)
    if not rent_amount.is_finite() or rent_amount <= 0 or rent_amount > Decimal('99999999.99'):
        return JsonResponse({'error': 'Rent amount must be greater than zero.'}, status=400)
    try:
        monthly_rent = Decimal(monthly_rent_value)
    except (InvalidOperation, TypeError, ValueError):
        return JsonResponse({'error': 'Enter a valid monthly rent in KES.'}, status=400)
    if not monthly_rent.is_finite() or monthly_rent <= 0 or monthly_rent > Decimal('99999999.99'):
        return JsonResponse({'error': 'Monthly rent must be greater than zero.'}, status=400)
    try:
        deposit_amount = Decimal(str(deposit_value))
    except (InvalidOperation, TypeError, ValueError):
        return JsonResponse({'error': 'Enter a valid security deposit amount.'}, status=400)
    if (
        not deposit_amount.is_finite()
        or deposit_amount < 0
        or deposit_amount > Decimal('99999999.99')
    ):
        return JsonResponse({'error': 'Security deposit must be from KES 0 to KES 99,999,999.99.'}, status=400)
    if (
        not isinstance(payment_frequency, str)
        or payment_frequency not in dict(OwnerHostel.PAYMENT_FREQUENCY_CHOICES)
    ):
        return JsonResponse({'error': 'Choose monthly or semester rent.'}, status=400)
    if (
        not isinstance(payment_timing, str)
        or payment_timing not in dict(OwnerHostel.PAYMENT_TIMING_CHOICES)
    ):
        return JsonResponse({'error': 'Choose a valid upfront payment rule.'}, status=400)
    if (
        not isinstance(description, str)
        or not isinstance(facilities, str)
        or not isinstance(gender_policy, str)
        or not isinstance(distance_value, str)
        or any(not isinstance(value, str) for value in hostel_details.values())
    ):
        return JsonResponse({'error': 'Hostel details must be text.'}, status=400)
    if any(len(hostel_details[field].strip()) > limit for field, limit in (
        ('full_address', 350),
        ('deposit_requirements', 1000),
        ('security_arrangements', 2000),
        ('laundry_facilities', 2000),
        ('kitchen_facilities', 2000),
        ('rules_and_regulations', 5000),
    )):
        return JsonResponse({'error': 'A hostel detail exceeds its allowed length.'}, status=400)
    for field in ('water_availability', 'electricity_availability', 'internet_availability'):
        if hostel_details[field] not in dict(OwnerHostel.AVAILABILITY_CHOICES):
            return JsonResponse({'error': f'Choose a valid {field.replace("_", " ")} status.'}, status=400)
    availability_fields = {
        'water_availability',
        'electricity_availability',
        'internet_availability',
    }
    hostel_details = {
        field: value if field in availability_fields else value.strip()
        for field, value in hostel_details.items()
    }
    if gender_policy not in dict(OwnerHostel.GENDER_POLICY_CHOICES) and gender_policy != '':
        return JsonResponse({'error': 'Choose a valid gender accommodation policy.'}, status=400)
    distance_to_university_km = None
    if distance_value.strip():
        try:
            distance_to_university_km = Decimal(distance_value)
        except (InvalidOperation, TypeError, ValueError):
            return JsonResponse({'error': 'Enter a valid university distance in kilometres.'}, status=400)
        if (
            not distance_to_university_km.is_finite()
            or distance_to_university_km < 0
            or distance_to_university_km > Decimal('9999.99')
        ):
            return JsonResponse({'error': 'Distance must be between 0 and 9999.99 km.'}, status=400)
    if any(len(value.strip()) > limit for value, limit in (
        (name, 120), (location, 200), (description, 5000), (payment_terms, 2000),
        (facilities, 2000),
    )):
        return JsonResponse({'error': 'A hostel field exceeds its allowed length.'}, status=400)

    base_slug = slugify(name.strip())[:120] or 'hostel'
    slug = base_slug
    suffix = 2
    while OwnerHostel.objects.filter(slug=slug).exists():
        slug = f'{base_slug[:130]}-{suffix}'
        suffix += 1
    hostel = OwnerHostel.objects.create(
        owner=request.user,
        name=name.strip(),
        slug=slug,
        university=university.strip(),
        location=location.strip(),
        description=description.strip(),
        rent_amount=rent_amount,
        monthly_rent=monthly_rent,
        deposit_amount=deposit_amount,
        payment_frequency=payment_frequency,
        payment_timing=payment_timing,
        payment_terms=payment_terms.strip(),
        distance_to_university_km=distance_to_university_km,
        facilities=facilities.strip(),
        gender_policy=gender_policy,
        **hostel_details,
    )
    _record_activity(
        request.user,
        'hostel_registered',
        f'{hostel.name} was submitted for administrator verification.',
    )
    return JsonResponse({'id': hostel.pk, 'slug': hostel.slug, 'status': hostel.status}, status=201)


@require_POST
def update_owner_hostel(request, hostel_id):
    owner_error = _owner_required(request)
    if owner_error:
        return owner_error
    hostel = get_object_or_404(_owner_hostels_for(request.user), pk=hostel_id)
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)

    allowed_fields = (
        'name',
        'university',
        'location',
        'full_address',
        'description',
        'payment_terms',
        'rent_amount',
        'monthly_rent',
        'deposit_amount',
        'payment_frequency',
        'payment_timing',
        'distance_to_university_km',
        'facilities',
        'gender_policy',
        'deposit_requirements',
        'water_availability',
        'electricity_availability',
        'internet_availability',
        'security_arrangements',
        'laundry_facilities',
        'kitchen_facilities',
        'rules_and_regulations',
    )
    if not payload or any(field not in allowed_fields for field in payload):
        return JsonResponse({'error': 'Provide hostel details to update.'}, status=400)
    for field in ('name', 'location', 'payment_terms', 'description'):
        if field in payload:
            value = payload[field]
            if not isinstance(value, str) or not value.strip():
                return JsonResponse({'error': f'{field.replace("_", " ").capitalize()} is required.'}, status=400)
            maximum = {
                'name': 120,
                'location': 200,
                'payment_terms': 2000,
                'description': 5000,
            }[field]
            if len(value.strip()) > maximum:
                return JsonResponse({'error': f'{field.replace("_", " ").capitalize()} is too long.'}, status=400)
            setattr(hostel, field, value.strip())
    if 'facilities' in payload:
        facilities = payload['facilities']
        if not isinstance(facilities, str) or len(facilities.strip()) > 2000:
            return JsonResponse({'error': 'Facilities must be text of 2000 characters or fewer.'}, status=400)
        hostel.facilities = facilities.strip()
    text_detail_limits = {
        'full_address': 350,
        'deposit_requirements': 1000,
        'security_arrangements': 2000,
        'laundry_facilities': 2000,
        'kitchen_facilities': 2000,
        'rules_and_regulations': 5000,
    }
    for field, maximum in text_detail_limits.items():
        if field in payload:
            value = payload[field]
            if not isinstance(value, str) or len(value.strip()) > maximum:
                return JsonResponse(
                    {'error': f'{field.replace("_", " ").capitalize()} must be text of {maximum} characters or fewer.'},
                    status=400,
                )
            setattr(hostel, field, value.strip())
    for field in ('water_availability', 'electricity_availability', 'internet_availability'):
        if field in payload:
            value = payload[field]
            if not isinstance(value, str) or value not in dict(OwnerHostel.AVAILABILITY_CHOICES):
                return JsonResponse({'error': f'Choose a valid {field.replace("_", " ")} status.'}, status=400)
            setattr(hostel, field, value)
    if 'university' in payload:
        university = payload['university']
        if not isinstance(university, str) or len(university.strip()) > 180:
            return JsonResponse({'error': 'Choose a university name of 180 characters or fewer.'}, status=400)
        hostel.university = university.strip()
    if 'rent_amount' in payload:
        try:
            rent_amount = Decimal(str(payload['rent_amount']))
        except (InvalidOperation, TypeError, ValueError):
            return JsonResponse({'error': 'Enter a valid rent amount in KES.'}, status=400)
        if not rent_amount.is_finite() or rent_amount <= 0 or rent_amount > Decimal('99999999.99'):
            return JsonResponse({'error': 'Rent amount must be greater than zero.'}, status=400)
        hostel.rent_amount = rent_amount
    if 'monthly_rent' in payload:
        monthly_rent_value = payload['monthly_rent']
        if monthly_rent_value in ('', None):
            hostel.monthly_rent = None
        else:
            try:
                monthly_rent = Decimal(str(monthly_rent_value))
            except (InvalidOperation, TypeError, ValueError):
                return JsonResponse({'error': 'Enter a valid monthly rent in KES.'}, status=400)
            if (
                not monthly_rent.is_finite()
                or monthly_rent <= 0
                or monthly_rent > Decimal('99999999.99')
            ):
                return JsonResponse({'error': 'Monthly rent must be greater than zero.'}, status=400)
            hostel.monthly_rent = monthly_rent
    if 'deposit_amount' in payload:
        try:
            deposit_amount = Decimal(str(payload['deposit_amount']))
        except (InvalidOperation, TypeError, ValueError):
            return JsonResponse({'error': 'Enter a valid security deposit amount.'}, status=400)
        if (
            not deposit_amount.is_finite()
            or deposit_amount < 0
            or deposit_amount > Decimal('99999999.99')
        ):
            return JsonResponse(
                {'error': 'Security deposit must be from KES 0 to KES 99,999,999.99.'},
                status=400,
            )
        hostel.deposit_amount = deposit_amount
    if 'payment_frequency' in payload:
        value = payload['payment_frequency']
        if (
            not isinstance(value, str)
            or value not in dict(OwnerHostel.PAYMENT_FREQUENCY_CHOICES)
        ):
            return JsonResponse({'error': 'Choose monthly or semester rent.'}, status=400)
        hostel.payment_frequency = value
    if 'payment_timing' in payload:
        value = payload['payment_timing']
        if (
            not isinstance(value, str)
            or value not in dict(OwnerHostel.PAYMENT_TIMING_CHOICES)
        ):
            return JsonResponse({'error': 'Choose a valid upfront payment rule.'}, status=400)
        hostel.payment_timing = value
    if 'distance_to_university_km' in payload:
        distance_value = payload['distance_to_university_km']
        if distance_value in ('', None):
            hostel.distance_to_university_km = None
        else:
            try:
                distance = Decimal(str(distance_value))
            except (InvalidOperation, TypeError, ValueError):
                return JsonResponse({'error': 'Enter a valid university distance in kilometres.'}, status=400)
            if not distance.is_finite() or distance < 0 or distance > Decimal('9999.99'):
                return JsonResponse({'error': 'Distance must be between 0 and 9999.99 km.'}, status=400)
            hostel.distance_to_university_km = distance
    if 'gender_policy' in payload:
        gender_policy = payload['gender_policy']
        if (
            not isinstance(gender_policy, str)
            or (
                gender_policy not in dict(OwnerHostel.GENDER_POLICY_CHOICES)
                and gender_policy != ''
            )
        ):
            return JsonResponse({'error': 'Choose a valid gender accommodation policy.'}, status=400)
        hostel.gender_policy = gender_policy
    hostel.status = 'pending'
    hostel.admin_note = ''
    hostel.verified_at = None
    hostel.save()
    _record_activity(
        request.user,
        'hostel_updated',
        f'{hostel.name} was updated and resubmitted for verification.',
    )
    return JsonResponse({'message': 'Hostel details updated.'})


def _validate_hostel_photo(upload):
    if upload.size > 5 * 1024 * 1024:
        return 'Each hostel photo must be 5 MB or smaller.'
    extension = upload.name.rsplit('.', 1)[-1].lower() if '.' in upload.name else ''
    header = upload.read(12)
    upload.seek(0)
    valid_image = (
        (extension in ('jpg', 'jpeg') and header.startswith(b'\xff\xd8\xff'))
        or (extension == 'png' and header.startswith(b'\x89PNG\r\n\x1a\n'))
        or (extension == 'webp' and header[:4] == b'RIFF' and header[8:12] == b'WEBP')
    )
    if not valid_image:
        return 'Upload a valid JPEG, PNG, or WebP hostel photo.'
    return None


@require_POST
def owner_hostel_photos(request, hostel_id):
    owner_error = _owner_required(request)
    if owner_error:
        return owner_error
    hostel = get_object_or_404(_owner_hostels_for(request.user), pk=hostel_id)
    uploads = request.FILES.getlist('photos')
    if not uploads:
        return JsonResponse({'error': 'Choose at least one hostel photo to upload.'}, status=400)
    if len(uploads) + hostel.photos.count() > 8:
        return JsonResponse({'error': 'A hostel can have up to 8 photos.'}, status=400)
    for upload in uploads:
        upload_error = _validate_hostel_photo(upload)
        if upload_error:
            return JsonResponse({'error': upload_error}, status=400)
    photos = [
        OwnerHostelPhoto.objects.create(hostel=hostel, image=upload)
        for upload in uploads
    ]
    hostel.status = 'pending'
    hostel.admin_note = ''
    hostel.verified_at = None
    hostel.save(update_fields=('status', 'admin_note', 'verified_at'))
    return JsonResponse({
        'photo_count': hostel.photos.count(),
        'photo_ids': [photo.pk for photo in photos],
    }, status=201)


@require_GET
def public_hostel_photo(request, photo_id):
    photo = get_object_or_404(
        OwnerHostelPhoto.objects.filter(hostel__status='approved'),
        pk=photo_id,
    )
    try:
        image = photo.image.open('rb')
    except FileNotFoundError:
        return JsonResponse({'error': 'The hostel photo could not be found.'}, status=404)
    extension = photo.image.name.rsplit('.', 1)[-1].lower()
    content_type = {
        'jpg': 'image/jpeg',
        'jpeg': 'image/jpeg',
        'png': 'image/png',
        'webp': 'image/webp',
    }.get(extension)
    if content_type is None:
        image.close()
        return JsonResponse({'error': 'The hostel photo has an unsupported format.'}, status=404)
    response = FileResponse(image, content_type=content_type)
    response['Content-Disposition'] = 'inline'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@require_POST
def create_owner_building(request, hostel_id):
    owner_error = _owner_required(request)
    if owner_error:
        return owner_error
    hostel = get_object_or_404(_owner_hostels_for(request.user), pk=hostel_id)
    payload = _read_json_object(request)
    name = payload.get('name') if payload else None
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
        return JsonResponse({'error': 'Enter a building name of up to 120 characters.'}, status=400)
    building, created = OwnerBuilding.objects.get_or_create(
        hostel=hostel,
        name=name.strip(),
    )
    if not created:
        return JsonResponse({'error': 'That building is already registered for this hostel.'}, status=409)
    _record_activity(
        request.user,
        'building_added',
        f'{request.user.get_username()} added {building.name} to {hostel.name}.',
    )
    return JsonResponse({'id': building.pk, 'name': building.name}, status=201)


@require_POST
def create_owner_room(request, building_id):
    owner_error = _owner_required(request)
    if owner_error:
        return owner_error
    building = get_object_or_404(
        OwnerBuilding.objects.filter(hostel__in=_owner_hostels_for(request.user)),
        pk=building_id,
    )
    payload = _read_json_object(request)
    code = payload.get('code') if payload else None
    bed_codes = payload.get('bed_codes') if payload else None
    if not isinstance(code, str) or not code.strip() or len(code.strip()) > 20:
        return JsonResponse({'error': 'Enter a room name of up to 20 characters.'}, status=400)
    if (
        not isinstance(bed_codes, list)
        or not bed_codes
        or any(not isinstance(bed, str) or not bed.strip() or len(bed.strip()) > 20 for bed in bed_codes)
        or len({bed.strip().casefold() for bed in bed_codes}) != len(bed_codes)
    ):
        return JsonResponse({'error': 'Enter one or more unique bed names for this room.'}, status=400)
    if len(bed_codes) > 30:
        return JsonResponse({'error': 'A room cannot have more than 30 beds.'}, status=400)

    try:
        with transaction.atomic():
            room = OwnerRoom.objects.create(building=building, code=code.strip())
            OwnerBed.objects.bulk_create(
                OwnerBed(room=room, code=bed.strip())
                for bed in bed_codes
            )
    except IntegrityError:
        return JsonResponse({'error': 'That room is already registered in this building.'}, status=409)
    _record_activity(
        request.user,
        'room_added',
        f'{request.user.get_username()} added room {room.code} to {building.name}.',
    )
    return JsonResponse({
        'id': room.pk,
        'code': room.code,
        'beds': [{'code': bed.strip()} for bed in bed_codes],
    }, status=201)


@require_POST
def create_owner_bed(request, room_id):
    owner_error = _owner_required(request)
    if owner_error:
        return owner_error
    room = get_object_or_404(
        OwnerRoom.objects.filter(building__hostel__in=_owner_hostels_for(request.user)),
        pk=room_id,
    )
    payload = _read_json_object(request)
    code = payload.get('code') if payload else None
    if not isinstance(code, str) or not code.strip() or len(code.strip()) > 20:
        return JsonResponse({'error': 'Enter a bed name of up to 20 characters.'}, status=400)
    try:
        bed = OwnerBed.objects.create(room=room, code=code.strip())
    except IntegrityError:
        return JsonResponse({'error': 'That bed is already registered in this room.'}, status=409)
    _record_activity(
        request.user,
        'bed_added',
        f'{request.user.get_username()} added bed {bed.code} to room {room.code}.',
    )
    return JsonResponse({'id': bed.pk, 'code': bed.code}, status=201)


def _payment_refund_payload(refund):
    if refund.campus_payment_id:
        payment = refund.campus_payment
        booking = payment.booking
        payer = booking.user.get_username() if booking.user else booking.guest_name
        property_name = booking.hostel_name
        payment_type = 'campus'
        reference = payment.receipt_number or payment.checkout_request_id or 'Not issued'
    else:
        payment = refund.owner_rent_payment
        booking = payment.booking
        payer = booking.student.get_username()
        property_name = booking.bed.room.building.hostel.name
        payment_type = 'owner_rent'
        reference = payment.reference or 'Not provided'

    return {
        'id': refund.pk,
        'source_type': payment_type,
        'payment_id': payment.pk,
        'payer': payer,
        'property': property_name,
        'payment_reference': reference,
        'amount': str(refund.amount),
        'reason': refund.reason,
        'status': refund.status,
        'approved_by': refund.approved_by.get_username() if refund.approved_by else 'Former administrator',
        'approved_at': refund.approved_at.isoformat(),
        'processed_by': refund.processed_by.get_username() if refund.processed_by else '',
        'processed_at': refund.processed_at.isoformat() if refund.processed_at else '',
        'external_reference': refund.external_reference,
    }


@require_GET
def admin_dashboard(request):
    admin_error = _admin_required(request)
    if admin_error:
        return admin_error

    users = get_user_model().objects.filter(is_staff=False, is_superuser=False).select_related(
        'booking_profile'
    ).order_by('username')
    accounts = []
    for user in users:
        profile = getattr(user, 'booking_profile', None)
        if profile and profile.role == 'system_admin':
            continue
        accounts.append({
            'id': user.pk,
            'username': user.get_username(),
            'email': user.email,
            'role': _role_from_profile(profile),
            'is_active': user.is_active,
            'date_joined': user.date_joined.isoformat(),
        })

    student_verifications = UserProfile.objects.filter(
        role='student',
        student_verification_status__in=('pending', 'rejected'),
    ).select_related('user').order_by('user__date_joined')
    hostels = OwnerHostel.objects.select_related('owner').order_by('-created_at')
    complaints = Complaint.objects.select_related('student', 'booking').all()
    contact_messages = ContactMessage.objects.all()
    caretakers = get_user_model().objects.filter(
        booking_profile__role='caretaker',
    ).order_by('username')
    finance_officers = get_user_model().objects.filter(
        booking_profile__role='finance_officer',
    ).order_by('username')
    maintenance_issues = MaintenanceIssue.objects.select_related(
        'caretaker',
        'owner_hostel',
    ).all()
    incident_reports = CaretakerIncidentReport.objects.select_related(
        'caretaker',
        'owner_hostel',
        'reviewed_by',
    ).all()
    campus_payments = {
        payment['booking_id']: payment
        for payment in Payment.objects.values('booking_id', 'status', 'amount')
    }
    bookings = [{
        'id': booking.pk,
        'type': 'campus',
        'student': booking.user.get_username() if booking.user else booking.guest_name,
        'hostel': booking.hostel_name,
        'room': booking.room.code if booking.room else 'Not assigned',
        'status': booking.status,
        'check_in': booking.check_in.isoformat(),
        'check_out': booking.check_out.isoformat(),
        'payment_status': campus_payments.get(booking.pk, {}).get('status', 'not started'),
        'amount': str(campus_payments.get(booking.pk, {}).get('amount', '0')),
        'created_at': booking.created_at.isoformat(),
        'bed': booking.bed.code if booking.bed else 'Not assigned',
    } for booking in Booking.objects.select_related('user', 'room', 'bed').all()]
    for booking in OwnerBooking.objects.select_related(
        'student',
        'bed__room__building__hostel',
    ).prefetch_related('rent_payments__refunds'):
        hostel = booking.bed.room.building.hostel
        paid_amount = _owner_net_rent_paid(booking)
        bookings.append({
            'id': booking.pk,
            'type': 'managed hostel',
            'student': booking.student.get_username(),
            'hostel': hostel.name,
            'room': f'{booking.bed.room.code} / {booking.bed.code}',
            'status': booking.status,
            'check_in': booking.check_in.isoformat(),
            'check_out': booking.check_out.isoformat(),
            'payment_status': 'recorded' if paid_amount else 'unpaid',
            'amount': str(paid_amount),
            'created_at': booking.created_at.isoformat(),
        })
    bookings.sort(key=lambda item: item['created_at'], reverse=True)

    payments = [{
        'id': payment.pk,
        'type': 'M-Pesa',
        'booking': payment.booking_id,
        'student': payment.booking.user.get_username() if payment.booking.user else payment.booking.guest_name,
        'amount': str(payment.amount),
        'status': payment.status,
        'reference': payment.receipt_number or payment.checkout_request_id or 'Not issued',
        'created_at': (
            payment.paid_at or payment.created_at
        ).isoformat(),
        'finance_verified_at': (
            payment.finance_verified_at.isoformat()
            if payment.finance_verified_at else ''
        ),
        'finance_verified_by': (
            payment.finance_verified_by.get_username()
            if payment.finance_verified_by else ''
        ),
    } for payment in Payment.objects.select_related(
        'booking__user',
        'finance_verified_by',
    ).all()]
    payments.extend({
        'id': payment.pk,
        'type': 'Managed-hostel rent',
        'booking': payment.booking_id,
        'student': payment.booking.student.get_username(),
        'amount': str(payment.amount),
        'status': payment.method,
        'reference': payment.reference or 'Not provided',
        'created_at': payment.paid_at.isoformat(),
        'finance_verified_at': (
            payment.finance_verified_at.isoformat()
            if payment.finance_verified_at else ''
        ),
        'finance_verified_by': (
            payment.finance_verified_by.get_username()
            if payment.finance_verified_by else ''
        ),
    } for payment in OwnerRentPayment.objects.select_related(
        'booking__student',
        'finance_verified_by',
    ).all())
    payments.sort(key=lambda item: item['created_at'], reverse=True)
    campus_refunded_totals = dict(
        PaymentRefund.objects.filter(campus_payment__isnull=False)
        .values('campus_payment_id')
        .annotate(total=Sum('amount'))
        .values_list('campus_payment_id', 'total')
    )
    rent_refunded_totals = dict(
        PaymentRefund.objects.filter(owner_rent_payment__isnull=False)
        .values('owner_rent_payment_id')
        .annotate(total=Sum('amount'))
        .values_list('owner_rent_payment_id', 'total')
    )
    refundable_payments = []
    for payment in Payment.objects.filter(
        status='paid',
        finance_verified_at__isnull=False,
    ).select_related('booking__user', 'booking__room'):
        refundable_amount = Decimal(payment.amount) - campus_refunded_totals.get(
            payment.pk,
            Decimal('0.00'),
        )
        if refundable_amount > 0:
            refundable_payments.append({
                'source_type': 'campus',
                'payment_id': payment.pk,
                'payer': payment.booking.user.get_username() if payment.booking.user else payment.booking.guest_name,
                'property': payment.booking.hostel_name,
                'reference': payment.receipt_number or payment.checkout_request_id or 'Not issued',
                'paid_amount': str(payment.amount),
                'refundable_amount': str(refundable_amount),
            })
    for payment in OwnerRentPayment.objects.filter(
        finance_verified_at__isnull=False,
    ).select_related(
        'booking__student',
        'booking__bed__room__building__hostel',
    ):
        refundable_amount = payment.amount - rent_refunded_totals.get(
            payment.pk,
            Decimal('0.00'),
        )
        if refundable_amount > 0:
            refundable_payments.append({
                'source_type': 'owner_rent',
                'payment_id': payment.pk,
                'payer': payment.booking.student.get_username(),
                'property': payment.booking.bed.room.building.hostel.name,
                'reference': payment.reference or 'Not provided',
                'paid_amount': str(payment.amount),
                'refundable_amount': str(refundable_amount),
            })
    refunds = PaymentRefund.objects.select_related(
        'approved_by',
        'processed_by',
        'campus_payment__booking__user',
        'owner_rent_payment__booking__student',
        'owner_rent_payment__booking__bed__room__building__hostel',
    )

    today = date.today()
    properties = []
    campus_bed_total = 0
    campus_occupied_total = 0
    for hostel in HOSTELS:
        rooms = Room.objects.filter(hostel_slug=hostel['slug'])
        bed_count = rooms.aggregate(total=Sum('capacity'))['total'] or 0
        occupied = Booking.objects.filter(
            hostel_slug=hostel['slug'],
            status='confirmed',
            check_in__lte=today,
            check_out__gt=today,
        ).aggregate(total=Sum('guests'))['total'] or 0
        campus_bed_total += bed_count
        campus_occupied_total += occupied
        properties.append({
            'key': f"campus-{hostel['slug']}",
            'kind': 'campus',
            'name': hostel['name'],
            'owner': 'University',
            'location': hostel['location'],
            'room_count': rooms.count(),
            'bed_count': bed_count,
            'occupied_bed_count': occupied,
            'occupancy_rate': round(occupied / bed_count * 100) if bed_count else 0,
            'status': 'approved',
        })

    managed_bed_total = 0
    managed_occupied_total = 0
    for hostel in hostels:
        beds = OwnerBed.objects.filter(room__building__hostel=hostel)
        bed_count = beds.count()
        occupied = OwnerBooking.objects.filter(
            bed__room__building__hostel=hostel,
            status='approved',
            check_in__lte=today,
            check_out__gt=today,
        ).count() if hostel.status == 'approved' else 0
        if hostel.status == 'approved':
            managed_bed_total += bed_count
            managed_occupied_total += occupied
        properties.append({
            'key': f'managed-{hostel.pk}',
            'kind': 'managed',
            'name': hostel.name,
            'owner': hostel.owner.get_username(),
            'university': hostel.university,
            'location': hostel.location,
            'room_count': OwnerRoom.objects.filter(building__hostel=hostel).count(),
            'bed_count': bed_count,
            'occupied_bed_count': occupied,
            'occupancy_rate': round(occupied / bed_count * 100) if bed_count else 0,
            'status': hostel.status,
        })

    total_beds = campus_bed_total + managed_bed_total
    occupied_beds = campus_occupied_total + managed_occupied_total
    month_start = today.replace(day=1)
    campus_monthly_revenue = Payment.objects.filter(
        status='paid',
        paid_at__date__gte=month_start,
        paid_at__date__lte=today,
    ).aggregate(total=Sum('amount'))['total'] or 0
    managed_monthly_revenue = OwnerRentPayment.objects.filter(
        paid_at__date__gte=month_start,
        paid_at__date__lte=today,
    ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    monthly_revenue = Decimal(str(campus_monthly_revenue)) + managed_monthly_revenue
    imported_hostel_slugs = set(
        OwnerHostel.objects.exclude(legacy_hostel_slug__isnull=True)
        .values_list('legacy_hostel_slug', flat=True)
    )
    return JsonResponse({
        'metrics': {
            'property_count': len(HOSTELS) + hostels.count(),
            'total_beds': total_beds,
            'occupied_beds': occupied_beds,
            'available_beds': max(total_beds - occupied_beds, 0),
            'active_tenants': occupied_beds,
            'occupancy_rate': round(occupied_beds / total_beds * 100) if total_beds else 0,
            'monthly_revenue': str(monthly_revenue),
            'students': UserProfile.objects.filter(role='student').count(),
            'owners': UserProfile.objects.filter(role='hostel_owner', is_seeded_owner=True).count(),
            'caretakers': UserProfile.objects.filter(role='caretaker').count(),
            'finance_officers': UserProfile.objects.filter(role='finance_officer').count(),
            'hostels_pending': hostels.filter(status='pending').count(),
            'hostels_approved': hostels.filter(status='approved').count(),
            'open_complaints': complaints.filter(status__in=('open', 'investigating')).count(),
            'bookings': Booking.objects.count() + OwnerBooking.objects.count(),
            'payments': Payment.objects.filter(status='paid').count()
                + OwnerRentPayment.objects.count(),
            'open_maintenance_issues': maintenance_issues.filter(
                status__in=('reported', 'in_progress'),
            ).count(),
        },
        'properties': properties,
        'accounts': accounts,
        'student_verifications': [{
            'user_id': profile.user_id,
            'username': profile.user.get_username(),
            'email': profile.user.email,
            'full_name': profile.full_name,
            'registration_number': profile.registration_number,
            'university': profile.university,
            'course': profile.course,
            'year_of_study': profile.year_of_study,
            'phone_number': profile.phone_number,
            'status': profile.student_verification_status,
            'admin_note': profile.student_verification_note,
            'verification_method': profile.student_verification_method,
            'has_document': bool(profile.student_verification_document),
            'submitted_at': profile.user.date_joined.isoformat(),
        } for profile in student_verifications],
        'caretakers': [{
            'id': caretaker.pk,
            'username': caretaker.get_username(),
            'email': caretaker.email,
            'is_active': caretaker.is_active,
            'assignments': _caretaker_assignment_payload(caretaker),
        } for caretaker in caretakers],
        'finance_officers': [{
            'id': officer.pk,
            'username': officer.get_username(),
            'email': officer.email,
            'is_active': officer.is_active,
        } for officer in finance_officers],
        'campus_hostels': [{
            'kind': 'campus',
            'slug': hostel['slug'],
            'name': hostel['name'],
        } for hostel in HOSTELS if hostel['slug'] not in imported_hostel_slugs],
        'assignable_owner_hostels': [{
            'kind': 'managed',
            'id': hostel.pk,
            'name': hostel.name,
        } for hostel in OwnerHostel.objects.filter(status='approved').order_by('name')],
        'maintenance_issues': [{
            'id': issue.pk,
            'caretaker': issue.caretaker.get_username() if issue.caretaker else 'Former caretaker',
            'hostel': issue.owner_hostel.name if issue.owner_hostel else HOSTELS_BY_SLUG[
                issue.campus_hostel_slug
            ]['name'],
            'room_or_area': issue.room_or_area,
            'subject': issue.subject,
            'description': issue.description,
            'status': issue.status,
            'admin_note': issue.admin_note,
            'created_at': issue.created_at.isoformat(),
        } for issue in maintenance_issues],
        'incident_reports': [{
            'id': report.pk,
            'caretaker': (
                report.caretaker.get_username()
                if report.caretaker else 'Former caretaker'
            ),
            'hostel': report.owner_hostel.name if report.owner_hostel else HOSTELS_BY_SLUG[
                report.campus_hostel_slug
            ]['name'],
            'category': report.get_category_display(),
            'severity': report.get_severity_display(),
            'subject': report.subject,
            'description': report.description,
            'status': report.status,
            'admin_note': report.admin_note,
            'reviewed_by': (
                report.reviewed_by.get_username()
                if report.reviewed_by else ''
            ),
            'created_at': report.created_at.isoformat(),
            'reviewed_at': (
                report.reviewed_at.isoformat()
                if report.reviewed_at else None
            ),
        } for report in incident_reports],
        'bookings': bookings,
        'payments': payments,
        'refundable_payments': refundable_payments,
        'refunds': [
            _payment_refund_payload(refund)
            for refund in refunds
        ],
        'hostels': [{
            'id': hostel.pk,
            'name': hostel.name,
            'owner': hostel.owner.get_username(),
            'university': hostel.university,
            'location': hostel.location,
            'description': hostel.description,
            'rent_amount': str(hostel.rent_amount),
            'payment_terms': hostel.payment_terms,
            'status': hostel.status,
            'admin_note': hostel.admin_note,
            'created_at': hostel.created_at.isoformat(),
        } for hostel in hostels],
        'complaints': [{
            'id': complaint.pk,
            'student': complaint.student.get_username(),
            'subject': complaint.subject,
            'description': complaint.description,
            'booking_id': complaint.booking_id,
            'status': complaint.status,
            'admin_response': complaint.admin_response,
            'created_at': complaint.created_at.isoformat(),
        } for complaint in complaints],
        'contact_messages': [{
            'id': message.pk,
            'name': message.name,
            'email': message.email,
            'subject': message.subject,
            'message': message.message,
            'is_reviewed': message.is_reviewed,
            'created_at': message.created_at.isoformat(),
        } for message in contact_messages],
        'activity': [{
            'id': activity.pk,
            'actor': activity.actor.get_username() if activity.actor else 'System',
            'action': activity.action,
            'summary': activity.summary,
            'created_at': activity.created_at.isoformat(),
        } for activity in PlatformActivity.objects.select_related('actor')[:100]],
    })


@require_POST
def admin_create_caretaker(request):
    admin_error = _admin_required(request)
    if admin_error:
        return admin_error
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)

    username = payload.get('username')
    email = payload.get('email')
    password = payload.get('password')
    if not all(
        isinstance(value, str) and value.strip()
        for value in (username, email, password)
    ):
        return JsonResponse({'error': 'Username, email, and password are required.'}, status=400)
    username = username.strip()
    email = email.strip().lower()
    User = get_user_model()
    if User.objects.filter(username=username).exists():
        return JsonResponse({'error': 'That username is already in use.'}, status=409)
    try:
        User._meta.get_field('username').clean(username, None)
        validate_email(email)
        _parse_caretaker_assignments(payload.get('assignments'))
    except ValidationError:
        return JsonResponse({'error': 'Enter a valid username and email address.'}, status=400)
    except ValueError as error:
        return JsonResponse({'error': str(error)}, status=400)

    candidate = User(username=username, email=email)
    try:
        validate_password(password, user=candidate)
    except ValidationError as error:
        return JsonResponse({'error': ' '.join(error.messages)}, status=400)

    try:
        with transaction.atomic():
            caretaker = User.objects.create_user(
                username=username,
                email=email,
                password=password,
            )
            UserProfile.objects.create(user=caretaker, role='caretaker')
            _replace_caretaker_assignments(caretaker, payload['assignments'])
            _record_activity(
                request.user,
                'caretaker_created',
                f'{request.user.get_username()} created caretaker account {username}.',
            )
    except IntegrityError:
        return JsonResponse({'error': 'Could not create that caretaker account.'}, status=409)
    return JsonResponse(
        {
            'id': caretaker.pk,
            'username': caretaker.get_username(),
            'assignments': _caretaker_assignment_payload(caretaker),
        },
        status=201,
    )


@require_POST
def admin_create_finance_officer(request):
    admin_error = _admin_required(request)
    if admin_error:
        return admin_error
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)

    username = payload.get('username')
    email = payload.get('email')
    password = payload.get('password')
    if not all(
        isinstance(value, str) and value.strip()
        for value in (username, email, password)
    ):
        return JsonResponse({'error': 'Username, email, and password are required.'}, status=400)
    username = username.strip()
    email = email.strip().lower()
    User = get_user_model()
    if User.objects.filter(username=username).exists():
        return JsonResponse({'error': 'That username is already in use.'}, status=409)
    try:
        User._meta.get_field('username').clean(username, None)
        validate_email(email)
    except ValidationError:
        return JsonResponse({'error': 'Enter a valid username and email address.'}, status=400)

    candidate = User(username=username, email=email)
    try:
        validate_password(password, user=candidate)
    except ValidationError as error:
        return JsonResponse({'error': ' '.join(error.messages)}, status=400)

    try:
        with transaction.atomic():
            officer = User.objects.create_user(
                username=username,
                email=email,
                password=password,
            )
            UserProfile.objects.create(user=officer, role='finance_officer')
            _record_activity(
                request.user,
                'finance_officer_created',
                f'{request.user.get_username()} created finance officer account {username}.',
            )
    except IntegrityError:
        return JsonResponse({'error': 'Could not create that finance officer account.'}, status=409)
    return JsonResponse(
        {
            'id': officer.pk,
            'username': officer.get_username(),
            'email': officer.email,
        },
        status=201,
    )


@require_POST
def admin_update_caretaker_assignments(request, user_id):
    admin_error = _admin_required(request)
    if admin_error:
        return admin_error
    payload = _read_json_object(request)
    if payload is None or 'assignments' not in payload:
        return JsonResponse({'error': 'Provide the caretaker hostel assignments.'}, status=400)
    caretaker = get_object_or_404(
        get_user_model().objects.filter(booking_profile__role='caretaker'),
        pk=user_id,
    )
    try:
        with transaction.atomic():
            _replace_caretaker_assignments(caretaker, payload['assignments'])
            _record_activity(
                request.user,
                'caretaker_assignments_updated',
                f'{request.user.get_username()} updated assignments for {caretaker.get_username()}.',
            )
    except ValueError as error:
        return JsonResponse({'error': str(error)}, status=400)
    return JsonResponse({
        'id': caretaker.pk,
        'assignments': _caretaker_assignment_payload(caretaker),
    })


def _caretaker_payment_summary(booking, booking_type):
    if booking_type == 'campus':
        required = Decimal(booking.amount_due)
        payment = Payment.objects.filter(booking=booking).first()
        paid = Decimal('0.00')
        verified_paid = Decimal('0.00')
        verified_satisfied = False
        if payment and payment.status == 'paid':
            refunded = PaymentRefund.objects.filter(
                campus_payment=payment,
                status='processed',
            ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
            paid = max(Decimal(payment.amount) - refunded, Decimal('0.00'))
            if payment.finance_verified_at:
                verified_paid = paid
                verified_satisfied = verified_paid >= required
    else:
        rent_due = (
            booking.rent_due_amount
            or booking.bed.room.building.hostel.rent_amount
        )
        required = booking.initial_amount or (
            rent_due + booking.deposit_due_amount
        )
        payments = list(
            OwnerRentPayment.objects.filter(booking=booking).prefetch_related('refunds')
        )
        paid = (
            _net_rent_payments(payments, 'rent')
            + _net_rent_payments(payments, 'deposit')
        )
        verified_payments = [
            payment for payment in payments if payment.finance_verified_at
        ]
        verified_paid = (
            _net_rent_payments(verified_payments, 'rent')
            + _net_rent_payments(verified_payments, 'deposit')
        )
        verified_satisfied = bool(verified_payments) and verified_paid >= required
    return {
        'required': required,
        'paid': paid,
        'satisfied': paid >= required,
        'verified_paid': verified_paid,
        'verified_satisfied': verified_satisfied,
    }


def _caretaker_bed_is_usable(booking, booking_type):
    if booking_type == 'campus':
        if not booking.bed_id:
            return False
        campus_conflicts = Booking.objects.filter(
            bed_id=booking.bed_id,
            check_in__lt=booking.check_out,
            check_out__gt=booking.check_in,
            departure_recorded_at__isnull=True,
        ).filter(_active_booking_filter()).exclude(
            pk=booking.pk,
        ).exclude(
            managed_booking__isnull=False,
        ).exists()
        owner_conflicts = OwnerBooking.objects.filter(
            bed__legacy_bed_id=booking.bed_id,
            check_in__lt=booking.check_out,
            check_out__gt=booking.check_in,
        ).filter(
            Q(status='approved', departure_recorded_at__isnull=True)
            | Q(status='pending', hold_expires_at__gt=timezone.now())
        ).exclude(legacy_booking_id=booking.pk).exists()
        return not campus_conflicts and not owner_conflicts

    bed = booking.bed
    if not bed.is_available:
        return False
    owner_conflicts = OwnerBooking.objects.filter(
        bed=bed,
        check_in__lt=booking.check_out,
        check_out__gt=booking.check_in,
    ).filter(
        Q(status='approved', departure_recorded_at__isnull=True)
        | Q(status='pending', hold_expires_at__gt=timezone.now())
    ).exclude(pk=booking.pk).exists()
    campus_conflicts = Booking.objects.filter(
        bed_id=bed.legacy_bed_id,
        check_in__lt=booking.check_out,
        check_out__gt=booking.check_in,
        departure_recorded_at__isnull=True,
    ).filter(_active_booking_filter()).exclude(
        managed_booking__isnull=False,
    ).exists() if bed.legacy_bed_id else False
    return not owner_conflicts and not campus_conflicts


def _caretaker_booking_payload(booking, booking_type, hostel, hostel_key, room, bed, student):
    profile = getattr(student, 'booking_profile', None) if student else None
    if booking_type == 'campus':
        student_name = (
            (profile.full_name if profile else '')
            or booking.guest_name
        )
        reference = f'CP-{booking.pk:06d}'
    else:
        student_name = (
            (profile.full_name if profile else '')
            or student.get_username()
        )
        reference = f'OH-{booking.pk:06d}'
    payment = _caretaker_payment_summary(booking, booking_type)
    today = timezone.localdate()
    move_in_date = booking.move_in_date or booking.check_in
    return {
        'id': booking.pk,
        'type': booking_type,
        'booking_reference': reference,
        'student': student_name,
        'username': student.get_username() if student else '',
        'email': student.email if student else booking.guest_email,
        'registration_number': (profile.registration_number or '') if profile else '',
        'hostel': hostel['name'] if booking_type == 'campus' else hostel.name,
        'hostel_key': hostel_key,
        'room': room,
        'bed': bed,
        'bed_assigned': bool(booking.bed_id),
        'bed_usable': _caretaker_bed_is_usable(booking, booking_type),
        'rules': (
            hostel.rules_and_regulations
            if booking_type == 'managed'
            else ''
        ),
        'payment_required': str(payment['required']),
        'payment_received': str(payment['paid']),
        'payment_satisfied': payment['satisfied'],
        'payment_verified': payment['verified_satisfied'],
        'check_in': booking.check_in.isoformat(),
        'check_out': booking.check_out.isoformat(),
        'move_in_date': (
            booking.move_in_date.isoformat()
            if booking.move_in_date else None
        ),
        'status': booking.status,
        'arrival_confirmed_at': (
            booking.arrival_confirmed_at.isoformat()
            if booking.arrival_confirmed_at else None
        ),
        'student_check_in_requested_at': (
            booking.student_check_in_requested_at.isoformat()
            if booking.student_check_in_requested_at else None
        ),
        'departure_recorded_at': (
            booking.departure_recorded_at.isoformat()
            if booking.departure_recorded_at else None
        ),
        'identity_verified_at': (
            booking.identity_verified_at.isoformat()
            if booking.identity_verified_at else None
        ),
        'payment_confirmed_at': (
            booking.payment_confirmed_at.isoformat()
            if booking.payment_confirmed_at else None
        ),
        'bed_confirmed_at': (
            booking.bed_confirmed_at.isoformat()
            if booking.bed_confirmed_at else None
        ),
        'rules_acknowledged_at': (
            booking.rules_acknowledged_at.isoformat()
            if booking.rules_acknowledged_at else None
        ),
        'is_occupying': bool(
            booking.arrival_confirmed_at
            and not booking.departure_recorded_at
            and move_in_date <= today < booking.check_out
        ),
    }


def _caretaker_payment_notifications(caretaker):
    return [{
        'id': notification.pk,
        'created_at': notification.created_at.isoformat(),
        **notification.details,
    } for notification in CaretakerNotification.objects.filter(
        caretaker=caretaker,
    ).order_by('-created_at')
    if (
        (notification.details or {}).get('payment', {}).get('finance_verified_at')
    )][:50]


def _caretaker_hostel_scope(caretaker):
    assignments = CaretakerHostelAssignment.objects.filter(caretaker=caretaker)
    owner_hostels = assignments.filter(
        owner_hostel__isnull=False,
    ).values_list('owner_hostel_id', flat=True)
    campus_slugs = assignments.filter(
        campus_hostel_slug__isnull=False,
    ).values_list('campus_hostel_slug', flat=True)
    return Q(owner_hostel_id__in=owner_hostels) | Q(
        campus_hostel_slug__in=campus_slugs,
    )


def _caretaker_hostel_fields_for_payload(caretaker, payload):
    assignments = CaretakerHostelAssignment.objects.filter(caretaker=caretaker)
    kind = payload.get('kind')
    if kind == 'campus':
        slug = payload.get('slug')
        if not isinstance(slug, str) or slug not in HOSTELS_BY_SLUG:
            return None, JsonResponse({'error': 'Choose a valid campus hostel.'}, status=400)
        if not assignments.filter(campus_hostel_slug=slug).exists():
            return None, JsonResponse({'error': 'You are not assigned to that campus hostel.'}, status=403)
        return {
            'owner_hostel': None,
            'campus_hostel_slug': slug,
        }, None

    if kind == 'managed':
        try:
            hostel_id = int(payload.get('id'))
        except (TypeError, ValueError):
            return None, JsonResponse({'error': 'Choose a valid owner-managed hostel.'}, status=400)
        assignment = assignments.filter(
            owner_hostel_id=hostel_id,
            owner_hostel__status='approved',
        ).select_related('owner_hostel').first()
        if assignment is None:
            return None, JsonResponse({'error': 'You are not assigned to that approved hostel.'}, status=403)
        return {
            'owner_hostel': assignment.owner_hostel,
            'campus_hostel_slug': None,
        }, None

    return None, JsonResponse({'error': 'Choose a valid hostel type.'}, status=400)


def _caretaker_operation_hostel_name(record):
    return record.owner_hostel.name if record.owner_hostel else HOSTELS_BY_SLUG[
        record.campus_hostel_slug
    ]['name']


@require_GET
def caretaker_dashboard(request):
    caretaker_error = _caretaker_required(request)
    if caretaker_error:
        return caretaker_error

    assignments = CaretakerHostelAssignment.objects.filter(
        caretaker=request.user,
    ).select_related('owner_hostel')
    campus_slugs = list(assignments.filter(
        campus_hostel_slug__isnull=False,
    ).values_list('campus_hostel_slug', flat=True))
    owner_hostels = list(assignments.filter(
        owner_hostel__isnull=False,
    ).values_list('owner_hostel_id', flat=True))
    today = timezone.localdate()
    hostel_cards = {}
    for assignment in assignments:
        if assignment.owner_hostel_id:
            hostel = assignment.owner_hostel
            key = f'managed-{hostel.pk}'
            capacity = OwnerBed.objects.filter(room__building__hostel=hostel).count()
            hostel_cards[key] = {
                'key': key,
                'kind': 'managed',
                'id': hostel.pk,
                'slug': None,
                'name': hostel.name,
                'location': hostel.location,
                'capacity': capacity,
                'allocated_students': 0,
                'occupied_students': 0,
            }
        else:
            hostel = HOSTELS_BY_SLUG[assignment.campus_hostel_slug]
            key = f'campus-{assignment.campus_hostel_slug}'
            capacity = Room.objects.filter(
                hostel_slug=assignment.campus_hostel_slug,
            ).aggregate(total=Sum('capacity'))['total'] or 0
            hostel_cards[key] = {
                'key': key,
                'kind': 'campus',
                'id': None,
                'slug': assignment.campus_hostel_slug,
                'name': hostel['name'],
                'location': hostel['location'],
                'capacity': capacity,
                'allocated_students': 0,
                'occupied_students': 0,
            }

    bookings = []
    campus_bookings = Booking.objects.filter(
        hostel_slug__in=campus_slugs,
        status='confirmed',
    ).filter(
        Q(check_out__gte=today) | Q(departure_recorded_at__isnull=False),
    ).select_related('user__booking_profile', 'room', 'bed').order_by('check_in')
    for booking in campus_bookings:
        key = f'campus-{booking.hostel_slug}'
        hostel = HOSTELS_BY_SLUG[booking.hostel_slug]
        is_occupying = bool(
            booking.arrival_confirmed_at
            and not booking.departure_recorded_at
            and (booking.move_in_date or booking.check_in) <= today < booking.check_out
        )
        hostel_cards[key]['allocated_students'] += booking.guests
        if is_occupying:
            hostel_cards[key]['occupied_students'] += booking.guests
        bookings.append(_caretaker_booking_payload(
            booking,
            'campus',
            hostel,
            key,
            booking.room.code if booking.room else 'Not assigned',
            booking.bed.code if booking.bed else 'Not assigned',
            booking.user,
        ))

    managed_bookings = OwnerBooking.objects.filter(
        bed__room__building__hostel_id__in=owner_hostels,
        status='approved',
    ).filter(
        Q(check_out__gte=today) | Q(departure_recorded_at__isnull=False),
    ).select_related(
        'student__booking_profile',
        'bed__room__building__hostel',
    ).order_by('check_in')
    for booking in managed_bookings:
        hostel = booking.bed.room.building.hostel
        key = f'managed-{hostel.pk}'
        is_occupying = bool(
            booking.arrival_confirmed_at
            and not booking.departure_recorded_at
            and (booking.move_in_date or booking.check_in) <= today < booking.check_out
        )
        hostel_cards[key]['allocated_students'] += 1
        if is_occupying:
            hostel_cards[key]['occupied_students'] += 1
        bookings.append(_caretaker_booking_payload(
            booking,
            'managed',
            hostel,
            key,
            booking.bed.room.code,
            booking.bed.code,
            booking.student,
        ))

    bookings.sort(key=lambda item: (item['check_in'], item['id']))
    operation_scope = (
        Q(owner_hostel_id__in=owner_hostels)
        | Q(campus_hostel_slug__in=campus_slugs)
    )
    visitor_logs = CaretakerVisitorLog.objects.filter(
        operation_scope,
    ).select_related('owner_hostel').order_by('-arrived_at')[:50]
    incident_reports = CaretakerIncidentReport.objects.filter(
        operation_scope,
    ).select_related('owner_hostel', 'caretaker').order_by('-created_at')[:50]
    inspections = CaretakerRoomInspection.objects.filter(
        operation_scope,
    ).select_related('owner_hostel', 'caretaker').order_by(
        '-inspection_date',
        '-created_at',
    )[:50]
    inventory_items = CaretakerInventoryItem.objects.filter(
        operation_scope,
    ).select_related('owner_hostel', 'caretaker').order_by('name')[:200]
    announcements = CaretakerAnnouncement.objects.filter(
        operation_scope,
    ).select_related('owner_hostel', 'caretaker').order_by('-published_at')[:50]
    issues = MaintenanceIssue.objects.filter(caretaker=request.user).select_related(
        'owner_hostel',
    )
    return JsonResponse({
        'hostels': list(hostel_cards.values()),
        'bookings': bookings,
        'payment_notifications': _caretaker_payment_notifications(request.user),
        'visitor_logs': [{
            'id': visitor.pk,
            'hostel': _caretaker_operation_hostel_name(visitor),
            'visitor_name': visitor.visitor_name,
            'resident_name': visitor.resident_name,
            'purpose': visitor.purpose,
            'arrived_at': visitor.arrived_at.isoformat(),
            'departed_at': visitor.departed_at.isoformat() if visitor.departed_at else None,
        } for visitor in visitor_logs],
        'incident_reports': [{
            'id': report.pk,
            'hostel': _caretaker_operation_hostel_name(report),
            'category': report.get_category_display(),
            'severity': report.get_severity_display(),
            'subject': report.subject,
            'description': report.description,
            'status': report.status,
            'admin_note': report.admin_note,
            'created_at': report.created_at.isoformat(),
        } for report in incident_reports],
        'inspections': [{
            'id': inspection.pk,
            'hostel': _caretaker_operation_hostel_name(inspection),
            'inspection_date': inspection.inspection_date.isoformat(),
            'checklist': inspection.checklist,
            'findings': inspection.findings,
            'result': inspection.result,
            'caretaker': (
                inspection.caretaker.get_username()
                if inspection.caretaker else 'Former caretaker'
            ),
            'created_at': inspection.created_at.isoformat(),
        } for inspection in inspections],
        'inventory_items': [{
            'id': item.pk,
            'hostel': _caretaker_operation_hostel_name(item),
            'name': item.name,
            'quantity': item.quantity,
            'condition': item.condition,
            'location': item.location,
            'notes': item.notes,
            'updated_at': item.updated_at.isoformat(),
        } for item in inventory_items],
        'announcements': [{
            'id': announcement.pk,
            'hostel': _caretaker_operation_hostel_name(announcement),
            'title': announcement.title,
            'message': announcement.message,
            'published_at': announcement.published_at.isoformat(),
            'expires_on': (
                announcement.expires_on.isoformat()
                if announcement.expires_on else None
            ),
        } for announcement in announcements],
        'maintenance_issues': [{
            'id': issue.pk,
            'hostel': issue.owner_hostel.name if issue.owner_hostel else HOSTELS_BY_SLUG[
                issue.campus_hostel_slug
            ]['name'],
            'room_or_area': issue.room_or_area,
            'subject': issue.subject,
            'description': issue.description,
            'status': issue.status,
            'admin_note': issue.admin_note,
            'created_at': issue.created_at.isoformat(),
        } for issue in issues],
    })


@require_GET
def caretaker_notifications(request):
    caretaker_error = _caretaker_required(request)
    if caretaker_error:
        return caretaker_error
    return JsonResponse({
        'payment_notifications': _caretaker_payment_notifications(request.user),
    })


@require_POST
def caretaker_booking_attendance(request, booking_type, booking_id):
    caretaker_error = _caretaker_required(request)
    if caretaker_error:
        return caretaker_error
    payload = _read_json_object(request)
    action = payload.get('action') if payload else None
    if action not in ('arrival', 'departure'):
        return JsonResponse({'error': 'Choose arrival or departure.'}, status=400)

    if booking_type not in ('campus', 'managed'):
        return JsonResponse({'error': 'Choose a valid booking type.'}, status=400)

    with transaction.atomic():
        assignments = CaretakerHostelAssignment.objects.filter(caretaker=request.user)
        if booking_type == 'campus':
            hostel_slugs = assignments.filter(
                campus_hostel_slug__isnull=False,
            ).values_list('campus_hostel_slug', flat=True)
            booking = get_object_or_404(
                Booking.objects.select_for_update().filter(
                    hostel_slug__in=hostel_slugs,
                    status='confirmed',
                ),
                pk=booking_id,
            )
        else:
            hostel_ids = assignments.filter(
                owner_hostel__isnull=False,
            ).values_list('owner_hostel_id', flat=True)
            booking = get_object_or_404(
                OwnerBooking.objects.select_for_update().filter(
                    bed__room__building__hostel_id__in=hostel_ids,
                    status='approved',
                ),
                pk=booking_id,
            )

        if action == 'arrival':
            if booking.arrival_confirmed_at:
                return JsonResponse({'error': 'Arrival has already been confirmed.'}, status=409)
            today = timezone.localdate()
            if today < booking.check_in or today >= booking.check_out:
                return JsonResponse({'error': 'Arrival can only be confirmed during the booked stay.'}, status=409)

            required_checks = (
                ('identity_verified', 'Verify the student identity.'),
                ('payment_confirmed', 'Confirm the payment requirements.'),
                ('bed_confirmed', 'Confirm the assigned bed.'),
                ('rules_acknowledged', 'Record the student rules acknowledgment.'),
            )
            missing_checks = [
                message for field, message in required_checks
                if payload.get(field) is not True
            ]
            if missing_checks:
                return JsonResponse({'error': ' '.join(missing_checks)}, status=400)

            payment = _caretaker_payment_summary(booking, booking_type)
            if not payment['satisfied']:
                return JsonResponse({
                    'error': (
                        f"Recorded payments ({payment['paid']:.2f}) do not meet "
                        f"the required amount ({payment['required']:.2f})."
                    ),
                }, status=409)
            if not payment['verified_satisfied']:
                return JsonResponse({
                    'error': 'Finance must verify the required payment before check-in.',
                }, status=409)

            if booking_type == 'managed':
                booking.bed = OwnerBed.objects.select_for_update().get(pk=booking.bed_id)
            elif booking.bed_id:
                booking.bed = CampusBed.objects.select_for_update().get(pk=booking.bed_id)
            if not _caretaker_bed_is_usable(booking, booking_type):
                return JsonResponse({
                    'error': 'The booking has no available assigned bed. Resolve the bed allocation before check-in.',
                }, status=409)

            raw_move_in_date = payload.get('move_in_date')
            try:
                move_in_date = (
                    parse_date(raw_move_in_date)
                    if isinstance(raw_move_in_date, str)
                    else None
                )
            except ValueError:
                move_in_date = None
            if (
                move_in_date is None
                or move_in_date < booking.check_in
                or move_in_date >= booking.check_out
                or move_in_date > today
            ):
                return JsonResponse({
                    'error': 'Enter a move-in date within the booked stay that is not in the future.',
                }, status=400)

            now = timezone.now()
            booking.arrival_confirmed_at = now
            booking.arrival_confirmed_by = request.user
            booking.identity_verified_at = now
            booking.payment_confirmed_at = now
            booking.bed_confirmed_at = now
            booking.rules_acknowledged_at = now
            booking.move_in_date = move_in_date
            booking.save(update_fields=(
                'arrival_confirmed_at',
                'arrival_confirmed_by',
                'identity_verified_at',
                'payment_confirmed_at',
                'bed_confirmed_at',
                'rules_acknowledged_at',
                'move_in_date',
            ))
            if booking_type == 'managed':
                booking.bed.is_available = False
                booking.bed.save(update_fields=('is_available',))
            action_name = 'arrival_confirmed'
        else:
            if booking_type == 'managed':
                return JsonResponse({
                    'error': 'Managed-hostel departures must be completed through the checkout review and settlement process.',
                }, status=409)
            if not booking.arrival_confirmed_at:
                return JsonResponse({'error': 'Confirm the student arrival before recording departure.'}, status=409)
            if booking.departure_recorded_at:
                return JsonResponse({'error': 'Departure has already been recorded.'}, status=409)
            booking.departure_recorded_at = timezone.now()
            booking.departure_recorded_by = request.user
            booking.save(update_fields=('departure_recorded_at', 'departure_recorded_by'))
            action_name = 'departure_recorded'

        _record_activity(
            request.user,
            action_name,
            f'{request.user.get_username()} {action_name.replace("_", " ")} '
            f'for {booking_type} booking {booking.pk}.',
        )
        return JsonResponse({
            'id': booking.pk,
            'arrival_confirmed_at': (
                booking.arrival_confirmed_at.isoformat()
                if booking.arrival_confirmed_at else None
            ),
            'departure_recorded_at': (
                booking.departure_recorded_at.isoformat()
                if booking.departure_recorded_at else None
            ),
            'move_in_date': (
                booking.move_in_date.isoformat()
                if booking.move_in_date else None
            ),
        })


@require_POST
def caretaker_visitor_create(request):
    caretaker_error = _caretaker_required(request)
    if caretaker_error:
        return caretaker_error
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)
    hostel_fields, error = _caretaker_hostel_fields_for_payload(request.user, payload)
    if error:
        return error

    visitor_name = payload.get('visitor_name')
    resident_name = payload.get('resident_name')
    purpose = payload.get('purpose')
    if (
        not isinstance(visitor_name, str)
        or not visitor_name.strip()
        or len(visitor_name.strip()) > 120
        or not isinstance(resident_name, str)
        or not resident_name.strip()
        or len(resident_name.strip()) > 180
        or not isinstance(purpose, str)
        or not purpose.strip()
        or len(purpose.strip()) > 500
    ):
        return JsonResponse({
            'error': 'Enter the visitor name, resident name, and visit purpose within the allowed lengths.',
        }, status=400)

    visitor = CaretakerVisitorLog.objects.create(
        caretaker=request.user,
        visitor_name=visitor_name.strip(),
        resident_name=resident_name.strip(),
        purpose=purpose.strip(),
        **hostel_fields,
    )
    _record_activity(
        request.user,
        'visitor_registered',
        f'{request.user.get_username()} registered visitor log {visitor.pk}.',
    )
    return JsonResponse({
        'id': visitor.pk,
        'arrived_at': visitor.arrived_at.isoformat(),
    }, status=201)


@require_POST
def caretaker_visitor_checkout(request, visitor_id):
    caretaker_error = _caretaker_required(request)
    if caretaker_error:
        return caretaker_error
    visitor = get_object_or_404(
        CaretakerVisitorLog.objects.filter(_caretaker_hostel_scope(request.user)),
        pk=visitor_id,
    )
    if visitor.departed_at:
        return JsonResponse({'error': 'This visitor has already been checked out.'}, status=409)
    visitor.departed_at = timezone.now()
    visitor.departed_by = request.user
    visitor.save(update_fields=('departed_at', 'departed_by', 'updated_at'))
    _record_activity(
        request.user,
        'visitor_checked_out',
        f'{request.user.get_username()} checked out visitor log {visitor.pk}.',
    )
    return JsonResponse({
        'id': visitor.pk,
        'departed_at': visitor.departed_at.isoformat(),
    })


@require_POST
def caretaker_incident_create(request):
    caretaker_error = _caretaker_required(request)
    if caretaker_error:
        return caretaker_error
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)
    hostel_fields, error = _caretaker_hostel_fields_for_payload(request.user, payload)
    if error:
        return error

    category = payload.get('category')
    severity = payload.get('severity')
    subject = payload.get('subject')
    description = payload.get('description')
    if (
        not isinstance(category, str)
        or category not in dict(CaretakerIncidentReport.CATEGORY_CHOICES)
        or not isinstance(severity, str)
        or severity not in dict(CaretakerIncidentReport.SEVERITY_CHOICES)
        or not isinstance(subject, str)
        or not subject.strip()
        or len(subject.strip()) > 180
        or not isinstance(description, str)
        or not description.strip()
        or len(description.strip()) > 5000
    ):
        return JsonResponse({'error': 'Provide a valid incident category, severity, subject, and description.'}, status=400)

    incident = CaretakerIncidentReport.objects.create(
        caretaker=request.user,
        category=category,
        severity=severity,
        subject=subject.strip(),
        description=description.strip(),
        **hostel_fields,
    )
    _record_activity(
        request.user,
        'incident_reported',
        f'{request.user.get_username()} reported incident {incident.pk}.',
    )
    return JsonResponse({'id': incident.pk, 'status': incident.status}, status=201)


@require_POST
def caretaker_room_inspection_create(request):
    caretaker_error = _caretaker_required(request)
    if caretaker_error:
        return caretaker_error
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)
    hostel_fields, error = _caretaker_hostel_fields_for_payload(request.user, payload)
    if error:
        return error

    inspection_checklist = {
        'rooms_clean',
        'bathrooms_clean',
        'common_areas_clean',
        'safety_equipment_present',
    }
    checklist = payload.get('checklist')
    if (
        not isinstance(checklist, dict)
        or set(checklist) != inspection_checklist
        or any(type(value) is not bool for value in checklist.values())
    ):
        return JsonResponse({'error': 'Complete each room-inspection checklist item.'}, status=400)
    findings = payload.get('findings', '')
    inspection_date = payload.get('inspection_date')
    if not isinstance(findings, str) or len(findings) > 5000:
        return JsonResponse({'error': 'Inspection findings must be 5,000 characters or fewer.'}, status=400)
    if inspection_date:
        try:
            inspection_date = (
                parse_date(inspection_date)
                if isinstance(inspection_date, str)
                else None
            )
        except ValueError:
            inspection_date = None
        if inspection_date is None or inspection_date > timezone.localdate():
            return JsonResponse({'error': 'Enter a valid inspection date that is not in the future.'}, status=400)
    else:
        inspection_date = timezone.localdate()

    result = 'passed' if all(checklist.values()) else 'attention_required'
    inspection = CaretakerRoomInspection.objects.create(
        caretaker=request.user,
        checklist=checklist,
        findings=findings.strip(),
        inspection_date=inspection_date,
        result=result,
        **hostel_fields,
    )
    _record_activity(
        request.user,
        'room_inspection_completed',
        f'{request.user.get_username()} completed room inspection {inspection.pk}.',
    )
    return JsonResponse({
        'id': inspection.pk,
        'result': inspection.result,
    }, status=201)


def _caretaker_inventory_values(payload):
    name = payload.get('name')
    quantity = payload.get('quantity')
    condition = payload.get('condition')
    location = payload.get('location', '')
    notes = payload.get('notes', '')
    try:
        quantity_text = str(quantity).strip()
        parsed_quantity = int(quantity_text) if quantity_text.isdecimal() else None
    except (TypeError, ValueError):
        parsed_quantity = None
    if (
        not isinstance(name, str)
        or not name.strip()
        or len(name.strip()) > 160
        or parsed_quantity is None
        or parsed_quantity > 100000
        or not isinstance(condition, str)
        or condition not in dict(CaretakerInventoryItem.CONDITION_CHOICES)
        or not isinstance(location, str)
        or len(location) > 120
        or not isinstance(notes, str)
        or len(notes) > 2000
    ):
        return None, JsonResponse({'error': 'Provide a valid item name, quantity, condition, location, and notes.'}, status=400)
    return {
        'name': name.strip(),
        'quantity': parsed_quantity,
        'condition': condition,
        'location': location.strip(),
        'notes': notes.strip(),
    }, None


@require_POST
def caretaker_inventory_create(request):
    caretaker_error = _caretaker_required(request)
    if caretaker_error:
        return caretaker_error
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)
    hostel_fields, error = _caretaker_hostel_fields_for_payload(request.user, payload)
    if error:
        return error
    item_fields, error = _caretaker_inventory_values(payload)
    if error:
        return error

    item = CaretakerInventoryItem.objects.create(
        caretaker=request.user,
        updated_by=request.user,
        **hostel_fields,
        **item_fields,
    )
    _record_activity(
        request.user,
        'inventory_item_added',
        f'{request.user.get_username()} added hostel inventory item {item.pk}.',
    )
    return JsonResponse({'id': item.pk}, status=201)


@require_POST
def caretaker_inventory_update(request, item_id):
    caretaker_error = _caretaker_required(request)
    if caretaker_error:
        return caretaker_error
    item = get_object_or_404(
        CaretakerInventoryItem.objects.filter(_caretaker_hostel_scope(request.user)),
        pk=item_id,
    )
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)
    item_fields, error = _caretaker_inventory_values(payload)
    if error:
        return error
    for field, value in item_fields.items():
        setattr(item, field, value)
    item.updated_by = request.user
    item.save(update_fields=(*item_fields.keys(), 'updated_by', 'updated_at'))
    _record_activity(
        request.user,
        'inventory_item_updated',
        f'{request.user.get_username()} updated hostel inventory item {item.pk}.',
    )
    return JsonResponse({'id': item.pk, 'updated_at': item.updated_at.isoformat()})


@require_POST
def caretaker_announcement_create(request):
    caretaker_error = _caretaker_required(request)
    if caretaker_error:
        return caretaker_error
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)
    hostel_fields, error = _caretaker_hostel_fields_for_payload(request.user, payload)
    if error:
        return error
    title = payload.get('title')
    message = payload.get('message')
    expires_on = payload.get('expires_on')
    if (
        not isinstance(title, str)
        or not title.strip()
        or len(title.strip()) > 160
        or not isinstance(message, str)
        or not message.strip()
        or len(message.strip()) > 5000
    ):
        return JsonResponse({'error': 'Enter an announcement title and message within the allowed lengths.'}, status=400)
    if expires_on in ('', None):
        expires_on = None
    elif isinstance(expires_on, str):
        try:
            expires_on = parse_date(expires_on)
        except ValueError:
            expires_on = None
        if expires_on is None or expires_on < timezone.localdate():
            return JsonResponse({'error': 'Enter a valid expiration date that is today or later.'}, status=400)
    else:
        return JsonResponse({'error': 'Enter a valid expiration date.'}, status=400)

    announcement = CaretakerAnnouncement.objects.create(
        caretaker=request.user,
        title=title.strip(),
        message=message.strip(),
        expires_on=expires_on,
        **hostel_fields,
    )
    _record_activity(
        request.user,
        'announcement_published',
        f'{request.user.get_username()} published hostel announcement {announcement.pk}.',
    )
    return JsonResponse({'id': announcement.pk}, status=201)


@require_POST
def admin_incident_decision(request, incident_id):
    admin_error = _admin_required(request)
    if admin_error:
        return admin_error
    payload = _read_json_object(request)
    status = payload.get('status') if payload else None
    note = payload.get('admin_note', '') if payload else ''
    if (
        not isinstance(status, str)
        or status not in dict(CaretakerIncidentReport.STATUS_CHOICES)
        or not isinstance(note, str)
        or len(note) > 5000
    ):
        return JsonResponse({'error': 'Choose a valid incident status and response.'}, status=400)

    incident = get_object_or_404(CaretakerIncidentReport, pk=incident_id)
    incident.status = status
    incident.admin_note = note.strip()
    incident.reviewed_by = request.user
    incident.reviewed_at = timezone.now()
    incident.save(update_fields=(
        'status',
        'admin_note',
        'reviewed_by',
        'reviewed_at',
        'updated_at',
    ))
    _record_activity(
        request.user,
        f'incident_{status}',
        f'Incident report {incident.pk} was marked {status}.',
    )
    return JsonResponse({
        'id': incident.pk,
        'status': incident.status,
        'reviewed_at': incident.reviewed_at.isoformat(),
    })


@require_POST
def caretaker_report_maintenance(request):
    caretaker_error = _caretaker_required(request)
    if caretaker_error:
        return caretaker_error
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)
    kind = payload.get('kind')
    room_or_area = payload.get('room_or_area', '')
    subject = payload.get('subject')
    description = payload.get('description')
    if (
        not isinstance(room_or_area, str)
        or len(room_or_area) > 120
        or not isinstance(subject, str)
        or not subject.strip()
        or len(subject.strip()) > 180
        or not isinstance(description, str)
        or not description.strip()
        or len(description.strip()) > 10000
    ):
        return JsonResponse({'error': 'Enter a subject and description within the allowed lengths.'}, status=400)

    assignments = CaretakerHostelAssignment.objects.filter(caretaker=request.user)
    hostel_fields = {}
    if kind == 'campus':
        slug = payload.get('slug')
        if not isinstance(slug, str) or not assignments.filter(campus_hostel_slug=slug).exists():
            return JsonResponse({'error': 'You are not assigned to that campus hostel.'}, status=403)
        if slug not in HOSTELS_BY_SLUG:
            return JsonResponse({'error': 'Choose a valid campus hostel.'}, status=400)
        hostel_fields['campus_hostel_slug'] = slug
    elif kind == 'managed':
        hostel_id = payload.get('id')
        try:
            hostel_id = int(hostel_id)
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Choose a valid owner-managed hostel.'}, status=400)
        hostel = assignments.filter(
            owner_hostel_id=hostel_id,
            owner_hostel__status='approved',
        ).select_related('owner_hostel').first()
        if hostel is None:
            return JsonResponse({'error': 'You are not assigned to that approved hostel.'}, status=403)
        hostel_fields['owner_hostel'] = hostel.owner_hostel
    else:
        return JsonResponse({'error': 'Choose a valid hostel type.'}, status=400)

    issue = MaintenanceIssue.objects.create(
        caretaker=request.user,
        room_or_area=room_or_area.strip(),
        subject=subject.strip(),
        description=description.strip(),
        **hostel_fields,
    )
    _record_activity(
        request.user,
        'maintenance_reported',
        f'{request.user.get_username()} reported maintenance issue {issue.pk}.',
    )
    return JsonResponse({'id': issue.pk, 'status': issue.status}, status=201)


@require_POST
def admin_maintenance_decision(request, issue_id):
    admin_error = _admin_required(request)
    if admin_error:
        return admin_error
    payload = _read_json_object(request)
    status = payload.get('status') if payload else None
    note = payload.get('admin_note', '') if payload else ''
    if (
        status not in ('reported', 'in_progress', 'resolved')
        or not isinstance(note, str)
        or len(note) > 5000
    ):
        return JsonResponse({'error': 'Choose a valid issue status and note.'}, status=400)
    issue = get_object_or_404(MaintenanceIssue, pk=issue_id)
    issue.status = status
    issue.admin_note = note.strip()
    issue.save(update_fields=('status', 'admin_note', 'updated_at'))
    _record_activity(
        request.user,
        f'maintenance_{status}',
        f'Maintenance issue {issue.pk} was marked {status}.',
    )
    return JsonResponse({'id': issue.pk, 'status': issue.status})


@require_POST
def admin_contact_message_review(request, message_id):
    admin_error = _admin_required(request)
    if admin_error:
        return admin_error
    message = get_object_or_404(ContactMessage, pk=message_id)
    if not message.is_reviewed:
        message.is_reviewed = True
        message.save(update_fields=('is_reviewed',))
        _record_activity(
            request.user,
            'contact_message_reviewed',
            f'{request.user.get_username()} reviewed contact message {message.pk}.',
        )
    return JsonResponse({'id': message.pk, 'is_reviewed': message.is_reviewed})


@require_POST
def admin_account_activation(request, user_id):
    admin_error = _admin_required(request)
    if admin_error:
        return admin_error
    payload = _read_json_object(request)
    if payload is None or not isinstance(payload.get('is_active'), bool):
        return JsonResponse({'error': 'Provide an account active status.'}, status=400)

    User = get_user_model()
    account = get_object_or_404(User, pk=user_id)
    if account.pk == request.user.pk:
        return JsonResponse({'error': 'You cannot deactivate your own account.'}, status=400)
    if account.is_staff or account.is_superuser or UserProfile.objects.filter(
        user=account,
        role='system_admin',
    ).exists():
        return JsonResponse({'error': 'Administrator accounts cannot be managed here.'}, status=403)
    account.is_active = payload['is_active']
    account.save(update_fields=('is_active',))
    action = 'account_activated' if account.is_active else 'account_deactivated'
    _record_activity(
        request.user,
        action,
        f'{request.user.get_username()} changed {account.get_username()} account access.',
    )
    return JsonResponse({'id': account.pk, 'is_active': account.is_active})


@require_POST
def admin_student_verification(request, user_id):
    admin_error = _admin_required(request)
    if admin_error:
        return admin_error
    payload = _read_json_object(request)
    action = payload.get('action') if payload else None
    note = payload.get('admin_note', '') if payload else ''
    if (
        action not in ('approve', 'reject')
        or not isinstance(note, str)
        or len(note) > 500
        or (action == 'reject' and not note.strip())
    ):
        return JsonResponse(
            {'error': 'Choose approve or reject; rejected applications need a review note.'},
            status=400,
        )

    profile = get_object_or_404(
        UserProfile.objects.select_related('user'),
        user_id=user_id,
        role='student',
    )
    if profile.student_verification_status == 'approved':
        return JsonResponse({'error': 'This student has already been approved.'}, status=409)
    if action == 'approve' and not profile.student_verification_document:
        return JsonResponse({'error': 'A student verification document is required for approval.'}, status=400)

    profile.student_verification_status = 'approved' if action == 'approve' else 'rejected'
    profile.student_verification_note = note.strip()
    profile.student_verification_reviewed_at = timezone.now()
    profile.save(update_fields=(
        'student_verification_status',
        'student_verification_note',
        'student_verification_reviewed_at',
    ))
    _record_activity(
        request.user,
        f'student_verification_{profile.student_verification_status}',
        f'{request.user.get_username()} {profile.student_verification_status} student {profile.user.get_username()}.',
    )
    return JsonResponse({
        'user_id': profile.user_id,
        'student_verification_status': profile.student_verification_status,
    })


@require_GET
def admin_student_verification_document(request, user_id):
    admin_error = _admin_required(request)
    if admin_error:
        return admin_error
    profile = get_object_or_404(
        UserProfile,
        user_id=user_id,
        role='student',
    )
    if not profile.student_verification_document:
        return JsonResponse({'error': 'No student verification document was submitted.'}, status=404)
    try:
        document = profile.student_verification_document.open('rb')
    except FileNotFoundError:
        return JsonResponse({'error': 'The student verification document could not be found.'}, status=404)

    extension = profile.student_verification_document.name.rsplit('.', 1)[-1].lower()
    content_type = {
        'pdf': 'application/pdf',
        'png': 'image/png',
        'jpg': 'image/jpeg',
        'jpeg': 'image/jpeg',
    }.get(extension, 'application/octet-stream')
    return FileResponse(
        document,
        as_attachment=True,
        filename=f'student-verification-{user_id}.{extension}',
        content_type=content_type,
    )


@require_POST
def admin_hostel_decision(request, hostel_id):
    admin_error = _admin_required(request)
    if admin_error:
        return admin_error
    payload = _read_json_object(request)
    action = payload.get('action') if payload else None
    note = payload.get('admin_note', '') if payload else ''
    if action not in ('approve', 'reject') or not isinstance(note, str) or len(note) > 500:
        return JsonResponse({'error': 'Choose approve or reject and provide a valid note.'}, status=400)

    hostel = get_object_or_404(OwnerHostel, pk=hostel_id)
    hostel.status = 'approved' if action == 'approve' else 'rejected'
    hostel.admin_note = note.strip()
    hostel.verified_at = timezone.now()
    hostel.save(update_fields=('status', 'admin_note', 'verified_at'))
    _record_activity(
        request.user,
        f'hostel_{hostel.status}',
        f'{hostel.name} was {hostel.status} by {request.user.get_username()}.',
    )
    return JsonResponse({'id': hostel.pk, 'status': hostel.status})


@require_POST
def submit_complaint(request):
    student_error = _student_required(request)
    if student_error:
        return student_error
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)
    subject = payload.get('subject')
    description = payload.get('description')
    booking_id = payload.get('booking_id')
    if (
        not isinstance(subject, str)
        or not subject.strip()
        or len(subject.strip()) > 180
        or not isinstance(description, str)
        or not description.strip()
        or len(description.strip()) > 10000
    ):
        return JsonResponse({'error': 'Enter a subject and description within the allowed lengths.'}, status=400)

    booking = None
    if booking_id not in (None, ''):
        try:
            booking = get_object_or_404(Booking, pk=int(booking_id), user=request.user)
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Choose a valid booking.'}, status=400)
    complaint = Complaint.objects.create(
        student=request.user,
        booking=booking,
        subject=subject.strip(),
        description=description.strip(),
    )
    _record_activity(
        request.user,
        'complaint_submitted',
        f'{request.user.get_username()} submitted complaint {complaint.pk}.',
    )
    return JsonResponse({'id': complaint.pk, 'status': complaint.status}, status=201)


@require_POST
def admin_complaint_decision(request, complaint_id):
    admin_error = _admin_required(request)
    if admin_error:
        return admin_error
    payload = _read_json_object(request)
    status = payload.get('status') if payload else None
    response_text = payload.get('admin_response', '') if payload else ''
    if (
        status not in ('investigating', 'resolved', 'dismissed')
        or not isinstance(response_text, str)
        or len(response_text) > 5000
    ):
        return JsonResponse({'error': 'Choose a valid complaint status and response.'}, status=400)

    complaint = get_object_or_404(Complaint, pk=complaint_id)
    complaint.status = status
    complaint.admin_response = response_text.strip()
    complaint.save(update_fields=('status', 'admin_response', 'updated_at'))
    _record_activity(
        request.user,
        f'complaint_{status}',
        f'Complaint {complaint.pk} was marked {status}.',
    )
    return JsonResponse({'id': complaint.pk, 'status': complaint.status})


@require_GET
def finance_dashboard(request):
    finance_error = _finance_required(request)
    if finance_error:
        return finance_error

    payments = []
    for payment in Payment.objects.select_related('booking__user').order_by('-created_at'):
        booking = payment.booking
        payments.append({
            'id': payment.pk,
            'source_type': 'campus',
            'booking_id': booking.pk,
            'payer': booking.user.get_username() if booking.user else booking.guest_name,
            'property': booking.hostel_name,
            'amount': str(payment.amount),
            'status': payment.status,
            'method': 'M-Pesa',
            'reference': payment.receipt_number or payment.checkout_request_id or 'Not issued',
            'paid_at': (payment.paid_at or payment.created_at).isoformat(),
            'finance_verified_at': (
                payment.finance_verified_at.isoformat()
                if payment.finance_verified_at else ''
            ),
            'finance_verified_by': (
                payment.finance_verified_by.get_username()
                if payment.finance_verified_by else ''
            ),
        })
    for payment in OwnerRentPayment.objects.select_related(
        'booking__student',
        'booking__bed__room__building__hostel',
        'finance_verified_by',
    ).order_by('-paid_at'):
        booking = payment.booking
        payments.append({
            'id': payment.pk,
            'source_type': 'owner_rent',
            'booking_id': booking.pk,
            'payer': booking.student.get_username(),
            'property': booking.bed.room.building.hostel.name,
            'amount': str(payment.amount),
            'payment_type': payment.payment_type,
            'status': 'recorded',
            'method': payment.get_method_display(),
            'reference': payment.reference or 'Not provided',
            'paid_at': payment.paid_at.isoformat(),
            'finance_verified_at': (
                payment.finance_verified_at.isoformat()
                if payment.finance_verified_at else ''
            ),
            'finance_verified_by': (
                payment.finance_verified_by.get_username()
                if payment.finance_verified_by else ''
            ),
        })
    payments.sort(key=lambda payment: payment['paid_at'], reverse=True)

    rent_balances = []
    overdue_total = Decimal('0.00')
    outstanding_total = Decimal('0.00')
    outstanding_deposit_total = Decimal('0.00')
    today = timezone.localdate()
    approved_bookings = OwnerBooking.objects.filter(status='approved').select_related(
        'student',
        'bed__room__building__hostel',
    ).prefetch_related(
        'rent_payments__refunds',
        'rent_payments__finance_verified_by',
    )
    for booking in approved_bookings:
        hostel = booking.bed.room.building.hostel
        paid = _owner_net_rent_paid(booking)
        rent_due = booking.rent_due_amount or hostel.rent_amount
        balance = max(rent_due - paid, Decimal('0.00'))
        deposit_paid = _net_rent_payments(booking.rent_payments.all(), 'deposit')
        deposit_balance = max(booking.deposit_due_amount - deposit_paid, Decimal('0.00'))
        if balance <= 0 and deposit_balance <= 0:
            continue
        overdue = booking.check_in < today
        outstanding_total += balance
        if overdue:
            overdue_total += balance
        outstanding_deposit_total += deposit_balance
        rent_balances.append({
            'booking_id': booking.pk,
            'student': booking.student.get_username(),
            'hostel': hostel.name,
            'room': booking.bed.room.code,
            'bed': booking.bed.code,
            'due_date': booking.check_in.isoformat(),
            'rent_due': str(rent_due),
            'rent_paid': str(paid),
            'rent_balance': str(balance),
            'deposit_due': str(booking.deposit_due_amount),
            'deposit_paid': str(deposit_paid),
            'deposit_balance': str(deposit_balance),
            'overdue': overdue,
        })
    rent_balances.sort(key=lambda balance: (not balance['overdue'], balance['due_date']))

    campus_income = Payment.objects.filter(status='paid').aggregate(
        total=Sum('amount'),
    )['total'] or 0
    rent_income = OwnerRentPayment.objects.filter(payment_type='rent').aggregate(
        total=Sum('amount'),
    )['total'] or Decimal('0.00')
    deposit_income = OwnerRentPayment.objects.filter(payment_type='deposit').aggregate(
        total=Sum('amount'),
    )['total'] or Decimal('0.00')
    campus_verified = Payment.objects.filter(
        status='paid',
        finance_verified_at__isnull=False,
    ).aggregate(total=Sum('amount'))['total'] or 0
    rent_verified = OwnerRentPayment.objects.filter(
        payment_type='rent',
        finance_verified_at__isnull=False,
    ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    deposit_verified = OwnerRentPayment.objects.filter(
        payment_type='deposit',
        finance_verified_at__isnull=False,
    ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    refunds = PaymentRefund.objects.select_related(
        'approved_by',
        'processed_by',
        'campus_payment__booking__user',
        'owner_rent_payment__booking__student',
        'owner_rent_payment__booking__bed__room__building__hostel',
    )
    return JsonResponse({
        'metrics': {
            'campus_income': str(campus_income),
            'rent_income': str(rent_income),
            'deposit_income': str(deposit_income),
            'total_income': str(Decimal(str(campus_income)) + rent_income + deposit_income),
            'verified_income': str(
                Decimal(str(campus_verified)) + rent_verified + deposit_verified
            ),
            'unverified_payments': Payment.objects.filter(
                status='paid',
                finance_verified_at__isnull=True,
            ).count() + OwnerRentPayment.objects.filter(
                finance_verified_at__isnull=True,
            ).count(),
            'outstanding_rent': str(outstanding_total),
            'outstanding_deposits': str(outstanding_deposit_total),
            'overdue_rent': str(overdue_total),
            'refunds_to_process': refunds.filter(status='approved').count(),
        },
        'payments': payments,
        'rent_balances': rent_balances,
        'refunds': [_payment_refund_payload(refund) for refund in refunds],
    })


@require_POST
def finance_verify_payment(request, source_type, payment_id):
    finance_error = _finance_required(request)
    if finance_error:
        return finance_error
    now = timezone.now()
    with transaction.atomic():
        if source_type == 'campus':
            payment = get_object_or_404(
                Payment.objects.select_for_update().select_related('booking'),
                pk=payment_id,
            )
            if payment.status != 'paid':
                return JsonResponse(
                    {'error': 'Only confirmed M-Pesa payments can be verified.'},
                    status=409,
                )
        elif source_type == 'owner_rent':
            payment = get_object_or_404(
                OwnerRentPayment.objects.select_for_update().select_related('booking'),
                pk=payment_id,
            )
        else:
            return JsonResponse({'error': 'Choose a valid payment source.'}, status=400)
        if payment.finance_verified_at:
            return JsonResponse({'error': 'This payment has already been verified.'}, status=409)
        payment.finance_verified_at = now
        payment.finance_verified_by = request.user
        payment.save(update_fields=('finance_verified_at', 'finance_verified_by'))
        if source_type == 'campus':
            _notify_caretakers_of_verified_payment(
                'campus',
                payment.booking,
                payment.amount,
                payment.receipt_number or payment.checkout_request_id or 'Not issued',
                payment.phone_number,
                payment.paid_at,
                payment.finance_verified_at,
                request.user,
            )
        else:
            booking = OwnerBooking.objects.select_for_update().get(
                pk=payment.booking_id,
            )
            summary = _caretaker_payment_summary(booking, 'managed')
            if summary['verified_satisfied']:
                verified_payments = list(
                    OwnerRentPayment.objects.filter(
                        booking=booking,
                        finance_verified_at__isnull=False,
                    ).order_by('paid_at')
                )
                receipt_references = list(dict.fromkeys(
                    item.reference for item in verified_payments if item.reference
                ))
                mpesa_payment = OwnerMpesaPayment.objects.filter(
                    booking=booking,
                    status='paid',
                ).order_by('-paid_at').first()
                _notify_caretakers_of_verified_payment(
                    'managed',
                    booking,
                    summary['verified_paid'],
                    ', '.join(receipt_references) or 'Not provided',
                    mpesa_payment.phone_number if mpesa_payment else '',
                    max(item.paid_at for item in verified_payments),
                    max(item.finance_verified_at for item in verified_payments),
                    request.user,
                )
        _record_activity(
            request.user,
            'payment_finance_verified',
            f'{request.user.get_username()} verified {source_type} payment {payment.pk}.',
        )
    return JsonResponse({
        'message': 'Payment marked as verified.',
        'verified_at': now.isoformat(),
    })


@require_POST
def admin_approve_refund(request):
    admin_error = _admin_required(request)
    if admin_error:
        return admin_error
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)

    source_type = payload.get('source_type')
    payment_id = payload.get('payment_id')
    reason = payload.get('reason')
    if (
        source_type not in ('campus', 'owner_rent')
        or isinstance(payment_id, bool)
        or not isinstance(payment_id, int)
        or payment_id < 1
        or not isinstance(reason, str)
        or not reason.strip()
        or len(reason.strip()) > 500
    ):
        return JsonResponse(
            {'error': 'Choose a payment and provide a refund reason of 500 characters or fewer.'},
            status=400,
        )
    try:
        amount = Decimal(str(payload.get('amount')))
        rounded_amount = amount.quantize(Decimal('0.01'))
    except (InvalidOperation, TypeError, ValueError):
        return JsonResponse({'error': 'Enter a valid refund amount in KES.'}, status=400)
    if (
        not amount.is_finite()
        or amount <= 0
        or amount > Decimal('99999999.99')
        or amount != rounded_amount
    ):
        return JsonResponse({'error': 'Refund amount must be positive and have at most two decimal places.'}, status=400)

    with transaction.atomic():
        if source_type == 'campus':
            payment = get_object_or_404(
                Payment.objects.select_for_update().select_related('booking'),
                pk=payment_id,
            )
            if payment.status != 'paid':
                return JsonResponse(
                    {'error': 'Only confirmed M-Pesa payments can be refunded.'},
                    status=409,
                )
            if not payment.finance_verified_at:
                return JsonResponse(
                    {'error': 'A finance officer must verify the payment before a refund can be approved.'},
                    status=409,
                )
            refunded = PaymentRefund.objects.filter(
                campus_payment=payment,
            ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
            original_amount = Decimal(payment.amount)
            refund = PaymentRefund(
                campus_payment=payment,
                amount=amount,
            )
        else:
            payment = get_object_or_404(
                OwnerRentPayment.objects.select_for_update(),
                pk=payment_id,
            )
            if not payment.finance_verified_at:
                return JsonResponse(
                    {'error': 'A finance officer must verify the payment before a refund can be approved.'},
                    status=409,
                )
            refunded = PaymentRefund.objects.filter(
                owner_rent_payment=payment,
            ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
            original_amount = payment.amount
            refund = PaymentRefund(
                owner_rent_payment=payment,
                amount=amount,
            )
        remaining_refundable = original_amount - refunded
        if amount > remaining_refundable:
            return JsonResponse(
                {'error': f'Refund exceeds the remaining refundable amount of KES {remaining_refundable}.'},
                status=400,
            )
        refund.reason = reason.strip()
        refund.approved_by = request.user
        refund.save()
        _record_activity(
            request.user,
            'payment_refund_approved',
            f'{request.user.get_username()} approved a KES {refund.amount} refund for {source_type} payment {payment.pk}.',
        )
    refund = PaymentRefund.objects.select_related(
        'approved_by',
        'processed_by',
        'campus_payment__booking__user',
        'owner_rent_payment__booking__student',
        'owner_rent_payment__booking__bed__room__building__hostel',
    ).get(pk=refund.pk)
    return JsonResponse(_payment_refund_payload(refund), status=201)


@require_POST
def finance_process_refund(request, refund_id):
    finance_error = _finance_required(request)
    if finance_error:
        return finance_error
    payload = _read_json_object(request)
    reference = payload.get('external_reference') if payload else None
    if not isinstance(reference, str) or not reference.strip() or len(reference.strip()) > 120:
        return JsonResponse(
            {'error': 'Enter the external transfer reference (maximum 120 characters).'},
            status=400,
        )
    now = timezone.now()
    with transaction.atomic():
        refund = get_object_or_404(
            PaymentRefund.objects.select_for_update(),
            pk=refund_id,
        )
        if refund.status != 'approved':
            return JsonResponse(
                {'error': 'Only administrator-approved refunds can be processed.'},
                status=409,
            )
        refund.status = 'processed'
        refund.processed_by = request.user
        refund.processed_at = now
        refund.external_reference = reference.strip()
        refund.save(update_fields=(
            'status',
            'processed_by',
            'processed_at',
            'external_reference',
        ))
        _record_activity(
            request.user,
            'payment_refund_processed',
            f'{request.user.get_username()} recorded processing of refund {refund.pk} using reference {refund.external_reference}.',
        )
    return JsonResponse({
        'message': 'Refund processing recorded.',
        'processed_at': now.isoformat(),
    })


def _spreadsheet_safe_cell(value):
    value = str(value)
    if value.startswith(('=', '+', '-', '@', '\t', '\r')):
        return f"'{value}"
    return value


def _report_csv(filename, headings):
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow(headings)
    return response, writer


def _write_report_row(writer, values):
    writer.writerow([
        _spreadsheet_safe_cell(value if value is not None else '')
        for value in values
    ])


@require_GET
def finance_report(request):
    finance_error = _finance_required(request)
    if finance_error:
        return finance_error

    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="hostel-financial-statement.csv"'
    writer = csv.writer(response)
    writer.writerow((
        'Record type',
        'Direction',
        'Date',
        'Booking',
        'Payer',
        'Property',
        'Status',
        'Method',
        'Reference',
        'Amount KES',
        'Finance verified by',
        'Finance verified at',
        'Refund approved by',
        'Refund processed by',
    ))
    campus_income = Payment.objects.filter(status='paid').aggregate(total=Sum('amount'))['total'] or 0
    rent_income = OwnerRentPayment.objects.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    processed_refunds = PaymentRefund.objects.filter(status='processed').aggregate(
        total=Sum('amount'),
    )['total'] or Decimal('0.00')
    summary_rows = (
        ('Summary', 'Campus M-Pesa income', 'IN', campus_income),
        ('Summary', 'Managed-hostel rent recorded', 'IN', rent_income),
        ('Summary', 'Refunds approved but not processed', 'PENDING', PaymentRefund.objects.filter(
            status='approved',
        ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')),
        ('Summary', 'Refunds processed', 'OUT', processed_refunds),
        ('Summary', 'Net income after processed refunds', 'NET', Decimal(str(campus_income)) + rent_income - processed_refunds),
    )
    for row_type, description, direction, amount in summary_rows:
        writer.writerow([_spreadsheet_safe_cell(value) for value in (
            row_type,
            direction,
            '',
            '',
            '',
            description,
            '',
            '',
            '',
            amount,
            '',
            '',
            '',
            '',
        )])

    for payment in Payment.objects.select_related(
        'booking__user',
        'finance_verified_by',
    ).order_by('created_at'):
        booking = payment.booking
        writer.writerow([_spreadsheet_safe_cell(value) for value in (
            'Campus payment',
            'IN',
            (payment.paid_at or payment.created_at).isoformat(),
            booking.pk,
            booking.user.get_username() if booking.user else booking.guest_name,
            booking.hostel_name,
            payment.status,
            'M-Pesa',
            payment.receipt_number or payment.checkout_request_id or 'Not issued',
            payment.amount,
            payment.finance_verified_by.get_username() if payment.finance_verified_by else 'Not reviewed',
            payment.finance_verified_at.isoformat() if payment.finance_verified_at else '',
            '',
            '',
        )])
    for payment in OwnerRentPayment.objects.select_related(
        'booking__student',
        'booking__bed__room__building__hostel',
        'finance_verified_by',
    ).order_by('paid_at'):
        booking = payment.booking
        writer.writerow([_spreadsheet_safe_cell(value) for value in (
            'Managed-hostel rent',
            'IN',
            payment.paid_at.isoformat(),
            booking.pk,
            booking.student.get_username(),
            booking.bed.room.building.hostel.name,
            'recorded',
            payment.get_method_display(),
            payment.reference or 'Not provided',
            payment.amount,
            payment.finance_verified_by.get_username() if payment.finance_verified_by else 'Not reviewed',
            payment.finance_verified_at.isoformat() if payment.finance_verified_at else '',
            '',
            '',
        )])
    refunds = PaymentRefund.objects.select_related(
        'approved_by',
        'processed_by',
        'campus_payment__booking__user',
        'owner_rent_payment__booking__student',
        'owner_rent_payment__booking__bed__room__building__hostel',
    ).order_by('approved_at')
    for refund in refunds:
        if refund.campus_payment_id:
            booking = refund.campus_payment.booking
            payer = booking.user.get_username() if booking.user else booking.guest_name
            property_name = booking.hostel_name
        else:
            booking = refund.owner_rent_payment.booking
            payer = booking.student.get_username()
            property_name = booking.bed.room.building.hostel.name
        writer.writerow([_spreadsheet_safe_cell(value) for value in (
            'Refund',
            'OUT' if refund.status == 'processed' else 'PENDING',
            refund.processed_at.isoformat() if refund.processed_at else refund.approved_at.isoformat(),
            booking.pk,
            payer,
            property_name,
            refund.status,
            '',
            refund.external_reference or refund.reason,
            refund.amount,
            '',
            '',
            refund.approved_by.get_username() if refund.approved_by else '',
            refund.processed_by.get_username() if refund.processed_by else '',
        )])
    return response


@require_GET
def admin_report(request):
    admin_error = _admin_required(request)
    if admin_error:
        return admin_error

    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="hostel-platform-report.csv"'
    writer = csv.writer(response)
    writer.writerow(('Section', 'Name', 'Status', 'Details', 'Created'))
    metrics = {
        'students': UserProfile.objects.filter(role='student').count(),
        'hostel_owners': UserProfile.objects.filter(role='hostel_owner', is_seeded_owner=True).count(),
        'caretakers': UserProfile.objects.filter(role='caretaker').count(),
        'finance_officers': UserProfile.objects.filter(role='finance_officer').count(),
        'hostels': OwnerHostel.objects.count(),
        'bookings': Booking.objects.count() + OwnerBooking.objects.count(),
        'payments': Payment.objects.count() + OwnerRentPayment.objects.count(),
        'complaints': Complaint.objects.count(),
        'open_maintenance_issues': MaintenanceIssue.objects.filter(
            status__in=('reported', 'in_progress'),
        ).count(),
    }
    for name, value in metrics.items():
        writer.writerow(('Platform metric', name, value, '', ''))
    for hostel in OwnerHostel.objects.select_related('owner').order_by('name'):
        writer.writerow((
            'Hostel',
            hostel.name,
            hostel.status,
            f'Owner: {hostel.owner.get_username()}; Location: {hostel.location}; Rent KES {hostel.rent_amount}',
            hostel.created_at.isoformat(),
        ))
    for complaint in Complaint.objects.select_related('student').order_by('-created_at'):
        writer.writerow((
            'Complaint',
            complaint.subject,
            complaint.status,
            f'Student: {complaint.student.get_username()}; {complaint.description}',
            complaint.created_at.isoformat(),
        ))
    for booking in Booking.objects.select_related('room').order_by('-created_at'):
        writer.writerow((
            'Campus booking',
            f'{booking.hostel_name} booking {booking.pk}',
            booking.status,
            f'Guest: {booking.guest_name}; Room: {booking.room.code if booking.room else "Not assigned"}; '
            f'Dates: {booking.check_in} to {booking.check_out}; '
            f'Arrival: {booking.arrival_confirmed_at or "Not confirmed"}; '
            f'Departure: {booking.departure_recorded_at or "Not recorded"}',
            booking.created_at.isoformat(),
        ))
    for booking in OwnerBooking.objects.select_related(
        'student',
        'bed__room__building__hostel',
    ).order_by('-created_at'):
        hostel = booking.bed.room.building.hostel
        writer.writerow((
            'Managed-hostel booking',
            f'{hostel.name} booking {booking.pk}',
            booking.status,
            f'Student: {booking.student.get_username()}; Bed: {booking.bed.code}; '
            f'Dates: {booking.check_in} to {booking.check_out}; '
            f'Arrival: {booking.arrival_confirmed_at or "Not confirmed"}; '
            f'Departure: {booking.departure_recorded_at or "Not recorded"}',
            booking.created_at.isoformat(),
        ))
    for payment in Payment.objects.select_related('booking').order_by('-created_at'):
        writer.writerow((
            'M-Pesa payment',
            f'Payment {payment.pk}',
            payment.status,
            f'Booking: {payment.booking_id}; Amount KES {payment.amount}; '
            f'Receipt: {payment.receipt_number or "Not issued"}',
            payment.created_at.isoformat(),
        ))
    for payment in OwnerRentPayment.objects.select_related(
        'booking__student',
        'booking__bed__room__building__hostel',
    ).order_by('-paid_at'):
        hostel = payment.booking.bed.room.building.hostel
        writer.writerow((
            f'Managed-hostel {payment.payment_type} payment',
            f'Payment {payment.pk}',
            payment.method,
            f'Hostel: {hostel.name}; Student: {payment.booking.student.get_username()}; '
            f'Amount KES {payment.amount}; Type: {payment.payment_type}; '
            f'Reference: {payment.reference or "Not provided"}',
            payment.paid_at.isoformat(),
        ))
    for user in get_user_model().objects.filter(is_staff=False, is_superuser=False).order_by('username'):
        profile = UserProfile.objects.filter(user=user).first()
        if profile and profile.role == 'system_admin':
            continue
        writer.writerow((
            'Account',
            user.get_username(),
            'active' if user.is_active else 'inactive',
            _role_from_profile(profile),
            user.date_joined.isoformat(),
        ))
        if profile and profile.role == 'caretaker':
            assignments = _caretaker_assignment_payload(user)
            writer.writerow((
                'Caretaker assignments',
                user.get_username(),
                'active' if user.is_active else 'inactive',
                '; '.join(item['name'] for item in assignments),
                user.date_joined.isoformat(),
            ))
    for issue in MaintenanceIssue.objects.select_related(
        'caretaker',
        'owner_hostel',
    ).order_by('-created_at'):
        hostel_name = (
            issue.owner_hostel.name
            if issue.owner_hostel
            else HOSTELS_BY_SLUG[issue.campus_hostel_slug]['name']
        )
        writer.writerow((
            'Maintenance issue',
            issue.subject,
            issue.status,
            f'Hostel: {hostel_name}; Room/area: {issue.room_or_area}; '
            f'Caretaker: {issue.caretaker.get_username() if issue.caretaker else "Former caretaker"}; '
            f'{issue.description}; Admin note: {issue.admin_note}',
            issue.created_at.isoformat(),
        ))
    return response


@require_GET
def student_report(request):
    if not request.user.is_authenticated:
        return _auth_required()
    if _user_role(request.user) != 'student':
        return JsonResponse({'error': 'A student account is required.'}, status=403)

    response, writer = _report_csv(
        'student-accommodation-report.csv',
        (
            'Record type',
            'Reference',
            'Hostel',
            'Room / bed',
            'Check-in',
            'Check-out',
            'Status',
            'Amount KES',
            'Payment method',
            'Payment reference',
            'Date',
            'Details',
        ),
    )
    campus_payments = {
        payment.booking_id: payment
        for payment in Payment.objects.filter(
            booking__user=request.user,
        ).select_related('booking')
    }
    campus_bookings = Booking.objects.filter(
        user=request.user,
        managed_booking__isnull=True,
    ).select_related('room', 'bed').order_by('-created_at')
    for booking in campus_bookings:
        payment = campus_payments.get(booking.pk)
        _write_report_row(writer, (
            'Campus booking',
            booking.pk,
            booking.hostel_name,
            ' / '.join(filter(None, (
                booking.room.code if booking.room else '',
                booking.bed.code if booking.bed else '',
            ))),
            booking.check_in.isoformat(),
            booking.check_out.isoformat(),
            booking.status,
            payment.amount if payment else booking.amount_due,
            'M-Pesa' if payment else '',
            payment.receipt_number or payment.checkout_request_id if payment else '',
            (payment.paid_at or payment.created_at).isoformat() if payment else booking.created_at.isoformat(),
            payment.status if payment else 'No payment record',
        ))

    managed_bookings = OwnerBooking.objects.filter(
        student=request.user,
    ).select_related(
        'bed__room__building__hostel',
    ).prefetch_related('rent_payments').order_by('-created_at')
    for booking in managed_bookings:
        hostel = booking.bed.room.building.hostel
        _write_report_row(writer, (
            'Managed-hostel booking',
            booking.pk,
            hostel.name,
            f'{booking.bed.room.code} / {booking.bed.code}',
            booking.check_in.isoformat(),
            booking.check_out.isoformat(),
            booking.status,
            booking.initial_amount,
            '',
            '',
            booking.created_at.isoformat(),
            (
                f'Rent due: KES {booking.rent_due_amount}; '
                f'Deposit due: KES {booking.deposit_due_amount}'
            ),
        ))
        for payment in booking.rent_payments.all():
            _write_report_row(writer, (
                f'{payment.get_payment_type_display()} payment',
                booking.pk,
                hostel.name,
                f'{booking.bed.room.code} / {booking.bed.code}',
                booking.check_in.isoformat(),
                booking.check_out.isoformat(),
                'recorded',
                payment.amount,
                payment.get_method_display(),
                payment.reference,
                payment.paid_at.isoformat(),
                '',
            ))

    for complaint in Complaint.objects.filter(
        student=request.user,
    ).select_related('booking').order_by('-created_at'):
        _write_report_row(writer, (
            'Complaint',
            complaint.pk,
            complaint.booking.hostel_name if complaint.booking_id else '',
            '',
            '',
            '',
            complaint.status,
            '',
            '',
            '',
            complaint.created_at.isoformat(),
            f'{complaint.subject}: {complaint.description}',
        ))
    return response


@require_GET
def owner_report(request):
    owner_error = _owner_required(request)
    if owner_error:
        return owner_error

    response, writer = _report_csv(
        'hostel-owner-report.csv',
        (
            'Record type',
            'Reference',
            'Hostel',
            'Student',
            'Room / bed',
            'Check-in',
            'Check-out',
            'Status',
            'Amount KES',
            'Payment method',
            'Payment reference',
            'Date',
            'Details',
        ),
    )
    hostels = _owner_hostels_for(request.user)
    for hostel in hostels.order_by('name'):
        _write_report_row(writer, (
            'Hostel',
            hostel.pk,
            hostel.name,
            '',
            '',
            '',
            '',
            hostel.status,
            hostel.rent_amount,
            hostel.get_payment_frequency_display(),
            '',
            hostel.created_at.isoformat(),
            f'{hostel.location}; Monthly rent: {hostel.monthly_rent or "Not set"}',
        ))

    bookings = _owner_bookings_for(request.user).select_related(
        'student',
        'bed__room__building__hostel',
    ).order_by('-created_at')
    booking_ids = bookings.values_list('pk', flat=True)
    for booking in bookings:
        hostel = booking.bed.room.building.hostel
        _write_report_row(writer, (
            'Booking',
            booking.pk,
            hostel.name,
            booking.student.get_username(),
            f'{booking.bed.room.code} / {booking.bed.code}',
            booking.check_in.isoformat(),
            booking.check_out.isoformat(),
            booking.status,
            booking.initial_amount,
            '',
            '',
            booking.created_at.isoformat(),
            (
                f'Rent due: KES {booking.rent_due_amount}; '
                f'Deposit due: KES {booking.deposit_due_amount}'
            ),
        ))

    payments = OwnerRentPayment.objects.filter(
        booking_id__in=booking_ids,
    ).select_related(
        'booking__student',
        'booking__bed__room__building__hostel',
    ).order_by('-paid_at')
    for payment in payments:
        booking = payment.booking
        _write_report_row(writer, (
            f'{payment.get_payment_type_display()} payment',
            booking.pk,
            booking.bed.room.building.hostel.name,
            booking.student.get_username(),
            f'{booking.bed.room.code} / {booking.bed.code}',
            booking.check_in.isoformat(),
            booking.check_out.isoformat(),
            'recorded',
            payment.amount,
            payment.get_method_display(),
            payment.reference,
            payment.paid_at.isoformat(),
            '',
        ))
    return response


@require_GET
def caretaker_report(request):
    caretaker_error = _caretaker_required(request)
    if caretaker_error:
        return caretaker_error

    response, writer = _report_csv(
        'caretaker-operations-report.csv',
        (
            'Record type',
            'Reference',
            'Hostel',
            'Student',
            'Room / bed',
            'Check-in',
            'Check-out',
            'Status',
            'Amount KES',
            'Payment method',
            'Payment reference',
            'Date',
            'Details',
        ),
    )
    assignments = CaretakerHostelAssignment.objects.filter(
        caretaker=request.user,
    ).select_related('owner_hostel')
    campus_slugs = list(assignments.filter(
        campus_hostel_slug__isnull=False,
    ).values_list('campus_hostel_slug', flat=True))
    owner_hostel_ids = list(assignments.filter(
        owner_hostel__isnull=False,
    ).values_list('owner_hostel_id', flat=True))

    for slug in campus_slugs:
        hostel = HOSTELS_BY_SLUG[slug]
        _write_report_row(writer, (
            'Assigned hostel',
            slug,
            hostel['name'],
            '',
            '',
            '',
            '',
            'assigned',
            '',
            '',
            '',
            '',
            hostel['location'],
        ))
    for hostel in OwnerHostel.objects.filter(
        pk__in=owner_hostel_ids,
    ).order_by('name'):
        _write_report_row(writer, (
            'Assigned hostel',
            hostel.pk,
            hostel.name,
            '',
            '',
            '',
            '',
            'assigned',
            '',
            '',
            '',
            '',
            hostel.location,
        ))

    campus_bookings = Booking.objects.filter(
        hostel_slug__in=campus_slugs,
    ).select_related('user', 'room', 'bed').order_by('-created_at')
    for booking in campus_bookings:
        _write_report_row(writer, (
            'Campus booking',
            booking.pk,
            booking.hostel_name,
            booking.user.get_username() if booking.user else booking.guest_name,
            ' / '.join(filter(None, (
                booking.room.code if booking.room else '',
                booking.bed.code if booking.bed else '',
            ))),
            booking.check_in.isoformat(),
            booking.check_out.isoformat(),
            booking.status,
            booking.amount_due,
            '',
            '',
            booking.created_at.isoformat(),
            booking.special_requests,
        ))

    managed_bookings = OwnerBooking.objects.filter(
        bed__room__building__hostel_id__in=owner_hostel_ids,
    ).select_related(
        'student',
        'bed__room__building__hostel',
    ).order_by('-created_at')
    managed_booking_ids = managed_bookings.values_list('pk', flat=True)
    for booking in managed_bookings:
        _write_report_row(writer, (
            'Managed-hostel booking',
            booking.pk,
            booking.bed.room.building.hostel.name,
            booking.student.get_username(),
            f'{booking.bed.room.code} / {booking.bed.code}',
            booking.check_in.isoformat(),
            booking.check_out.isoformat(),
            booking.status,
            booking.initial_amount,
            '',
            '',
            booking.created_at.isoformat(),
            booking.special_requests,
        ))

    campus_payments = Payment.objects.filter(
        booking__hostel_slug__in=campus_slugs,
    ).select_related('booking').order_by('-created_at')
    for payment in campus_payments:
        _write_report_row(writer, (
            'Campus payment',
            payment.booking_id,
            payment.booking.hostel_name,
            payment.booking.user.get_username() if payment.booking.user else payment.booking.guest_name,
            '',
            payment.booking.check_in.isoformat(),
            payment.booking.check_out.isoformat(),
            payment.status,
            payment.amount,
            'M-Pesa',
            payment.receipt_number or payment.checkout_request_id,
            (payment.paid_at or payment.created_at).isoformat(),
            payment.result_description,
        ))
    for payment in OwnerRentPayment.objects.filter(
        booking_id__in=managed_booking_ids,
    ).select_related(
        'booking__student',
        'booking__bed__room__building__hostel',
    ).order_by('-paid_at'):
        booking = payment.booking
        _write_report_row(writer, (
            f'Managed-hostel {payment.get_payment_type_display()} payment',
            booking.pk,
            booking.bed.room.building.hostel.name,
            booking.student.get_username(),
            f'{booking.bed.room.code} / {booking.bed.code}',
            booking.check_in.isoformat(),
            booking.check_out.isoformat(),
            'recorded',
            payment.amount,
            payment.get_method_display(),
            payment.reference,
            payment.paid_at.isoformat(),
            '',
        ))

    issues = MaintenanceIssue.objects.filter(
        Q(owner_hostel_id__in=owner_hostel_ids)
        | Q(campus_hostel_slug__in=campus_slugs),
    ).select_related('owner_hostel', 'caretaker').order_by('-created_at')
    for issue in issues:
        hostel_name = (
            issue.owner_hostel.name
            if issue.owner_hostel_id
            else HOSTELS_BY_SLUG[issue.campus_hostel_slug]['name']
        )
        _write_report_row(writer, (
            'Maintenance issue',
            issue.pk,
            hostel_name,
            '',
            issue.room_or_area,
            '',
            '',
            issue.status,
            '',
            '',
            '',
            issue.created_at.isoformat(),
            (
                f'{issue.subject}: {issue.description}; '
                f'Reported by: {issue.caretaker.get_username() if issue.caretaker else "Former caretaker"}; '
                f'Admin note: {issue.admin_note}'
            ),
        ))
    return response


@require_GET
def public_owner_hostels(request):
    student_error = _student_required(request)
    if student_error:
        return student_error
    _expire_pending_owner_bookings()
    check_in_value = request.GET.get('check_in', '')
    check_out_value = request.GET.get('check_out', '')
    period_value = request.GET.get('accommodation_period_months', '')
    check_in = parse_date(check_in_value) if check_in_value else date.today()
    if check_in is None:
        return JsonResponse({'error': 'Enter a valid move-in date.'}, status=400)
    if check_out_value:
        check_out = parse_date(check_out_value)
        if check_out is None:
            return JsonResponse({'error': 'Enter a valid check-out date.'}, status=400)
    elif period_value:
        try:
            period_months = int(period_value)
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Accommodation period must be from 1 to 36 months.'}, status=400)
        if not 1 <= period_months <= 36:
            return JsonResponse({'error': 'Accommodation period must be from 1 to 36 months.'}, status=400)
        check_out = _add_months(check_in, period_months)
    else:
        check_out = check_in + timedelta(days=1)
    if check_in < date.today() or check_out <= check_in:
        return JsonResponse({'error': 'Choose a future move-in date and valid accommodation period.'}, status=400)
    hostels = OwnerHostel.objects.filter(status='approved').prefetch_related(
        'buildings__rooms__beds',
        'photos',
    )
    results = []
    for hostel in hostels:
        monthly_rent = _monthly_rent_details(hostel)
        beds = _available_owner_beds(hostel, check_in, check_out)
        results.append({
            'id': hostel.pk,
            'name': hostel.name,
            'slug': hostel.slug,
            'university': hostel.university,
            'location': hostel.location,
            'description': hostel.description,
            'rent_amount': str(hostel.rent_amount),
            'payment_frequency': hostel.payment_frequency,
            'payment_timing': hostel.payment_timing,
            'deposit_amount': str(hostel.deposit_amount),
            'payment_terms': hostel.payment_terms,
            'monthly_rent': monthly_rent['price'],
            'monthly_rent_note': monthly_rent['note'],
            'distance_to_university_km': (
                str(hostel.distance_to_university_km)
                if hostel.distance_to_university_km is not None
                else None
            ),
            'facilities': _hostel_facilities(hostel.facilities),
            'gender_policy': hostel.gender_policy,
            'room_types': _room_type_labels(
                OwnerRoom.objects.filter(building__hostel=hostel)
                .annotate(capacity=Count('beds'))
                .values_list('capacity', flat=True)
                .distinct()
            ),
            'photos': _hostel_photo_payload(hostel),
            'beds': [
                {
                    'id': bed.pk,
                    'code': bed.code,
                    'room': bed.room.code,
                    'building': bed.room.building.name,
                }
                for bed in beds
            ],
        })
    return JsonResponse({'hostels': results})


@require_GET
def public_hostel_directory(request):
    _expire_pending_owner_bookings()
    selected_university = request.GET.get('university', '').strip()
    search_term = request.GET.get('q', '').strip()
    max_price_text = request.GET.get('max_price', '').strip()
    available_only_text = request.GET.get('available_only', '').strip().casefold()
    sort_order = request.GET.get('sort', 'name').strip().casefold()
    if len(selected_university) > 180 or len(search_term) > 120:
        return JsonResponse({'error': 'Search fields exceed their allowed length.'}, status=400)
    if sort_order not in ('name', 'price_asc', 'price_desc', 'availability'):
        return JsonResponse({'error': 'The selected sort option is not supported.'}, status=400)

    max_price = None
    if max_price_text:
        try:
            max_price = Decimal(max_price_text)
            if max_price < 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            return JsonResponse({'error': 'Maximum monthly rent must be a valid amount.'}, status=400)

    available_only = available_only_text in ('1', 'true', 'yes')

    university_names = {}
    for university in (*UNIVERSITY_OPTIONS, *OwnerHostel.objects.filter(
        status='approved',
    ).exclude(university='').values_list('university', flat=True)):
        university_names.setdefault(university.casefold(), university)

    campus_hostels = []
    today = date.today()
    migrated_campus_slugs = set(
        OwnerHostel.objects.filter(
            legacy_hostel_slug__isnull=False,
        ).values_list('legacy_hostel_slug', flat=True)
    )
    for hostel in HOSTELS:
        if hostel['slug'] in migrated_campus_slugs:
            continue
        if selected_university and hostel.get('university', '').casefold() != selected_university.casefold():
            continue
        if search_term and search_term.casefold() not in (
            f"{hostel['name']} {hostel['location']} {hostel['description']}"
        ).casefold():
            continue
        rooms = Room.objects.filter(hostel_slug=hostel['slug'])
        bed_count = rooms.aggregate(total=Sum('capacity'))['total'] or 0
        available_bed_count = _campus_available_bed_count(
            hostel['slug'],
            today,
            today + timedelta(days=1),
        )
        if available_only and available_bed_count <= 0:
            continue
        semester_price = Decimal(str(settings.HOSTEL_SEMESTER_FEES[hostel['slug']]))
        monthly_price = (semester_price / Decimal('4')).quantize(Decimal('0.01'))
        if max_price is not None and monthly_price > max_price:
            continue
        campus_hostels.append({
            'id': hostel['slug'],
            'slug': hostel['slug'],
            'kind': 'campus',
            'name': hostel['name'],
            'university': hostel.get('university', ''),
            'location': hostel['location'],
            'description': hostel['description'],
            'room_count': rooms.count(),
            'bed_count': bed_count,
            'available_bed_count': available_bed_count,
            'price': str(monthly_price),
            'price_label': 'per student / month',
            'price_note': (
                f'Calculated from KES {semester_price:,.0f} per semester ÷ 4 months.'
            ),
            'room_types': _room_type_labels(
                rooms.values_list('capacity', flat=True).distinct(),
            ),
            'facilities': [],
            'gender_policy': '',
            'distance_to_university_km': None,
            'distance_label': 'On campus',
            'photos': [],
        })

    managed_query = OwnerHostel.objects.filter(status='approved').prefetch_related('photos')
    if selected_university:
        managed_query = managed_query.filter(university__iexact=selected_university)
    if search_term:
        managed_query = managed_query.filter(
            Q(name__icontains=search_term)
            | Q(location__icontains=search_term)
            | Q(description__icontains=search_term)
            | Q(university__icontains=search_term)
            | Q(facilities__icontains=search_term)
        )
    managed_hostels = []
    for hostel in managed_query:
        available_beds = _available_owner_beds(
            hostel,
            today,
            today + timedelta(days=1),
        )
        if available_only and not available_beds.exists():
            continue
        monthly_rent = _monthly_rent_details(hostel)
        if max_price is not None and Decimal(monthly_rent['price']) > max_price:
            continue
        managed_hostels.append({
            'id': hostel.pk,
            'slug': hostel.slug,
            'kind': 'managed',
            'name': hostel.name,
            'university': hostel.university,
            'location': hostel.location,
            'description': hostel.description,
            'room_count': OwnerRoom.objects.filter(building__hostel=hostel).count(),
            'available_bed_count': available_beds.count(),
            'bed_count': OwnerBed.objects.filter(
                room__building__hostel=hostel,
            ).count(),
            'price': monthly_rent['price'],
            'price_label': 'per student / month',
            'price_note': monthly_rent['note'],
            'payment_terms': hostel.payment_terms,
            'room_types': _room_type_labels(
                OwnerRoom.objects.filter(building__hostel=hostel)
                .annotate(capacity=Count('beds'))
                .values_list('capacity', flat=True)
                .distinct()
            ),
            'facilities': _hostel_facilities(hostel.facilities),
            'gender_policy': hostel.gender_policy,
            'distance_to_university_km': (
                str(hostel.distance_to_university_km)
                if hostel.distance_to_university_km is not None
                else None
            ),
            'distance_label': '',
            'photos': _hostel_photo_payload(hostel),
        })

    listings = [*campus_hostels, *managed_hostels]
    if sort_order == 'price_asc':
        listings.sort(key=lambda hostel: (Decimal(hostel['price']), hostel['name'].casefold()))
    elif sort_order == 'price_desc':
        listings.sort(key=lambda hostel: (Decimal(hostel['price']), hostel['name'].casefold()), reverse=True)
    elif sort_order == 'availability':
        listings.sort(key=lambda hostel: (
            -int(hostel['available_bed_count']),
            hostel['name'].casefold(),
        ))
    else:
        listings.sort(key=lambda hostel: (hostel['name'].casefold(), hostel['kind']))
    return JsonResponse({
        'universities': sorted(university_names.values(), key=str.casefold),
        'hostels': listings,
        'result_count': len(listings),
    })


def _room_type_labels(capacities):
    labels = {
        1: 'Single',
        2: 'Double sharing',
        3: 'Triple sharing',
    }
    return sorted({
        labels.get(capacity, f'Shared ({capacity} beds)')
        for capacity in capacities
        if capacity > 0
    })


def _hostel_facilities(value):
    return [
        facility.strip()
        for facility in re.split(r'[,\n]', value)
        if facility.strip()
    ]


def _monthly_rent_details(hostel):
    if hostel.monthly_rent is not None:
        return {'price': str(hostel.monthly_rent), 'note': ''}

    terms = hostel.payment_terms.casefold()
    if 'semester' in terms:
        monthly_rent = (hostel.rent_amount / Decimal('4')).quantize(Decimal('0.01'))
        return {
            'price': str(monthly_rent),
            'note': f'Calculated from KES {hostel.rent_amount:,.0f} per semester ÷ 4 months.',
        }
    if 'month' in terms:
        return {'price': str(hostel.rent_amount), 'note': ''}
    return {'price': None, 'note': ''}


def _hostel_photo_payload(hostel):
    return [
        {
            'id': photo.pk,
            'url': f'/api/public-hostels/photos/{photo.pk}/',
        }
        for photo in hostel.photos.all()
    ]


def _hostel_review_payload(kind, slug, owner_hostel, user):
    reviews = HostelReview.objects.filter(
        owner_hostel=owner_hostel,
    ) if owner_hostel else HostelReview.objects.filter(campus_hostel_slug=slug)
    review_items = [
        {
            'rating': review.rating,
            'comment': review.comment,
            'created_at': review.created_at.date().isoformat(),
            'student_name': 'Verified student',
        }
        for review in reviews
    ]
    profile = (
        UserProfile.objects.filter(user=user, role='student').first()
        if user.is_authenticated
        else None
    )
    has_review = bool(
        profile and reviews.filter(student=user).exists()
    )
    completed_stay = False
    if profile and owner_hostel:
        completed_stay = OwnerBooking.objects.filter(
            student=user,
            bed__room__building__hostel=owner_hostel,
            status='approved',
            departure_recorded_at__isnull=False,
        ).exists()
    elif profile:
        completed_stay = Booking.objects.filter(
            user=user,
            hostel_slug=slug,
            status='confirmed',
            departure_recorded_at__isnull=False,
        ).exists()
    average_rating = (
        round(sum(review['rating'] for review in review_items) / len(review_items), 1)
        if review_items
        else None
    )
    return {
        'reviews': review_items,
        'review_count': len(review_items),
        'average_rating': average_rating,
        'can_review': bool(profile and completed_stay and not has_review),
        'has_review': has_review,
    }


@require_http_methods(['GET', 'POST'])
def public_hostel_detail(request, kind, slug):
    if kind == 'campus':
        migrated_hostel = OwnerHostel.objects.filter(
            legacy_hostel_slug=slug,
        ).first()
        if migrated_hostel:
            kind = 'managed'
            slug = migrated_hostel.slug

    if kind == 'campus':
        hostel = next((item for item in HOSTELS if item['slug'] == slug), None)
        if hostel is None:
            return JsonResponse({'error': 'Hostel not found.'}, status=404)
        rooms = Room.objects.filter(hostel_slug=slug)
        bed_count = rooms.aggregate(total=Sum('capacity'))['total'] or 0
        available_bed_count = _campus_available_bed_count(
            slug,
            date.today(),
            date.today() + timedelta(days=1),
        )
        semester_price = Decimal(str(settings.HOSTEL_SEMESTER_FEES[slug]))
        monthly_price = (semester_price / Decimal('4')).quantize(Decimal('0.01'))
        owner_hostel = None
        details = {
            'full_address': '',
            'deposit_requirements': '',
            'deposit_amount': '0.00',
            'payment_terms': (
                f'KES {semester_price:,.0f} per semester; the monthly rate is calculated '
                'using a four-month semester.'
            ),
            'water_availability': 'not_provided',
            'electricity_availability': 'not_provided',
            'internet_availability': 'not_provided',
            'security_arrangements': '',
            'laundry_facilities': '',
            'kitchen_facilities': '',
            'rules_and_regulations': '',
            'facilities': [],
            'gender_policy': '',
            'distance_to_university_km': None,
            'photos': [],
            'available_bed_count': available_bed_count,
            'bed_count': bed_count,
            'room_count': rooms.count(),
            'room_types': _room_type_labels(rooms.values_list('capacity', flat=True).distinct()),
            'monthly_rent': str(monthly_price),
            'monthly_rent_note': (
                f'Calculated from KES {semester_price:,.0f} per semester ÷ 4 months.'
            ),
        }
    elif kind == 'managed':
        owner_hostel = OwnerHostel.objects.filter(
            status='approved',
            slug=slug,
        ).prefetch_related('photos').first()
        if owner_hostel is None:
            return JsonResponse({'error': 'Hostel not found.'}, status=404)
        today = date.today()
        available_beds = OwnerBed.objects.filter(
            room__building__hostel=owner_hostel,
            is_available=True,
        ).exclude(
            bookings__status='approved',
            bookings__check_in__lte=today,
            bookings__check_out__gt=today,
        ).distinct()
        total_beds = OwnerBed.objects.filter(room__building__hostel=owner_hostel).count()
        monthly_rent = _monthly_rent_details(owner_hostel)
        details = {
            'full_address': owner_hostel.full_address,
            'deposit_requirements': owner_hostel.deposit_requirements,
            'deposit_amount': str(owner_hostel.deposit_amount),
            'payment_terms': owner_hostel.payment_terms,
            'water_availability': owner_hostel.water_availability,
            'electricity_availability': owner_hostel.electricity_availability,
            'internet_availability': owner_hostel.internet_availability,
            'security_arrangements': owner_hostel.security_arrangements,
            'laundry_facilities': owner_hostel.laundry_facilities,
            'kitchen_facilities': owner_hostel.kitchen_facilities,
            'rules_and_regulations': owner_hostel.rules_and_regulations,
            'facilities': _hostel_facilities(owner_hostel.facilities),
            'gender_policy': owner_hostel.gender_policy,
            'distance_to_university_km': (
                str(owner_hostel.distance_to_university_km)
                if owner_hostel.distance_to_university_km is not None
                else None
            ),
            'photos': _hostel_photo_payload(owner_hostel),
            'available_bed_count': available_beds.count(),
            'bed_count': total_beds,
            'room_count': OwnerRoom.objects.filter(building__hostel=owner_hostel).count(),
            'room_types': _room_type_labels(
                OwnerRoom.objects.filter(building__hostel=owner_hostel)
                .annotate(capacity=Count('beds'))
                .values_list('capacity', flat=True)
                .distinct()
            ),
            'monthly_rent': monthly_rent['price'],
            'monthly_rent_note': monthly_rent['note'],
        }
    else:
        return JsonResponse({'error': 'Choose a valid hostel type.'}, status=404)

    if request.method == 'POST':
        student_error = _student_required(request)
        if student_error:
            return student_error
        payload = _read_json_object(request)
        if payload is None:
            return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)
        rating = payload.get('rating')
        comment = payload.get('comment')
        if isinstance(rating, bool) or not isinstance(rating, int) or not 1 <= rating <= 5:
            return JsonResponse({'error': 'Choose a rating from 1 to 5.'}, status=400)
        if not isinstance(comment, str) or not comment.strip() or len(comment.strip()) > 2000:
            return JsonResponse({'error': 'Write a review of 1 to 2000 characters.'}, status=400)
        review_state = _hostel_review_payload(kind, slug, owner_hostel, request.user)
        if review_state['has_review']:
            return JsonResponse({'error': 'You have already reviewed this hostel.'}, status=409)
        if not review_state['can_review']:
            return JsonResponse(
                {'error': 'A review can be submitted after a caretaker records your departure.'},
                status=403,
            )
        review_fields = {
            'student': request.user,
            'hostel_kind': kind,
            'rating': rating,
            'comment': comment.strip(),
        }
        if owner_hostel:
            review_fields['owner_hostel'] = owner_hostel
        else:
            review_fields['campus_hostel_slug'] = slug
        try:
            with transaction.atomic():
                HostelReview.objects.create(**review_fields)
        except IntegrityError:
            return JsonResponse({'error': 'You have already reviewed this hostel.'}, status=409)

    review_data = _hostel_review_payload(kind, slug, owner_hostel, request.user)
    response_data = {
        'id': owner_hostel.pk if owner_hostel else slug,
        'kind': kind,
        'slug': slug,
        'name': hostel['name'] if kind == 'campus' else owner_hostel.name,
        'university': hostel.get('university', '') if kind == 'campus' else owner_hostel.university,
        'location': hostel['location'] if kind == 'campus' else owner_hostel.location,
        'description': hostel['description'] if kind == 'campus' else owner_hostel.description,
        **details,
        **review_data,
    }
    return JsonResponse(response_data, status=201 if request.method == 'POST' else 200)


@require_POST
def create_owner_booking(request):
    student_error = _student_required(request)
    if student_error:
        return student_error
    _expire_pending_owner_bookings()
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)
    bed_id_value = payload.get('bed_id')
    if isinstance(bed_id_value, bool):
        return JsonResponse({'error': 'Choose an available bed.'}, status=400)
    try:
        bed_id = int(bed_id_value)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Choose an available bed.'}, status=400)
    check_in_value = payload.get('check_in')
    check_in = parse_date(check_in_value) if isinstance(check_in_value, str) else None
    period_value = payload.get('accommodation_period_months')
    if check_in is None or check_in < date.today():
        return JsonResponse({'error': 'Enter a valid future move-in date.'}, status=400)
    if isinstance(period_value, bool) or not (
        isinstance(period_value, int)
        or isinstance(period_value, str) and period_value.isdigit()
    ):
        return JsonResponse({'error': 'Accommodation period must be from 1 to 36 months.'}, status=400)
    try:
        accommodation_period_months = int(period_value)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Accommodation period must be from 1 to 36 months.'}, status=400)
    if not 1 <= accommodation_period_months <= 36:
        return JsonResponse({'error': 'Accommodation period must be from 1 to 36 months.'}, status=400)
    check_out = _add_months(check_in, accommodation_period_months)
    emergency_contact_name = payload.get('emergency_contact_name')
    emergency_contact_phone = payload.get('emergency_contact_phone')
    special_requests = payload.get('special_requests', '')
    if not isinstance(special_requests, str) or len(special_requests.strip()) > 2000:
        return JsonResponse({'error': 'Special requests must be 2000 characters or fewer.'}, status=400)
    if (
        not isinstance(emergency_contact_name, str)
        or not emergency_contact_name.strip()
        or len(emergency_contact_name.strip()) > 120
        or not isinstance(emergency_contact_phone, str)
        or not emergency_contact_phone.strip()
        or len(emergency_contact_phone.strip()) > 30
    ):
        return JsonResponse(
            {'error': 'Enter an emergency contact name and phone (within the allowed lengths).'},
            status=400,
        )

    with transaction.atomic():
        bed = get_object_or_404(
            OwnerBed.objects.select_for_update().filter(
                is_available=True,
                room__building__hostel__status='approved',
            ),
            pk=bed_id,
        )
        overlapping = OwnerBooking.objects.filter(
            bed=bed,
            check_in__lt=check_out,
            check_out__gt=check_in,
            status__in=('pending', 'approved'),
        ).exists()
        if overlapping:
            return JsonResponse(
                {'error': 'That bed is already requested or occupied for those dates.'},
                status=409,
            )
        hostel = bed.room.building.hostel
        try:
            amounts = _owner_booking_amounts(hostel, accommodation_period_months)
        except ValueError as error:
            return JsonResponse({'error': str(error)}, status=409)
        hold_expires_at = timezone.now() + timedelta(
            minutes=settings.OWNER_BOOKING_HOLD_MINUTES,
        )
        booking = OwnerBooking.objects.create(
            student=request.user,
            bed=bed,
            check_in=check_in,
            check_out=check_out,
            accommodation_period_months=accommodation_period_months,
            emergency_contact_name=emergency_contact_name.strip(),
            emergency_contact_phone=emergency_contact_phone.strip(),
            special_requests=special_requests.strip(),
            hold_expires_at=hold_expires_at,
            rent_due_amount=amounts['rent_due_amount'],
            deposit_due_amount=amounts['deposit_due_amount'],
            initial_amount=amounts['initial_amount'],
        )
    _record_activity(
        request.user,
        'booking_requested',
        f'{request.user.get_username()} requested a managed-hostel booking ({booking.pk}).',
    )
    return JsonResponse({
        'id': booking.pk,
        'status': booking.status,
        'check_in': booking.check_in.isoformat(),
        'check_out': booking.check_out.isoformat(),
        'accommodation_period_months': booking.accommodation_period_months,
        'rent_due_amount': str(booking.rent_due_amount),
        'deposit_due_amount': str(booking.deposit_due_amount),
        'initial_amount': str(booking.initial_amount),
        'hold_expires_at': booking.hold_expires_at.isoformat(),
    }, status=201)


@require_POST
def owner_booking_decision(request, booking_id):
    owner_error = _owner_required(request)
    if owner_error:
        return owner_error
    payload = _read_json_object(request)
    action = payload.get('action') if payload else None
    note = payload.get('owner_note', '') if payload else ''
    if action not in ('approve', 'reject'):
        return JsonResponse({'error': 'Choose approve or reject.'}, status=400)
    if not isinstance(note, str) or len(note) > 500:
        return JsonResponse({'error': 'Owner note must be 500 characters or fewer.'}, status=400)
    with transaction.atomic():
        booking = get_object_or_404(
            _owner_bookings_for(request.user).select_related('bed'),
            pk=booking_id,
        )
        OwnerBed.objects.select_for_update().get(pk=booking.bed_id)
        if (
            booking.status == 'pending'
            and booking.hold_expires_at
            and booking.hold_expires_at <= timezone.now()
        ):
            booking.status = 'expired'
            booking.save(update_fields=('status', 'updated_at'))
            _sync_legacy_booking_status(booking)
            return JsonResponse({'error': 'This booking request has expired.'}, status=409)
        if booking.status != 'pending':
            return JsonResponse({'error': 'Only pending booking requests can be reviewed.'}, status=409)
        if action == 'approve':
            conflict = OwnerBooking.objects.filter(
                bed=booking.bed,
                status='approved',
                check_in__lt=booking.check_out,
                check_out__gt=booking.check_in,
            ).exists()
            if conflict:
                return JsonResponse(
                    {'error': 'This bed has already been approved for overlapping dates.'},
                    status=409,
                )
            booking.status = 'approved'
        else:
            booking.status = 'rejected'
        booking.owner_note = note.strip()
        booking.save(update_fields=('status', 'owner_note', 'updated_at'))
        _sync_legacy_booking_status(booking)
    _record_activity(
        request.user,
        f'booking_{booking.status}',
        f'{request.user.get_username()} {booking.status} managed-hostel booking {booking.pk}.',
    )
    return JsonResponse({'message': f'Booking request {booking.status}.'})


@require_http_methods(['GET', 'POST'])
def owner_booking_beds(request, booking_id):
    owner_error = _owner_required(request)
    if owner_error:
        return owner_error
    _expire_pending_owner_bookings()

    booking = get_object_or_404(
        _owner_bookings_for(request.user).select_related('bed__room__building__hostel'),
        pk=booking_id,
    )
    if booking.departure_recorded_at:
        return JsonResponse({'error': 'A checked-out booking can no longer be reassigned.'}, status=409)
    if booking.status not in ('pending', 'approved'):
        return JsonResponse(
            {'error': 'Beds can only be assigned to pending or approved bookings.'},
            status=409,
        )
    if (
        booking.status == 'pending'
        and booking.hold_expires_at
        and booking.hold_expires_at <= timezone.now()
    ):
        return JsonResponse({'error': 'This booking request has expired.'}, status=409)
    hostel = booking.bed.room.building.hostel

    if request.method == 'GET':
        beds = list(_available_owner_beds(
            hostel,
            booking.check_in,
            booking.check_out,
            exclude_booking_id=booking.pk,
        ))
        beds.append(booking.bed)
        return JsonResponse({
            'current_bed_id': booking.bed_id,
            'beds': [
                {
                    'id': bed.pk,
                    'label': (
                        f'{bed.room.building.name} · {bed.room.code} · {bed.code}'
                    ),
                }
                for bed in sorted(
                    {bed.pk: bed for bed in beds}.values(),
                    key=lambda item: (
                        item.room.building.name.casefold(),
                        item.room.code.casefold(),
                        item.code.casefold(),
                    ),
                )
            ],
        })

    payload = _read_json_object(request)
    if payload is None or isinstance(payload.get('bed_id'), bool):
        return JsonResponse({'error': 'Choose an available bed.'}, status=400)
    try:
        bed_id = int(payload.get('bed_id'))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Choose an available bed.'}, status=400)

    with transaction.atomic():
        booking = _owner_bookings_for(request.user).select_for_update().select_related(
            'bed__room__building__hostel',
        ).get(pk=booking.pk)
        if booking.status not in ('pending', 'approved'):
            return JsonResponse(
                {'error': 'Beds can only be assigned to pending or approved bookings.'},
                status=409,
            )
        if (
            booking.status == 'pending'
            and booking.hold_expires_at
            and booking.hold_expires_at <= timezone.now()
        ):
            booking.status = 'expired'
            booking.save(update_fields=('status', 'updated_at'))
            _sync_legacy_booking_status(booking)
            return JsonResponse({'error': 'This booking request has expired.'}, status=409)
        target_bed = OwnerBed.objects.select_for_update().filter(
            pk=bed_id,
            room__building__hostel=booking.bed.room.building.hostel,
            is_available=True,
        ).select_related('room__building').first()
        if target_bed is None:
            return JsonResponse({'error': 'Choose an available bed in this hostel.'}, status=400)
        conflict = OwnerBooking.objects.filter(
            bed=target_bed,
            check_in__lt=booking.check_out,
            check_out__gt=booking.check_in,
        ).filter(
            Q(status='approved')
            | Q(status='pending', hold_expires_at__gt=timezone.now())
        ).exclude(pk=booking.pk).exists()
        if conflict:
            return JsonResponse(
                {'error': 'That bed is already reserved for overlapping dates.'},
                status=409,
            )
        booking.bed = target_bed
        booking.save(update_fields=('bed', 'updated_at'))
        if booking.legacy_booking_id:
            legacy_booking = booking.legacy_booking
            legacy_booking.room = target_bed.room.legacy_room or legacy_booking.room
            legacy_booking.bed = target_bed.legacy_bed
            legacy_booking.save(update_fields=('room', 'bed'))

    _record_activity(
        request.user,
        'booking_bed_assigned',
        f'{request.user.get_username()} assigned {target_bed} to booking {booking.pk}.',
    )
    return JsonResponse({
        'message': 'Booking bed assignment updated.',
        'bed_id': target_bed.pk,
        'bed': target_bed.code,
        'room': target_bed.room.code,
        'building': target_bed.room.building.name,
    })


@require_POST
def record_owner_rent_payment(request, booking_id):
    owner_error = _owner_required(request)
    if owner_error:
        return owner_error
    booking = get_object_or_404(
        _owner_bookings_for(request.user).select_related('bed__room__building__hostel'),
        pk=booking_id,
    )
    if booking.departure_recorded_at:
        return JsonResponse({'error': 'Payments cannot be added after checkout is finalized.'}, status=409)
    if booking.status != 'approved':
        return JsonResponse(
            {'error': 'Rent can be recorded only for an approved booking.'},
            status=409,
        )
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)
    try:
        amount = Decimal(str(payload.get('amount')))
    except (InvalidOperation, TypeError, ValueError):
        return JsonResponse({'error': 'Enter a valid payment amount in KES.'}, status=400)
    method = payload.get('method')
    reference = payload.get('reference', '')
    payment_type = payload.get('payment_type', 'rent')
    methods = {choice[0] for choice in OwnerRentPayment.METHOD_CHOICES}
    payment_types = {choice[0] for choice in OwnerRentPayment.PAYMENT_TYPE_CHOICES}
    if (
        not amount.is_finite()
        or amount <= 0
        or amount > Decimal('99999999.99')
        or not isinstance(method, str)
        or method not in methods
        or not isinstance(payment_type, str)
        or payment_type not in payment_types
    ):
        return JsonResponse({'error': 'Enter a positive amount and valid payment method.'}, status=400)
    if not isinstance(reference, str) or len(reference) > 120:
        return JsonResponse({'error': 'Payment reference must be 120 characters or fewer.'}, status=400)
    with transaction.atomic():
        booking = OwnerBooking.objects.select_for_update().select_related(
            'bed__room__building__hostel'
        ).get(pk=booking.pk)
        if OwnerMpesaPayment.objects.filter(booking=booking, status='pending').exists():
            return JsonResponse({
                'error': 'Wait for the pending M-Pesa payment to finish before recording another payment.',
            }, status=409)
        already_paid = _net_rent_payments(
            OwnerRentPayment.objects.filter(booking=booking).prefetch_related('refunds'),
            payment_type,
        )
        due_amount = (
            booking.deposit_due_amount
            if payment_type == 'deposit'
            else booking.rent_due_amount or booking.bed.room.building.hostel.rent_amount
        )
        balance = due_amount - already_paid
        if amount > balance:
            balance_name = 'deposit' if payment_type == 'deposit' else 'rent'
            return JsonResponse(
                {'error': f'Payment exceeds the remaining {balance_name} balance of KES {balance}.'},
                status=400,
            )
        payment = OwnerRentPayment.objects.create(
            booking=booking,
            amount=amount,
            payment_type=payment_type,
            method=method,
            reference=reference.strip(),
        )
    _record_activity(
        request.user,
        f'{payment.payment_type}_payment_recorded',
        f'{request.user.get_username()} recorded KES {payment.amount} for booking {booking.pk}.',
    )
    return JsonResponse({'id': payment.pk, 'amount': str(payment.amount)}, status=201)


@require_GET
@ensure_csrf_cookie
def hostel_list(request):
    student_error = _student_required(request)
    if student_error:
        return student_error
    hostels = []
    for hostel in HOSTELS:
        if OwnerHostel.objects.filter(legacy_hostel_slug=hostel['slug']).exists():
            continue
        rooms = Room.objects.filter(hostel_slug=hostel['slug'])
        bed_count = rooms.aggregate(total=Sum('capacity'))['total'] or 0
        available_bed_count = _campus_available_bed_count(
            hostel['slug'],
            date.today(),
            date.today() + timedelta(days=1),
        )
        semester_price = Decimal(str(settings.HOSTEL_SEMESTER_FEES[hostel['slug']]))
        monthly_price = (semester_price / Decimal('4')).quantize(Decimal('0.01'))
        hostels.append({
            **hostel,
            'id': hostel['slug'],
            'kind': 'campus',
            'room_count': rooms.count(),
            'bed_count': bed_count,
            'available_bed_count': available_bed_count,
            'semester_fee_per_person': settings.HOSTEL_SEMESTER_FEES[hostel['slug']],
            'price': str(monthly_price),
            'price_label': 'per student / month',
            'price_note': (
                f'Calculated from KES {semester_price:,.0f} per semester ÷ 4 months.'
            ),
            'room_types': _room_type_labels(
                rooms.values_list('capacity', flat=True).distinct(),
            ),
            'facilities': [],
            'gender_policy': '',
            'distance_to_university_km': None,
            'distance_label': 'On campus',
            'photos': [],
        })
    return JsonResponse({'hostels': hostels})


@require_GET
def room_list(request):
    student_error = _student_required(request)
    if student_error:
        return student_error

    hostel_slug = request.GET.get('hostel_slug', '')
    if hostel_slug not in HOSTELS_BY_SLUG:
        return JsonResponse({'error': 'Choose a listed hostel.'}, status=400)
    if OwnerHostel.objects.filter(legacy_hostel_slug=hostel_slug).exists():
        return JsonResponse(
            {'error': 'This hostel now uses bed-level booking. Open it from the hostel listings.'},
            status=409,
        )

    check_in_value = request.GET.get('check_in')
    check_out_value = request.GET.get('check_out')
    if bool(check_in_value) != bool(check_out_value):
        return JsonResponse(
            {'error': 'Enter both check-in and check-out dates to search availability.'},
            status=400,
        )

    rooms = Room.objects.filter(hostel_slug=hostel_slug)
    requested_guests_value = request.GET.get('guests', '1')
    try:
        requested_guests = int(requested_guests_value)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Guests must be a whole number from 1 to 3.'}, status=400)
    if not 1 <= requested_guests <= 3:
        return JsonResponse({'error': 'Guests must be a whole number from 1 to 3.'}, status=400)

    check_in = None
    check_out = None
    if check_in_value and check_out_value:
        check_in = parse_date(check_in_value)
        check_out = parse_date(check_out_value)
        if check_in is None or check_out is None:
            return JsonResponse(
                {'error': 'Enter valid check-in and check-out dates.'},
                status=400,
            )
        if check_in < date.today():
            return JsonResponse({'error': 'Check-in cannot be in the past.'}, status=400)
        if check_out <= check_in:
            return JsonResponse(
                {'error': 'Check-out must be after check-in.'},
                status=400,
            )
    available_rooms = sorted(list(rooms), key=lambda room: int(room.code[1:]))
    beds_by_room = {room.pk: [] for room in available_rooms}
    for bed in CampusBed.objects.filter(room__in=available_rooms).select_related(
        'room'
    ).order_by('room_id', 'code'):
        beds_by_room[bed.room_id].append(bed)
    if check_in and check_out:
        bookings_by_room = {}
        overlapping_bookings = Booking.objects.filter(
            room__in=available_rooms,
            check_in__lt=check_out,
            check_out__gt=check_in,
        ).filter(_active_booking_filter()).values_list('room_id', 'bed_id', 'guests')
        for room_id, bed_id, guests in overlapping_bookings:
            occupancy = bookings_by_room.setdefault(
                room_id,
                {'occupied_bed_ids': set(), 'legacy_occupancy': 0, 'group_occupancy': 0},
            )
            if bed_id is None:
                occupancy['legacy_occupancy'] += guests
            else:
                occupancy['occupied_bed_ids'].add(bed_id)
                occupancy['group_occupancy'] += max(guests - 1, 0)
        for room_id, beds in beds_by_room.items():
            occupancy = bookings_by_room.get(room_id, {})
            occupied_bed_ids = occupancy.get('occupied_bed_ids', set())
            remaining_beds = [
                bed for bed in beds if bed.pk not in occupied_bed_ids
            ]
            blocked_count = (
                occupancy.get('legacy_occupancy', 0)
                + occupancy.get('group_occupancy', 0)
            )
            beds_by_room[room_id] = remaining_beds[min(blocked_count, len(remaining_beds)):]
    available_beds = [
        {
            'id': bed.pk,
            'code': bed.code,
            'room_code': bed.room.code,
        }
        for room in available_rooms
        for bed in beds_by_room[room.pk]
    ]
    available_rooms = [
        room
        for room in available_rooms
        if sum(bed['room_code'] == room.code for bed in available_beds) >= requested_guests
    ]
    return JsonResponse(
        {
            'beds': available_beds,
            'rooms': [
                {
                    'code': room.code,
                    'hostel_slug': room.hostel_slug,
                    'capacity': room.capacity,
                    'remaining_capacity': sum(
                        bed['room_code'] == room.code for bed in available_beds
                    ),
                }
                for room in available_rooms
            ],
        }
    )


@require_POST
def create_booking(request):
    student_error = _student_required(request)
    if student_error:
        return student_error

    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)

    guest_name = payload.get('guest_name')
    guest_email = payload.get('guest_email')
    hostel_slug = payload.get('hostel_slug', '')
    room_code = payload.get('room_code', '')
    bed_id_value = payload.get('bed_id')
    check_in_value = payload.get('check_in')
    check_out_value = payload.get('check_out')
    period_value = payload.get('accommodation_period_months')
    guests = payload.get('guests', 1)
    emergency_contact_name = payload.get('emergency_contact_name', '')
    emergency_contact_phone = payload.get('emergency_contact_phone', '')
    special_requests = payload.get('special_requests', '')

    if not all(
        isinstance(value, str) and value.strip()
        for value in (guest_name, guest_email, hostel_slug, room_code)
    ):
        return JsonResponse(
            {'error': 'Name, email, hostel, and room are required.'},
            status=400,
        )
    guest_name = guest_name.strip()
    guest_email = guest_email.strip()
    hostel_slug = hostel_slug.strip()
    try:
        validate_email(guest_email)
    except ValidationError:
        return JsonResponse({'error': 'Enter a valid email address.'}, status=400)
    if hostel_slug not in HOSTELS_BY_SLUG:
        return JsonResponse({'error': 'Choose a listed hostel.'}, status=400)
    if OwnerHostel.objects.filter(legacy_hostel_slug=hostel_slug).exists():
        return JsonResponse(
            {'error': 'This hostel now uses bed-level booking. Open it from the hostel listings.'},
            status=409,
        )
    if not isinstance(check_in_value, str):
        return JsonResponse(
            {'error': 'Enter a valid move-in date.'},
            status=400,
        )
    check_in = parse_date(check_in_value)
    if check_in is None:
        return JsonResponse(
            {'error': 'Enter a valid move-in date.'},
            status=400,
        )
    if period_value is not None:
        if isinstance(period_value, bool) or not (
            isinstance(period_value, int)
            or isinstance(period_value, str) and period_value.isdigit()
        ):
            return JsonResponse({'error': 'Accommodation period must be from 1 to 36 months.'}, status=400)
        try:
            accommodation_period_months = int(period_value)
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Accommodation period must be from 1 to 36 months.'}, status=400)
        if not 1 <= accommodation_period_months <= 36:
            return JsonResponse({'error': 'Accommodation period must be from 1 to 36 months.'}, status=400)
        check_out = _add_months(check_in, accommodation_period_months)
    elif isinstance(check_out_value, str):
        check_out = parse_date(check_out_value)
        if check_out is None:
            return JsonResponse(
                {'error': 'Enter valid check-in and check-out dates.'},
                status=400,
            )
        accommodation_period_months = max(1, (check_out - check_in).days // 30)
    else:
        return JsonResponse({'error': 'Enter an accommodation period.'}, status=400)
    if check_in < date.today():
        return JsonResponse({'error': 'Check-in cannot be in the past.'}, status=400)
    if check_out <= check_in:
        return JsonResponse(
            {'error': 'Check-out must be after check-in.'},
            status=400,
        )
    if isinstance(guests, bool) or not isinstance(guests, int) or not 1 <= guests <= 3:
        return JsonResponse({'error': 'Guests must be a whole number from 1 to 3.'}, status=400)
    if not isinstance(special_requests, str) or len(special_requests.strip()) > 2000:
        return JsonResponse({'error': 'Special requests must be 2000 characters or fewer.'}, status=400)
    if (
        not isinstance(emergency_contact_name, str)
        or len(emergency_contact_name.strip()) > 120
        or not isinstance(emergency_contact_phone, str)
        or len(emergency_contact_phone.strip()) > 30
        or bed_id_value is not None
        and (not emergency_contact_name.strip() or not emergency_contact_phone.strip())
    ):
        return JsonResponse(
            {'error': 'Enter an emergency contact name and phone (within the allowed lengths).'},
            status=400,
        )
    if bed_id_value is not None and guests != 1:
        return JsonResponse({'error': 'Each bed booking is for one student.'}, status=400)
    if bed_id_value is not None:
        if isinstance(bed_id_value, bool):
            return JsonResponse({'error': 'Choose an available bed.'}, status=400)
        try:
            bed_id = int(bed_id_value)
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Choose an available bed.'}, status=400)
    else:
        bed_id = None

    hostel = HOSTELS_BY_SLUG[hostel_slug]
    with transaction.atomic():
        room = Room.objects.select_for_update().filter(
            hostel_slug=hostel_slug,
            code=room_code,
        ).first()
        if room is None:
            return JsonResponse({'error': 'Choose a room in the selected hostel.'}, status=400)
        bed = None
        if bed_id is not None:
            bed = CampusBed.objects.select_for_update().filter(
                pk=bed_id,
                room=room,
            ).first()
            if bed is None or bed not in _campus_beds_available(room, check_in, check_out):
                return JsonResponse(
                    {'error': 'That bed is no longer available for those dates. Choose another bed.'},
                    status=409,
                )
        else:
            occupied_guests = Booking.objects.filter(
                room=room,
                check_in__lt=check_out,
                check_out__gt=check_in,
            ).filter(_active_booking_filter()).aggregate(total=Sum('guests'))['total'] or 0
            if occupied_guests + guests > room.capacity:
                remaining_capacity = max(room.capacity - occupied_guests, 0)
                return JsonResponse(
                    {
                        'error': (
                            f'{room.code} is full for those dates. Only '
                            f'{remaining_capacity} place(s) remain; please select another room.'
                        ),
                    },
                    status=409,
                )
        if bed is None:
            amount_due = settings.HOSTEL_SEMESTER_FEES[hostel_slug] * guests
        else:
            amount_due = int(
                (
                    Decimal(str(settings.HOSTEL_SEMESTER_FEES[hostel_slug]))
                    / Decimal('4')
                    * accommodation_period_months
                ).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
            )

        booking = Booking.objects.create(
            user=request.user,
            guest_name=guest_name,
            guest_email=guest_email,
            hostel_slug=hostel_slug,
            hostel_name=hostel['name'],
            room=room,
            bed=bed,
            check_in=check_in,
            check_out=check_out,
            accommodation_period_months=accommodation_period_months,
            emergency_contact_name=emergency_contact_name.strip(),
            emergency_contact_phone=emergency_contact_phone.strip(),
            special_requests=special_requests.strip(),
            amount_due=amount_due,
            guests=guests,
            status='pending_payment',
        )
    _record_activity(
        request.user,
        'booking_requested',
        f'{request.user.get_username()} requested a campus-room booking ({booking.pk}).',
    )
    fee_per_person = settings.HOSTEL_SEMESTER_FEES[hostel_slug]
    return JsonResponse(
        {
            'id': booking.pk,
            'guest_name': booking.guest_name,
            'hostel_name': booking.hostel_name,
            'room_code': room.code,
            'bed_code': bed.code if bed else None,
            'check_in': booking.check_in.isoformat(),
            'check_out': booking.check_out.isoformat(),
            'accommodation_period_months': booking.accommodation_period_months,
            'guests': booking.guests,
            'status': booking.status,
            'payment_status': None,
            'semester_fee_per_person': fee_per_person,
            'emergency_contact_name': booking.emergency_contact_name,
            'emergency_contact_phone': booking.emergency_contact_phone,
            'special_requests': booking.special_requests,
            'amount': booking.amount_due,
        },
        status=201,
    )


@require_POST
def initiate_booking_payment(request, booking_id):
    student_error = _student_required(request)
    if student_error:
        return student_error

    booking = get_object_or_404(Booking, pk=booking_id, user=request.user)
    _expire_booking_if_needed(booking)
    if booking.status != 'pending_payment':
        return JsonResponse(
            {'error': 'This booking is no longer awaiting payment.'},
            status=409,
        )

    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'error': 'Request body must be a JSON object.'}, status=400)
    try:
        phone_number = normalize_phone_number(payload.get('phone_number'))
    except ValueError as error:
        return JsonResponse({'error': str(error)}, status=400)

    amount = booking.amount_due or (
        settings.HOSTEL_SEMESTER_FEES[booking.hostel_slug] * booking.guests
    )
    payment, created = Payment.objects.get_or_create(
        booking=booking,
        defaults={
            'amount': amount,
            'phone_number': phone_number,
        },
    )
    if not created:
        if payment.status == 'paid':
            return JsonResponse(
                {'error': 'This booking has already been paid.'},
                status=409,
            )
        if payment.status == 'pending':
            return JsonResponse(
                {
                    'payment_status': payment.status,
                    'amount': payment.amount,
                    'message': 'An M-Pesa payment request is already pending for this booking.',
                },
                status=202,
            )
        return JsonResponse(
            {'error': 'This payment attempt failed. Create a new booking to try again.'},
            status=409,
        )

    try:
        request_details = initiate_stk_push(
            phone_number=phone_number,
            amount=payment.amount,
            booking_id=booking.pk,
        )
    except DarajaError as error:
        payment.status = 'failed'
        payment.result_description = str(error)[:500]
        payment.save(update_fields=('status', 'result_description', 'updated_at'))
        booking.status = 'cancelled'
        booking.save(update_fields=('status',))
        logger.warning('M-Pesa payment initiation failed for booking %s: %s', booking.pk, error)
        return JsonResponse({'error': str(error)}, status=503)

    payment.phone_number = phone_number
    payment.checkout_request_id = request_details['checkout_request_id']
    payment.merchant_request_id = request_details['merchant_request_id']
    payment.save(
        update_fields=(
            'phone_number',
            'checkout_request_id',
            'merchant_request_id',
            'updated_at',
        )
    )
    return JsonResponse(
        {
            'payment_status': payment.status,
            'amount': payment.amount,
            'message': 'A payment request was sent to your phone. Enter your M-Pesa PIN to continue.',
        },
        status=202,
    )


@require_GET
def booking_detail(request, booking_id):
    student_error = _student_required(request)
    if student_error:
        return student_error
    booking = get_object_or_404(
        Booking.objects.select_related('room', 'bed'),
        pk=booking_id,
        user=request.user,
    )
    _expire_booking_if_needed(booking)
    payment = Payment.objects.filter(booking=booking).first()
    return JsonResponse(
        {
            'id': booking.pk,
            'guest_name': booking.guest_name,
            'hostel_name': booking.hostel_name,
            'room_code': booking.room.code if booking.room else None,
            'bed_code': booking.bed.code if booking.bed else None,
            'check_in': booking.check_in.isoformat(),
            'check_out': booking.check_out.isoformat(),
            'accommodation_period_months': booking.accommodation_period_months,
            'guests': booking.guests,
            'emergency_contact_name': booking.emergency_contact_name,
            'emergency_contact_phone': booking.emergency_contact_phone,
            'special_requests': booking.special_requests,
            'status': booking.status,
            'payment_status': payment.status if payment else None,
            'amount': (
                payment.amount
                if payment
                else booking.amount_due or settings.HOSTEL_SEMESTER_FEES[booking.hostel_slug] * booking.guests
            ),
            'receipt_url': (
                f'/api/bookings/{booking.pk}/receipt/'
                if payment and payment.status == 'paid'
                else None
            ),
        }
    )


def _pdf_receipt_response(filename, title, rows):
    font_directory = os.path.join(os.path.dirname(reportlab.__file__), 'fonts')
    if 'CampusLiving' not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(
            TTFont('CampusLiving', os.path.join(font_directory, 'Vera.ttf')),
        )
        pdfmetrics.registerFont(
            TTFont('CampusLiving-Bold', os.path.join(font_directory, 'VeraBd.ttf')),
        )
        pdfmetrics.registerFontFamily(
            'CampusLiving',
            normal='CampusLiving',
            bold='CampusLiving-Bold',
        )

    buffer = BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=20 * mm,
        leftMargin=20 * mm,
        topMargin=22 * mm,
        bottomMargin=20 * mm,
        title=title,
        author='CampusLiving',
    )
    styles = getSampleStyleSheet()
    heading_style = ParagraphStyle(
        'ReceiptHeading',
        parent=styles['Title'],
        fontName='CampusLiving-Bold',
        fontSize=18,
        leading=23,
        alignment=TA_CENTER,
        textColor=colors.HexColor('#1f4935'),
        spaceAfter=8 * mm,
    )
    label_style = ParagraphStyle(
        'ReceiptLabel',
        parent=styles['Normal'],
        fontName='CampusLiving-Bold',
        fontSize=9,
        leading=13,
        textColor=colors.HexColor('#3f5848'),
    )
    value_style = ParagraphStyle(
        'ReceiptValue',
        parent=styles['Normal'],
        fontName='CampusLiving',
        fontSize=9,
        leading=13,
        textColor=colors.HexColor('#26352c'),
    )
    table_data = [
        [
            Paragraph(escape(str(label)), label_style),
            Paragraph(escape(str(value)).replace('\n', '<br/>'), value_style),
        ]
        for label, value in rows
    ]
    table = Table(table_data, colWidths=(43 * mm, 127 * mm), hAlign='LEFT')
    table.setStyle(TableStyle((
        ('BACKGROUND', (0, 0), (0, -1), colors.HexColor('#eff5ef')),
        ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#d9e3da')),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 10),
        ('RIGHTPADDING', (0, 0), (-1, -1), 10),
        ('TOPPADDING', (0, 0), (-1, -1), 9),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 9),
    )))
    document.build([
        Paragraph(escape(title), heading_style),
        table,
    ])
    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@require_GET
def owner_rent_payment_receipt(request, payment_id):
    student_error = _student_required(request)
    if student_error:
        return student_error

    payment = get_object_or_404(
        OwnerRentPayment.objects.select_related(
            'booking__student',
            'booking__bed__room__building__hostel',
        ),
        pk=payment_id,
        booking__student=request.user,
    )
    booking = payment.booking
    return _pdf_receipt_response(
        f'hostel-payment-receipt-{payment.pk}.pdf',
        'Hostel Accommodation Payment Receipt',
        (
            ('Receipt number', payment.reference or f'PAY-{payment.pk:06d}'),
            ('Booking reference', booking.pk),
            ('Payment date', payment.paid_at.isoformat()),
            ('Payment type', payment.get_payment_type_display()),
            ('Payment method', payment.get_method_display()),
            ('Amount paid', f'KES {payment.amount:,.2f}'),
            ('Student', booking.student.get_username()),
            ('Hostel', booking.bed.room.building.hostel.name),
            ('Room / bed', f'{booking.bed.room.code} / {booking.bed.code}'),
            (
                'Accommodation',
                f'{booking.check_in.isoformat()} to {booking.check_out.isoformat()}',
            ),
        ),
    )


@require_GET
def owner_mpesa_payment_receipt(request, payment_id):
    student_error = _student_required(request)
    if student_error:
        return student_error

    payment = get_object_or_404(
        OwnerMpesaPayment.objects.select_related(
            'booking__student',
            'booking__bed__room__building__hostel',
        ),
        pk=payment_id,
        booking__student=request.user,
    )
    if payment.status != 'paid' or not payment.receipt_number:
        return JsonResponse(
            {'error': 'A receipt is available after Safaricom confirms the payment.'},
            status=409,
        )
    booking = payment.booking
    return _pdf_receipt_response(
        f'mpesa-receipt-{payment.pk}.pdf',
        'M-Pesa Hostel Payment Receipt',
        (
            ('M-Pesa receipt number', payment.receipt_number),
            ('Booking reference', booking.pk),
            ('Payment date', payment.paid_at.isoformat() if payment.paid_at else ''),
            ('Amount paid', f'KES {payment.amount:,.2f}'),
            ('Phone number', payment.phone_number),
            ('Student', booking.student.get_username()),
            ('Hostel', booking.bed.room.building.hostel.name),
            ('Room / bed', f'{booking.bed.room.code} / {booking.bed.code}'),
            (
                'Accommodation',
                f'{booking.check_in.isoformat()} to {booking.check_out.isoformat()}',
            ),
        ),
    )


@require_GET
def owner_booking_receipt(request, booking_id):
    student_error = _student_required(request)
    if student_error:
        return student_error

    booking = get_object_or_404(
        OwnerBooking.objects.select_related(
            'student',
            'bed__room__building__hostel',
        ).prefetch_related('rent_payments__refunds'),
        pk=booking_id,
        student=request.user,
    )
    payments = list(booking.rent_payments.all())
    amount_paid = (
        _net_rent_payments(payments, 'rent')
        + _net_rent_payments(payments, 'deposit')
    )
    if (
        booking.status != 'approved'
        or booking.initial_amount <= 0
        or amount_paid < booking.initial_amount
    ):
        return JsonResponse(
            {'error': 'A full booking receipt is available after the initial amount is paid.'},
            status=409,
        )

    receipt_rows = [
        ('Receipt number', f'MANAGED-{booking.pk:06d}'),
        ('Booking reference', booking.pk),
        ('Student', booking.student.get_username()),
        ('Hostel', booking.bed.room.building.hostel.name),
        ('Room / bed', f'{booking.bed.room.code} / {booking.bed.code}'),
        (
            'Accommodation',
            f'{booking.check_in.isoformat()} to {booking.check_out.isoformat()}',
        ),
        ('Initial amount due', f'KES {booking.initial_amount:,.2f}'),
        ('Amount paid', f'KES {amount_paid:,.2f}'),
    ]
    receipt_rows.extend(
        (
            f'Payment {index} · {payment.get_payment_type_display()}',
            (
                f'{payment.paid_at.isoformat()} · {payment.get_method_display()} · '
                f'KES {payment.amount:,.2f} · Ref: {payment.reference or "Not provided"}'
            ),
        )
        for index, payment in enumerate(payments, start=1)
    )
    return _pdf_receipt_response(
        f'hostel-booking-receipt-{booking.pk}.pdf',
        'Hostel Accommodation Payment Receipt',
        receipt_rows,
    )


@require_GET
def booking_receipt(request, booking_id):
    student_error = _student_required(request)
    if student_error:
        return student_error

    booking = get_object_or_404(
        Booking.objects.select_related('room'),
        pk=booking_id,
        user=request.user,
    )
    payment = Payment.objects.filter(booking=booking).first()
    if booking.status != 'confirmed' or payment is None or payment.status != 'paid':
        return JsonResponse(
            {'error': 'A receipt is available only after payment is confirmed.'},
            status=409,
        )

    return _pdf_receipt_response(
        f'hostel-receipt-{booking.pk}.pdf',
        'Hostel Booking Payment Receipt',
        (
            ('Receipt number', payment.receipt_number),
            ('Booking reference', booking.pk),
            ('Payment date', payment.paid_at.isoformat() if payment.paid_at else ''),
            ('Payment method', 'Safaricom M-Pesa'),
            ('M-Pesa phone', payment.phone_number),
            ('Amount paid', f'KES {payment.amount:,}'),
            ('Student', booking.guest_name),
            ('Email', booking.guest_email),
            ('Hostel', booking.hostel_name),
            ('Room', booking.room.code if booking.room else ''),
            ('Check-in', booking.check_in.isoformat()),
            ('Check-out', booking.check_out.isoformat()),
            ('Guests', booking.guests),
        ),
    )


def _notify_caretakers_of_verified_payment(
    booking_type,
    booking,
    amount,
    receipt_number,
    phone_number,
    paid_at,
    verified_at,
    verified_by,
):
    if booking_type == 'campus':
        hostel_name = booking.hostel_name
        hostel_key = booking.hostel_slug
        student = booking.user
        building_name = ''
        room_code = booking.room.code if booking.room else ''
        bed_code = booking.bed.code if booking.bed else ''
        guests = booking.guests
        start_date = booking.check_in
        end_date = booking.check_out
        special_requests = booking.special_requests
        emergency_contact_name = booking.emergency_contact_name
        emergency_contact_phone = booking.emergency_contact_phone
        caretaker_ids = CaretakerHostelAssignment.objects.filter(
            campus_hostel_slug=hostel_key,
        ).values_list('caretaker_id', flat=True)
    else:
        bed = booking.bed
        room = bed.room
        building = room.building
        hostel = building.hostel
        hostel_name = hostel.name
        hostel_key = str(hostel.pk)
        student = booking.student
        building_name = building.name
        room_code = room.code
        bed_code = bed.code
        guests = 1
        start_date = booking.check_in
        end_date = booking.check_out
        special_requests = booking.special_requests
        emergency_contact_name = booking.emergency_contact_name
        emergency_contact_phone = booking.emergency_contact_phone
        caretaker_ids = CaretakerHostelAssignment.objects.filter(
            owner_hostel=hostel,
        ).values_list('caretaker_id', flat=True)

    profile = UserProfile.objects.filter(user=student).first() if student else None
    details = {
        'booking_reference': (
            f'CP-{booking.pk:06d}'
            if booking_type == 'campus'
            else f'OH-{booking.pk:06d}'
        ),
        'booking_type': booking_type,
        'student': {
            'name': (
                (profile.full_name if profile else '')
                or (booking.guest_name if booking_type == 'campus' else student.get_username())
            ),
            'username': student.get_username() if student else '',
            'email': student.email if student else booking.guest_email,
            'phone_number': profile.phone_number if profile else '',
            'registration_number': (
                profile.registration_number or ''
                if profile else ''
            ),
            'university': profile.university if profile else '',
            'course': profile.course if profile else '',
            'year_of_study': profile.year_of_study if profile else None,
            'emergency_contact_name': emergency_contact_name,
            'emergency_contact_phone': emergency_contact_phone,
        },
        'allocation': {
            'hostel': hostel_name,
            'building': building_name,
            'room': room_code or 'Not assigned',
            'bed': bed_code or 'Not assigned',
            'check_in': start_date.isoformat(),
            'check_out': end_date.isoformat(),
            'guests': guests,
            'special_requests': special_requests,
        },
        'payment': {
            'amount': str(amount),
            'currency': 'KES',
            'receipt_number': receipt_number,
            'phone_number': phone_number,
            'paid_at': paid_at.isoformat() if paid_at else '',
            'finance_verified_at': verified_at.isoformat(),
            'finance_verified_by': verified_by.get_username(),
        },
    }

    for caretaker_id in caretaker_ids:
        CaretakerNotification.objects.update_or_create(
            caretaker_id=caretaker_id,
            booking_type=booking_type,
            booking_id=booking.pk,
            defaults={
                'details': details,
                'created_at': timezone.now(),
            },
        )


@csrf_exempt
@require_POST
def mpesa_callback(request):
    payload = _read_json_object(request)
    if payload is None:
        return JsonResponse({'ResultCode': 1, 'ResultDesc': 'Invalid JSON payload.'}, status=400)

    body = payload.get('Body')
    callback = body.get('stkCallback') if isinstance(body, dict) else None
    if not isinstance(callback, dict):
        return JsonResponse(
            {'ResultCode': 1, 'ResultDesc': 'Missing STK callback details.'},
            status=400,
        )

    checkout_request_id = callback.get('CheckoutRequestID')
    if not isinstance(checkout_request_id, str) or not checkout_request_id:
        return JsonResponse(
            {'ResultCode': 1, 'ResultDesc': 'Missing checkout request identifier.'},
            status=400,
        )

    with transaction.atomic():
        owner_payment = (
            OwnerMpesaPayment.objects.select_for_update()
            .select_related('booking')
            .filter(checkout_request_id=checkout_request_id)
            .first()
        )
        if owner_payment is not None:
            if owner_payment.status != 'pending':
                return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Accepted'})

            result_code = callback.get('ResultCode')
            result_description = callback.get('ResultDesc')
            failure_reason = (
                str(result_description)[:500]
                if str(result_code) != '0'
                else ''
            )
            metadata = callback.get('CallbackMetadata')
            items = metadata.get('Item') if isinstance(metadata, dict) else None
            callback_values = {
                item.get('Name'): item.get('Value')
                for item in items
                if isinstance(item, dict) and isinstance(item.get('Name'), str)
            } if isinstance(items, list) else {}

            if str(result_code) == '0':
                try:
                    amount_value = Decimal(str(callback_values.get('Amount')))
                    if (
                        not amount_value.is_finite()
                        or amount_value != amount_value.to_integral_value()
                    ):
                        raise ValueError('Amount must be a whole number.')
                    callback_amount = int(amount_value)
                    callback_phone = normalize_phone_number(
                        str(callback_values.get('PhoneNumber', ''))
                    )
                except (InvalidOperation, TypeError, ValueError):
                    callback_amount = None
                    callback_phone = None

                receipt_number = callback_values.get('MpesaReceiptNumber')
                booking = OwnerBooking.objects.select_for_update().get(
                    pk=owner_payment.booking_id,
                )
                existing_payments = OwnerRentPayment.objects.filter(
                    booking=booking,
                ).prefetch_related('refunds')
                rent_paid = _net_rent_payments(existing_payments, 'rent')
                deposit_paid = _net_rent_payments(existing_payments, 'deposit')
                remaining_balance = max(
                    booking.initial_amount - rent_paid - deposit_paid,
                    Decimal('0.00'),
                )
                expected_amount = int(
                    remaining_balance.to_integral_value(rounding=ROUND_UP),
                )

                if (
                    callback_amount != owner_payment.amount
                    or callback_amount > expected_amount
                    or callback_phone != owner_payment.phone_number
                    or not isinstance(receipt_number, str)
                    or not receipt_number.strip()
                    or booking.status != 'approved'
                    or booking.departure_recorded_at is not None
                ):
                    failure_reason = 'Payment callback details did not match the approved booking.'
                    logger.warning(
                        'M-Pesa callback verification failed for managed booking %s.',
                        booking.pk,
                    )
                else:
                    paid_at = timezone.now()
                    receipt_number = receipt_number.strip()[:32]
                    deposit_remaining = max(
                        booking.deposit_due_amount - deposit_paid,
                        Decimal('0.00'),
                    )
                    amount_received = Decimal(callback_amount)
                    deposit_amount = min(amount_received, deposit_remaining)
                    rent_amount = amount_received - deposit_amount

                    if deposit_amount > 0:
                        OwnerRentPayment.objects.create(
                            booking=booking,
                            amount=deposit_amount,
                            payment_type='deposit',
                            method='mpesa',
                            reference=receipt_number,
                            paid_at=paid_at,
                        )
                    if rent_amount > 0:
                        OwnerRentPayment.objects.create(
                            booking=booking,
                            amount=rent_amount,
                            payment_type='rent',
                            method='mpesa',
                            reference=receipt_number,
                            paid_at=paid_at,
                        )

                    owner_payment.status = 'paid'
                    owner_payment.receipt_number = receipt_number
                    owner_payment.result_description = str(
                        result_description or 'Payment confirmed.',
                    )[:500]
                    owner_payment.paid_at = paid_at
                    owner_payment.save(update_fields=(
                        'status',
                        'receipt_number',
                        'result_description',
                        'paid_at',
                        'updated_at',
                    ))
                    _record_activity(
                        booking.student,
                        'mpesa_payment_confirmed',
                        f'M-Pesa payment {owner_payment.pk} was confirmed for managed booking {booking.pk}.',
                    )
                    return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Accepted'})

            owner_payment.status = 'failed'
            owner_payment.result_description = failure_reason or 'M-Pesa payment failed.'
            owner_payment.save(update_fields=(
                'status',
                'result_description',
                'updated_at',
            ))
            return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Accepted'})

        payment = (
            Payment.objects.select_for_update()
            .select_related('booking')
            .filter(checkout_request_id=checkout_request_id)
            .first()
        )
        if payment is None:
            logger.warning('Received M-Pesa callback for an unknown checkout request.')
            return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Accepted'})
        if payment.status != 'pending':
            return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Accepted'})

        result_code = callback.get('ResultCode')
        result_description = callback.get('ResultDesc')
        failure_reason = (
            str(result_description)[:500]
            if str(result_code) != '0'
            else ''
        )
        metadata = callback.get('CallbackMetadata')
        items = metadata.get('Item') if isinstance(metadata, dict) else None
        callback_values = {
            item.get('Name'): item.get('Value')
            for item in items
            if isinstance(item, dict) and isinstance(item.get('Name'), str)
        } if isinstance(items, list) else {}

        if str(result_code) == '0':
            try:
                amount_value = Decimal(str(callback_values.get('Amount')))
                if (
                    not amount_value.is_finite()
                    or amount_value != amount_value.to_integral_value()
                ):
                    raise ValueError('Amount must be a whole number.')
                callback_amount = int(amount_value)
                callback_phone = normalize_phone_number(
                    str(callback_values.get('PhoneNumber', ''))
                )
            except (InvalidOperation, TypeError, ValueError):
                callback_amount = None
                callback_phone = None
            receipt_number = callback_values.get('MpesaReceiptNumber')
            if (
                callback_amount != payment.amount
                or callback_phone != payment.phone_number
                or not isinstance(receipt_number, str)
                or not receipt_number.strip()
                or payment.booking.status != 'pending_payment'
                or payment.booking.created_at
                < timezone.now() - timedelta(minutes=settings.MPESA_PAYMENT_HOLD_MINUTES)
            ):
                failure_reason = 'Payment callback details did not match the pending booking.'
                logger.warning(
                    'M-Pesa callback verification failed for booking %s.',
                    payment.booking_id,
                )
            else:
                payment.status = 'paid'
                payment.receipt_number = receipt_number.strip()[:32]
                payment.result_description = str(result_description or 'Payment confirmed.')[:500]
                payment.paid_at = timezone.now()
                payment.save(
                    update_fields=(
                        'status',
                        'receipt_number',
                        'result_description',
                        'paid_at',
                        'updated_at',
                    )
                )
                payment.booking.status = 'confirmed'
                payment.booking.save(update_fields=('status',))
                _record_activity(
                    payment.booking.user,
                    'mpesa_payment_confirmed',
                    f'M-Pesa payment {payment.pk} was confirmed for booking {payment.booking_id}.',
                )
                return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Accepted'})

        payment.status = 'failed'
        payment.result_description = failure_reason or 'M-Pesa payment failed.'
        payment.save(update_fields=('status', 'result_description', 'updated_at'))
        payment.booking.status = 'cancelled'
        payment.booking.save(update_fields=('status',))
    return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Accepted'})
