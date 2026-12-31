"""Two-factor authentication flows: enrol, verify-at-login, manage, disable."""
from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.shortcuts import redirect, render
from django.views import View

from .models import TwoFactor

# session keys
PENDING_USER = "2fa_pending_user_id"     # set after password ok, before TOTP
VERIFIED = "2fa_verified"                 # set true once TOTP passed this session
ATTEMPTS = "2fa_attempts"                 # failed-code counter for this pending login
MAX_ATTEMPTS = 5
PENDING_HASH = "2fa_pending_auth_hash"
PENDING_SINCE = "2fa_pending_since"
PENDING_NEXT = "2fa_next"
PENDING_TTL_SECONDS = 10 * 60


def clear_pending_login(request):
    for key in (PENDING_USER, PENDING_HASH, PENDING_SINCE, PENDING_NEXT, ATTEMPTS):
        request.session.pop(key, None)


def begin_pending_login(request, user, next_url=None):
    """The second factor is valid only for this password check, for ten minutes."""
    from django.utils import timezone

    clear_pending_login(request)
    request.session[PENDING_USER] = user.pk
    request.session[PENDING_HASH] = user.get_session_auth_hash()
    request.session[PENDING_SINCE] = timezone.now().timestamp()
    request.session[VERIFIED] = False
    if next_url:
        request.session[PENDING_NEXT] = next_url


def _qr_data_uri(uri):
    """Render the otpauth URI as an inline QR data URI (no external request).

    Uses qrcode's pure-Python SVG factory so it works without Pillow; falls back
    to a PNG if Pillow happens to be installed."""
    if not uri:
        return None
    # 1) SVG path image — needs no Pillow, so it always works
    try:
        import io, base64
        import qrcode
        import qrcode.image.svg
        img = qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage)
        buf = io.BytesIO(); img.save(buf)
        return "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:
        pass
    # 2) PNG fallback (only if Pillow is available)
    try:
        import io, base64
        import qrcode
        img = qrcode.make(uri)
        buf = io.BytesIO(); img.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return None


def _email_configured():
    from django.conf import settings
    backend = getattr(settings, "EMAIL_BACKEND", "")
    if "locmem" in backend:
        return True  # Django's test mail outbox
    if "console" in backend:
        return settings.DEBUG  # only developer machines may show codes in stdout
    if "dummy" in backend:
        return False
    return bool(getattr(settings, "EMAIL_HOST", ""))


def _sms_configured():
    try:
        from core.models import SiteConfig
        c = SiteConfig.get()
        return bool(c.sms_enabled and c.sms_api_key and c.sms_partner_id
                    and c.sms_shortcode)
    except Exception:
        return False


