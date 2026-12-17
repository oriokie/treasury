from django.urls import path
from . import views
from . import views_family
from giving.views_contrib import ContributionLinkSmsOneView, ContributionLinkSmsView

urlpatterns = [
    path("members/duplicates/merge-all/", views.BulkMergeView.as_view(), name="member_bulk_merge"),
    path("members/", views.MemberListView.as_view(), name="member_list"),
    path("members/new/", views.MemberCreateView.as_view(), name="member_create"),
    path("members/duplicates/", views.DuplicateReviewView.as_view(), name="member_duplicates"),
    path("members/bulk/", views.MemberBulkView.as_view(), name="member_bulk"),
    path("members/sms/", views.MemberSmsView.as_view(), name="member_sms"),
    path("members/contribution-link/sms/", ContributionLinkSmsView.as_view(),
         name="member_contrib_sms"),
    path("members/<int:pk>/contribution-link/sms/", ContributionLinkSmsOneView.as_view(),
         name="member_contrib_sms_one"),
    path("members/export/", views.MemberExportView.as_view(), name="member_export"),
    path("members/import/", views.MemberImportView.as_view(), name="member_import"),

    path("members/merge/", views.MergeMembersView.as_view(), name="member_merge"),
    path("members/duplicates/ignore/", views.IgnoreDuplicateView.as_view(),
         name="member_duplicate_ignore"),
    path("members/households/", views_family.HouseholdListView.as_view(), name="household_list"),
    path("members/households/<int:pk>/", views_family.HouseholdDetailView.as_view(),
         name="household_detail"),
    path("members/<int:pk>/household/", views_family.MemberHouseholdView.as_view(),
         name="member_household"),
    path("members/giving-summaries/", views_family.GivingSummaryView.as_view(),
         name="giving_summaries"),
    path("members/<int:pk>/", views.MemberDetailView.as_view(), name="member_detail"),
    path("members/<int:pk>/edit/", views.MemberUpdateView.as_view(), name="member_edit"),
    path("members/<int:pk>/phones/add/", views.MemberPhoneAddView.as_view(),
         name="member_phone_add"),
    path("members/<int:pk>/phones/<int:phone_id>/remove/",
         views.MemberPhoneRemoveView.as_view(), name="member_phone_remove"),
]
