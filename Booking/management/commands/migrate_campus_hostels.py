from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from django.utils import timezone

from Booking.models import (
    Booking,
    CaretakerHostelAssignment,
    OwnerBed,
    OwnerBooking,
    OwnerBuilding,
    OwnerHostel,
    OwnerRoom,
    Room,
    UserProfile,
)
from Booking.views import HOSTELS


class Command(BaseCommand):
    help = 'Import the campus hostel catalog and inventory into the seeded owner account.'

    def handle(self, *args, **options):
        profile = UserProfile.objects.filter(
            role='hostel_owner',
            is_seeded_owner=True,
        ).select_related('user').first()
        if profile is None:
            raise CommandError('Provision the seeded hostel owner before importing campus hostels.')

        hostel_slugs = [hostel['slug'] for hostel in HOSTELS]
        missing_fees = set(hostel_slugs) - set(settings.HOSTEL_SEMESTER_FEES)
        if missing_fees:
            raise CommandError('Semester pricing is missing for one or more campus hostels.')

        rooms = list(
            Room.objects.filter(hostel_slug__in=hostel_slugs)
            .prefetch_related('beds')
            .order_by('hostel_slug', 'code')
        )
        if not rooms:
            raise CommandError('No legacy campus rooms were found to import.')
        if any(len(room.beds.all()) != room.capacity for room in rooms):
            raise CommandError('Campus room capacity does not match its saved bed inventory.')

        campus_bookings = list(
            Booking.objects.filter(hostel_slug__in=hostel_slugs)
            .select_related('user', 'room')
            .order_by('check_in', 'pk')
        )
        for booking in campus_bookings:
            if (
                booking.user_id is None
                or booking.room_id is None
                or booking.guests != 1
                or booking.room.hostel_slug != booking.hostel_slug
            ):
                raise CommandError(
                    'A campus booking is missing a student, matching room, or single-bed allocation; '
                    'no records were imported.'
                )

        payment_states = dict(
            Booking.objects.filter(pk__in=[booking.pk for booking in campus_bookings])
            .values_list('pk', 'payment__status')
        )
        room_count = bed_count = booking_count = 0
        now = timezone.now()

        try:
            with transaction.atomic():
                hostels_by_slug = {}
                for campus_hostel in HOSTELS:
                    slug = campus_hostel['slug']
                    semester_rent = Decimal(str(settings.HOSTEL_SEMESTER_FEES[slug]))
                    monthly_rent = (semester_rent / Decimal('4')).quantize(Decimal('0.01'))
                    hostel, _ = OwnerHostel.objects.get_or_create(
                        legacy_hostel_slug=slug,
                        defaults={
                            'owner': profile.user,
                            'name': campus_hostel['name'],
                            'slug': f'campus-{slug}',
                            'university': campus_hostel.get('university', ''),
                            'location': campus_hostel['location'],
                            'description': campus_hostel['description'],
                            'rent_amount': monthly_rent,
                            'monthly_rent': monthly_rent,
                            'payment_frequency': 'monthly',
                            'payment_timing': 'full_upfront',
                            'payment_terms': (
                                f'KES {semester_rent:,.0f} per four-month semester '
                                f'(KES {monthly_rent:,.2f} per month).'
                            ),
                            'status': 'approved',
                            'verified_at': now,
                        },
                    )
                    if hostel.owner_id != profile.user_id:
                        hostel.owner = profile.user
                        hostel.save(update_fields=('owner',))
                    hostels_by_slug[slug] = hostel

                for assignment in CaretakerHostelAssignment.objects.filter(
                    campus_hostel_slug__in=hostels_by_slug,
                ).select_related('caretaker'):
                    hostel = hostels_by_slug[assignment.campus_hostel_slug]
                    duplicate = CaretakerHostelAssignment.objects.filter(
                        caretaker=assignment.caretaker,
                        owner_hostel=hostel,
                    ).exclude(pk=assignment.pk).exists()
                    if duplicate:
                        assignment.delete()
                    else:
                        assignment.owner_hostel = hostel
                        assignment.campus_hostel_slug = None
                        assignment.save(update_fields=('owner_hostel', 'campus_hostel_slug'))

                buildings = {
                    slug: OwnerBuilding.objects.get_or_create(
                        hostel=hostel,
                        name='Main Building',
                    )[0]
                    for slug, hostel in hostels_by_slug.items()
                }
                rooms_by_legacy_id = {}
                beds_by_legacy_id = {}
                for room in rooms:
                    owner_room = OwnerRoom.objects.filter(legacy_room=room).first()
                    if owner_room is None:
                        owner_room, _ = OwnerRoom.objects.get_or_create(
                            building=buildings[room.hostel_slug],
                            code=room.code,
                            defaults={'legacy_room': room},
                        )
                        if owner_room.legacy_room_id not in (None, room.pk):
                            raise CommandError('A campus room is already linked to a different owner room.')
                        if owner_room.legacy_room_id is None:
                            owner_room.legacy_room = room
                            owner_room.save(update_fields=('legacy_room',))
                    if owner_room.building_id != buildings[room.hostel_slug].pk:
                        raise CommandError('A campus room is linked to the wrong owner hostel.')
                    rooms_by_legacy_id[room.pk] = owner_room
                    room_count += 1

                    for campus_bed in room.beds.all():
                        owner_bed = OwnerBed.objects.filter(legacy_bed=campus_bed).first()
                        if owner_bed is None:
                            owner_bed, _ = OwnerBed.objects.get_or_create(
                                room=owner_room,
                                code=campus_bed.code,
                                defaults={'legacy_bed': campus_bed},
                            )
                            if owner_bed.legacy_bed_id not in (None, campus_bed.pk):
                                raise CommandError('A campus bed is already linked to a different owner bed.')
                            if owner_bed.legacy_bed_id is None:
                                owner_bed.legacy_bed = campus_bed
                                owner_bed.save(update_fields=('legacy_bed',))
                        if owner_bed.room_id != owner_room.pk:
                            raise CommandError('A campus bed is linked to the wrong owner room.')
                        beds_by_legacy_id[campus_bed.pk] = owner_bed
                        bed_count += 1

                campus_bookings.sort(
                    key=lambda booking: (
                        booking.status == 'cancelled',
                        booking.check_in,
                        booking.pk,
                    )
                )
                for campus_booking in campus_bookings:
                    if OwnerBooking.objects.filter(legacy_booking=campus_booking).exists():
                        continue

                    payment_state = payment_states.get(campus_booking.pk)
                    hold_expires_at = None
                    if campus_booking.status == 'confirmed':
                        status = 'approved'
                    elif campus_booking.status == 'pending_payment':
                        hold_expires_at = campus_booking.created_at + timedelta(
                            minutes=settings.MPESA_PAYMENT_HOLD_MINUTES,
                        )
                        status = (
                            'pending'
                            if payment_state == 'pending' and hold_expires_at > now
                            else 'cancelled'
                        )
                    else:
                        status = 'cancelled'
                        hold_expires_at = None

                    owner_room = rooms_by_legacy_id[campus_booking.room_id]
                    candidate_beds = list(
                        OwnerBed.objects.filter(room=owner_room).order_by('code')
                    )
                    if campus_booking.bed_id:
                        linked_bed = beds_by_legacy_id.get(campus_booking.bed_id)
                        candidate_beds = (
                            [linked_bed] if linked_bed else candidate_beds
                        )
                    if status in ('approved', 'pending'):
                        candidate_beds = [
                            bed for bed in candidate_beds
                            if not OwnerBooking.objects.filter(
                                bed=bed,
                                check_in__lt=campus_booking.check_out,
                                check_out__gt=campus_booking.check_in,
                            ).filter(
                                status='approved'
                            ).exists()
                            and not OwnerBooking.objects.filter(
                                bed=bed,
                                status='pending',
                                hold_expires_at__gt=now,
                                check_in__lt=campus_booking.check_out,
                                check_out__gt=campus_booking.check_in,
                            ).exists()
                        ]
                    if not candidate_beds:
                        raise CommandError(
                            f'No available bed could be mapped for campus booking {campus_booking.pk}.'
                        )

                    hostel = hostels_by_slug[campus_booking.hostel_slug]
                    monthly_rent = hostel.monthly_rent or (
                        Decimal(str(settings.HOSTEL_SEMESTER_FEES[campus_booking.hostel_slug]))
                        / Decimal('4')
                    ).quantize(Decimal('0.01'))
                    rent_due = (
                        Decimal(campus_booking.amount_due)
                        if campus_booking.amount_due
                        else monthly_rent * campus_booking.accommodation_period_months
                    )
                    owner_booking = OwnerBooking.objects.create(
                        student=campus_booking.user,
                        bed=candidate_beds[0],
                        legacy_booking=campus_booking,
                        check_in=campus_booking.check_in,
                        check_out=campus_booking.check_out,
                        accommodation_period_months=campus_booking.accommodation_period_months,
                        emergency_contact_name=campus_booking.emergency_contact_name,
                        emergency_contact_phone=campus_booking.emergency_contact_phone,
                        special_requests=campus_booking.special_requests,
                        hold_expires_at=hold_expires_at,
                        rent_due_amount=rent_due,
                        deposit_due_amount=Decimal('0.00'),
                        initial_amount=rent_due,
                        status=status,
                        arrival_confirmed_at=campus_booking.arrival_confirmed_at,
                        arrival_confirmed_by=campus_booking.arrival_confirmed_by,
                        departure_recorded_at=campus_booking.departure_recorded_at,
                        departure_recorded_by=campus_booking.departure_recorded_by,
                    )
                    OwnerBooking.objects.filter(pk=owner_booking.pk).update(
                        created_at=campus_booking.created_at,
                        updated_at=campus_booking.created_at,
                    )
                    campus_booking.bed = candidate_beds[0].legacy_bed
                    legacy_status = {
                        'approved': 'confirmed',
                        'pending': 'pending_payment',
                        'cancelled': 'cancelled',
                    }[status]
                    campus_booking.status = legacy_status
                    campus_booking.save(update_fields=('bed', 'status'))
                    booking_count += 1
        except IntegrityError as error:
            raise CommandError(
                'Campus hostel inventory could not be imported because it conflicts with existing owner data.'
            ) from error

        booking_label = 'booking' if booking_count == 1 else 'bookings'
        self.stdout.write(self.style.SUCCESS(
            f'Campus import complete: {len(hostels_by_slug)} hostels, {room_count} rooms, '
            f'{bed_count} beds, and {booking_count} new {booking_label}.'
        ))