@method_decorator(never_cache, name="dispatch")
@method_decorator(sensitive_post_parameters("token"), name="dispatch")
class TwoFactorSetupView(LoginRequiredMixin, View):
    template_name = "accounts/twofactor_setup.html"

    def _options(self):
        return {"sms_ok": _sms_configured(), "email_ok": _email_configured()}

    def _challenge(self, request, tf):
        return render(request, self.template_name, {
            "awaiting_code": True, "method": tf.method, "dest": tf.destination_masked,
            "tf": tf, "delivery_failed": not tf.otp_hash,
        })

    @transaction.atomic
    def get(self, request):
        tf, _ = TwoFactor.objects.select_for_update().get_or_create(user=request.user)
        if tf.confirmed:
            return render(request, "accounts/twofactor_manage.html",
                          {"tf": tf, "codes_remaining": len(tf.get_recovery_codes())})
        if tf.is_code_method:
            return self._challenge(request, tf)
        # default to the authenticator-app secret being ready
        if not tf.secret or not tf.secret_readable:
            import pyotp
            tf.set_secret(pyotp.random_base32())
            tf.last_totp_step = None
            tf.save(update_fields=["secret_enc", "last_totp_step"])
        uri = tf.provisioning_uri()
        ctx = {"secret": tf.secret, "qr": _qr_data_uri(uri), "uri": uri,
               "default_email": request.user.email or "", "tf": tf}
        ctx.update(self._options())
        return render(request, self.template_name, ctx)

    @transaction.atomic
    def post(self, request):
        tf, _ = TwoFactor.objects.select_for_update().get_or_create(user=request.user)
        # Confirmed factors are managed via the explicit management actions.
        # The enrollment POST must never overwrite the enrolled destination,
        # secret, method or recovery codes on a direct/form-forged request.
        action = request.POST.get("action", "confirm")
        if tf.confirmed:
            if action == "send_management" and tf.is_code_method:
                if tf.can_resend():
                    ok, dest = tf.send_code()
                    if ok:
                        messages.success(request, f"A confirmation code was sent to {dest}.")
                    else:
                        messages.error(request, f"Could not send a confirmation code. {dest}")
                else:
                    messages.info(request, "Please wait before requesting a new code.")
            return redirect("twofactor_setup")
        if action == "restart":
            if tf.is_code_method:
                # Discard any unfinished delivery when switching back to an app.
                # Keep the send timestamp so switching cannot reset the cooldown.
                tf.method = TwoFactor.Method.TOTP
                tf.phone = tf.delivery_email = tf.otp_hash = tf.secret_enc = ""
                tf.otp_expires_at = None
                tf.otp_attempts = 0
                tf.save(update_fields=["method", "phone", "delivery_email", "otp_hash",
                                       "secret_enc", "otp_expires_at", "otp_attempts"])
            return redirect("twofactor_setup")

        # 1) the user asked us to send a code to a phone / email
        if action in ("send_sms", "send_email"):
            if not tf.can_resend():
                messages.info(request, "Please wait a few seconds before requesting another code.")
                return self._challenge(request, tf) if tf.is_code_method else redirect("twofactor_setup")
            if action == "send_sms":
                if not _sms_configured():
                    messages.error(request, "SMS isn't configured on this server.")
                    return redirect("twofactor_setup")
                from members.models import normalize_phone
                phone = normalize_phone(request.POST.get("phone", "")) or ""
                if not phone:
                    messages.error(request, "Enter a valid phone number.")
                    return redirect("twofactor_setup")
                tf.method = TwoFactor.Method.SMS
                tf.phone = phone
            else:
                if not _email_configured():
                    messages.error(request, "Email isn't configured on this server.")
                    return redirect("twofactor_setup")
                email = (request.POST.get("email") or request.user.email or "").strip()
                from django.core.exceptions import ValidationError
                from django.core.validators import validate_email
                try:
                    validate_email(email)
                    if len(email) > TwoFactor._meta.get_field("delivery_email").max_length:
                        raise ValidationError("Email address is too long.")
                except ValidationError:
                    messages.error(request, "Enter a valid email address.")
                    return redirect("twofactor_setup")
                tf.method = TwoFactor.Method.EMAIL
                tf.delivery_email = email
            # A previous secret or delivery is unrelated to this new challenge.
            tf.secret_enc = tf.otp_hash = ""
            tf.otp_expires_at = None
            if tf.method == TwoFactor.Method.SMS:
                tf.delivery_email = ""
            else:
                tf.phone = ""
            tf.save(update_fields=["secret_enc", "method", "phone", "delivery_email",
                                   "otp_hash", "otp_expires_at"])
            ok, dest = tf.send_code()
            if ok:
                messages.success(request, f"We sent a code to {dest}. Enter it below.")
            else:
                messages.error(request, f"Couldn't send a code — {dest}.")
            return self._challenge(request, tf)

        if action != "confirm":
            return redirect("twofactor_setup")
        ok = tf.authenticate(request.POST.get("token", ""), enrolling=True)
        if ok:
            tf.confirmed = True
            tf.save(update_fields=["confirmed"])
            codes = tf.reset_recovery_codes()
            tf.save(update_fields=["recovery_codes"])
            request.session[VERIFIED] = True
            messages.success(request, "Two-factor authentication is now on.")
            return render(request, "accounts/twofactor_codes.html", {"codes": codes})
        if not tf.is_code_method and tf.otp_attempts >= tf.APP_ATTEMPTS:
            messages.error(request, "Too many attempts. Wait ten minutes before trying again.")
        elif tf.is_code_method and tf.otp_attempts >= 5:
            messages.error(request, "Request a new code to finish setup.")
        else:
            messages.error(request, "Enter a fresh code from your chosen method.")
        return redirect("twofactor_setup")


