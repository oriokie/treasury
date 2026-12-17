from django.urls import path
from . import views
from . import views_dev_share as dev_share
from . import views_fund_leaders as leaders
from . import budget_proposals

urlpatterns = [
    path("dev/share/", dev_share.DevShareControlView.as_view(), name="dev_share_control"),
    path("dev/codes/<str:token>/", dev_share.DevCodesPublicView.as_view(),
         name="dev_codes_public"),
    path("dev/live/<str:token>/", dev_share.DevLivePublicView.as_view(),
         name="dev_live_public"),
    path("dev/live/<str:token>/poll/", dev_share.DevLivePollView.as_view(),
         name="dev_live_poll"),

    path("fund-leaders/", leaders.FundLeaderListView.as_view(), name="fund_leader_list"),
    path("fund-leaders/new/", leaders.FundLeaderCreateView.as_view(), name="fund_leader_create"),
    path("fund-leaders/send/", leaders.FundLeaderSendView.as_view(), name="fund_leader_send"),
    path("fund-leaders/<int:pk>/edit/", leaders.FundLeaderUpdateView.as_view(),
         name="fund_leader_edit"),
    path("fund-leaders/<int:pk>/delete/", leaders.FundLeaderDeleteView.as_view(),
         name="fund_leader_delete"),
    path("fund-leaders/<int:pk>/send/", leaders.FundLeaderSendOneView.as_view(),
         name="fund_leader_send_one"),
    path("departments/", views.DepartmentListView.as_view(), name="department_list"),
    path("departments/new/", views.DepartmentCreateView.as_view(), name="department_create"),
    path("departments/<int:pk>/edit/", views.DepartmentUpdateView.as_view(), name="department_edit"),
    path("departments/<int:pk>/consolidate/", views.ConsolidateView.as_view(), name="department_consolidate"),
    path("departments/<int:pk>/close/", views.CloseAccountView.as_view(), name="department_close"),
    path("departments/<int:pk>/archive/", views.ArchiveAccountView.as_view(), name="department_archive"),
    path("departments/<int:pk>/reopen/", views.ReopenAccountView.as_view(), name="department_reopen"),
    path("departments/historical/", views.HistoricalAccountsView.as_view(), name="historical_accounts"),
    path("dev-groups/new/", views.DevGroupCreateView.as_view(), name="dev_group_create"),
    path("dev-groups/<int:pk>/edit/", views.DevGroupUpdateView.as_view(), name="dev_group_edit"),
    path("dev-groups/<int:pk>/delete/", views.DevGroupDeleteView.as_view(), name="dev_group_delete"),
    path("dev-groups/sms/", views.DevGroupSmsView.as_view(), name="dev_group_sms"),
    path("dev-groups/<int:pk>/sms/", views.DevGroupSmsView.as_view(), name="dev_group_sms_one"),
    path("budget/", views.BudgetView.as_view(), name="budget"),
    path("budget/proposals/", budget_proposals.BudgetProposalListView.as_view(),
         name="budget_proposal_list"),
    path("budget/proposals/<int:pk>/", budget_proposals.BudgetProposalDetailView.as_view(),
         name="budget_proposal_detail"),
    path("budget/proposals/<int:pk>/act/", budget_proposals.BudgetProposalActionView.as_view(),
         name="budget_proposal_act"),
    path("funds/bulk-import/", views.BulkFundImportView.as_view(), name="bulk_fund_import"),
    path("funds/structure-import/", views.FundStructureImportView.as_view(), name="fund_structure_import"),
    path("budget/template/", views.BudgetTemplateDownloadView.as_view(), name="budget_template_download"),
    path("budget/<int:pk>/lines/", views.BudgetLinesView.as_view(), name="budget_lines"),
]
