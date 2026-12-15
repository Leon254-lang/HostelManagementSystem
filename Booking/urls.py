"""
URL configuration for HostelBooking project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.urls import path

from . import views

urlpatterns = [
    path('auth/session/', views.auth_session, name='auth-session'),
    path('auth/register/', views.register, name='auth-register'),
    path('auth/login/', views.log_in, name='auth-login'),
    path('auth/logout/', views.log_out, name='auth-logout'),
    path('students/verification/resubmit/', views.student_verification_resubmit, name='student-verification-resubmit'),
    path('students/dashboard/', views.student_dashboard, name='student-dashboard'),
    path('students/reports/', views.student_report, name='student-report'),
    path('students/profile/', views.student_profile_update, name='student-profile-update'),
    path(
        'students/bookings/<int:booking_id>/checkout/',
        views.student_request_checkout,
        name='student-checkout-request',
    ),
    path(
        'students/bookings/<str:booking_type>/<int:booking_id>/check-in-request/',
        views.student_check_in_request,
        name='student-check-in-request',
    ),
    path(
        'students/checkouts/<int:checkout_id>/response/',
        views.student_checkout_response,
        name='student-checkout-response',
    ),
    path('checkout-requests/', views.checkout_requests, name='checkout-request-list'),
    path(
        'checkout-requests/<int:checkout_id>/review/',
        views.review_checkout_request,
        name='checkout-request-review',
    ),
    path(
        'checkout-requests/<int:checkout_id>/finalize/',
        views.finalize_checkout,
        name='checkout-request-finalize',
    ),
    path('owner/dashboard/', views.owner_dashboard, name='owner-dashboard'),
    path('owner/reports/', views.owner_report, name='owner-report'),
    path('admin/dashboard/', views.admin_dashboard, name='admin-dashboard'),
    path('admin/caretakers/', views.admin_create_caretaker, name='admin-caretaker-create'),
    path('admin/finance-officers/', views.admin_create_finance_officer, name='admin-finance-officer-create'),
    path('admin/refunds/', views.admin_approve_refund, name='admin-refund-approve'),
    path(
        'admin/caretakers/<int:user_id>/assignments/',
        views.admin_update_caretaker_assignments,
        name='admin-caretaker-assignments',
    ),
    path(
        'admin/maintenance/<int:issue_id>/decision/',
        views.admin_maintenance_decision,
        name='admin-maintenance-decision',
    ),
    path(
        'admin/incidents/<int:incident_id>/decision/',
        views.admin_incident_decision,
        name='admin-incident-decision',
    ),
    path('caretaker/dashboard/', views.caretaker_dashboard, name='caretaker-dashboard'),
    path('caretaker/reports/', views.caretaker_report, name='caretaker-report'),
    path('caretaker/notifications/', views.caretaker_notifications, name='caretaker-notifications'),
    path(
        'caretaker/bookings/<str:booking_type>/<int:booking_id>/attendance/',
        views.caretaker_booking_attendance,
        name='caretaker-booking-attendance',
    ),
    path('caretaker/visitors/', views.caretaker_visitor_create, name='caretaker-visitor-create'),
    path(
        'caretaker/visitors/<int:visitor_id>/checkout/',
        views.caretaker_visitor_checkout,
        name='caretaker-visitor-checkout',
    ),
    path('caretaker/incidents/', views.caretaker_incident_create, name='caretaker-incident-create'),
    path(
        'caretaker/inspections/',
        views.caretaker_room_inspection_create,
        name='caretaker-room-inspection-create',
    ),
    path('caretaker/inventory/', views.caretaker_inventory_create, name='caretaker-inventory-create'),
    path(
        'caretaker/inventory/<int:item_id>/update/',
        views.caretaker_inventory_update,
        name='caretaker-inventory-update',
    ),
    path(
        'caretaker/announcements/',
        views.caretaker_announcement_create,
        name='caretaker-announcement-create',
    ),
    path('caretaker/maintenance/', views.caretaker_report_maintenance, name='caretaker-maintenance-create'),
    path('finance/dashboard/', views.finance_dashboard, name='finance-dashboard'),
    path(
        'finance/payments/<str:source_type>/<int:payment_id>/verify/',
        views.finance_verify_payment,
        name='finance-payment-verify',
    ),
    path(
        'finance/refunds/<int:refund_id>/process/',
        views.finance_process_refund,
        name='finance-refund-process',
    ),
    path('finance/reports/', views.finance_report, name='finance-report'),
    path('admin/contact-messages/<int:message_id>/review/', views.admin_contact_message_review, name='admin-contact-message-review'),
    path('admin/accounts/<int:user_id>/activation/', views.admin_account_activation, name='admin-account-activation'),
    path('admin/students/<int:user_id>/verification/', views.admin_student_verification, name='admin-student-verification'),
    path(
        'admin/students/<int:user_id>/verification-document/',
        views.admin_student_verification_document,
        name='admin-student-verification-document',
    ),
    path('admin/hostels/<int:hostel_id>/decision/', views.admin_hostel_decision, name='admin-hostel-decision'),
    path('admin/complaints/<int:complaint_id>/decision/', views.admin_complaint_decision, name='admin-complaint-decision'),
    path('admin/reports/', views.admin_report, name='admin-report'),
    path('owner/hostels/', views.create_owner_hostel, name='owner-hostel-create'),
    path('owner/hostels/<int:hostel_id>/', views.update_owner_hostel, name='owner-hostel-update'),
    path(
        'owner/hostels/<int:hostel_id>/photos/',
        views.owner_hostel_photos,
        name='owner-hostel-photos',
    ),
    path(
        'owner/hostels/<int:hostel_id>/buildings/',
        views.create_owner_building,
        name='owner-building-create',
    ),
    path(
        'owner/buildings/<int:building_id>/rooms/',
        views.create_owner_room,
        name='owner-room-create',
    ),
    path(
        'owner/rooms/<int:room_id>/beds/',
        views.create_owner_bed,
        name='owner-bed-create',
    ),
    path('owner/bookings/<int:booking_id>/decision/', views.owner_booking_decision, name='owner-booking-decision'),
    path('owner/bookings/<int:booking_id>/beds/', views.owner_booking_beds, name='owner-booking-beds'),
    path('owner/bookings/<int:booking_id>/payments/', views.record_owner_rent_payment, name='owner-rent-payment'),
    path('owner/bookings/<int:booking_id>/pay/', views.initiate_owner_booking_payment, name='owner-booking-payment'),
    path('managed-hostels/', views.public_owner_hostels, name='managed-hostel-list'),
    path('public-hostels/', views.public_hostel_directory, name='public-hostel-directory'),
    path(
        'public-hostels/photos/<int:photo_id>/',
        views.public_hostel_photo,
        name='public-hostel-photo',
    ),
    path(
        'public-hostels/<str:kind>/<slug:slug>/',
        views.public_hostel_detail,
        name='public-hostel-detail',
    ),
    path('managed-bookings/', views.create_owner_booking, name='managed-booking-create'),
    path('complaints/', views.submit_complaint, name='complaint-submit'),
    path('contact/', views.submit_contact_message, name='contact-submit'),
    path('newsletter/', views.subscribe_newsletter, name='newsletter-subscribe'),
    path('hostels/', views.hostel_list, name='hostel-list'),
    path('rooms/', views.room_list, name='room-list'),
    path('bookings/', views.create_booking, name='booking-create'),
    path('bookings/<int:booking_id>/', views.booking_detail, name='booking-detail'),
    path('bookings/<int:booking_id>/pay/', views.initiate_booking_payment, name='booking-payment'),
    path('bookings/<int:booking_id>/receipt/', views.booking_receipt, name='booking-receipt'),
    path(
        'students/managed-payments/<int:payment_id>/receipt/',
        views.owner_rent_payment_receipt,
        name='managed-payment-receipt',
    ),
    path(
        'students/managed-mpesa-payments/<int:payment_id>/receipt/',
        views.owner_mpesa_payment_receipt,
        name='managed-mpesa-payment-receipt',
    ),
    path(
        'students/managed-bookings/<int:booking_id>/receipt/',
        views.owner_booking_receipt,
        name='managed-booking-receipt',
    ),
    path('payments/mpesa/callback/', views.mpesa_callback, name='mpesa-callback'),
]
