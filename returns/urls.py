from django.urls import path

from . import views

app_name = "returns"

urlpatterns = [
    # customer
    path("", views.my_returns, name="my_returns"),
    path("file/<int:order_item_id>/", views.file_return, name="file_return"),
    path("<int:return_id>/", views.return_detail, name="return_detail"),
    path("<int:return_id>/cancel/", views.cancel_return, name="cancel_return"),
    path("<int:return_id>/appeal/", views.file_appeal, name="file_appeal"),
    path("<int:return_id>/waive/", views.waive_appeal, name="waive_appeal"),
    # platform staff
    path("appeals/", views.appeals, name="appeals"),
    path("appeals/<int:return_id>/decide/", views.decide_appeal, name="decide_appeal"),
    # store staff
    path("store/<int:store_id>/pool/", views.inspection_pool, name="inspection_pool"),
    path(
        "store/<int:store_id>/claim/<int:return_id>/",
        views.claim_return,
        name="claim_return",
    ),
    path("store/<int:store_id>/incoming/", views.incoming, name="incoming"),
    path("store/<int:store_id>/all/", views.store_returns, name="store_returns"),
    path("claims/<int:claim_id>/finish/", views.finish_inspection, name="finish_inspection"),
    path("claims/<int:claim_id>/release/", views.release_claim, name="release_claim"),
]
