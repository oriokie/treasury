from django.urls import path

from billing import views

urlpatterns = [
    path("settings/plan/invoices/<int:pk>/pdf/", views.InvoicePdfView.as_view(),
         name="billing_invoice_pdf"),
    path("settings/plan/invoices/<int:pk>/pay/", views.PayNowView.as_view(),
         name="billing_pay_now"),
    path("settings/plan/credit-notes/<int:pk>/pdf/", views.CreditNotePdfView.as_view(),
         name="billing_credit_note_pdf"),
    path("settings/plan/receipts/<int:pk>/pdf/", views.ReceiptPdfView.as_view(),
         name="billing_receipt_pdf"),
]
