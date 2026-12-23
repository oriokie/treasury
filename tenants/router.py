"""Sends the platform tables to the control database and keeps them out of
every church database, and keeps church tables out of the control database."""

CONTROL = "control"
APP = "tenants"


class ControlRouter:
    def db_for_read(self, model, **hints):
        return CONTROL if model._meta.app_label == APP else None

    db_for_write = db_for_read

    def allow_relation(self, obj1, obj2, **hints):
        a = obj1._meta.app_label == APP
        b = obj2._meta.app_label == APP
        return None if a == b else False

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        if db == CONTROL:
            return app_label == APP
        if app_label == APP:
            return False
        return None
