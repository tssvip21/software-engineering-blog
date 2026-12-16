"""Authenticated entry point for the deployment's recurring record worker."""
import hmac
import logging

from django.conf import settings
from django.db import DatabaseError, InterfaceError
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from care.services.automatic_worker import run_cycle
from care.trial.lifecycle import purge_expired

logger = logging.getLogger(__name__)


@csrf_exempt
@require_POST
def automatic_records(request):
    secret = settings.AUTOMATIC_RECORD_CRON_SECRET
    if len(secret) < 32:
        return JsonResponse({"status": "unavailable"}, status=503)
    expected = ("Bearer " + secret).encode()
    supplied = request.headers.get("Authorization", "").encode()
    if not hmac.compare_digest(supplied, expected):
        return JsonResponse({"status": "forbidden"}, status=403)
    try:
        result = run_cycle(budget_seconds=40, max_days=31)
        # Expired trials are removed here too; failures are logged per account and retried next time.
        result["trials_removed"] = purge_expired(limit=20)
    except (DatabaseError, InterfaceError):
        # Never put credentials, payloads or database diagnostics in a response.
        logger.warning("Scheduled record cycle could not access the database")
        return JsonResponse({"status": "unavailable"}, status=503)
    return JsonResponse({"status": "retry" if result["errors"] else "ok", **result},
                        status=503 if result["errors"] else 200)
