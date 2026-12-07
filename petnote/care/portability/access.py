from django.core.exceptions import ObjectDoesNotExist, PermissionDenied

from care import services
from care.services.accounts import lock_user


def lock_export_member(member):
    """Lock account then room, matching browsing consent and account closure."""
    if member.user_id is None:
        raise PermissionDenied
    try:
        lock_user(member.user)
    except ObjectDoesNotExist:
        raise PermissionDenied from None
    return services._lock_member(member)
