"""Expose the operating entity's details to every template.

The company block appears on public pages (login, legal) so a visitor can see
who they are dealing with. Values come from settings so a re-brand or a change
of registered address never needs a template edit.

Deliberately absent: tax identifiers. A certificate's EIN (or any equivalent
national tax number) is not published on a marketing site — it is what identity
thieves and invoice fraud want first — so it is not a setting here.
"""

from django.conf import settings


def legal_identity(request):
    return {
        "legal_entity": settings.LEGAL_ENTITY_NAME,
        "legal_entity_type": getattr(settings, "LEGAL_ENTITY_TYPE", ""),
        "legal_registration_number": getattr(settings, "LEGAL_REGISTRATION_NUMBER", ""),
        "legal_jurisdiction": getattr(settings, "LEGAL_JURISDICTION", ""),
        "legal_address": getattr(settings, "LEGAL_ADDRESS", ""),
        "legal_contact_email": settings.LEGAL_CONTACT_EMAIL,
    }
