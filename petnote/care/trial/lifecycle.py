"""Trial accounts: creation, recognition, limits, ending and cleanup.

A trial is an ordinary user with a ``TrialAccount`` row, no usable password and no
Google link. It owns only the rooms copied from the template or added during the
trial, never shares them, and is removed with all of its rooms when the person ends
the trial or after it expires. Cleanup runs from the existing scheduled request and
opportunistically when trials start or end, so it never relies on a running process.
"""
import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.utils import timezone

from care.models import (
    ActionReceipt,
    Activity,
    ActivityRevision,
    AuditEvent,
    AutomaticBulkEdit,
    AutomaticRecordRule,
    GoogleAccount,
    Invitation,
    Membership,
    NoticeDismissal,
    Room,
    Routine,
    RoutineItem,
    RoutineRun,
    RoutineVersion,
    TrialAccount,
)
from care.trial.clone import insert_copy, prepare_copy

logger = logging.getLogger(__name__)
PREFIX = "trial_"
LIFETIME = timedelta(hours=24)
# A repeated request from the same browser may rejoin its trial only while it is new.
REJOIN_WINDOW = timedelta(minutes=10)
# Measured at about 1.4 MB each on PostgreSQL including indexes; 60 trials stay near 85 MB.
MAX_ACTIVE = 60
FULL = "지금은 체험하는 분이 많아요. 잠시 후 다시 시도해 주세요."
LABEL_PREFIX = "Guest-"


class TrialUnavailable(Exception):
    """The trial cannot start now; the message is shown to the visitor."""


class RetryExpired(TrialUnavailable):
    """The browser must submit a new trial attempt."""


def trial_of(user):
    """The user's TrialAccount, or None. Costs a query only for ``trial_`` usernames."""
    if not getattr(user, "is_authenticated", False) or not user.username.startswith(PREFIX):
        return None
    if not hasattr(user, "_petnote_trial"):
        user._petnote_trial = TrialAccount.objects.filter(user_id=user.pk).first()
    return user._petnote_trial


def is_trial(user):
    return trial_of(user) is not None


def expired(trial, now=None):
    return trial.expires_at <= (now or timezone.now())


