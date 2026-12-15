import json
from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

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
    CheckoutRequest,
    Complaint,
    ContactMessage,
    HostelReview,
    NewsletterSubscription,
    MaintenanceIssue,
    OwnerBed,
    OwnerBooking,
    OwnerBuilding,
    OwnerHostel,
    OwnerMpesaPayment,
    OwnerRoom,
    OwnerRentPayment,
    PlatformActivity,
    Payment,
    PaymentRefund,
    Room,
    UserProfile,
)


def booking_payload(**overrides):
    payload = {
        'guest_name': 'Avery Example',
        'guest_email': 'avery@example.com',
        'hostel_slug': 'hostel-1',
        'room_code': 'K1',
        'check_in': (date.today() + timedelta(days=1)).isoformat(),
        'check_out': (date.today() + timedelta(days=3)).isoformat(),
        'guests': 2,
    }
    return {**payload, **overrides}


def student_registration_data(
    username='avery',
    registration_number='KU-REG-001',
    verification_method='student_id',
):
    return {
        'username': username,
        'full_name': 'Avery Example',
        'registration_number': registration_number,
        'university': 'Kisii University',
        'course': 'Information Technology',
        'year_of_study': '2',
        'phone_number': '0712345678',
        'email': f'{username}@example.com',
        'gender': '',
        'student_verification_method': verification_method,
        'password': 'Violet-River-82!',
        'confirm_password': 'Violet-River-82!',
        'student_verification_document': SimpleUploadedFile(
            'student-id.pdf',
            b'%PDF-1.4\nStudent ID sample\n%%EOF',
            content_type='application/pdf',
        ),
    }


class PublicFormApiTests(TestCase):
    def test_contact_message_is_saved_for_admin_review(self):
        response = self.client.post(
            reverse('contact-submit'),
            data=json.dumps(
                {
                    'name': ' Avery Example ',
                    'email': 'AVERY@example.com',
                    'subject': 'Room question',
                    'message': 'Can I book a room?',
                }
            ),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 201)
        saved = ContactMessage.objects.get()
        self.assertEqual(saved.name, 'Avery Example')
        self.assertEqual(saved.email, 'avery@example.com')
        self.assertEqual(saved.subject, 'Room question')

    def test_contact_message_rejects_invalid_email(self):
        response = self.client.post(
            reverse('contact-submit'),
            data=json.dumps(
                {
                    'name': 'Avery Example',
                    'email': 'not-an-email',
                    'subject': 'Room question',
                    'message': 'Can I book a room?',
                }
            ),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(ContactMessage.objects.count(), 0)

    def test_newsletter_subscription_is_unique_case_insensitively(self):
        first_response = self.client.post(
            reverse('newsletter-subscribe'),
            data=json.dumps({'email': 'Avery@example.com'}),
            content_type='application/json',
        )
        second_response = self.client.post(
            reverse('newsletter-subscribe'),
            data=json.dumps({'email': 'avery@EXAMPLE.com'}),
            content_type='application/json',
        )

        self.assertEqual(first_response.status_code, 201)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(NewsletterSubscription.objects.count(), 1)


class AuthenticationApiTests(TestCase):
    def test_guest_session_is_anonymous(self):
        response = self.client.get(reverse('auth-session'))

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()['user'])

    def test_register_creates_user_and_starts_session(self):
        with TemporaryDirectory() as upload_dir, override_settings(MEDIA_ROOT=upload_dir):
            response = self.client.post(
                reverse('auth-register'),
                data=student_registration_data(),
            )
            self.assertEqual(response.status_code, 201)
            session_response = self.client.get(reverse('auth-session'))
            self.assertIsNone(session_response.json()['user'])
            student = get_user_model().objects.get(username='avery')
            self.assertTrue(student.check_password('Violet-River-82!'))
            profile = UserProfile.objects.get(user=student)
            self.assertEqual(profile.full_name, 'Avery Example')
            self.assertEqual(profile.registration_number, 'KU-REG-001')
            self.assertEqual(profile.university, 'Kisii University')
            self.assertEqual(profile.course, 'Information Technology')
            self.assertEqual(profile.year_of_study, 2)
            self.assertEqual(profile.phone_number, '0712345678')
            self.assertEqual(profile.student_verification_status, 'pending')
            self.assertEqual(profile.student_verification_method, 'student_id')
            self.assertTrue(
                profile.student_verification_document.storage.exists(
                    profile.student_verification_document.name,
                )
            )

            login_response = self.client.post(
                reverse('auth-login'),
                data=json.dumps(
                    {'username': 'avery', 'password': 'Violet-River-82!'}
                ),
                content_type='application/json',
            )
            self.assertEqual(login_response.status_code, 200)
            self.assertEqual(
                login_response.json()['user']['student_verification_status'],
                'pending',
            )
            self.assertEqual(login_response.json()['user']['full_name'], 'Avery Example')
            self.assertEqual(self.client.get(reverse('hostel-list')).status_code, 403)
            self.assertEqual(
                self.client.get(reverse('auth-session')).json()['user']['username'],
                'avery',
            )

    def test_login_and_logout_manage_session(self):
        user = get_user_model().objects.create_user(
            username='avery',
            password='Violet-River-82!',
        )
        login_response = self.client.post(
            reverse('auth-login'),
            data=json.dumps(
                {'username': user.username, 'password': 'Violet-River-82!'}
            ),
            content_type='application/json',
        )
        self.assertEqual(login_response.status_code, 200)
        self.assertEqual(self.client.get(reverse('auth-session')).json()['user']['username'], 'avery')

        logout_response = self.client.post(reverse('auth-logout'))

        self.assertEqual(logout_response.status_code, 200)
        self.assertIsNone(self.client.get(reverse('auth-session')).json()['user'])

    def test_booking_pages_require_login(self):
        hostel_response = self.client.get(reverse('hostel-list'))
        room_response = self.client.get(
            reverse('room-list'),
            {'hostel_slug': 'hostel-1'},
        )
        booking_response = self.client.post(
            reverse('booking-create'),
            data=json.dumps(booking_payload()),
            content_type='application/json',
        )

        self.assertEqual(hostel_response.status_code, 401)
        self.assertEqual(room_response.status_code, 401)
        self.assertEqual(hostel_response.json()['error'], 'Log in to continue.')
        self.assertEqual(booking_response.status_code, 401)
        self.assertEqual(Booking.objects.count(), 0)


class StudentVerificationApiTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser(
            username='studentreviewadmin',
            email='studentreviewadmin@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(
            user=self.admin,
            role='system_admin',
            is_seeded_admin=True,
        )
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)

    def test_registration_can_defer_proof_upload_until_student_verification_page(self):
        with TemporaryDirectory() as upload_dir, override_settings(MEDIA_ROOT=upload_dir):
            registration_data = student_registration_data()
            registration_data.pop('student_verification_method')
            registration_data.pop('student_verification_document')
            registration = self.client.post(
                reverse('auth-register'),
                data=registration_data,
            )
            self.assertEqual(registration.status_code, 201)

            login_response = self.client.post(
                reverse('auth-login'),
                data=json.dumps({
                    'username': 'avery',
                    'password': 'Violet-River-82!',
                }),
                content_type='application/json',
            )
            self.assertEqual(login_response.status_code, 200)
            self.assertFalse(login_response.json()['user']['has_verification_document'])

            proof = SimpleUploadedFile(
                'registration-confirmation.pdf',
                b'%PDF-1.4\nSchool registration confirmation\n%%EOF',
                content_type='application/pdf',
            )
            submission = self.client.post(
                reverse('student-verification-resubmit'),
                data={
                    'student_verification_method': 'registration_email',
                    'student_verification_document': proof,
                },
            )
            self.assertEqual(submission.status_code, 200)
            self.assertEqual(
                submission.json()['message'],
                'Your verification document was submitted for administrator review.',
            )
            self.assertTrue(
                self.client.get(reverse('auth-session')).json()['user']['has_verification_document'],
            )
            profile = UserProfile.objects.get(user__username='avery')
            self.assertEqual(profile.student_verification_status, 'pending')
            self.assertEqual(profile.student_verification_method, 'registration_email')
            self.assertTrue(profile.student_verification_document)

    def test_student_login_works_but_booking_waits_for_admin_verification(self):
        with TemporaryDirectory() as upload_dir, override_settings(MEDIA_ROOT=upload_dir):
            registration = self.client.post(
                reverse('auth-register'),
                data=student_registration_data(),
            )
            self.assertEqual(registration.status_code, 201)
            student = get_user_model().objects.get(username='avery')
            profile = UserProfile.objects.get(user=student)

            login_response = self.client.post(
                reverse('auth-login'),
                data=json.dumps({
                    'username': 'avery',
                    'password': 'Violet-River-82!',
                }),
                content_type='application/json',
            )
            self.assertEqual(login_response.status_code, 200)
            self.assertEqual(
                login_response.json()['user']['student_verification_status'],
                'pending',
            )
            self.assertEqual(self.client.get(reverse('hostel-list')).status_code, 403)
            self.assertEqual(
                self.client.get(
                    reverse('admin-student-verification-document', args=[student.pk]),
                ).status_code,
                403,
            )

            dashboard = self.admin_client.get(reverse('admin-dashboard'))
            student_application = dashboard.json()['student_verifications'][0]
            self.assertEqual(student_application['registration_number'], 'KU-REG-001')
            self.assertEqual(student_application['verification_method'], 'student_id')
            self.assertTrue(student_application['has_document'])
            document = self.admin_client.get(
                reverse('admin-student-verification-document', args=[student.pk]),
            )
            self.assertEqual(document.status_code, 200)
            self.assertTrue(b''.join(document.streaming_content).startswith(b'%PDF-1.4'))

            approval = self.admin_client.post(
                reverse('admin-student-verification', args=[student.pk]),
                data=json.dumps({'action': 'approve'}),
                content_type='application/json',
            )
            self.assertEqual(approval.status_code, 200)
            self.assertEqual(
                self.client.get(reverse('hostel-list')).status_code,
                200,
            )
            self.assertEqual(
                self.client.get(reverse('auth-session')).json()['user']['username'],
                'avery',
            )

    def test_rejected_student_can_resubmit_a_replacement_document(self):
        with TemporaryDirectory() as upload_dir, override_settings(MEDIA_ROOT=upload_dir):
            self.client.post(
                reverse('auth-register'),
                data=student_registration_data(verification_method='registration_email'),
            )
            student = get_user_model().objects.get(username='avery')
            profile = UserProfile.objects.get(user=student)
            previous_document_name = profile.student_verification_document.name
            self.assertEqual(profile.student_verification_method, 'registration_email')
            student_application = self.admin_client.get(
                reverse('admin-dashboard'),
            ).json()['student_verifications'][0]
            self.assertEqual(student_application['verification_method'], 'registration_email')
            self.client.post(
                reverse('auth-login'),
                data=json.dumps({
                    'username': 'avery',
                    'password': 'Violet-River-82!',
                }),
                content_type='application/json',
            )
            rejection = self.admin_client.post(
                reverse('admin-student-verification', args=[student.pk]),
                data=json.dumps({
                    'action': 'reject',
                    'admin_note': 'Upload a clearer image of your student card.',
                }),
                content_type='application/json',
            )
            self.assertEqual(rejection.status_code, 200)
            self.assertEqual(
                self.client.get(reverse('auth-session')).json()['user']['student_verification_note'],
                'Upload a clearer image of your student card.',
            )

            replacement = SimpleUploadedFile(
                'registration-confirmation.pdf',
                b'%PDF-1.4\nUpdated school registration confirmation\n%%EOF',
                content_type='application/pdf',
            )
            resubmission = self.client.post(
                reverse('student-verification-resubmit'),
                data={
                    'student_verification_method': 'registration_email',
                    'student_verification_document': replacement,
                },
            )
            self.assertEqual(resubmission.status_code, 200)
            profile.refresh_from_db()
            self.assertEqual(profile.student_verification_status, 'pending')
            self.assertEqual(profile.student_verification_note, '')
            self.assertEqual(profile.student_verification_method, 'registration_email')
            self.assertNotEqual(profile.student_verification_document.name, previous_document_name)
            self.assertFalse(
                profile.student_verification_document.storage.exists(previous_document_name),
            )
            self.assertTrue(
                profile.student_verification_document.storage.exists(
                    profile.student_verification_document.name,
                )
            )

    def test_registration_rejects_a_malformed_verification_document(self):
        invalid_registration = student_registration_data()
        invalid_registration['student_verification_document'] = SimpleUploadedFile(
            'student-id.pdf',
            b'not a PDF',
            content_type='application/pdf',
        )
        response = self.client.post(
            reverse('auth-register'),
            data=invalid_registration,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(get_user_model().objects.filter(username='avery').count(), 0)


class PublicHostelDirectoryApiTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(
            username='directoryowner',
            email='directoryowner@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(
            user=self.owner,
            role='hostel_owner',
            is_seeded_owner=True,
        )
        self.owner_client = Client()
        self.owner_client.force_login(self.owner)
        admin = get_user_model().objects.create_superuser(
            username='directoryadmin',
            email='directoryadmin@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(
            user=admin,
            role='system_admin',
            is_seeded_admin=True,
        )
        self.admin_client = Client()
        self.admin_client.force_login(admin)
        self.hostel = OwnerHostel.objects.create(
            owner=self.owner,
            name='Acacia House',
            slug='acacia-house',
            university='Kisii University',
            location='Kisii town',
            description='Independent student accommodation.',
            rent_amount=Decimal('12000.00'),
            monthly_rent=None,
            payment_terms='KES 12,000 per semester',
            distance_to_university_km=Decimal('2.40'),
            facilities='Wi-Fi, water, security',
            full_address='12 University Road, Kisii',
            deposit_requirements='KES 3,000 refundable deposit',
            water_availability='available',
            electricity_availability='available',
            internet_availability='unavailable',
            security_arrangements='Gated entry and night guard',
            laundry_facilities='Shared laundry area',
            kitchen_facilities='Shared kitchen',
            rules_and_regulations='Quiet hours after 10 pm.',
            gender_policy='female',
            status='approved',
        )
        building = OwnerBuilding.objects.create(hostel=self.hostel, name='North Wing')
        room = OwnerRoom.objects.create(building=building, code='N1')
        beds = [
            OwnerBed.objects.create(room=room, code=f'B{number}')
            for number in range(1, 3)
        ]
        student = get_user_model().objects.create_user(
            username='directory-student',
            password='Violet-River-82!',
        )
        OwnerBooking.objects.create(
            student=student,
            bed=beds[0],
            check_in=date.today(),
            check_out=date.today() + timedelta(days=2),
            status='approved',
        )

    def test_directory_lists_comparable_prices_rooms_facilities_and_live_beds(self):
        response = self.client.get(
            reverse('public-hostel-directory'),
            {'university': 'Kisii University'},
        )

        self.assertEqual(response.status_code, 200)
        listings = response.json()['hostels']
        campus_hostel = next(item for item in listings if item['slug'] == 'hostel-1')
        self.assertEqual(campus_hostel['price'], '750.00')
        self.assertEqual(campus_hostel['price_label'], 'per student / month')
        self.assertEqual(campus_hostel['available_bed_count'], 300)
        self.assertEqual(campus_hostel['room_types'], ['Triple sharing'])

        managed_hostel = next(item for item in listings if item['id'] == self.hostel.pk)
        self.assertEqual(managed_hostel['price'], '3000.00')
        self.assertIn('÷ 4 months', managed_hostel['price_note'])
        self.assertEqual(managed_hostel['available_bed_count'], 1)
        self.assertEqual(managed_hostel['room_types'], ['Double sharing'])
        self.assertEqual(managed_hostel['facilities'], ['Wi-Fi', 'water', 'security'])
        self.assertEqual(managed_hostel['gender_policy'], 'female')
        self.assertEqual(managed_hostel['distance_to_university_km'], '2.40')
        self.assertEqual(managed_hostel['payment_terms'], 'KES 12,000 per semester')

        facilities_search = self.client.get(
            reverse('public-hostel-directory'),
            {'q': 'security'},
        )
        self.assertEqual(
            [item['name'] for item in facilities_search.json()['hostels']],
            ['Acacia House'],
        )

    def test_directory_filters_by_budget_and_availability_and_sorts_by_price(self):
        budget_response = self.client.get(
            reverse('public-hostel-directory'),
            {'max_price': '2000', 'sort': 'price_asc'},
        )
        self.assertEqual(budget_response.status_code, 200)
        prices = [Decimal(item['price']) for item in budget_response.json()['hostels']]
        self.assertTrue(prices)
        self.assertTrue(all(price <= Decimal('2000') for price in prices))
        self.assertEqual(prices, sorted(prices))

        available_response = self.client.get(
            reverse('public-hostel-directory'),
            {'available_only': 'true', 'university': 'Kisii University'},
        )
        self.assertEqual(available_response.status_code, 200)
        listings = available_response.json()['hostels']
        self.assertTrue(listings)
        self.assertTrue(all(item['available_bed_count'] > 0 for item in listings))

    def test_directory_rejects_invalid_budget_or_sort_values(self):
        invalid_budget = self.client.get(
            reverse('public-hostel-directory'),
            {'max_price': 'not-a-number'},
        )
        invalid_sort = self.client.get(
            reverse('public-hostel-directory'),
            {'sort': 'random'},
        )
        self.assertEqual(invalid_budget.status_code, 400)
        self.assertEqual(invalid_sort.status_code, 400)

    def test_details_page_data_and_verified_student_reviews(self):
        campus_details = self.client.get(
            reverse('public-hostel-detail', args=('campus', 'hostel-1')),
        )
        self.assertEqual(campus_details.status_code, 200)
        self.assertEqual(campus_details.json()['monthly_rent'], '750.00')
        self.assertEqual(campus_details.json()['available_bed_count'], 300)
        self.assertEqual(campus_details.json()['full_address'], '')

        details_url = reverse(
            'public-hostel-detail',
            args=('managed', self.hostel.slug),
        )
        details_response = self.client.get(details_url)
        self.assertEqual(details_response.status_code, 200)
        details = details_response.json()
        self.assertEqual(details['full_address'], '12 University Road, Kisii')
        self.assertEqual(details['deposit_requirements'], 'KES 3,000 refundable deposit')
        self.assertEqual(details['water_availability'], 'available')
        self.assertEqual(details['electricity_availability'], 'available')
        self.assertEqual(details['internet_availability'], 'unavailable')
        self.assertEqual(details['security_arrangements'], 'Gated entry and night guard')
        self.assertEqual(details['laundry_facilities'], 'Shared laundry area')
        self.assertEqual(details['kitchen_facilities'], 'Shared kitchen')
        self.assertEqual(details['rules_and_regulations'], 'Quiet hours after 10 pm.')
        self.assertNotIn('owner_phone', details)
        self.assertNotIn('owner_email', details)

        student = get_user_model().objects.create_user(
            username='review-student',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(user=student, role='student')
        self.client.force_login(student)
        review_body = json.dumps({'rating': 4, 'comment': 'Clean and secure.'})
        ineligible_review = self.client.post(
            details_url,
            data=review_body,
            content_type='application/json',
        )
        self.assertEqual(ineligible_review.status_code, 403)

        completed_booking = OwnerBooking.objects.create(
            student=student,
            bed=OwnerBed.objects.get(room__building__hostel=self.hostel, code='B2'),
            check_in=date.today() - timedelta(days=4),
            check_out=date.today() - timedelta(days=1),
            status='approved',
            arrival_confirmed_at=timezone.now(),
            departure_recorded_at=timezone.now(),
        )
        self.assertEqual(completed_booking.status, 'approved')

        review = self.client.post(
            details_url,
            data=review_body,
            content_type='application/json',
        )
        self.assertEqual(review.status_code, 201)
        self.assertTrue(review.json()['has_review'])
        self.assertFalse(review.json()['can_review'])
        self.assertEqual(review.json()['average_rating'], 4.0)
        self.assertEqual(review.json()['review_count'], 1)
        self.assertEqual(review.json()['reviews'][0]['student_name'], 'Verified student')
        self.assertEqual(HostelReview.objects.count(), 1)

        duplicate_review = self.client.post(
            details_url,
            data=review_body,
            content_type='application/json',
        )
        self.assertEqual(duplicate_review.status_code, 409)

    def test_owner_can_edit_public_details_and_invalid_utility_values_are_rejected(self):
        response = self.owner_client.post(
            reverse('owner-hostel-update', args=(self.hostel.pk,)),
            data=json.dumps({
                'full_address': '5 College Lane, Kisii',
                'deposit_requirements': 'One month refundable',
                'water_availability': 'available',
                'electricity_availability': 'unavailable',
                'internet_availability': 'available',
                'security_arrangements': 'Guarded entrance',
                'laundry_facilities': 'Laundry room',
                'kitchen_facilities': 'Shared kitchen',
                'rules_and_regulations': 'No smoking.',
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.hostel.refresh_from_db()
        self.assertEqual(self.hostel.full_address, '5 College Lane, Kisii')
        self.assertEqual(self.hostel.water_availability, 'available')
        self.assertEqual(self.hostel.rules_and_regulations, 'No smoking.')

        invalid_response = self.owner_client.post(
            reverse('owner-hostel-update', args=(self.hostel.pk,)),
            data=json.dumps({'water_availability': 'sometimes'}),
            content_type='application/json',
        )
        self.assertEqual(invalid_response.status_code, 400)

    def test_owner_can_upload_photos_and_only_approved_photos_are_public(self):
        with TemporaryDirectory() as upload_dir, override_settings(MEDIA_ROOT=upload_dir):
            photo = SimpleUploadedFile(
                'room.png',
                b'\x89PNG\r\n\x1a\nimage-content',
                content_type='image/png',
            )
            upload_response = self.owner_client.post(
                reverse('owner-hostel-photos', args=[self.hostel.pk]),
                data={'photos': photo},
            )
            self.assertEqual(upload_response.status_code, 201)
            photo_id = upload_response.json()['photo_ids'][0]
            self.hostel.refresh_from_db()
            self.assertEqual(self.hostel.status, 'pending')
            self.assertEqual(
                self.client.get(reverse('public-hostel-photo', args=[photo_id])).status_code,
                404,
            )
            approval = self.admin_client.post(
                reverse('admin-hostel-decision', args=[self.hostel.pk]),
                data=json.dumps({'action': 'approve'}),
                content_type='application/json',
            )
            self.assertEqual(approval.status_code, 200)

            listing = self.client.get(reverse('public-hostel-directory')).json()['hostels']
            managed_hostel = next(item for item in listing if item['id'] == self.hostel.pk)
            self.assertEqual(managed_hostel['photos'], [{
                'id': photo_id,
                'url': f'/api/public-hostels/photos/{photo_id}/',
            }])
            photo_response = self.client.get(
                reverse('public-hostel-photo', args=[photo_id]),
            )
            self.assertEqual(photo_response.status_code, 200)
            self.assertEqual(photo_response['Content-Type'], 'image/png')
            self.assertEqual(b''.join(photo_response.streaming_content), b'\x89PNG\r\n\x1a\nimage-content')


class StudentDashboardApiTests(TestCase):
    def test_dashboard_shows_the_signed_in_students_managed_hostel_application(self):
        student = get_user_model().objects.create_user(
            username='dashboardstudent',
            email='dashboardstudent@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(
            user=student,
            role='student',
            student_verification_status='approved',
        )
        complaint = Complaint.objects.create(
            student=student,
            subject='Room maintenance',
            description='The desk lamp is not working.',
        )
        owner = get_user_model().objects.create_user(
            username='dashboardowner',
            email='dashboardowner@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(user=owner, role='hostel_owner')
        hostel = OwnerHostel.objects.create(
            owner=owner,
            name='Dashboard Residence',
            slug='dashboard-residence',
            university='Kisii University',
            location='Kisii town',
            rent_amount=Decimal('12000.00'),
            payment_terms='KES 12,000 per month',
        )
        building = OwnerBuilding.objects.create(hostel=hostel, name='North Wing')
        room = OwnerRoom.objects.create(building=building, code='N1')
        bed = OwnerBed.objects.create(room=room, code='B1')
        application = OwnerBooking.objects.create(
            student=student,
            bed=bed,
            check_in=date.today() + timedelta(days=2),
            check_out=date.today() + timedelta(days=32),
            accommodation_period_months=1,
            hold_expires_at=timezone.now() + timedelta(minutes=10),
            initial_amount=Decimal('12000.00'),
            status='pending',
        )
        client = Client()
        client.force_login(student)

        response = client.get(reverse('student-dashboard'))

        self.assertEqual(response.status_code, 200)
        dashboard = response.json()
        self.assertEqual(len(dashboard['applications']), 1)
        item = dashboard['applications'][0]
        self.assertEqual(item['id'], application.pk)
        self.assertEqual(item['kind'], 'managed')
        self.assertEqual(item['hostel_name'], 'Dashboard Residence')
        self.assertEqual((item['building'], item['room'], item['bed']), ('North Wing', 'N1', 'B1'))
        self.assertEqual((item['status'], item['status_label']), ('pending', 'Pending review'))
        self.assertEqual(item['rent_due'], '0.00')
        self.assertEqual(item['rent_balance'], '0.00')
        self.assertEqual(item['deposit_due'], '0.00')
        self.assertEqual(item['amount'], '12000.00')
        self.assertEqual(item['payments'], [])
        self.assertEqual(dashboard['profile']['username'], 'dashboardstudent')
        self.assertEqual(dashboard['complaints'][0]['id'], complaint.pk)
        self.assertEqual(dashboard['complaints'][0]['description'], 'The desk lamp is not working.')

    def test_student_report_is_available_before_verification_and_only_contains_own_data(self):
        student = get_user_model().objects.create_user(
            username='reportstudent',
            email='reportstudent@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(
            user=student,
            role='student',
            student_verification_status='pending',
        )
        other_student = get_user_model().objects.create_user(
            username='otherreportstudent',
            email='otherreportstudent@example.com',
            password='Violet-River-82!',
        )
        Complaint.objects.create(
            student=student,
            subject='My report complaint',
            description='A complaint belonging to this student.',
        )
        Complaint.objects.create(
            student=other_student,
            subject='Another student complaint',
            description='This must not appear in the report.',
        )
        client = Client()
        client.force_login(student)

        response = client.get(reverse('student-report'))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response['Content-Type'].startswith('text/csv'))
        report = response.content.decode()
        self.assertIn('My report complaint', report)
        self.assertNotIn('Another student complaint', report)

    def test_student_can_update_editable_profile_settings(self):
        student = get_user_model().objects.create_user(
            username='profileeditor',
            email='profileeditor@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(
            user=student,
            role='student',
            student_verification_status='approved',
            university='Kisii University',
        )
        client = Client()
        client.force_login(student)

        response = client.post(
            reverse('student-profile-update'),
            data=json.dumps({
                'full_name': 'Alex Student',
                'phone_number': '+254712345678',
                'course': 'Computer Science',
                'year_of_study': '3',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        profile = UserProfile.objects.get(user=student)
        self.assertEqual(profile.full_name, 'Alex Student')
        self.assertEqual(profile.phone_number, '+254712345678')
        self.assertEqual(profile.course, 'Computer Science')
        self.assertEqual(profile.year_of_study, 3)
        self.assertEqual(profile.university, 'Kisii University')


class CheckoutWorkflowApiTests(TestCase):
    def setUp(self):
        self.student = get_user_model().objects.create_user(
            username='checkoutstudent',
            email='checkoutstudent@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(
            user=self.student,
            role='student',
            student_verification_status='approved',
        )
        self.student_client = Client()
        self.student_client.force_login(self.student)
        self.owner = get_user_model().objects.create_user(
            username='checkoutowner',
            email='checkoutowner@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(
            user=self.owner,
            role='hostel_owner',
            is_seeded_owner=True,
        )
        self.hostel = OwnerHostel.objects.create(
            owner=self.owner,
            name='Checkout Residence',
            slug='checkout-residence',
            location='Nairobi',
            rent_amount='1500.00',
            payment_terms='Monthly',
            status='approved',
        )
        building = OwnerBuilding.objects.create(hostel=self.hostel, name='North Wing')
        room = OwnerRoom.objects.create(building=building, code='N1')
        self.bed = OwnerBed.objects.create(room=room, code='B1', is_available=False)
        self.booking = OwnerBooking.objects.create(
            student=self.student,
            bed=self.bed,
            check_in=date.today() - timedelta(days=30),
            check_out=date.today(),
            rent_due_amount='1500.00',
            deposit_due_amount='500.00',
            initial_amount='2000.00',
            status='approved',
            arrival_confirmed_at=timezone.now(),
        )
        self.rent_payment = OwnerRentPayment.objects.create(
            booking=self.booking,
            amount='1000.00',
            payment_type='rent',
            method='cash',
            reference='RENT-1',
        )
        OwnerRentPayment.objects.create(
            booking=self.booking,
            amount='500.00',
            payment_type='deposit',
            method='bank',
            reference='DEPOSIT-1',
        )
        self.owner_client = Client()
        self.owner_client.force_login(self.owner)

    def post_json(self, client, url, payload):
        return client.post(
            url,
            data=json.dumps(payload),
            content_type='application/json',
        )

    def test_final_booking_receipt_is_available_only_after_full_payment(self):
        dashboard = self.student_client.get(reverse('student-dashboard')).json()
        application = dashboard['applications'][0]
        self.assertEqual(application['payment_balance'], '500.00')
        self.assertIsNone(application['receipt_url'])
        receipt_url = reverse('managed-booking-receipt', args=[self.booking.pk])
        self.assertEqual(self.student_client.get(receipt_url).status_code, 409)

        payment = self.owner_client.post(
            reverse('owner-rent-payment', args=[self.booking.pk]),
            data=json.dumps({
                'amount': '500.00',
                'payment_type': 'rent',
                'method': 'cash',
                'reference': 'FINAL-RENT',
            }),
            content_type='application/json',
        )
        self.assertEqual(payment.status_code, 201)

        dashboard = self.student_client.get(reverse('student-dashboard')).json()
        application = dashboard['applications'][0]
        self.assertEqual(application['payment_status'], 'paid')
        self.assertEqual(application['receipt_url'], receipt_url)
        receipt = self.student_client.get(receipt_url)
        self.assertEqual(receipt.status_code, 200)
        self.assertEqual(receipt['Content-Type'], 'application/pdf')
        self.assertTrue(receipt.content.startswith(b'%PDF-'))

        another_student = get_user_model().objects.create_user(
            username='anothercheckoutstudent',
            email='anothercheckoutstudent@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(
            user=another_student,
            role='student',
            student_verification_status='approved',
        )
        other_client = Client()
        other_client.force_login(another_student)
        self.assertEqual(other_client.get(receipt_url).status_code, 404)

    def test_student_disputes_itemized_checkout_before_offline_settlement_and_bed_release(self):
        dashboard = self.student_client.get(reverse('student-dashboard')).json()
        managed_application = dashboard['applications'][0]
        rent_receipt = next(
            payment for payment in managed_application['payments']
            if payment['id'] == self.rent_payment.pk
        )
        self.assertEqual(
            rent_receipt['receipt_url'],
            f'/api/students/managed-payments/{self.rent_payment.pk}/receipt/',
        )
        receipt = self.student_client.get(
            reverse('managed-payment-receipt', args=[self.rent_payment.pk])
        )
        self.assertEqual(receipt.status_code, 200)
        self.assertEqual(receipt['Content-Type'], 'application/pdf')
        self.assertTrue(receipt.content.startswith(b'%PDF-'))

        request_url = reverse('student-checkout-request', args=[self.booking.pk])
        request_response = self.post_json(self.student_client, request_url, {})
        self.assertEqual(request_response.status_code, 201)
        checkout_id = request_response.json()['checkout']['id']
        checkout = CheckoutRequest.objects.get(pk=checkout_id)
        self.assertEqual(checkout.status, 'submitted')

        caretaker = get_user_model().objects.create_user(
            username='checkoutcaretaker',
            email='checkoutcaretaker@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(user=caretaker, role='caretaker')
        CaretakerHostelAssignment.objects.create(
            caretaker=caretaker,
            owner_hostel=self.hostel,
        )
        caretaker_client = Client()
        caretaker_client.force_login(caretaker)
        bypass_response = self.post_json(
            caretaker_client,
            reverse('caretaker-booking-attendance', args=['managed', self.booking.pk]),
            {'action': 'departure'},
        )
        self.assertEqual(bypass_response.status_code, 409)

        review_url = reverse('checkout-request-review', args=[checkout_id])
        review_payload = {
            'inspection_notes': 'Room inspected; window latch needs repair.',
            'items': [
                {'kind': 'charge', 'reason': 'Unpaid utilities', 'amount': '200.00'},
                {'kind': 'deduction', 'reason': 'Damaged window latch', 'amount': '100.00'},
            ],
        }
        review_response = self.post_json(self.owner_client, review_url, review_payload)
        self.assertEqual(review_response.status_code, 200)
        self.assertEqual(review_response.json()['checkout']['settlement_due'], '300.00')
        self.bed.refresh_from_db()
        self.assertFalse(self.bed.is_available)

        response_url = reverse('student-checkout-response', args=[checkout_id])
        dispute = self.post_json(
            self.student_client,
            response_url,
            {'decision': 'disputed', 'response': 'The window latch was already damaged.'},
        )
        self.assertEqual(dispute.status_code, 200)
        self.assertEqual(dispute.json()['checkout']['status'], 'disputed')

        rereview = self.post_json(self.owner_client, review_url, review_payload)
        self.assertEqual(rereview.status_code, 200)
        accepted = self.post_json(
            self.student_client,
            response_url,
            {'decision': 'accepted', 'response': ''},
        )
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(accepted.json()['checkout']['student_decision'], 'accepted')

        finalize = self.post_json(
            self.owner_client,
            reverse('checkout-request-finalize', args=[checkout_id]),
            {
                'settlement_amount': '300.00',
                'settlement_method': 'cash',
                'settlement_reference': 'FINAL-SETTLEMENT-1',
                'bed_prepared': True,
            },
        )
        self.assertEqual(finalize.status_code, 200)
        self.booking.refresh_from_db()
        self.bed.refresh_from_db()
        self.assertIsNotNone(self.booking.departure_recorded_at)
        self.assertTrue(self.bed.is_available)
        self.assertEqual(finalize.json()['checkout']['status'], 'finalized')
        dashboard = self.student_client.get(reverse('student-dashboard')).json()
        self.assertEqual(dashboard['applications'][0]['status_label'], 'Checked Out')
        late_payment = self.post_json(
            self.owner_client,
            reverse('owner-rent-payment', args=[self.booking.pk]),
            {'amount': '1.00', 'payment_type': 'rent', 'method': 'cash'},
        )
        self.assertEqual(late_payment.status_code, 409)


class HostelOwnerPortalApiTests(TestCase):
    def setUp(self):
        self.owner_client = Client()
        self.owner = get_user_model().objects.create_user(
            username='hostelowner',
            email='owner@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(
            user=self.owner,
            role='hostel_owner',
            is_seeded_owner=True,
        )
        self.owner_client.force_login(self.owner)
        self.admin = get_user_model().objects.create_superuser(
            username='systemadmin',
            email='admin@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(
            user=self.admin,
            role='system_admin',
            is_seeded_admin=True,
        )
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)
        self.student = get_user_model().objects.create_user(
            username='student',
            email='student@example.com',
            password='Violet-River-82!',
        )
        self.student_client = Client()
        self.student_client.force_login(self.student)

    def test_seeded_owner_report_includes_authorized_hostels_and_students_are_denied(self):
        other_owner = get_user_model().objects.create_user(
            username='reportotherowner',
            email='reportotherowner@example.com',
            password='Violet-River-82!',
        )
        own_hostel = OwnerHostel.objects.create(
            owner=self.owner,
            name='Scoped Owner Residence',
            slug='scoped-owner-residence',
            location='Nairobi',
            rent_amount='12000.00',
            payment_terms='KES 12,000 monthly',
        )
        OwnerHostel.objects.create(
            owner=other_owner,
            name='Private Other Residence',
            slug='private-other-residence',
            location='Nairobi',
            rent_amount='15000.00',
            payment_terms='KES 15,000 monthly',
        )
        own_student = get_user_model().objects.create_user(
            username='ownreporttenant',
            email='ownreporttenant@example.com',
            password='Violet-River-82!',
        )
        other_student = get_user_model().objects.create_user(
            username='otherreporttenant',
            email='otherreporttenant@example.com',
            password='Violet-River-82!',
        )
        own_building = OwnerBuilding.objects.create(
            hostel=own_hostel,
            name='Own Wing',
        )
        own_room = OwnerRoom.objects.create(building=own_building, code='OWN-1')
        own_bed = OwnerBed.objects.create(room=own_room, code='OWN-A')
        other_hostel = OwnerHostel.objects.get(slug='private-other-residence')
        other_building = OwnerBuilding.objects.create(
            hostel=other_hostel,
            name='Other Wing',
        )
        other_room = OwnerRoom.objects.create(building=other_building, code='OTHER-1')
        other_bed = OwnerBed.objects.create(room=other_room, code='OTHER-A')
        own_booking = OwnerBooking.objects.create(
            student=own_student,
            bed=own_bed,
            check_in=date.today(),
            check_out=date.today() + timedelta(days=30),
            initial_amount=Decimal('12000.00'),
            status='approved',
        )
        other_booking = OwnerBooking.objects.create(
            student=other_student,
            bed=other_bed,
            check_in=date.today(),
            check_out=date.today() + timedelta(days=30),
            initial_amount=Decimal('15000.00'),
            status='approved',
        )
        OwnerRentPayment.objects.create(
            booking=own_booking,
            amount=Decimal('12000.00'),
            method='cash',
            reference='OWN-REPORT-PAYMENT',
        )
        OwnerRentPayment.objects.create(
            booking=other_booking,
            amount=Decimal('15000.00'),
            method='cash',
            reference='OTHER-REPORT-PAYMENT',
        )
        response = self.owner_client.get(reverse('owner-report'))

        self.assertEqual(response.status_code, 200)
        report = response.content.decode()
        self.assertIn(own_hostel.name, report)
        self.assertIn('Private Other Residence', report)
        self.assertIn('OWN-REPORT-PAYMENT', report)
        self.assertIn('otherreporttenant', report)
        self.assertIn('OTHER-REPORT-PAYMENT', report)
        self.assertEqual(self.student_client.get(reverse('owner-report')).status_code, 403)

    def test_seeded_owner_dashboard_and_actions_cover_hostels_owned_by_others(self):
        other_owner = get_user_model().objects.create_user(
            username='anotherhostelowner',
            email='anotherowner@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(user=other_owner, role='hostel_owner')
        hostel = OwnerHostel.objects.create(
            owner=other_owner,
            name='Other Owner Residence',
            slug='other-owner-residence',
            university='Kisii University',
            location='Kisii town',
            rent_amount=Decimal('9000.00'),
            payment_terms='Monthly.',
        )
        building = OwnerBuilding.objects.create(hostel=hostel, name='East Wing')
        room = OwnerRoom.objects.create(building=building, code='E1')
        bed = OwnerBed.objects.create(room=room, code='Bed A')
        booking = OwnerBooking.objects.create(
            student=self.student,
            bed=bed,
            check_in=date.today() + timedelta(days=1),
            check_out=date.today() + timedelta(days=31),
            hold_expires_at=timezone.now() + timedelta(minutes=10),
        )

        dashboard = self.owner_client.get(reverse('owner-dashboard'))

        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(
            [item['id'] for item in dashboard.json()['hostels']],
            [hostel.pk],
        )
        self.assertEqual(
            [item['id'] for item in dashboard.json()['bookings']],
            [booking.pk],
        )
        building_response = self.owner_client.post(
            reverse('owner-building-create', args=[hostel.pk]),
            data=json.dumps({'name': 'West Wing'}),
            content_type='application/json',
        )
        self.assertEqual(building_response.status_code, 201)
        approval = self.owner_client.post(
            reverse('owner-booking-decision', args=[booking.pk]),
            data=json.dumps({'action': 'approve'}),
            content_type='application/json',
        )
        self.assertEqual(approval.status_code, 200)
        booking.refresh_from_db()
        self.assertEqual(booking.status, 'approved')

    def test_owner_registration_is_not_public_and_seeded_owner_can_log_in(self):
        response = self.client.post(
            '/api/auth/owner-register/',
            data=json.dumps({
                'username': 'newowner',
                'email': 'newowner@example.com',
                'password': 'Violet-River-82!',
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(get_user_model().objects.filter(username='newowner').exists())

        owner_login = self.client.post(
            reverse('auth-login'),
            data=json.dumps({
                'username': 'hostelowner',
                'password': 'Violet-River-82!',
                'account_type': 'hostel_owner',
            }),
            content_type='application/json',
        )
        self.assertEqual(owner_login.status_code, 200)
        self.assertEqual(owner_login.json()['user']['role'], 'hostel_owner')
        self.assertEqual(
            self.client.get(reverse('auth-session')).json()['user']['role'],
            'hostel_owner',
        )

    @patch.dict('os.environ', {
        'HOSTEL_OWNER_USERNAME': 'hostelowner',
        'HOSTEL_OWNER_EMAIL': 'seedowner@example.com',
        'HOSTEL_OWNER_PASSWORD': 'Violet-River-82!',
    })
    def test_seed_owner_command_is_idempotent_and_marks_owner_private(self):
        from django.core.management import call_command

        legacy_room = Room.objects.get(hostel_slug='hostel-1', code='K1')
        caretaker = get_user_model().objects.create_user(
            username='importcaretaker',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(user=caretaker, role='caretaker')
        campus_assignment = CaretakerHostelAssignment.objects.create(
            caretaker=caretaker,
            campus_hostel_slug='hostel-1',
        )
        legacy_booking = Booking.objects.create(
            user=self.student,
            guest_name='Student',
            guest_email='student@example.com',
            hostel_slug='hostel-1',
            hostel_name='KILIMANJARO',
            room=legacy_room,
            check_in=date.today() + timedelta(days=1),
            check_out=date.today() + timedelta(days=31),
            amount_due=750,
            guests=1,
            status='confirmed',
        )

        call_command('seed_hostel_owner', verbosity=0)
        call_command('seed_hostel_owner', verbosity=0)

        owner = get_user_model().objects.get(username='hostelowner')
        profile = UserProfile.objects.get(user=owner)
        self.assertEqual(profile.role, 'hostel_owner')
        self.assertTrue(profile.is_seeded_owner)
        self.assertTrue(owner.check_password('Violet-River-82!'))
        self.assertEqual(OwnerHostel.objects.filter(owner=owner).count(), 6)
        self.assertEqual(OwnerRoom.objects.filter(building__hostel__owner=owner).count(), 600)
        self.assertEqual(OwnerBed.objects.filter(room__building__hostel__owner=owner).count(), 1800)
        self.owner_client.force_login(owner)
        dashboard_response = self.owner_client.get(reverse('owner-dashboard'))
        self.assertEqual(dashboard_response.status_code, 200, dashboard_response.content)
        dashboard = dashboard_response.json()
        self.assertEqual(len(dashboard['hostels']), 6)
        self.assertEqual(sum(hostel['room_count'] for hostel in dashboard['hostels']), 600)
        self.assertEqual(sum(hostel['bed_count'] for hostel in dashboard['hostels']), 1800)
        migrated_booking = OwnerBooking.objects.get(legacy_booking=legacy_booking)
        self.assertEqual(migrated_booking.status, 'approved')
        campus_assignment.refresh_from_db()
        self.assertEqual(
            campus_assignment.owner_hostel.legacy_hostel_slug,
            'hostel-1',
        )
        self.assertIsNone(campus_assignment.campus_hostel_slug)
        legacy_booking.refresh_from_db()
        self.assertIsNotNone(legacy_booking.bed_id)
        admin_dashboard = self.admin_client.get(reverse('admin-dashboard')).json()
        self.assertNotIn(
            'hostel-1',
            {hostel['slug'] for hostel in admin_dashboard['campus_hostels']},
        )
        directory = self.student_client.get(reverse('public-hostel-directory'))
        self.assertEqual(directory.json()['result_count'], 6)
        self.assertEqual(
            {hostel['kind'] for hostel in directory.json()['hostels']},
            {'managed'},
        )
        self.assertEqual(self.student_client.get(reverse('hostel-list')).json()['hostels'], [])

    def test_owner_can_register_hostel_inventory_review_requests_and_track_rent(self):
        hostel_response = self.owner_client.post(
            reverse('owner-hostel-create'),
            data=json.dumps({
                'name': 'Acacia Residence',
                'university': 'Kisii University',
                'location': 'Kisii town',
                'description': 'Quiet student accommodation.',
                'rent_amount': '12500',
                'payment_terms': 'Pay by the first day of each month.',
                'monthly_rent': '6500',
                'deposit_amount': '2000',
                'payment_frequency': 'monthly',
                'payment_timing': 'deposit_first',
                'distance_to_university_km': '1.50',
                'facilities': 'Wi-Fi, water, security',
                'gender_policy': 'mixed',
            }),
            content_type='application/json',
        )
        self.assertEqual(hostel_response.status_code, 201)
        hostel = OwnerHostel.objects.get(pk=hostel_response.json()['id'])
        self.assertEqual(hostel.university, 'Kisii University')
        self.assertEqual(hostel.monthly_rent, Decimal('6500.00'))
        self.assertEqual(hostel.facilities, 'Wi-Fi, water, security')
        self.assertEqual(hostel.gender_policy, 'mixed')
        university_update = self.owner_client.post(
            reverse('owner-hostel-update', args=[hostel.pk]),
            data=json.dumps({'university': 'Kisii University - Main Campus'}),
            content_type='application/json',
        )
        self.assertEqual(university_update.status_code, 200)
        hostel.refresh_from_db()
        self.assertEqual(hostel.university, 'Kisii University - Main Campus')
        approval_response = self.admin_client.post(
            reverse('admin-hostel-decision', args=[hostel.pk]),
            data=json.dumps({'action': 'approve', 'admin_note': 'Verified.'}),
            content_type='application/json',
        )
        self.assertEqual(approval_response.status_code, 200)
        building_response = self.owner_client.post(
            reverse('owner-building-create', args=[hostel.pk]),
            data=json.dumps({'name': 'North Wing'}),
            content_type='application/json',
        )
        self.assertEqual(building_response.status_code, 201)
        room_response = self.owner_client.post(
            reverse('owner-room-create', args=[building_response.json()['id']]),
            data=json.dumps({'code': 'N12', 'bed_codes': ['Bed 1', 'Bed 2']}),
            content_type='application/json',
        )
        self.assertEqual(room_response.status_code, 201)

        listings = self.student_client.get(reverse('managed-hostel-list'))
        self.assertEqual(listings.status_code, 200)
        public_hostel = listings.json()['hostels'][0]
        self.assertEqual(public_hostel['monthly_rent'], '6500.00')
        self.assertEqual(public_hostel['distance_to_university_km'], '1.50')
        self.assertEqual(public_hostel['facilities'], ['Wi-Fi', 'water', 'security'])
        self.assertEqual(public_hostel['gender_policy'], 'mixed')
        self.assertEqual(public_hostel['room_types'], ['Double sharing'])
        bed = listings.json()['hostels'][0]['beds'][0]
        second_bed = listings.json()['hostels'][0]['beds'][1]
        booking_response = self.student_client.post(
            reverse('managed-booking-create'),
            data=json.dumps({
                'bed_id': bed['id'],
                'check_in': (date.today() + timedelta(days=1)).isoformat(),
                'accommodation_period_months': 1,
                'emergency_contact_name': 'Jordan Example',
                'emergency_contact_phone': '0712345678',
            }),
            content_type='application/json',
        )
        self.assertEqual(booking_response.status_code, 201)
        self.assertEqual(booking_response.json()['rent_due_amount'], '6500.00')
        self.assertEqual(booking_response.json()['deposit_due_amount'], '2000.00')
        self.assertEqual(booking_response.json()['initial_amount'], '8500.00')
        self.assertGreater(
            datetime.fromisoformat(booking_response.json()['hold_expires_at']),
            timezone.now(),
        )
        booking_id = booking_response.json()['id']
        assignment_options = self.owner_client.get(
            reverse('owner-booking-beds', args=[booking_id]),
        )
        self.assertEqual(assignment_options.status_code, 200)
        self.assertEqual(
            {item['id'] for item in assignment_options.json()['beds']},
            {bed['id'], second_bed['id']},
        )
        assignment = self.owner_client.post(
            reverse('owner-booking-beds', args=[booking_id]),
            data=json.dumps({'bed_id': second_bed['id']}),
            content_type='application/json',
        )
        self.assertEqual(assignment.status_code, 200)
        self.assertEqual(assignment.json()['bed_id'], second_bed['id'])
        expired_request = self.student_client.post(
            reverse('managed-booking-create'),
            data=json.dumps({
                'bed_id': bed['id'],
                'check_in': (date.today() + timedelta(days=1)).isoformat(),
                'accommodation_period_months': 1,
                'emergency_contact_name': 'Jordan Example',
                'emergency_contact_phone': '0712345678',
            }),
            content_type='application/json',
        )
        self.assertEqual(expired_request.status_code, 201)
        OwnerBooking.objects.filter(pk=expired_request.json()['id']).update(
            hold_expires_at=timezone.now() - timedelta(seconds=1),
        )
        available_after_expiry = self.student_client.get(
            reverse('managed-hostel-list'),
            {
                'check_in': (date.today() + timedelta(days=1)).isoformat(),
                'accommodation_period_months': 1,
            },
        )
        self.assertEqual(available_after_expiry.status_code, 200)
        self.assertEqual(
            [item['id'] for item in available_after_expiry.json()['hostels'][0]['beds']],
            [bed['id']],
        )
        self.assertEqual(
            OwnerBooking.objects.get(pk=expired_request.json()['id']).status,
            'expired',
        )

        dashboard = self.owner_client.get(reverse('owner-dashboard'))
        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(dashboard.json()['hostels'][0]['bed_count'], 2)
        active_booking = next(
            item for item in dashboard.json()['bookings'] if item['id'] == booking_id
        )
        self.assertEqual(active_booking['status'], 'pending')
        self.assertEqual(active_booking['bed'], second_bed['code'])

        decision = self.owner_client.post(
            reverse('owner-booking-decision', args=[booking_id]),
            data=json.dumps({'action': 'approve', 'owner_note': 'Welcome.'}),
            content_type='application/json',
        )
        self.assertEqual(decision.status_code, 200)
        student_dashboard = self.student_client.get(
            reverse('student-dashboard'),
        ).json()
        approved_application = next(
            item for item in student_dashboard['applications']
            if item['kind'] == 'managed' and item['id'] == booking_id
        )
        self.assertEqual(approved_application['status'], 'approved')
        self.assertIsNone(approved_application['receipt_url'])
        payment = self.owner_client.post(
            reverse('owner-rent-payment', args=[booking_id]),
            data=json.dumps({
                'amount': '5000',
                'method': 'mpesa',
                'reference': 'QWE123',
            }),
            content_type='application/json',
        )
        self.assertEqual(payment.status_code, 201)
        deposit_payment = self.owner_client.post(
            reverse('owner-rent-payment', args=[booking_id]),
            data=json.dumps({
                'amount': '2000',
                'payment_type': 'deposit',
                'method': 'cash',
            }),
            content_type='application/json',
        )
        self.assertEqual(deposit_payment.status_code, 201)
        booking_summary = next(
            item
            for item in self.owner_client.get(reverse('owner-dashboard')).json()['bookings']
            if item['id'] == booking_id
        )
        self.assertEqual(booking_summary['rent_paid'], '5000.00')
        self.assertEqual(booking_summary['rent_balance'], '1500.00')
        self.assertEqual(booking_summary['deposit_paid'], '2000.00')
        self.assertEqual(booking_summary['deposit_balance'], '0.00')

    def test_owner_and_student_permissions_are_separate(self):
        self.assertEqual(
            self.owner_client.get(reverse('hostel-list')).status_code,
            403,
        )
        self.assertEqual(
            self.student_client.get(reverse('owner-dashboard')).status_code,
            403,
        )
        self.assertEqual(
            self.owner_client.post(
                reverse('owner-hostel-create'),
                data=json.dumps({
                    'name': 'Not Created',
                    'location': 'Nairobi',
                    'rent_amount': '0',
                    'payment_terms': 'Monthly.',
                }),
                content_type='application/json',
            ).status_code,
            400,
        )


class SystemAdministratorApiTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser(
            username='administrator',
            email='administrator@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(
            user=self.admin,
            role='system_admin',
            is_seeded_admin=True,
        )
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)

        self.student = get_user_model().objects.create_user(
            username='reportstudent',
            email='student@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(user=self.student, role='student')
        self.student_client = Client()
        self.student_client.force_login(self.student)

        self.owner = get_user_model().objects.create_user(
            username='reviewowner',
            email='owner@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(
            user=self.owner,
            role='hostel_owner',
            is_seeded_owner=True,
        )
        self.hostel = OwnerHostel.objects.create(
            owner=self.owner,
            name='Pending Residence',
            slug='pending-residence',
            university='Kisii University',
            location='Kisii town',
            description='Student accommodation.',
            rent_amount='12000.00',
            payment_terms='Monthly.',
        )

    def test_only_seeded_admin_can_use_admin_endpoints_and_admin_role_login(self):
        guest_response = self.client.get(reverse('admin-dashboard'))
        student_response = self.student_client.get(reverse('admin-dashboard'))
        self.assertEqual(guest_response.status_code, 401)
        self.assertEqual(student_response.status_code, 403)

        admin_login = self.client.post(
            reverse('auth-login'),
            data=json.dumps({
                'username': 'administrator',
                'password': 'Violet-River-82!',
                'account_type': 'system_admin',
            }),
            content_type='application/json',
        )
        self.assertEqual(admin_login.status_code, 200)
        self.assertEqual(admin_login.json()['user']['role'], 'system_admin')

        registration_data = student_registration_data(
            username='publicadmin',
            registration_number='KU-ADMIN-001',
        )
        registration_data['role'] = 'system_admin'
        with TemporaryDirectory() as upload_dir, override_settings(MEDIA_ROOT=upload_dir):
            registration = self.client.post(
                reverse('auth-register'),
                data=registration_data,
            )
        self.assertEqual(registration.status_code, 201)
        self.assertEqual(
            UserProfile.objects.get(user__username='publicadmin').role,
            'student',
        )

    def test_admin_can_approve_hostels_manage_accounts_and_resolve_complaints(self):
        self_deactivation = self.admin_client.post(
            reverse('admin-account-activation', args=[self.admin.pk]),
            data=json.dumps({'is_active': False}),
            content_type='application/json',
        )
        self.assertEqual(self_deactivation.status_code, 400)

        listings = self.student_client.get(reverse('managed-hostel-list'))
        self.assertEqual(listings.status_code, 200)
        self.assertEqual(listings.json()['hostels'], [])
        kisii_listings = self.client.get(
            reverse('public-hostel-directory'),
            {'university': 'Kisii University'},
        )
        self.assertEqual(kisii_listings.status_code, 200)
        self.assertEqual(
            [hostel['name'] for hostel in kisii_listings.json()['hostels']],
            ['BRANTON', 'KAPITANI', 'KENDRICK', 'KILIMANJARO', 'RIHANNA', 'WAYNE'],
        )

        complaint_response = self.student_client.post(
            reverse('complaint-submit'),
            data=json.dumps({
                'subject': 'Rent dispute',
                'description': 'The amount charged differs from the agreed rent.',
            }),
            content_type='application/json',
        )
        self.assertEqual(complaint_response.status_code, 201)
        complaint_id = complaint_response.json()['id']

        approval = self.admin_client.post(
            reverse('admin-hostel-decision', args=[self.hostel.pk]),
            data=json.dumps({'action': 'approve', 'admin_note': 'Verified with owner.'}),
            content_type='application/json',
        )
        self.assertEqual(approval.status_code, 200)
        self.assertEqual(
            self.student_client.get(reverse('managed-hostel-list')).json()['hostels'][0]['name'],
            'Pending Residence',
        )
        kisii_listings = self.client.get(
            reverse('public-hostel-directory'),
            {'university': 'Kisii University'},
        )
        self.assertEqual(kisii_listings.status_code, 200)
        self.assertEqual(
            [hostel['name'] for hostel in kisii_listings.json()['hostels']],
            [
                'BRANTON',
                'KAPITANI',
                'KENDRICK',
                'KILIMANJARO',
                'Pending Residence',
                'RIHANNA',
                'WAYNE',
            ],
        )
        self.assertIn('Kisii University', kisii_listings.json()['universities'])
        searched_listings = self.client.get(
            reverse('public-hostel-directory'),
            {'university': 'Kisii University', 'q': 'Pending'},
        )
        self.assertEqual(
            [hostel['name'] for hostel in searched_listings.json()['hostels']],
            ['Pending Residence'],
        )
        no_match = self.client.get(
            reverse('public-hostel-directory'),
            {'university': 'Kisii University', 'q': 'No matching hostel'},
        )
        self.assertEqual(no_match.json()['hostels'], [])

        resolution = self.admin_client.post(
            reverse('admin-complaint-decision', args=[complaint_id]),
            data=json.dumps({
                'status': 'resolved',
                'admin_response': 'The housing office has reviewed the rent agreement.',
            }),
            content_type='application/json',
        )
        self.assertEqual(resolution.status_code, 200)
        complaint = Complaint.objects.get(pk=complaint_id)
        self.assertEqual(complaint.status, 'resolved')
        self.assertTrue(complaint.admin_response)

        deactivation = self.admin_client.post(
            reverse('admin-account-activation', args=[self.student.pk]),
            data=json.dumps({'is_active': False}),
            content_type='application/json',
        )
        self.assertEqual(deactivation.status_code, 200)
        self.student.refresh_from_db()
        self.assertFalse(self.student.is_active)

        dashboard = self.admin_client.get(reverse('admin-dashboard'))
        self.assertEqual(dashboard.status_code, 200)
        dashboard_data = dashboard.json()
        self.assertEqual(dashboard_data['hostels'][0]['status'], 'approved')
        self.assertEqual(dashboard_data['complaints'][0]['status'], 'resolved')
        self.assertEqual(dashboard_data['metrics']['property_count'], 7)
        self.assertTrue(any(
            property_data['name'] == 'Pending Residence'
            for property_data in dashboard_data['properties']
        ))
        self.assertGreaterEqual(PlatformActivity.objects.count(), 3)

        report = self.admin_client.get(reverse('admin-report'))
        self.assertEqual(report.status_code, 200)
        self.assertIn('text/csv', report['Content-Type'])
        self.assertIn('Pending Residence', report.content.decode())

    def test_seed_system_admin_command_provisions_private_account(self):
        from django.core.management import call_command

        self.admin.delete()
        with patch.dict('os.environ', {
            'SYSTEM_ADMIN_USERNAME': 'seededadmin',
            'SYSTEM_ADMIN_EMAIL': 'seededadmin@example.com',
            'SYSTEM_ADMIN_PASSWORD': 'Violet-River-82!',
        }):
            call_command('seed_system_admin', verbosity=0)
            call_command('seed_system_admin', verbosity=0)

        seeded = get_user_model().objects.get(username='seededadmin')
        profile = UserProfile.objects.get(user=seeded)
        self.assertEqual(profile.role, 'system_admin')
        self.assertTrue(profile.is_seeded_admin)
        self.assertTrue(seeded.is_superuser)
        self.assertTrue(seeded.is_staff)
        self.assertTrue(seeded.check_password('Violet-River-82!'))

    def test_admin_can_review_public_contact_messages(self):
        response = self.client.post(
            reverse('contact-submit'),
            data=json.dumps({
                'name': 'Housing Applicant',
                'email': 'applicant@example.com',
                'subject': 'Availability question',
                'message': 'Are rooms available for the next semester?',
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        message = ContactMessage.objects.get()

        review = self.admin_client.post(
            reverse('admin-contact-message-review', args=[message.pk]),
        )
        self.assertEqual(review.status_code, 200)
        message.refresh_from_db()
        self.assertTrue(message.is_reviewed)
        self.assertTrue(
            any(
                item['id'] == message.pk
                for item in self.admin_client.get(reverse('admin-dashboard')).json()['contact_messages']
            )
        )


class FinanceOfficerApiTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser(
            username='financeadmin',
            email='financeadmin@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(
            user=self.admin,
            role='system_admin',
            is_seeded_admin=True,
        )
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)

        self.student = get_user_model().objects.create_user(
            username='financestudent',
            email='financestudent@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(user=self.student, role='student')
        self.student_client = Client()
        self.student_client.force_login(self.student)

        create_officer = self.admin_client.post(
            reverse('admin-finance-officer-create'),
            data=json.dumps({
                'username': 'financeofficer',
                'email': 'financeofficer@example.com',
                'password': 'Violet-River-82!',
            }),
            content_type='application/json',
        )
        self.assertEqual(create_officer.status_code, 201)
        self.officer = get_user_model().objects.get(username='financeofficer')
        self.finance_client = Client()
        self.finance_client.force_login(self.officer)

        self.owner = get_user_model().objects.create_user(
            username='financeowner',
            email='financeowner@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(
            user=self.owner,
            role='hostel_owner',
            is_seeded_owner=True,
        )
        self.owner_client = Client()
        self.owner_client.force_login(self.owner)
        self.hostel = OwnerHostel.objects.create(
            owner=self.owner,
            name='Finance Residence',
            slug='finance-residence',
            location='Nairobi',
            description='Student accommodation.',
            rent_amount='12000.00',
            payment_terms='Monthly.',
            status='approved',
        )
        building = OwnerBuilding.objects.create(hostel=self.hostel, name='Finance Wing')
        owner_room = OwnerRoom.objects.create(building=building, code='F1')
        bed = OwnerBed.objects.create(room=owner_room, code='B1')
        self.owner_booking = OwnerBooking.objects.create(
            student=self.student,
            bed=bed,
            check_in=date.today() - timedelta(days=2),
            check_out=date.today() + timedelta(days=28),
            initial_amount=Decimal('3000.00'),
            status='approved',
        )
        self.rent_payment = OwnerRentPayment.objects.create(
            booking=self.owner_booking,
            amount=Decimal('3000.00'),
            method='mpesa',
            reference='RENT-12345',
        )

        campus_room, _ = Room.objects.get_or_create(
            hostel_slug='hostel-1',
            code='K1',
            defaults={'hostel_name': 'KILIMANJARO', 'capacity': 3},
        )
        self.campus_booking = Booking.objects.create(
            user=self.student,
            guest_name='Finance Student',
            guest_email='financestudent@example.com',
            hostel_slug='hostel-1',
            hostel_name='KILIMANJARO',
            room=campus_room,
            check_in=date.today(),
            check_out=date.today() + timedelta(days=2),
            guests=1,
            status='confirmed',
        )
        self.campus_payment = Payment.objects.create(
            booking=self.campus_booking,
            status='paid',
            amount=7500,
            phone_number='254712345678',
            receipt_number='CAMPUS123',
        )

    def test_admin_provisions_finance_login_without_public_registration(self):
        login = self.client.post(
            reverse('auth-login'),
            data=json.dumps({
                'username': 'financeofficer',
                'password': 'Violet-River-82!',
                'account_type': 'finance_officer',
            }),
            content_type='application/json',
        )
        self.assertEqual(login.status_code, 200)
        self.assertEqual(login.json()['user']['role'], 'finance_officer')

        wrong_login = self.client.post(
            reverse('auth-login'),
            data=json.dumps({
                'username': 'financeofficer',
                'password': 'Violet-River-82!',
                'account_type': 'student',
            }),
            content_type='application/json',
        )
        self.assertEqual(wrong_login.status_code, 403)
        self.assertIn('finance officer login page', wrong_login.json()['error'])
        self.assertEqual(
            self.admin_client.get(reverse('admin-dashboard')).json()['metrics']['finance_officers'],
            1,
        )
        self.assertEqual(
            self.student_client.post(
                reverse('admin-finance-officer-create'),
                data=json.dumps({}),
                content_type='application/json',
            ).status_code,
            403,
        )

    def test_finance_officer_verifies_payments_tracks_overdue_and_downloads_statement(self):
        self.assertEqual(
            self.student_client.get(reverse('finance-dashboard')).status_code,
            403,
        )
        dashboard = self.finance_client.get(reverse('finance-dashboard'))
        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(dashboard.json()['metrics']['unverified_payments'], 2)
        self.assertEqual(dashboard.json()['metrics']['outstanding_rent'], '9000.00')
        self.assertEqual(dashboard.json()['metrics']['overdue_rent'], '9000.00')
        self.assertTrue(dashboard.json()['rent_balances'][0]['overdue'])

        caretaker = get_user_model().objects.create_user(
            username='financecaretaker',
            email='financecaretaker@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(user=caretaker, role='caretaker')
        CaretakerHostelAssignment.objects.create(
            caretaker=caretaker,
            owner_hostel=self.hostel,
        )
        CaretakerHostelAssignment.objects.create(
            caretaker=caretaker,
            campus_hostel_slug='hostel-1',
        )
        caretaker_client = Client()
        caretaker_client.force_login(caretaker)
        self.assertEqual(
            caretaker_client.get(reverse('caretaker-dashboard')).json()['payment_notifications'],
            [],
        )

        campus_verify = self.finance_client.post(
            reverse('finance-payment-verify', args=['campus', self.campus_payment.pk]),
        )
        self.assertEqual(campus_verify.status_code, 200)
        self.campus_payment.refresh_from_db()
        self.assertEqual(self.campus_payment.finance_verified_by, self.officer)

        rent_verify = self.finance_client.post(
            reverse('finance-payment-verify', args=['owner_rent', self.rent_payment.pk]),
        )
        self.assertEqual(rent_verify.status_code, 200)
        self.rent_payment.refresh_from_db()
        self.assertEqual(self.rent_payment.finance_verified_by, self.officer)

        caretaker_notifications = caretaker_client.get(
            reverse('caretaker-dashboard'),
        ).json()['payment_notifications']
        self.assertEqual(len(caretaker_notifications), 2)
        campus_notification = next(
            item for item in caretaker_notifications
            if item['booking_type'] == 'campus'
        )
        managed_notification = next(
            item for item in caretaker_notifications
            if item['booking_type'] == 'managed'
        )
        self.assertEqual(
            campus_notification['payment']['finance_verified_by'],
            self.officer.username,
        )
        self.assertEqual(
            managed_notification['payment']['receipt_number'],
            'RENT-12345',
        )
        self.assertEqual(
            managed_notification['payment']['finance_verified_by'],
            self.officer.username,
        )

        owner_dashboard = self.owner_client.get(reverse('owner-dashboard')).json()
        owner_booking = next(
            item for item in owner_dashboard['bookings']
            if item['id'] == self.owner_booking.pk
        )
        self.assertEqual(
            owner_booking['payments'][0]['finance_verified_by'],
            self.officer.username,
        )
        admin_dashboard = self.admin_client.get(reverse('admin-dashboard')).json()
        admin_payment = next(
            item for item in admin_dashboard['payments']
            if item['type'] == 'Managed-hostel rent'
            and item['id'] == self.rent_payment.pk
        )
        self.assertEqual(admin_payment['finance_verified_by'], self.officer.username)

        statement = self.finance_client.get(reverse('finance-report'))
        self.assertEqual(statement.status_code, 200)
        self.assertIn('text/csv', statement['Content-Type'])
        self.assertIn('RENT-12345', statement.content.decode())
        self.assertIn('CAMPUS123', statement.content.decode())

    def test_only_admin_approves_refunds_and_finance_records_external_processing(self):
        unverified_refund = self.admin_client.post(
            reverse('admin-refund-approve'),
            data=json.dumps({
                'source_type': 'campus',
                'payment_id': self.campus_payment.pk,
                'amount': '5000.00',
                'reason': 'Payment is not reconciled yet.',
            }),
            content_type='application/json',
        )
        self.assertEqual(unverified_refund.status_code, 409)

        self.finance_client.post(
            reverse('finance-payment-verify', args=['campus', self.campus_payment.pk]),
        )
        self.finance_client.post(
            reverse('finance-payment-verify', args=['owner_rent', self.rent_payment.pk]),
        )
        forbidden_approval = self.finance_client.post(
            reverse('admin-refund-approve'),
            data=json.dumps({
                'source_type': 'campus',
                'payment_id': self.campus_payment.pk,
                'amount': '5000.00',
                'reason': 'Approved campus refund.',
            }),
            content_type='application/json',
        )
        self.assertEqual(forbidden_approval.status_code, 403)

        refund_response = self.admin_client.post(
            reverse('admin-refund-approve'),
            data=json.dumps({
                'source_type': 'campus',
                'payment_id': self.campus_payment.pk,
                'amount': '5000.00',
                'reason': 'Approved campus refund.',
            }),
            content_type='application/json',
        )
        self.assertEqual(refund_response.status_code, 201)
        refund = PaymentRefund.objects.get(pk=refund_response.json()['id'])
        self.assertEqual(refund.status, 'approved')
        self.assertEqual(refund.approved_by, self.admin)

        over_refund = self.admin_client.post(
            reverse('admin-refund-approve'),
            data=json.dumps({
                'source_type': 'campus',
                'payment_id': self.campus_payment.pk,
                'amount': '2500.01',
                'reason': 'Exceeds remaining paid amount.',
            }),
            content_type='application/json',
        )
        self.assertEqual(over_refund.status_code, 400)

        denied_process = self.admin_client.post(
            reverse('finance-refund-process', args=[refund.pk]),
            data=json.dumps({'external_reference': 'REFUND-9988'}),
            content_type='application/json',
        )
        self.assertEqual(denied_process.status_code, 403)
        no_reference = self.finance_client.post(
            reverse('finance-refund-process', args=[refund.pk]),
            data=json.dumps({'external_reference': ''}),
            content_type='application/json',
        )
        self.assertEqual(no_reference.status_code, 400)

        processed = self.finance_client.post(
            reverse('finance-refund-process', args=[refund.pk]),
            data=json.dumps({'external_reference': 'REFUND-9988'}),
            content_type='application/json',
        )
        self.assertEqual(processed.status_code, 200)
        refund.refresh_from_db()
        self.assertEqual(refund.status, 'processed')
        self.assertEqual(refund.processed_by, self.officer)
        self.assertEqual(refund.external_reference, 'REFUND-9988')

        duplicate = self.finance_client.post(
            reverse('finance-refund-process', args=[refund.pk]),
            data=json.dumps({'external_reference': 'REFUND-9988'}),
            content_type='application/json',
        )
        self.assertEqual(duplicate.status_code, 409)

        rent_refund_response = self.admin_client.post(
            reverse('admin-refund-approve'),
            data=json.dumps({
                'source_type': 'owner_rent',
                'payment_id': self.rent_payment.pk,
                'amount': '1000.00',
                'reason': 'Approved rent overpayment refund.',
            }),
            content_type='application/json',
        )
        self.assertEqual(rent_refund_response.status_code, 201)
        rent_refund = PaymentRefund.objects.get(pk=rent_refund_response.json()['id'])
        self.assertEqual(rent_refund.owner_rent_payment, self.rent_payment)
        rent_process = self.finance_client.post(
            reverse('finance-refund-process', args=[rent_refund.pk]),
            data=json.dumps({'external_reference': 'RENT-REFUND-123'}),
            content_type='application/json',
        )
        self.assertEqual(rent_process.status_code, 200)
        finance_dashboard = self.finance_client.get(reverse('finance-dashboard'))
        self.assertEqual(finance_dashboard.status_code, 200)
        self.assertEqual(finance_dashboard.json()['metrics']['outstanding_rent'], '10000.00')
        owner_dashboard = self.owner_client.get(reverse('owner-dashboard')).json()
        owner_booking = next(
            item for item in owner_dashboard['bookings']
            if item['id'] == self.owner_booking.pk
        )
        self.assertEqual(owner_booking['rent_paid'], '2000.00')
        self.assertEqual(owner_booking['rent_balance'], '10000.00')


class HostelCaretakerApiTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser(
            username='careadmin',
            email='careadmin@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(
            user=self.admin,
            role='system_admin',
            is_seeded_admin=True,
        )
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)

        self.student = get_user_model().objects.create_user(
            username='allocatedstudent',
            email='allocated@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(user=self.student, role='student')

        self.owner = get_user_model().objects.create_user(
            username='caretakerowner',
            email='caretakerowner@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(
            user=self.owner,
            role='hostel_owner',
            is_seeded_owner=True,
        )
        self.owner_hostel = OwnerHostel.objects.create(
            owner=self.owner,
            name='Caretaker Residence',
            slug='caretaker-residence',
            location='Nairobi',
            description='Approved student accommodation.',
            rent_amount='10000.00',
            payment_terms='Monthly.',
            status='approved',
        )
        building = OwnerBuilding.objects.create(
            hostel=self.owner_hostel,
            name='North Wing',
        )
        owner_room = OwnerRoom.objects.create(building=building, code='N1')
        bed = OwnerBed.objects.create(room=owner_room, code='B1')
        self.managed_booking = OwnerBooking.objects.create(
            student=self.student,
            bed=bed,
            check_in=date.today(),
            check_out=date.today() + timedelta(days=2),
            rent_due_amount='1000.00',
            initial_amount='1000.00',
            status='approved',
        )
        self.managed_payment = OwnerRentPayment.objects.create(
            booking=self.managed_booking,
            amount='1000.00',
            method='cash',
            reference='ARRIVAL-RENT',
        )

        campus_room, _ = Room.objects.get_or_create(
            hostel_slug='hostel-1',
            code='K1',
            defaults={
                'hostel_name': 'KILIMANJARO',
                'capacity': 3,
            },
        )
        campus_bed, _ = CampusBed.objects.get_or_create(
            room=campus_room,
            code='K1-A',
        )
        self.campus_booking = Booking.objects.create(
            user=self.student,
            guest_name='Allocated Student',
            guest_email='allocated@example.com',
            hostel_slug='hostel-1',
            hostel_name='KILIMANJARO',
            room=campus_room,
            bed=campus_bed,
            check_in=date.today(),
            check_out=date.today() + timedelta(days=2),
            amount_due=750,
            guests=1,
            status='confirmed',
        )
        self.campus_payment = Payment.objects.create(
            booking=self.campus_booking,
            status='paid',
            amount=750,
            phone_number='254712345678',
        )
        other_room, _ = Room.objects.get_or_create(
            hostel_slug='hostel-2',
            code='L1',
            defaults={
                'hostel_name': 'KENDRICK',
                'capacity': 3,
            },
        )
        self.unassigned_booking = Booking.objects.create(
            user=self.student,
            guest_name='Another Student',
            guest_email='another@example.com',
            hostel_slug='hostel-2',
            hostel_name='KENDRICK',
            room=other_room,
            check_in=date.today(),
            check_out=date.today() + timedelta(days=2),
            guests=1,
            status='confirmed',
        )

    def create_caretaker(self):
        response = self.admin_client.post(
            reverse('admin-caretaker-create'),
            data=json.dumps({
                'username': 'northcaretaker',
                'email': 'northcaretaker@example.com',
                'password': 'Violet-River-82!',
                'assignments': [
                    {'kind': 'campus', 'slug': 'hostel-1'},
                    {'kind': 'managed', 'id': self.owner_hostel.pk},
                ],
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        return response.json()

    def test_caretaker_report_contains_only_assigned_hostels(self):
        self.create_caretaker()
        caretaker = get_user_model().objects.get(username='northcaretaker')
        client = Client()
        client.force_login(caretaker)

        response = client.get(reverse('caretaker-report'))

        self.assertEqual(response.status_code, 200)
        report = response.content.decode()
        self.assertIn('Caretaker Residence', report)
        self.assertIn('KILIMANJARO', report)
        self.assertNotIn('KENDRICK', report)
        self.assertNotIn('Another Student', report)

    def test_caretaker_can_manage_hostel_operations_and_records(self):
        caretaker_data = self.create_caretaker()
        caretaker = get_user_model().objects.get(pk=caretaker_data['id'])
        client = Client()
        client.force_login(caretaker)
        hostel = {'kind': 'campus', 'slug': 'hostel-1'}

        visitor = client.post(
            reverse('caretaker-visitor-create'),
            data=json.dumps({
                **hostel,
                'visitor_name': 'Jane Visitor',
                'resident_name': 'Allocated Student',
                'purpose': 'Deliver supplies',
            }),
            content_type='application/json',
        )
        self.assertEqual(visitor.status_code, 201)
        checkout = client.post(
            reverse('caretaker-visitor-checkout', args=[visitor.json()['id']]),
        )
        self.assertEqual(checkout.status_code, 200)
        self.assertTrue(CaretakerVisitorLog.objects.filter(
            pk=visitor.json()['id'],
            departed_at__isnull=False,
        ).exists())

        incident = client.post(
            reverse('caretaker-incident-create'),
            data=json.dumps({
                **hostel,
                'category': 'security',
                'severity': 'high',
                'subject': 'Gate door issue',
                'description': 'The main gate door does not latch securely.',
            }),
            content_type='application/json',
        )
        self.assertEqual(incident.status_code, 201)
        self.assertTrue(CaretakerIncidentReport.objects.filter(
            pk=incident.json()['id'],
            status='reported',
        ).exists())

        inspection = client.post(
            reverse('caretaker-room-inspection-create'),
            data=json.dumps({
                **hostel,
                'inspection_date': date.today().isoformat(),
                'findings': 'Replace one corridor bulb.',
                'checklist': {
                    'rooms_clean': True,
                    'bathrooms_clean': True,
                    'common_areas_clean': True,
                    'safety_equipment_present': False,
                },
            }),
            content_type='application/json',
        )
        self.assertEqual(inspection.status_code, 201)
        self.assertEqual(inspection.json()['result'], 'attention_required')
        self.assertTrue(CaretakerRoomInspection.objects.filter(
            pk=inspection.json()['id'],
        ).exists())

        inventory = client.post(
            reverse('caretaker-inventory-create'),
            data=json.dumps({
                **hostel,
                'name': 'Fire extinguisher',
                'quantity': 2,
                'condition': 'good',
                'location': 'Main corridor',
                'notes': 'Annual inspection completed.',
            }),
            content_type='application/json',
        )
        self.assertEqual(inventory.status_code, 201)
        inventory_id = inventory.json()['id']
        inventory_update = client.post(
            reverse('caretaker-inventory-update', args=[inventory_id]),
            data=json.dumps({
                'name': 'Fire extinguisher',
                'quantity': 1,
                'condition': 'needs_repair',
                'location': 'Main corridor',
                'notes': 'One unit removed for servicing.',
            }),
            content_type='application/json',
        )
        self.assertEqual(inventory_update.status_code, 200)
        self.assertTrue(CaretakerInventoryItem.objects.filter(
            pk=inventory_id,
            quantity=1,
            condition='needs_repair',
        ).exists())

        announcement = client.post(
            reverse('caretaker-announcement-create'),
            data=json.dumps({
                **hostel,
                'title': 'Water maintenance',
                'message': 'Water will be restored by 4 PM.',
                'expires_on': (date.today() + timedelta(days=1)).isoformat(),
            }),
            content_type='application/json',
        )
        self.assertEqual(announcement.status_code, 201)
        self.assertTrue(CaretakerAnnouncement.objects.filter(
            pk=announcement.json()['id'],
        ).exists())

        dashboard = client.get(reverse('caretaker-dashboard'))
        self.assertEqual(dashboard.status_code, 200)
        payload = dashboard.json()
        self.assertEqual(len(payload['visitor_logs']), 1)
        self.assertEqual(len(payload['incident_reports']), 1)
        self.assertEqual(len(payload['inspections']), 1)
        self.assertEqual(len(payload['inventory_items']), 1)
        self.assertEqual(len(payload['announcements']), 1)

    def test_assigned_caretaker_cannot_bypass_managed_checkout_finalization(self):
        self.create_caretaker()
        login = self.client.post(
            reverse('auth-login'),
            data=json.dumps({
                'username': 'northcaretaker',
                'password': 'Violet-River-82!',
                'account_type': 'caretaker',
            }),
            content_type='application/json',
        )
        self.assertEqual(login.status_code, 200)
        self.assertEqual(login.json()['user']['role'], 'caretaker')

        dashboard = self.client.get(reverse('caretaker-dashboard'))
        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(len(dashboard.json()['hostels']), 2)
        self.assertEqual(len(dashboard.json()['bookings']), 2)
        student_client = Client()
        student_client.force_login(self.student)
        student_request = student_client.post(
            reverse(
                'student-check-in-request',
                args=['campus', self.campus_booking.pk],
            ),
            data=json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(student_request.status_code, 200)
        self.assertIsNotNone(student_request.json()['student_check_in_requested_at'])
        student_dashboard = student_client.get(reverse('student-dashboard')).json()
        campus_application = next(
            item for item in student_dashboard['applications']
            if item['kind'] == 'campus' and item['id'] == self.campus_booking.pk
        )
        self.assertIsNotNone(campus_application['student_check_in_requested_at'])
        caretaker_dashboard = self.client.get(reverse('caretaker-dashboard')).json()
        campus_payload = next(
            item for item in caretaker_dashboard['bookings']
            if item['type'] == 'campus'
        )
        self.assertIsNotNone(campus_payload['student_check_in_requested_at'])
        self.assertEqual(
            sum(hostel['allocated_students'] for hostel in dashboard.json()['hostels']),
            2,
        )
        campus_payload = next(
            item for item in dashboard.json()['bookings']
            if item['type'] == 'campus'
        )
        self.assertEqual(campus_payload['booking_reference'], f'CP-{self.campus_booking.pk:06d}')
        self.assertEqual(campus_payload['registration_number'], '')
        self.assertTrue(campus_payload['payment_satisfied'])
        self.assertFalse(campus_payload['payment_verified'])
        self.assertTrue(campus_payload['bed_usable'])

        unassigned = self.client.post(
            reverse(
                'caretaker-booking-attendance',
                args=['campus', self.unassigned_booking.pk],
            ),
            data=json.dumps({'action': 'arrival'}),
            content_type='application/json',
        )
        self.assertEqual(unassigned.status_code, 404)

        attendance_url = reverse(
            'caretaker-booking-attendance',
            args=['campus', self.campus_booking.pk],
        )
        missing_checklist = self.client.post(
            attendance_url,
            data=json.dumps({'action': 'arrival'}),
            content_type='application/json',
        )
        self.assertEqual(missing_checklist.status_code, 400)

        checklist = {
            'action': 'arrival',
            'identity_verified': True,
            'payment_confirmed': True,
            'bed_confirmed': True,
            'rules_acknowledged': True,
            'move_in_date': (date.today() + timedelta(days=1)).isoformat(),
        }
        waiting_for_verification = self.client.post(
            attendance_url,
            data=json.dumps({
                **checklist,
                'move_in_date': date.today().isoformat(),
            }),
            content_type='application/json',
        )
        self.assertEqual(waiting_for_verification.status_code, 409)
        self.assertIn('Finance must verify', waiting_for_verification.json()['error'])
        self.campus_payment.finance_verified_at = timezone.now()
        self.campus_payment.save(update_fields=('finance_verified_at',))

        invalid_move_in = self.client.post(
            attendance_url,
            data=json.dumps(checklist),
            content_type='application/json',
        )
        self.assertEqual(invalid_move_in.status_code, 400)
        checklist['move_in_date'] = date.today().isoformat()
        self.campus_payment.amount = 500
        self.campus_payment.save(update_fields=('amount',))
        insufficient_payment = self.client.post(
            attendance_url,
            data=json.dumps(checklist),
            content_type='application/json',
        )
        self.assertEqual(insufficient_payment.status_code, 409)
        self.campus_payment.amount = 750
        self.campus_payment.save(update_fields=('amount',))
        arrival = self.client.post(
            attendance_url,
            data=json.dumps(checklist),
            content_type='application/json',
        )
        self.assertEqual(arrival.status_code, 200)
        self.campus_booking.refresh_from_db()
        self.assertIsNotNone(self.campus_booking.arrival_confirmed_by)
        self.assertEqual(self.campus_booking.move_in_date, date.today())
        self.assertIsNotNone(self.campus_booking.identity_verified_at)
        self.assertIsNotNone(self.campus_booking.payment_confirmed_at)
        self.assertIsNotNone(self.campus_booking.bed_confirmed_at)
        self.assertIsNotNone(self.campus_booking.rules_acknowledged_at)

        campus_listings = self.client.get(reverse('public-hostel-directory')).json()['hostels']
        campus_listing = next(item for item in campus_listings if item['slug'] == 'hostel-1')
        available_campus_beds_before_departure = campus_listing['available_bed_count']
        departure = self.client.post(
            reverse(
                'caretaker-booking-attendance',
                args=['campus', self.campus_booking.pk],
            ),
            data=json.dumps({'action': 'departure'}),
            content_type='application/json',
        )
        self.assertEqual(departure.status_code, 200)
        self.campus_booking.refresh_from_db()
        self.assertIsNotNone(self.campus_booking.departure_recorded_at)
        campus_listings = self.client.get(reverse('public-hostel-directory')).json()['hostels']
        campus_listing = next(item for item in campus_listings if item['slug'] == 'hostel-1')
        self.assertEqual(
            campus_listing['available_bed_count'],
            available_campus_beds_before_departure + 1,
        )

        owner_client = Client()
        owner_client.force_login(self.owner)
        owner_dashboard = owner_client.get(reverse('owner-dashboard')).json()
        owner_hostel = next(
            item for item in owner_dashboard['hostels']
            if item['id'] == self.owner_hostel.pk
        )
        self.assertEqual(owner_hostel['occupied_bed_count'], 0)
        self.assertEqual(owner_hostel['reserved_bed_count'], 1)

        self.managed_payment.finance_verified_at = timezone.now()
        self.managed_payment.save(update_fields=('finance_verified_at',))
        managed_arrival = self.client.post(
            reverse(
                'caretaker-booking-attendance',
                args=['managed', self.managed_booking.pk],
            ),
            data=json.dumps({
                **checklist,
                'move_in_date': date.today().isoformat(),
            }),
            content_type='application/json',
        )
        self.assertEqual(managed_arrival.status_code, 200)
        self.managed_booking.refresh_from_db()
        self.assertEqual(self.managed_booking.arrival_confirmed_by.username, 'northcaretaker')
        self.assertFalse(self.managed_booking.bed.is_available)
        owner_dashboard = owner_client.get(reverse('owner-dashboard')).json()
        owner_hostel = next(
            item for item in owner_dashboard['hostels']
            if item['id'] == self.owner_hostel.pk
        )
        self.assertEqual(owner_hostel['occupied_bed_count'], 1)
        self.assertEqual(owner_hostel['reserved_bed_count'], 0)
        self.assertEqual(owner_hostel['buildings'][0]['rooms'][0]['beds'][0]['status'], 'Occupied')

        managed_departure = self.client.post(
            reverse(
                'caretaker-booking-attendance',
                args=['managed', self.managed_booking.pk],
            ),
            data=json.dumps({'action': 'departure'}),
            content_type='application/json',
        )
        self.assertEqual(managed_departure.status_code, 409)
        self.managed_booking.bed.refresh_from_db()
        self.assertFalse(self.managed_booking.bed.is_available)
        owner_dashboard = owner_client.get(reverse('owner-dashboard')).json()
        owner_hostel = next(
            item for item in owner_dashboard['hostels']
            if item['id'] == self.owner_hostel.pk
        )
        self.assertEqual(owner_hostel['occupied_bed_count'], 1)
        self.assertEqual(owner_hostel['available_bed_count'], 0)
        managed_listings = self.client.get(reverse('public-hostel-directory')).json()['hostels']
        managed_listing = next(
            item for item in managed_listings
            if item.get('id') == self.owner_hostel.pk
        )
        self.assertEqual(managed_listing['available_bed_count'], 0)

    def test_caretaker_reports_maintenance_and_admin_can_track_it(self):
        self.create_caretaker()
        self.client.post(
            reverse('auth-login'),
            data=json.dumps({
                'username': 'northcaretaker',
                'password': 'Violet-River-82!',
                'account_type': 'caretaker',
            }),
            content_type='application/json',
        )
        report = self.client.post(
            reverse('caretaker-maintenance-create'),
            data=json.dumps({
                'kind': 'managed',
                'id': self.owner_hostel.pk,
                'room_or_area': 'North Wing, room N1',
                'subject': 'Leaking tap',
                'description': 'The bathroom tap is leaking and needs repair.',
            }),
            content_type='application/json',
        )
        self.assertEqual(report.status_code, 201)
        issue = MaintenanceIssue.objects.get(pk=report.json()['id'])

        resolution = self.admin_client.post(
            reverse('admin-maintenance-decision', args=[issue.pk]),
            data=json.dumps({
                'status': 'in_progress',
                'admin_note': 'A plumber has been assigned.',
            }),
            content_type='application/json',
        )
        self.assertEqual(resolution.status_code, 200)
        issue.refresh_from_db()
        self.assertEqual(issue.status, 'in_progress')

        dashboard = self.client.get(reverse('caretaker-dashboard'))
        self.assertEqual(dashboard.json()['maintenance_issues'][0]['admin_note'], 'A plumber has been assigned.')

    def test_only_admin_can_create_caretakers_and_assignments_are_replaceable(self):
        create = self.create_caretaker()
        caretaker_id = create['id']
        assignment_response = self.admin_client.post(
            reverse('admin-caretaker-assignments', args=[caretaker_id]),
            data=json.dumps({
                'assignments': [{'kind': 'campus', 'slug': 'hostel-2'}],
            }),
            content_type='application/json',
        )
        self.assertEqual(assignment_response.status_code, 200)
        assignment = CaretakerHostelAssignment.objects.get(caretaker_id=caretaker_id)
        self.assertEqual(assignment.campus_hostel_slug, 'hostel-2')
        self.assertIsNone(assignment.owner_hostel_id)

        self.client.force_login(self.student)
        denied = self.client.post(
            reverse('admin-caretaker-create'),
            data=json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(denied.status_code, 403)


class BookingInventoryApiTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='booker',
            email='booker@example.com',
            password='Violet-River-82!',
        )
        self.client.force_login(self.user)

    def test_hostel_list_returns_available_choices(self):
        response = self.client.get(reverse('hostel-list'))

        self.assertEqual(response.status_code, 200)
        hostels = response.json()['hostels']
        self.assertEqual(len(hostels), 6)
        self.assertEqual(
            [hostel['name'] for hostel in hostels],
            ['KILIMANJARO', 'KENDRICK', 'WAYNE', 'RIHANNA', 'KAPITANI', 'BRANTON'],
        )
        self.assertEqual([hostel['room_count'] for hostel in hostels], [100] * 6)
        self.assertEqual(
            [hostel['room_prefix'] for hostel in hostels],
            ['K', 'L', 'M', 'N', 'O', 'P'],
        )
        self.assertEqual(Room.objects.count(), 600)
        for hostel_number, prefix in enumerate(
            ('K', 'L', 'M', 'N', 'O', 'P'),
            start=1,
        ):
            room_codes = set(
                Room.objects.filter(hostel_slug=f'hostel-{hostel_number}')
                .values_list('code', flat=True)
            )
            self.assertEqual(
                room_codes,
                {f'{prefix}{room_number}' for room_number in range(1, 101)},
            )
            room = Room.objects.filter(hostel_slug=f'hostel-{hostel_number}').first()
            self.assertEqual(room.hostel_name, hostels[hostel_number - 1]['name'])
            self.assertEqual(room.capacity, 3)

    def test_room_search_returns_named_rooms_in_numeric_order(self):
        response = self.client.get(
            reverse('room-list'),
            {'hostel_slug': 'hostel-1'},
        )

        self.assertEqual(response.status_code, 200)
        codes = [room['code'] for room in response.json()['rooms']]
        self.assertEqual(len(codes), 100)
        self.assertEqual(codes[0], 'K1')
        self.assertEqual(codes[-1], 'K100')

    def test_create_booking_persists_valid_request(self):
        response = self.client.post(
            reverse('booking-create'),
            data=json.dumps(booking_payload()),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(Booking.objects.count(), 1)
        booking = Booking.objects.get()
        self.assertEqual(booking.user, self.user)
        self.assertEqual(booking.room.code, 'K1')
        self.assertEqual(response.json()['room_code'], 'K1')
        detail = self.client.get(
            reverse('booking-detail', args=[response.json()['id']])
        )
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()['guest_name'], 'Avery Example')
        self.assertEqual(detail.json()['room_code'], 'K1')

    def test_booking_reserves_an_individual_bed_and_calculates_amount(self):
        check_in = date.today() + timedelta(days=1)
        availability = self.client.get(
            reverse('room-list'),
            {
                'hostel_slug': 'hostel-1',
                'check_in': check_in.isoformat(),
                'check_out': (check_in + timedelta(days=60)).isoformat(),
                'guests': '1',
            },
        )
        bed = next(item for item in availability.json()['beds'] if item['room_code'] == 'K1')
        response = self.client.post(
            reverse('booking-create'),
            data=json.dumps(booking_payload(
                bed_id=bed['id'],
                guests=1,
                check_in=check_in.isoformat(),
                accommodation_period_months=2,
                emergency_contact_name='Jordan Example',
                emergency_contact_phone='0712345678',
                special_requests='Lower floor if available.',
            )),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 201)
        booking = Booking.objects.get(pk=response.json()['id'])
        self.assertEqual(booking.bed_id, bed['id'])
        self.assertEqual(booking.accommodation_period_months, 2)
        month_index = check_in.month - 1 + 2
        expected_check_out = date(
            check_in.year + month_index // 12,
            month_index % 12 + 1,
            min(check_in.day, monthrange(
                check_in.year + month_index // 12,
                month_index % 12 + 1,
            )[1]),
        )
        self.assertEqual(booking.check_out, expected_check_out)
        self.assertEqual(booking.amount_due, 1500)
        self.assertEqual(booking.emergency_contact_name, 'Jordan Example')
        self.assertEqual(booking.special_requests, 'Lower floor if available.')
        refreshed = self.client.get(
            reverse('room-list'),
            {
                'hostel_slug': 'hostel-1',
                'check_in': check_in.isoformat(),
                'check_out': (check_in + timedelta(days=60)).isoformat(),
                'guests': '1',
            },
        )
        self.assertNotIn(bed['id'], [item['id'] for item in refreshed.json()['beds']])

    def test_bed_booking_rejects_a_second_reservation_for_overlapping_dates(self):
        bed = CampusBed.objects.filter(room__hostel_slug='hostel-1').first()
        payload = booking_payload(
            bed_id=bed.pk,
            guests=1,
            accommodation_period_months=1,
            emergency_contact_name='Jordan Example',
            emergency_contact_phone='0712345678',
        )
        first_response = self.client.post(
            reverse('booking-create'),
            data=json.dumps(payload),
            content_type='application/json',
        )
        second_response = self.client.post(
            reverse('booking-create'),
            data=json.dumps(payload),
            content_type='application/json',
        )

        self.assertEqual(first_response.status_code, 201)
        self.assertEqual(second_response.status_code, 409)


class MpesaPaymentApiTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='payer',
            email='payer@example.com',
            password='Violet-River-82!',
        )
        self.client.force_login(self.user)
        booking_response = self.client.post(
            reverse('booking-create'),
            data=json.dumps(booking_payload(guests=2)),
            content_type='application/json',
        )
        self.booking_id = booking_response.json()['id']

    @patch(
        'Booking.views.initiate_stk_push',
        return_value={
            'checkout_request_id': 'ws_CO_123',
            'merchant_request_id': 'mr_123',
        },
    )
    def test_initiates_payment_using_configured_semester_fee(self, initiate):
        response = self.client.post(
            reverse('booking-payment', args=[self.booking_id]),
            data=json.dumps({'phone_number': '0712 345 678'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()['amount'], 6000)
        initiate.assert_called_once_with(
            phone_number='254712345678',
            amount=6000,
            booking_id=self.booking_id,
        )
        payment = Payment.objects.get(booking_id=self.booking_id)
        self.assertEqual(payment.status, 'pending')
        self.assertEqual(payment.checkout_request_id, 'ws_CO_123')

    @patch(
        'Booking.views.initiate_stk_push',
        return_value={
            'checkout_request_id': 'ws_CO_paid',
            'merchant_request_id': 'mr_paid',
        },
    )
    def test_verified_payment_confirms_booking_and_downloads_receipt(self, initiate):
        UserProfile.objects.create(
            user=self.user,
            role='student',
            full_name='Payer Student',
            registration_number='REG-100',
            university='Kisii University',
            course='Computer Science',
            year_of_study=2,
            phone_number='0711111111',
        )
        caretaker = get_user_model().objects.create_user(
            username='campuscaretaker',
            email='campuscaretaker@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(user=caretaker, role='caretaker')
        CaretakerHostelAssignment.objects.create(
            caretaker=caretaker,
            campus_hostel_slug='hostel-1',
        )
        self.client.post(
            reverse('booking-payment', args=[self.booking_id]),
            data=json.dumps({'phone_number': '0712345678'}),
            content_type='application/json',
        )

        callback_response = self.client.post(
            reverse('mpesa-callback'),
            data=json.dumps(
                {
                    'Body': {
                        'stkCallback': {
                            'CheckoutRequestID': 'ws_CO_paid',
                            'ResultCode': 0,
                            'ResultDesc': 'The service request is processed successfully.',
                            'CallbackMetadata': {
                                'Item': [
                                    {'Name': 'Amount', 'Value': 6000},
                                    {'Name': 'MpesaReceiptNumber', 'Value': 'QWE12345'},
                                    {'Name': 'PhoneNumber', 'Value': 254712345678},
                                ],
                            },
                        },
                    },
                }
            ),
            content_type='application/json',
        )

        self.assertEqual(callback_response.status_code, 200)
        duplicate_callback = self.client.post(
            reverse('mpesa-callback'),
            data=json.dumps(
                {
                    'Body': {
                        'stkCallback': {
                            'CheckoutRequestID': 'ws_CO_paid',
                            'ResultCode': 0,
                            'ResultDesc': 'The service request is processed successfully.',
                            'CallbackMetadata': {
                                'Item': [
                                    {'Name': 'Amount', 'Value': 6000},
                                    {'Name': 'MpesaReceiptNumber', 'Value': 'QWE12345'},
                                    {'Name': 'PhoneNumber', 'Value': 254712345678},
                                ],
                            },
                        },
                    },
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(duplicate_callback.status_code, 200)
        booking = Booking.objects.get(pk=self.booking_id)
        self.assertEqual(booking.status, 'confirmed')
        self.assertEqual(booking.payment.status, 'paid')
        self.assertFalse(CaretakerNotification.objects.filter(
            caretaker=caretaker,
            booking_type='campus',
            booking_id=self.booking_id,
        ).exists())
        caretaker_client = Client()
        caretaker_client.force_login(caretaker)
        caretaker_dashboard = caretaker_client.get(reverse('caretaker-dashboard')).json()
        self.assertEqual(len(caretaker_dashboard['payment_notifications']), 0)
        notifications_response = caretaker_client.get(reverse('caretaker-notifications'))
        self.assertEqual(notifications_response.status_code, 200)
        self.assertEqual(len(notifications_response.json()['payment_notifications']), 0)
        receipt_response = self.client.get(
            reverse('booking-receipt', args=[self.booking_id])
        )
        self.assertEqual(receipt_response.status_code, 200)
        self.assertIn('attachment;', receipt_response['Content-Disposition'])
        self.assertEqual(receipt_response['Content-Type'], 'application/pdf')
        self.assertTrue(receipt_response.content.startswith(b'%PDF-'))

    @patch(
        'Booking.views.initiate_stk_push',
        return_value={
            'checkout_request_id': 'ws_CO_bad',
            'merchant_request_id': 'mr_bad',
        },
    )
    def test_callback_with_mismatched_amount_does_not_confirm_booking(self, initiate):
        self.client.post(
            reverse('booking-payment', args=[self.booking_id]),
            data=json.dumps({'phone_number': '0712345678'}),
            content_type='application/json',
        )
        self.client.post(
            reverse('mpesa-callback'),
            data=json.dumps(
                {
                    'Body': {
                        'stkCallback': {
                            'CheckoutRequestID': 'ws_CO_bad',
                            'ResultCode': 0,
                            'ResultDesc': 'Success',
                            'CallbackMetadata': {
                                'Item': [
                                    {'Name': 'Amount', 'Value': 1},
                                    {'Name': 'MpesaReceiptNumber', 'Value': 'QWE12345'},
                                    {'Name': 'PhoneNumber', 'Value': 254712345678},
                                ],
                            },
                        },
                    },
                }
            ),
            content_type='application/json',
        )

        booking = Booking.objects.get(pk=self.booking_id)
        self.assertEqual(booking.status, 'cancelled')
        self.assertEqual(booking.payment.status, 'failed')
        receipt_response = self.client.get(
            reverse('booking-receipt', args=[self.booking_id])
        )
        self.assertEqual(receipt_response.status_code, 409)

    @patch('Booking.views.initiate_stk_push')
    def test_invalid_phone_does_not_start_payment(self, initiate):
        response = self.client.post(
            reverse('booking-payment', args=[self.booking_id]),
            data=json.dumps({'phone_number': 'not-a-phone'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Payment.objects.filter(booking_id=self.booking_id).exists())
        initiate.assert_not_called()

    @patch('Booking.views.initiate_stk_push')
    def test_expired_booking_cannot_start_payment(self, initiate):
        Booking.objects.filter(pk=self.booking_id).update(
            created_at=timezone.now() - timedelta(minutes=16)
        )

        response = self.client.post(
            reverse('booking-payment', args=[self.booking_id]),
            data=json.dumps({'phone_number': '0712345678'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(Booking.objects.get(pk=self.booking_id).status, 'cancelled')
        initiate.assert_not_called()


class ManagedBookingMpesaPaymentApiTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(
            username='managedowner',
            email='managedowner@example.com',
            password='Violet-River-82!',
        )
        self.student = get_user_model().objects.create_user(
            username='managedstudent',
            email='managedstudent@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(user=self.student, role='student')
        self.client.force_login(self.student)
        hostel = OwnerHostel.objects.create(
            owner=self.owner,
            name='Managed Payment Residence',
            slug='managed-payment-residence',
            location='Kisii town',
            rent_amount=Decimal('6500.00'),
            monthly_rent=Decimal('6500.00'),
            deposit_amount=Decimal('2000.00'),
            payment_timing='deposit_first',
            payment_terms='Monthly.',
            status='approved',
        )
        building = OwnerBuilding.objects.create(hostel=hostel, name='North Wing')
        room = OwnerRoom.objects.create(building=building, code='N1')
        bed = OwnerBed.objects.create(room=room, code='Bed 1')
        self.booking = OwnerBooking.objects.create(
            student=self.student,
            bed=bed,
            check_in=date.today() + timedelta(days=1),
            check_out=date.today() + timedelta(days=31),
            status='approved',
            rent_due_amount=Decimal('6500.00'),
            deposit_due_amount=Decimal('2000.00'),
            initial_amount=Decimal('8500.00'),
        )

    @patch('Booking.views.initiate_stk_push')
    def test_booking_must_be_approved_before_student_can_pay(self, initiate):
        OwnerBooking.objects.filter(pk=self.booking.pk).update(status='pending')

        response = self.client.post(
            reverse('owner-booking-payment', args=[self.booking.pk]),
            data=json.dumps({'phone_number': '0712345678'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertFalse(OwnerMpesaPayment.objects.filter(booking=self.booking).exists())
        initiate.assert_not_called()

    @patch(
        'Booking.views.initiate_stk_push',
        return_value={
            'checkout_request_id': 'managed_ws_CO_1',
            'merchant_request_id': 'managed_mr_1',
        },
    )
    def test_approved_booking_starts_payment_and_callback_credits_receipt_once(self, initiate):
        student_profile = self.student.booking_profile
        student_profile.full_name = 'Managed Student'
        student_profile.registration_number = 'REG-200'
        student_profile.university = 'Nairobi University'
        student_profile.course = 'Engineering'
        student_profile.year_of_study = 3
        student_profile.phone_number = '0722222222'
        student_profile.save()
        caretaker = get_user_model().objects.create_user(
            username='managedcaretaker',
            email='managedcaretaker@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(user=caretaker, role='caretaker')
        CaretakerHostelAssignment.objects.create(
            caretaker=caretaker,
            owner_hostel=self.booking.bed.room.building.hostel,
        )
        response = self.client.post(
            reverse('owner-booking-payment', args=[self.booking.pk]),
            data=json.dumps({'phone_number': '0712345678'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()['amount'], 8500)
        pending_attempt = OwnerMpesaPayment.objects.get(booking=self.booking)
        pending_application = self.client.get(
            reverse('student-dashboard'),
        ).json()['applications'][0]
        self.assertEqual(pending_application['payment_status'], 'pending')
        self.assertIsNone(pending_application['payment_receipt_url'])
        self.assertEqual(
            self.client.get(
                reverse('managed-mpesa-payment-receipt', args=[pending_attempt.pk]),
            ).status_code,
            409,
        )
        duplicate_response = self.client.post(
            reverse('owner-booking-payment', args=[self.booking.pk]),
            data=json.dumps({'phone_number': '0798765432'}),
            content_type='application/json',
        )
        self.assertEqual(duplicate_response.status_code, 202)
        self.assertEqual(duplicate_response.json()['payment_status'], 'pending')
        initiate.assert_called_once_with(
            phone_number='254712345678',
            amount=8500,
            booking_id=self.booking.pk,
        )

        callback = {
            'Body': {
                'stkCallback': {
                    'CheckoutRequestID': 'managed_ws_CO_1',
                    'ResultCode': 0,
                    'ResultDesc': 'Payment successful.',
                    'CallbackMetadata': {
                        'Item': [
                            {'Name': 'Amount', 'Value': 8500},
                            {'Name': 'MpesaReceiptNumber', 'Value': 'MPE12345'},
                            {'Name': 'PhoneNumber', 'Value': 254712345678},
                        ],
                    },
                },
            },
        }
        callback_response = self.client.post(
            reverse('mpesa-callback'),
            data=json.dumps(callback),
            content_type='application/json',
        )
        self.assertEqual(callback_response.status_code, 200)

        callback_response = self.client.post(
            reverse('mpesa-callback'),
            data=json.dumps(callback),
            content_type='application/json',
        )
        self.assertEqual(callback_response.status_code, 200)
        payment = OwnerMpesaPayment.objects.get(booking=self.booking)
        self.assertEqual(payment.status, 'paid')
        self.assertEqual(
            list(
                OwnerRentPayment.objects.filter(booking=self.booking)
                .order_by('payment_type')
                .values_list('payment_type', 'amount', 'reference')
            ),
            [
                ('deposit', Decimal('2000.00'), 'MPE12345'),
                ('rent', Decimal('6500.00'), 'MPE12345'),
            ],
        )
        student_application = self.client.get(
            reverse('student-dashboard'),
        ).json()['applications'][0]
        self.assertEqual(student_application['payment_status'], 'paid')
        self.assertIsNotNone(student_application['payment_receipt_url'])
        mpesa_receipt = self.client.get(
            reverse('managed-mpesa-payment-receipt', args=[payment.pk]),
        )
        self.assertEqual(mpesa_receipt.status_code, 200)
        self.assertEqual(mpesa_receipt['Content-Type'], 'application/pdf')
        self.assertTrue(mpesa_receipt.content.startswith(b'%PDF-'))
        self.assertFalse(CaretakerNotification.objects.filter(
            caretaker=caretaker,
            booking_type='managed',
            booking_id=self.booking.pk,
        ).exists())
        caretaker_client = Client()
        caretaker_client.force_login(caretaker)
        caretaker_dashboard = caretaker_client.get(reverse('caretaker-dashboard')).json()
        self.assertEqual(len(caretaker_dashboard['payment_notifications']), 0)
        finance_officer = get_user_model().objects.create_user(
            username='managedfinanceofficer',
            email='managedfinanceofficer@example.com',
            password='Violet-River-82!',
        )
        UserProfile.objects.create(user=finance_officer, role='finance_officer')
        finance_client = Client()
        finance_client.force_login(finance_officer)
        ledger_payments = list(
            OwnerRentPayment.objects.filter(booking=self.booking).order_by('payment_type')
        )
        self.assertEqual(len(ledger_payments), 2)
        first_verification = finance_client.post(
            reverse('finance-payment-verify', args=['owner_rent', ledger_payments[0].pk]),
        )
        self.assertEqual(first_verification.status_code, 200)
        self.assertEqual(
            caretaker_client.get(reverse('caretaker-dashboard')).json()['payment_notifications'],
            [],
        )
        second_verification = finance_client.post(
            reverse('finance-payment-verify', args=['owner_rent', ledger_payments[1].pk]),
        )
        self.assertEqual(second_verification.status_code, 200)
        caretaker_dashboard = caretaker_client.get(reverse('caretaker-dashboard')).json()
        self.assertEqual(len(caretaker_dashboard['payment_notifications']), 1)
        self.assertEqual(
            caretaker_dashboard['payment_notifications'][0]['payment']['finance_verified_by'],
            finance_officer.username,
        )
        dashboard = self.client.get(reverse('student-dashboard')).json()
        managed_application = next(
            item for item in dashboard['applications']
            if item['kind'] == 'managed'
        )
        self.assertEqual(managed_application['payment_status'], 'paid')
        self.assertEqual(len(managed_application['payments']), 2)

    @patch(
        'Booking.views.initiate_stk_push',
        return_value={
            'checkout_request_id': 'managed_ws_CO_bad',
            'merchant_request_id': 'managed_mr_bad',
        },
    )
    def test_mismatched_callback_fails_attempt_without_changing_booking_or_ledger(self, initiate):
        self.client.post(
            reverse('owner-booking-payment', args=[self.booking.pk]),
            data=json.dumps({'phone_number': '0712345678'}),
            content_type='application/json',
        )
        response = self.client.post(
            reverse('mpesa-callback'),
            data=json.dumps({
                'Body': {
                    'stkCallback': {
                        'CheckoutRequestID': 'managed_ws_CO_bad',
                        'ResultCode': 0,
                        'ResultDesc': 'Payment successful.',
                        'CallbackMetadata': {
                            'Item': [
                                {'Name': 'Amount', 'Value': 1},
                                {'Name': 'MpesaReceiptNumber', 'Value': 'MPE12345'},
                                {'Name': 'PhoneNumber', 'Value': 254712345678},
                            ],
                        },
                    },
                },
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            OwnerMpesaPayment.objects.get(booking=self.booking).status,
            'failed',
        )
        self.assertEqual(
            OwnerBooking.objects.get(pk=self.booking.pk).status,
            'approved',
        )
        self.assertFalse(OwnerRentPayment.objects.filter(booking=self.booking).exists())
        dashboard = self.client.get(reverse('student-dashboard')).json()
        managed_application = next(
            item for item in dashboard['applications']
            if item['kind'] == 'managed'
        )
        self.assertEqual(managed_application['payment_status'], 'failed')


class BookingApiTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='booker',
            email='booker@example.com',
            password='Violet-River-82!',
        )
        self.client.force_login(self.user)

    def test_room_search_excludes_full_rooms_for_overlapping_dates(self):
        payload = booking_payload(guests=3)
        payload.pop('room_code')
        Booking.objects.create(
            user=self.user,
            room=Room.objects.get(hostel_slug='hostel-1', code='K1'),
            **payload,
        )

        response = self.client.get(
            reverse('room-list'),
            {
                'hostel_slug': 'hostel-1',
                'check_in': (date.today() + timedelta(days=2)).isoformat(),
                'check_out': (date.today() + timedelta(days=4)).isoformat(),
            },
        )
        self.assertEqual(response.status_code, 200)
        codes = [room['code'] for room in response.json()['rooms']]
        self.assertEqual(len(codes), 99)
        self.assertNotIn('K1', codes)
        self.assertIn('K2', codes)

    def test_expired_unpaid_booking_is_released_from_room_search(self):
        booking_response = self.client.post(
            reverse('booking-create'),
            data=json.dumps(booking_payload()),
            content_type='application/json',
        )
        booking_id = booking_response.json()['id']
        Booking.objects.filter(pk=booking_id).update(
            created_at=timezone.now() - timedelta(minutes=16)
        )

        response = self.client.get(
            reverse('room-list'),
            {
                'hostel_slug': 'hostel-1',
                'check_in': (date.today() + timedelta(days=1)).isoformat(),
                'check_out': (date.today() + timedelta(days=3)).isoformat(),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn('K1', [room['code'] for room in response.json()['rooms']])

    def test_room_can_be_shared_until_its_three_person_capacity_is_full(self):
        first_response = self.client.post(
            reverse('booking-create'),
            data=json.dumps(booking_payload(guests=2)),
            content_type='application/json',
        )
        second_response = self.client.post(
            reverse('booking-create'),
            data=json.dumps(booking_payload(guests=1)),
            content_type='application/json',
        )
        full_response = self.client.post(
            reverse('booking-create'),
            data=json.dumps(booking_payload(guests=1)),
            content_type='application/json',
        )
        availability_response = self.client.get(
            reverse('room-list'),
            {
                'hostel_slug': 'hostel-1',
                'check_in': (date.today() + timedelta(days=1)).isoformat(),
                'check_out': (date.today() + timedelta(days=3)).isoformat(),
                'guests': '1',
            },
        )

        self.assertEqual(first_response.status_code, 201)
        self.assertEqual(second_response.status_code, 201)
        self.assertEqual(full_response.status_code, 409)
        self.assertIn('select another room', full_response.json()['error'])
        self.assertEqual(Booking.objects.count(), 2)
        self.assertNotIn(
            'K1',
            [room['code'] for room in availability_response.json()['rooms']],
        )

    def test_booking_rejects_more_than_three_people(self):
        response = self.client.post(
            reverse('booking-create'),
            data=json.dumps(booking_payload(guests=4)),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(Booking.objects.count(), 0)

    def test_create_booking_rejects_an_overlapping_room_reservation(self):
        self.client.post(
            reverse('booking-create'),
            data=json.dumps(booking_payload()),
            content_type='application/json',
        )

        response = self.client.post(
            reverse('booking-create'),
            data=json.dumps(booking_payload()),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(Booking.objects.count(), 1)

    def test_create_booking_rejects_checkout_before_checkin(self):
        response = self.client.post(
            reverse('booking-create'),
            data=json.dumps(
                booking_payload(
                    check_in=(date.today() + timedelta(days=3)).isoformat(),
                    check_out=(date.today() + timedelta(days=2)).isoformat(),
                )
            ),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(Booking.objects.count(), 0)

    def test_user_cannot_read_another_users_booking(self):
        payload = booking_payload(
            check_in=date.today() + timedelta(days=1),
            check_out=date.today() + timedelta(days=2),
        )
        payload.pop('room_code')
        booking = Booking.objects.create(
            user=self.user,
            room=Room.objects.get(hostel_slug='hostel-1', code='K1'),
            **payload,
        )
        other_user = get_user_model().objects.create_user(
            username='other',
            password='Violet-River-82!',
        )
        self.client.force_login(other_user)

        response = self.client.get(reverse('booking-detail', args=[booking.pk]))

        self.assertEqual(response.status_code, 404)

    def test_booking_accepts_csrf_token_from_frontend_origin(self):
        client = Client(enforce_csrf_checks=True)
        csrf_response = client.get(reverse('auth-session'))
        csrf_token = csrf_response.cookies['csrftoken'].value
        client.force_login(self.user)

        response = client.post(
            reverse('booking-create'),
            data=json.dumps(booking_payload()),
            content_type='application/json',
            HTTP_ORIGIN='http://localhost:5173',
            HTTP_X_CSRFTOKEN=csrf_token,
        )

        self.assertEqual(response.status_code, 201)
