"""Cache keys carry the church code, so one church never reads another's
cached figures. In single-church mode the key is Django's own, unchanged."""
from tenants import context


def make_key(key, key_prefix, version):
    code = context.current_code()
    if code:
        return f"church:{code}:{key_prefix}:{version}:{key}"
    return f"{key_prefix}:{version}:{key}"
