from django.apps import AppConfig


class ReportsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'reports'

    def ready(self):
        # Import engine-registered reports so they populate the report registry
        # at startup. Kept in ready() (not at module import) to avoid import
        # cycles with models during app loading.
        from . import engine_reports  # noqa: F401
        # Register the reusable component library and the component-demo report.
        from core.reporting import component_library  # noqa: F401
        from core.reporting import narrative_library  # noqa: F401
        from core.reporting import builder  # noqa: F401  (designer: build-your-own components)
        from . import component_demo  # noqa: F401
        from . import financial_statements  # noqa: F401
        from . import board_sections
        board_sections.register_components()
        from . import board_report  # noqa: F401
        from . import asset_reports  # noqa: F401
        from . import collection_reports  # noqa: F401
        from . import trust_reports  # noqa: F401
        from . import fund_reports  # noqa: F401
        from . import cash_bank_reports  # noqa: F401
        from . import budget_reports  # noqa: F401
        from . import loan_registry_reports  # noqa: F401
        from . import statement_reports  # noqa: F401
        from . import consistency_reports
        consistency_reports.register_report()
        # Intelligence-backed components + the comprehensive Treasurer's Report.
        from . import intelligence_components
        intelligence_components.register_components()
        from . import board_pack_components
        board_pack_components.register_components()
        from . import treasurer_report  # noqa: F401
        # A profile's "Report access" choice narrows which reports its people
        # may open; one check on the engine covers pages, exports and lists.
        from core.reporting.engine import add_access_check
        from .report_access import report_allowed
        add_access_check(report_allowed)
        # Settings -> Modules: a report of a switched-off module (Loans, Assets,
        # Budget, Benevolent...) is refused everywhere the engine is asked.
        from core.modules import report_allowed as module_report_allowed
        add_access_check(module_report_allowed)
        # Admin-designed report definitions are compiled and registered lazily on
        # first request (see EngineReportView), NOT at startup — this avoids a
        # database query during app initialisation while keeping designed reports
        # available at their URLs.