@method_decorator(login_not_required, name="dispatch")
@method_decorator(never_cache, name="dispatch")
@method_decorator(sensitive_post_parameters("token"), name="dispatch")
class TwoFactorVerifyView(View):
    # Runs DURING login — the password step has passed but the session is not yet
    # VERIFIED, so request.user is deliberately anonymous here. Exempt from the
    # global login-required gate (P1-1) so the second factor can be completed;
    # access is instead controlled by the PENDING_USER session token below.
    template_name = "accounts/twofactor_verify.html"

    def _pending_tf(self, request):
        uid = request.session.get(PENDING_USER)
        if not uid:
            return None, None
        from django.contrib.auth import get_user_model
        User = get_user_model()
        from django.utils import timezone
        from django.utils.crypto import constant_time_compare

        user = User.objects.filter(pk=uid, is_active=True).first()
        tf = getattr(user, "two_factor", None)
        profile = getattr(user, "profile", None)
        now = timezone.now().timestamp()
        since = request.session.get(PENDING_SINCE)
        auth_hash = request.session.get(PENDING_HASH, "")
        if (not user or not tf or not tf.confirmed
                or (profile and profile.locked)
                or not isinstance(since, (int, float))
                or not 0 <= now - since <= PENDING_TTL_SECONDS
                or not constant_time_compare(auth_hash, user.get_session_auth_hash())):
            clear_pending_login(request)
            return None, None
        return user, tf

    def get(self, request):
        user, tf = self._pending_tf(request)
        if not user:
            return redirect("login")
        ctx = {}
        # For SMS/email, send a code automatically on arrival (unless one was just
        # sent), so the user lands on a "code sent to ***" screen.
        if tf and tf.is_code_method:
            ctx["method"] = tf.method
            ctx["dest"] = tf.destination_masked
            if tf.can_resend(within_seconds=20):
                ok, dest = tf.send_code()
                ctx["sent"] = ok
                if not ok:
                    messages.error(request, f"Couldn't send your code — {dest}.")
            else:
                ctx["sent"] = bool(tf.otp_hash)
        return render(request, self.template_name, ctx)

    def post(self, request):
        user, tf = self._pending_tf(request)
        if not user:
            return redirect("login")
        from django.contrib.auth import login

        # resend a code (SMS/email)
        if request.POST.get("action") == "resend" and tf and tf.is_code_method:
            if tf.can_resend():
                ok, dest = tf.send_code()
                messages.success(request, f"A new code was sent to {dest}.") if ok \
                    else messages.error(request, f"Couldn't resend — {dest}.")
            else:
                messages.info(request, "Please wait a few seconds before requesting "
                                       "another code.")
            return render(request, self.template_name,
                          {"method": tf.method, "dest": tf.destination_masked,
                           "sent": bool(tf.otp_hash)})

        ok = tf.authenticate(request.POST.get("token", "")) if tf else False
        if ok:
            user.backend = "django.contrib.auth.backends.ModelBackend"
            nxt = request.session.get(PENDING_NEXT)
            clear_pending_login(request)
            login(request, user)
            request.session[VERIFIED] = True
            return redirect(nxt or "/")
        # Rate-limit code guesses: the password step is protected by django-axes,
        # but without this, a 6-digit TOTP (only 1,000,000 possibilities, often
        # accepted across a ±1 window) could otherwise be brute-forced with
        # unlimited attempts once someone reaches this screen. After a handful
        # of wrong codes, drop the pending login entirely and require the
        # password to be re-entered — which axes does rate-limit.
        attempts = request.session.get(ATTEMPTS, 0) + 1
        request.session[ATTEMPTS] = attempts
        if attempts >= MAX_ATTEMPTS:
            clear_pending_login(request)
            messages.error(request, "Too many incorrect codes. Please sign in again.")
            return redirect("login")
        if tf and tf.method == TwoFactor.Method.TOTP and tf.otp_attempts >= tf.APP_ATTEMPTS:
            if tf.otp_attempts >= tf.APP_ATTEMPTS + tf.RECOVERY_ATTEMPTS:
                clear_pending_login(request)
                messages.error(request, "Too many incorrect codes. Please wait ten minutes before signing in.")
                return redirect("login")
            messages.error(request, "Authenticator codes are temporarily paused. "
                           "Use a saved recovery code or wait ten minutes before signing in again.")
            return render(request, self.template_name, {"secret_lost": True})
        secret_lost = bool(tf and tf.method == TwoFactor.Method.TOTP
                           and not tf.secret_readable)
        messages.error(request, "Invalid code. You can use a recovery code if you "
                                "can't reach your usual method." +
                                (" (Your authenticator secret can't be read on this "
                                 "server — sign in with a recovery code, then re-enrol "
                                 "two-factor.)" if secret_lost else ""))
        ctx = {"secret_lost": secret_lost}
        if tf and tf.is_code_method:
            ctx.update({"method": tf.method, "dest": tf.destination_masked, "sent": bool(tf.otp_hash)})
        return render(request, self.template_name, ctx)


@method_decorator(never_cache, name="dispatch")
@method_decorator(sensitive_post_parameters("token"), name="dispatch")
class _ManageFactorView(LoginRequiredMixin, View):
    @transaction.atomic
    def post(self, request):
        tf = TwoFactor.objects.select_for_update().filter(user=request.user, confirmed=True).first()
        token = request.POST.get("token", "").strip()
        if not tf or not token or not tf.authenticate(token):
            messages.error(request, "Confirm this change with a fresh verification or recovery code.")
            return redirect("twofactor_setup")
        return self.change(request, tf)


class TwoFactorDisableView(_ManageFactorView):
    def change(self, request, tf):
        tf.delete()
        request.session.pop(VERIFIED, None)
        messages.success(request, "Two-factor authentication was turned off. "
                                  "If required by your role, set it up again to continue.")
        return redirect("twofactor_setup")


class TwoFactorRecoveryRegenView(_ManageFactorView):
    def change(self, request, tf):
        codes = tf.reset_recovery_codes()
        tf.save(update_fields=["recovery_codes"])
        return render(request, "accounts/twofactor_codes.html",
                      {"codes": codes, "regenerated": True})
