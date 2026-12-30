from django.urls import path

from . import views

app_name = "delivery"

urlpatterns = [
    path("pool/", views.work_pool, name="work_pool"),
    path("claim/<int:mission_id>/", views.claim_mission, name="claim_mission"),
    path("claims/<int:claim_id>/", views.claim_detail, name="claim_detail"),
    path("claims/<int:claim_id>/pickup/", views.pick_up_claim, name="pick_up_claim"),
    path("claims/<int:claim_id>/complete/", views.complete_claim, name="complete_claim"),
    path("claims/<int:claim_id>/fail/", views.fail_claim, name="fail_claim"),
    path(
        "claims/<int:claim_id>/contact-attempt/",
        views.log_contact_attempt,
        name="log_contact_attempt",
    ),
    path("claims/<int:claim_id>/release/", views.release_claim, name="release_claim"),
    path("orders/<int:order_id>/tracking/", views.order_tracking, name="order_tracking"),
    path("orders/<int:order_id>/confirm-failure/", views.confirm_failure, name="confirm_failure"),
    path("orders/<int:order_id>/dispute/", views.dispute_failure, name="dispute_failure"),
    path("staff/failure-rates/", views.failure_rates, name="failure_rates"),
    path("staff/disputes/<int:failure_id>/decide/", views.decide_failure_dispute, name="decide_failure_dispute"),
    path("staff/overdue/", views.overdue_claims, name="overdue_claims"),
    path("staff/claims/<int:claim_id>/reassign/", views.reassign_claim, name="reassign_claim"),
    path("staff/blocked-orders/", views.blocked_orders, name="blocked_orders"),
]