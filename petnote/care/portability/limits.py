from django.conf import settings
from django.http import HttpResponse


def file_limit():
    # Hosted functions also cap the multipart request and response sizes.
    return (4 if getattr(settings, "ON_VERCEL", False) else 12) * 1024 * 1024


class RestoreUploadLimit:
    """Bound multipart input before Django's CSRF check consumes an upload."""
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method == "POST" and request.path_info == "/data/restore/":
            try:
                size = int(request.META.get("CONTENT_LENGTH") or "0")
            except (ValueError, TypeError):
                size = 0
            if not 0 < size <= file_limit() + 32 * 1024:
                response = HttpResponse("백업 파일 크기 한도를 확인해 주세요.", status=413,
                                        content_type="text/plain; charset=utf-8")
                response["Cache-Control"] = "no-store, private"
                return response
        return self.get_response(request)
