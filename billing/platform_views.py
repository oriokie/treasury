"""Payment callbacks from Safaricom, on the platform's own address."""
import hmac
import json
import logging

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from billing.models import BillingSettings

logger = logging.getLogger(__name__)


def health(request):
    from tenants.middleware import _platform_health
    return _platform_health()


@csrf_exempt
def payment_callback(request, token, kind):
    """Daraja posts here: ``validate`` and ``confirm`` for paybill payments,
    ``prompt`` for the result of a payment prompt. The token in the address
    is the platform's secret, so a post without it is refused."""
    if request.method != "POST":
        return JsonResponse({"error": "POST only"}, status=405)
    settings = BillingSettings.get()
    if not settings.callback_token or not hmac.compare_digest(
            token.encode(), settings.callback_token.encode()):
        logger.warning("Payment callback with a wrong token from %s",
                       request.META.get("REMOTE_ADDR"))
        return JsonResponse({"error": "not found"}, status=404)
    try:
        payload = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"ResultCode": 1, "ResultDesc": "Bad JSON"}, status=400)
    from billing.services import mpesa
    handlers = {"validate": mpesa.validate, "confirm": mpesa.confirm,
                "prompt": mpesa.prompt_result}
    handler = handlers.get(kind)
    if handler is None:
        return JsonResponse({"error": "not found"}, status=404)
    try:
        return JsonResponse(handler(payload))
    except Exception:  # noqa: BLE001
        logger.exception("Payment callback %s failed: %s", kind, payload)
        if kind == "validate":
            # never turn a payer away because of a fault on this side
            return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})
        # an error makes Safaricom send it again; a repeat is counted once
        return JsonResponse({"ResultCode": 1, "ResultDesc": "Try again"}, status=500)
