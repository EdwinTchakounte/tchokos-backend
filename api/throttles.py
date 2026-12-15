from rest_framework.throttling import AnonRateThrottle


class VerifyThrottle(AnonRateThrottle):
    scope = "verify"


class PublicFormThrottle(AnonRateThrottle):
    scope = "public_form"
