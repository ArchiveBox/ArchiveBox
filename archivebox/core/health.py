"""Collection-independent HTTP liveness."""

from django.conf import settings
from django.http import HttpResponse
from django.views import View


def is_liveness_request(scope):
    return (
        scope["type"] == "http"
        and scope["path"] == "/health/"
        and not scope.get("root_path")
        and scope["method"] in {"GET", "HEAD"}
        and not any(
            name == b"transfer-encoding" or (name == b"content-length" and value != b"0") for name, value in scope.get("headers", ())
        )
    )


class HealthCheckView(View):
    """
    A Django view that renders plain text "OK" for service discovery tools
    """

    def get(self, request):
        """
        Handle a GET request
        """
        response = HttpResponse("OK", content_type="text/plain", status=200)
        response["Access-Control-Allow-Origin"] = "*"
        response["Access-Control-Expose-Headers"] = "X-ArchiveBox-Health"
        response["X-ArchiveBox-Health"] = "OK"
        # A process that has not registered its collection can report
        # liveness, but cannot vouch for an alternate login address.
        if settings.ARCHIVEBOX_COLLECTION_ID:
            response["X-ArchiveBox-Collection"] = settings.ARCHIVEBOX_COLLECTION_ID
        response["Cache-Control"] = "no-store"
        return response
