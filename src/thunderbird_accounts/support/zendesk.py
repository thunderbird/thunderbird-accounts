import mimetypes

import requests
from django.conf import settings
from django.utils.translation import gettext as _, gettext_noop

# Zendesk supplies the English form copy at runtime. Only translate known labels, never option values.
TICKET_FIELD_TEXT = {
    gettext_noop('Subject'),
    gettext_noop('How can we help?'),
    gettext_noop("Please provide details about your request or the issue you're experiencing."),
    gettext_noop('How urgent is this for you?'),
    gettext_noop('This helps us understand how quickly you need a response. We’ll always do our best to help.'),
    gettext_noop('It’s not urgent – I just have a question or suggestion.'),
    gettext_noop('I’d like help soon – It’s inconvenient, but I can still use Thunderbird Pro.'),
    gettext_noop('It’s pretty urgent – I’m blocked and really need help to keep working.'),
    gettext_noop('It’s critical – Something is broken and I can’t use Thunderbird Pro at all.'),
    gettext_noop('What service do you need help with?'),
    gettext_noop(
        'Select the service your question relates to so we can get you the right support as quickly as possible.'
    ),
}


def translate_ticket_text(text: str) -> str:
    return _(text) if text in TICKET_FIELD_TEXT else text


class ZendeskClient(object):
    """Client to connect to Zendesk API."""

    def __init__(self, **kwargs):
        """Initialize Zendesk API client."""
        self.email = settings.ZENDESK_USER_EMAIL
        self.token = settings.ZENDESK_API_TOKEN
        self.subdomain = settings.ZENDESK_SUBDOMAIN
        self.form_id = settings.ZENDESK_FORM_ID
        self.base_url = f'https://{self.subdomain}.zendesk.com/api/v2'

    def create_ticket(self, ticket_fields):
        """Create a ticket in Zendesk using the Requests API."""
        url = f'{self.base_url}/requests.json'
        comment = {
            'body': ticket_fields.get('description', ''),
        }

        # Add upload tokens if attachments are provided
        attachments = ticket_fields.get('attachments', [])
        if attachments:
            upload_tokens = []
            for attachment in attachments:
                token = attachment.get('token')
                if token:
                    upload_tokens.append(token)

            if upload_tokens:
                comment['uploads'] = upload_tokens

        payload = {
            'request': {
                'subject': ticket_fields.get('subject'),
                'comment': comment,
                'requester': {'name': ticket_fields.get('name'), 'email': ticket_fields.get('email')},
                'custom_fields': ticket_fields.get('custom_fields', []),
            }
        }

        response = requests.post(
            url,
            headers={'Content-Type': 'application/json'},
            # This needs to be the end user's email for the ticket to be tracked correctly
            # within Zendesk, NOT the ZENDESK_USER_EMAIL
            auth=(f'{ticket_fields.get("email")}/token', self.token),
            json=payload,
        )

        return response

    def update_ticket(self, ticket_id, ticket_fields):
        """Update a ticket in Zendesk using the Tickets API."""
        url = f'{self.base_url}/tickets/{ticket_id}'

        # For the full payload format, see:
        # https://developer.zendesk.com/api-reference/ticketing/tickets/tickets/#update-ticket
        payload = {'ticket': ticket_fields}

        # This request needs to be made on behalf of the agent (not the end user)
        # so any fields can be updated (including hidden fields)
        response = requests.put(
            url,
            headers={'Content-Type': 'application/json'},
            auth=(f'{settings.ZENDESK_USER_EMAIL}/token', settings.ZENDESK_API_TOKEN),
            json=payload,
        )

        return response

    def create_or_update_user(self, user_fields):
        """Create or update a Zendesk user (matched on external_id, then email) using the Users API.
        Ref https://developer.zendesk.com/api-reference/ticketing/users/users/#create-or-update-user"""
        url = f'{self.base_url}/users/create_or_update.json'

        response = requests.post(
            url,
            headers={'Content-Type': 'application/json'},
            auth=(f'{settings.ZENDESK_USER_EMAIL}/token', settings.ZENDESK_API_TOKEN),
            json={'user': user_fields},
        )

        return response

    def upload_file(self, uploaded_file):
        """Upload a file to Zendesk and return the upload token."""
        url = f'{self.base_url}/uploads.json'

        content_type = mimetypes.guess_type(uploaded_file.name)[0]
        if not content_type:
            content_type = 'application/binary'

        response = requests.post(
            url,
            auth=(f'{self.email}/token', self.token),
            headers={'Content-Type': content_type},
            data=uploaded_file.read(),
            params={'filename': uploaded_file.name},
        )

        if response.status_code == 201:
            data = response.json()
            upload_data = data.get('upload', {})
            upload_token = upload_data.get('token')

            # Get filename from the attachment data
            attachment = upload_data.get('attachment', {})
            filename = attachment.get('file_name', uploaded_file.name)

            return {'success': True, 'upload_token': upload_token, 'filename': filename}
        else:
            return {'success': False, 'error': _('Zendesk upload failed'), 'details': response.text}

    def get_ticket_fields(self):
        """Get ticket fields from the ZENDESK_FORM_ID through Zendesk API including fields."""
        url = f'{self.base_url}/ticket_forms/{self.form_id}?include=ticket_fields'

        response = requests.get(
            url, auth=(f'{self.email}/token', self.token), headers={'Content-Type': 'application/json'}
        )

        if response.status_code == 200:
            return {'success': True, 'data': response.json()}
        else:
            return {'success': False, 'error': _('Failed to fetch ticket fields'), 'details': response.text}