def request_key(token, browser_secret):
    """Bind a start request to the browser that sent it; the token alone never grants access."""
    try:
        token = str(uuid.UUID(str(token)))
    except ValueError:
        token = str(uuid.uuid4())
    if not browser_secret:
        token = str(uuid.uuid4())
    message = f"petnote-trial:{token}:{browser_secret}".encode()
    return hmac.new(settings.SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()


def active_count(now=None):
    return TrialAccount.objects.filter(expires_at__gt=now or timezone.now()).count()


def start(key, now=None):
    """Return a ready trial user; a retried request from the same browser returns the same user."""
    now = now or timezone.now()
    existing = TrialAccount.objects.select_related("user").filter(request_key=key).first()
    if existing is not None:
        return _rejoin(existing, now)
    purge_expired(limit=3, now=now)
    if active_count(now) >= MAX_ACTIVE:
        # The same browser may have claimed the final seat since our first read.
        existing = TrialAccount.objects.select_related("user").filter(request_key=key).first()
        if existing is not None:
            return _rejoin(existing, now)
        raise TrialUnavailable(FULL)
    label = f"{LABEL_PREFIX}{secrets.randbelow(900000) + 100000}"
    User = get_user_model()
    # Generate and shift static template values before holding a database writer.
    prepared = prepare_copy(label, now=now)
    try:
        with transaction.atomic():
            user = User(username=PREFIX + uuid.uuid4().hex[:24], first_name=label, date_joined=now)
            user.set_unusable_password()
            user.save()
            rooms = insert_copy(user, prepared)
            virtual = [str(pk) for pk in Membership.objects.filter(room__in=rooms, user__isnull=True).values_list("pk", flat=True)]
            TrialAccount.objects.create(user=user, label=label, request_key=key, created_at=now,
                                        expires_at=now + LIFETIME, virtual_members=virtual)
            # The initial check is only a fast exit. Another visitor may have
            # taken the last seat during the copy. SQLite serializes writers;
            # on PostgreSQL lock only the final admission check until commit.
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(hashtext('petnote'), hashtext('trial-capacity'))")
            if active_count(now) > MAX_ACTIVE:
                raise TrialUnavailable(FULL)
    except IntegrityError:
        # A concurrent retry from the same browser finished first.
        existing = TrialAccount.objects.select_related("user").filter(request_key=key).first()
        if existing is None:
            raise
        return _rejoin(existing, now)
    return user


def _rejoin(trial, now):
    if expired(trial, now) or now - trial.created_at > REJOIN_WINDOW:
        raise RetryExpired("체험을 다시 시작해 주세요.")
    return trial.user


def purge(trial):
    """Delete a trial account and every room it owns; refuses anything it cannot prove is a trial's."""
    user = trial.user
    if user.has_usable_password() or not user.username.startswith(PREFIX) or GoogleAccount.objects.filter(user=user).exists():
        logger.warning("Trial cleanup refused an account that is not a plain trial")
        return False
    with transaction.atomic():
        room_ids = list(Room.objects.filter(owner=user).values_list("pk", flat=True))
        members = Membership.objects.filter(room_id__in=room_ids)
        allowed = set(trial.virtual_members)
        strangers = members.exclude(user=user).exclude(user__isnull=True, pk__in=allowed)
        if strangers.exists() or Membership.objects.filter(user=user).exclude(room_id__in=room_ids).exists():
            # Trials cannot invite or join, so this needs a person to look at it.
            logger.warning("Trial cleanup skipped an account with members it did not create")
            return False
        member_ids = list(members.values_list("pk", flat=True))
        ActivityRevision.objects.filter(activity__room_id__in=room_ids).delete()
        AuditEvent.objects.filter(room_id__in=room_ids).delete()
        Invitation.objects.filter(room_id__in=room_ids).delete()
        AutomaticBulkEdit.objects.filter(room_id__in=room_ids).delete()
        AutomaticRecordRule.objects.filter(room_id__in=room_ids).delete()
        ActionReceipt.objects.filter(room_id__in=room_ids).delete()
        NoticeDismissal.objects.filter(member_id__in=member_ids).delete()
        RoutineRun.objects.filter(item__routine__room_id__in=room_ids).delete()
        Activity.objects.filter(room_id__in=room_ids).delete()
        RoutineVersion.objects.filter(routine__room_id__in=room_ids).delete()
        RoutineItem.objects.filter(routine__room_id__in=room_ids).delete()
        Routine.objects.filter(room_id__in=room_ids).delete()
        Membership.objects.filter(pk__in=member_ids).delete()
        Room.objects.filter(pk__in=room_ids).delete()
        # The TrialAccount row goes with the user.
        get_user_model().objects.filter(pk=user.pk).delete()
    return True


def finish(trial):
    """End access even if the initial attempt to remove the trial fails."""
    try:
        if purge(trial):
            return True
    except Exception:
        logger.exception("Could not remove trial data on exit")
    # A visitor can end a trial long before its original expiry. Keep the
    # existing ownership checks on retry, and never extend an expired trial.
    now = timezone.now()
    if not expired(trial, now):
        try:
            TrialAccount.objects.filter(pk=trial.pk, expires_at__gt=now).update(expires_at=now)
        except DatabaseError:
            logger.exception("Could not advance trial expiry for deferred cleanup")
    return False


def _cleanup_candidates(limit, now):
    keys = TrialAccount.objects.filter(expires_at__lte=now).values_list("pk", flat=True)
    oldest = list(keys.order_by("expires_at", "pk")[:limit])
    yield from oldest
    if oldest and len(oldest) == limit:
        # Only reached when the first batch was full but some trials could
        # not be removed. Sample beyond that prefix so even a long queue of
        # deferred trials cannot keep the same accounts out of every sweep.
        yield from keys.exclude(pk__in=oldest).order_by("?")[:2 * limit]


def purge_expired(limit=20, now=None):
    """Remove up to ``limit`` expired trials; returns how many were removed."""
    now = now or timezone.now()
    removed = 0
    for pk in _cleanup_candidates(limit, now):
        try:
            with transaction.atomic():
                query = TrialAccount.objects.select_related("user").filter(pk=pk, expires_at__lte=now)
                if connection.features.has_select_for_update_skip_locked:
                    # Another cleanup is already removing this one.
                    query = query.select_for_update(skip_locked=True, of=("self",))
                trial = query.first()
                deleted = trial is not None and purge(trial)
            if deleted:
                removed += 1
                if removed == limit:
                    break
        except Exception:
            logger.exception("Trial cleanup failed for one account")
    return removed
