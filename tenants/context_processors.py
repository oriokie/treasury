def church(request):
    """The church being served, for the TRAINING banner (multi-church mode)."""
    from tenants.context import current
    ch = current()
    training = ch if ch is not None and ch.is_training else None
    out = {"CURRENT_CHURCH": ch, "TRAINING_CHURCH": training,
           "can_reset_training": False}
    if training is not None:
        from tenants.views import may_reset_training
        out["can_reset_training"] = may_reset_training(getattr(request, "user", None))
    return out
