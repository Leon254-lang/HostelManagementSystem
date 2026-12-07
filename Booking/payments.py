import base64
import re
from datetime import datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests
from django.conf import settings
from django.urls import reverse


class DarajaError(Exception):
    pass


def normalize_phone_number(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('Enter a Safaricom number such as 0712345678 or +254712345678.')

    phone = re.sub(r'[\s()-]', '', value.strip())
    match = re.fullmatch(r'(?:\+?254|0)([17]\d{8})', phone)
    if match is None:
        raise ValueError('Enter a valid Kenyan mobile number, such as 0712345678.')
    return f'254{match.group(1)}'


def _configuration():
    required_values = (
        settings.MPESA_CONSUMER_KEY,
        settings.MPESA_CONSUMER_SECRET,
        settings.MPESA_SHORTCODE,
        settings.MPESA_PASSKEY,
        settings.MPESA_CALLBACK_URL,
    )
    if not all(required_values):
        raise DarajaError('M-Pesa Daraja credentials and callback URL are required in the backend .env file.')
    if settings.MPESA_ENVIRONMENT not in ('sandbox', 'production'):
        raise DarajaError('MPESA_ENVIRONMENT must be either sandbox or production.')
    if not settings.MPESA_SHORTCODE.isdigit():
        raise DarajaError('MPESA_SHORTCODE must contain digits only.')

    callback = urlparse(settings.MPESA_CALLBACK_URL)
    callback_path = reverse('mpesa-callback').rstrip('/')
    if (
        callback.scheme != 'https'
        or not callback.netloc
        or callback.path.rstrip('/') != callback_path
    ):
        raise DarajaError(
            'MPESA_CALLBACK_URL must be a public HTTPS URL ending in '
            f'{callback_path}/.'
        )


def _access_token():
    _configuration()
    try:
        response = requests.get(
            f'{settings.MPESA_API_BASE_URL}/oauth/v1/generate',
            params={'grant_type': 'client_credentials'},
            auth=(settings.MPESA_CONSUMER_KEY, settings.MPESA_CONSUMER_SECRET),
            timeout=(5, 15),
        )
        response.raise_for_status()
        payload = response.json()
    except requests.RequestException as error:
        raise DarajaError('Could not connect to Safaricom M-Pesa. Please try again.') from error
    except ValueError as error:
        raise DarajaError('Safaricom returned an unreadable authentication response.') from error

    if not isinstance(payload, dict):
        raise DarajaError('Safaricom returned an invalid authentication response.')
    token = payload.get('access_token')
    if not isinstance(token, str) or not token:
        raise DarajaError('Safaricom did not return an M-Pesa access token.')
    return token


def initiate_stk_push(*, phone_number, amount, booking_id):
    token = _access_token()
    timestamp = datetime.now(ZoneInfo('Africa/Nairobi')).strftime('%Y%m%d%H%M%S')
    password = base64.b64encode(
        f'{settings.MPESA_SHORTCODE}{settings.MPESA_PASSKEY}{timestamp}'.encode()
    ).decode()
    payload = {
        'BusinessShortCode': settings.MPESA_SHORTCODE,
        'Password': password,
        'Timestamp': timestamp,
        'TransactionType': 'CustomerPayBillOnline',
        'Amount': amount,
        'PartyA': phone_number,
        'PartyB': settings.MPESA_SHORTCODE,
        'PhoneNumber': phone_number,
        'CallBackURL': settings.MPESA_CALLBACK_URL,
        'AccountReference': f'HOSTEL-{booking_id}',
        'TransactionDesc': f'Hostel booking {booking_id}',
    }

    try:
        response = requests.post(
            f'{settings.MPESA_API_BASE_URL}/mpesa/stkpush/v1/processrequest',
            json=payload,
            headers={'Authorization': f'Bearer {token}'},
            timeout=(5, 20),
        )
        response.raise_for_status()
        result = response.json()
    except requests.RequestException as error:
        raise DarajaError('Could not send the M-Pesa payment request. Please try again.') from error
    except ValueError as error:
        raise DarajaError('Safaricom returned an unreadable payment response.') from error

    if not isinstance(result, dict):
        raise DarajaError('Safaricom returned an invalid payment response.')
    if str(result.get('ResponseCode')) != '0':
        message = result.get('errorMessage') or result.get('ResponseDescription')
        raise DarajaError(
            message if isinstance(message, str) else 'Safaricom did not accept the payment request.'
        )

    checkout_request_id = result.get('CheckoutRequestID')
    merchant_request_id = result.get('MerchantRequestID')
    if not isinstance(checkout_request_id, str) or not checkout_request_id:
        raise DarajaError('Safaricom did not return a checkout request identifier.')
    return {
        'checkout_request_id': checkout_request_id,
        'merchant_request_id': merchant_request_id or '',
    }
