# Treasury audit — Phase 2: security and tenant isolation

Scope: code review of sign-in, password recovery, account controls, security
configuration, uploads and installed packages at the v3.67.1 baseline. All
changes are proposed for review only; no production system was accessed.

## Fixed in this phase

- Enforced the second-factor gate on factor management endpoints, including
  password-only sessions from alternate authentication paths. A pending
  second factor now expires, is tied to the checked password, rechecks account
  eligibility, and is cleared on a different successful login. A confirmed
  factor cannot be overwritten by the enrollment form.
- Made delivered OTP attempts and consumption conditional on the current
  database row; recovery-code consumption cannot resurrect or reuse another
  request's consumed code. Newly generated/updated recovery lists use the
  app's encryption configuration. Delivered codes are keyed rather than
  bare low-entropy hashes. This invalidates outstanding delivered 2FA codes
  at deployment; request a fresh one.
- Throttled enrollment resends, validated its email destination and prevented
  issuing email codes through the production console mail backend.
- Made the SMS and email password-reset request share one durable account
  issuance budget. The username selects exactly one account even when more
  than one uses the same email. Reset requests and incorrect-code screens
  respond the same for absent, limited or existing accounts; a completed SMS
  code is claimed atomically when the password is changed.
- Preserved delivery outcomes without writing verification codes or provider
  echoes into SMS logs. HTTP failure statuses are no longer recorded as sent.
- Enforced tenant storage isolation, including the legacy church hosted at the
  media root, out-of-directory symlinks, and the development media-serving URL.
  Portal-only, suspended and unverified sessions no longer have an exception
  for raw media paths.
- Preserved singleton security configuration and removed shadowed permission
  helpers without changing their effective role/right behavior.
- Mocked the external SMS adapter in authentication/reset test fixtures.

## Dependency scan and updates

The initial direct-pin `pip-audit` scan identified 128 advisory matches in
four packages (the source listed one certifi advisory twice). These pins have
been upgraded to fixed releases, still on Django's 5.2 line:

| Package | Before | After |
| --- | --- | --- |
| Django | 5.2.17 | 5.2.20 |
| cryptography | 48.0.0 | 50.0.0 |
| certifi | 2026.5.20 | 2026.10.18 |
| pypdf | 5.1.0 | 7.2.0 |

Installation and `pip check` passed. Rescanning the installed environment
(including transitive packages) reported no matches in the upgraded packages.
One residual advisory remains: Pillow 13.0.0, CVE-2026-137940, for which the
scan reported no fixed version. No application reference to Pillow ImageMath
(the affected API) was found. Track its upstream remediation and retest when
a suitable release is available.

## Verification and deployment notes

- New security and storage regression tests passed with the migrated SQLite
  schema and normal password hashing.
- Broader targeted authentication, password reset, SMS, portal claim, upload,
  report/PDF and backup crypto/licence-signature checks passed with the
  upgraded dependency set, in a fast test database and with outbound network
  disabled. No external delivery or live account was used as a test.
- Django system and migration checks passed; this phase does not require a
  schema migration. The full project CI and representative production-engine
  checks remain release gates.

## Parked: operator/policy follow-up

- The trust model for uploading raw database backups through the web requires
  an operator decision. Treat a database dump as executable, trusted input;
  ordinary tenant users should not be able to invoke database client
  interpreters on arbitrary uploads. The recommended design is privileged
  offline/isolated restoration or authenticated server-generated backups with
  a confined worker. This phase does not silently disable the existing
  documented restore workflow.
- Verify and rotate any previously reported exposed credentials and decide
  repository-history remediation with the owner. Historical exposure was
  documented in the existing recommendations; validity and rotation were not
  confirmed. This audit did not retrieve or disclose historical secret values.
- Existing legacy plaintext recovery lists remain readable for compatibility and
  are protected on regeneration/consumption. Regenerate them and confirm a
  dedicated, stable encryption key is configured. Legacy SMS records/backups
  may already contain expired codes; retention/cleanup needs an operator
  decision.
- The reset flow removes deterministic response differences, not physical
  timing differences from network delivery. Additional protections (a durable
  multi-session TOTP guessing budget, per-object production media authorization,
  deployment-level proxy/cache/upload isolation) warrant separate validation in
  a safe staging environment. None was tested against live infrastructure.
