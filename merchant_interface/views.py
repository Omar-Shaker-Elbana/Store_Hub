from decimal import Decimal

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Prefetch, Q, Sum
from django.shortcuts import redirect, render
from django.utils import timezone

from allauth.account.models import EmailAddress
from notifications.models import Notification
from products.models import Product, Product_Image
from users.models import Profile

from .forms import (MembershipForm, MembershipInvitationForm, StoreForm,
                    SuggestNicheForm)
from .models import (Membership, MembershipChangeRequest, MembershipInvitation,
                     Promotion, Store)

User = get_user_model()


class _ChangeAcceptanceError(Exception):
    """
    Raised inside the change-request acceptance transaction to abort and
    roll back cleanly, with a user-facing message.
    """


def _invitation_email_verified(user, email):
    """Only a verified address may see or accept an invitation."""
    if not email:
        return False
    return EmailAddress.objects.filter(user=user, email__iexact=email, verified=True).exists()


def _notify_store_owners(store, message, *, sender=None, exclude=None):
    """Notify every owner of a store about a staffing or pay change."""
    recipients = User.objects.filter(
        membership__store=store, membership__role="owner", membership__is_active=True
    )
    if sender is not None:
        sender_id = sender.pk if hasattr(sender, "pk") else sender
        recipients = recipients.exclude(pk=sender_id)
    if exclude is not None:
        exclude_id = exclude.pk if hasattr(exclude, "pk") else exclude
        recipients = recipients.exclude(pk=exclude_id)
    for owner in recipients.distinct():
        Notification.objects.create(recipient=owner, sender=sender, message=message)


def _create_membership_change_request(request, user_membership, membership, form):
    """
    Shared logic for proposing a membership change, used by edit_membership.
    Returns True if a change request was created (success message already
    added), False otherwise (error message already added).
    """
    new_role = form.cleaned_data["role"]
    if new_role == "owner" and user_membership.role != "owner":
        messages.error(request, "Only an owner can promote someone to owner.")
        return False

    if (
        membership.role == "owner"
        and new_role != "owner"
        and Membership.objects.filter(store=membership.store, role="owner", is_active=True).count() <= 1
    ):
        messages.error(request, "This store must have at least one owner.")
        return False

    if MembershipChangeRequest.objects.filter(
        membership=membership, status="pending"
    ).exists():
        messages.error(
            request,
            "There is already a pending change request for this membership.",
        )
        return False

    needs_owner_approval = user_membership.role == "manager"
    MembershipChangeRequest.objects.create(
        membership=membership,
        requested_by=request.user,
        new_role=new_role,
        new_wage_type=form.cleaned_data["wage_type"],
        new_wage=form.cleaned_data["wage"],
        requires_owner_approval=needs_owner_approval,
        owner_approved=not needs_owner_approval,
    )
    Notification.objects.create(
        recipient=membership.user,
        sender=request.user,
        message=(
            f"{request.user} proposed changes to your membership at "
            f"{membership.store.name}. Review and respond."
            + (" An owner must approve this first." if needs_owner_approval else "")
        ),
    )
    _notify_store_owners(
        membership.store,
        (
            f"{request.user} proposed a {new_role} / "
            f"{form.cleaned_data['wage_type']} {form.cleaned_data['wage']} change "
            f"for {membership.user} at {membership.store.name}. "
            + ("Owner approval is required." if needs_owner_approval else "")
        ),
        sender=request.user,
    )
    messages.success(
        request,
        "Change request sent for owner approval!"
        if needs_owner_approval
        else "Change request sent for approval!",
    )
    return True


def show_store(request, store_id):
    store = Store.objects.filter(id=store_id).select_related("niche").first()
    if not store:
        messages.error(request, "Store not found.")
        return redirect("create_store")

    if not store.enabled:
        is_member = (
            request.user.is_authenticated
            and Membership.objects.filter(user=request.user, store=store, is_active=True).exists()
        )
        if not is_member:
            messages.error(request, "This store is currently closed.")
            return redirect("home")

    # Shoppers can only open active products, so only list those. Images are
    # prefetched (primary first) so the cards don't cost one query each, and
    # the ordering is made total so "Load more" can't repeat or skip items.
    product_list = (
        Product.active.filter(store=store)
        .prefetch_related(
            Prefetch(
                "images",
                queryset=Product_Image.objects.order_by("-is_primary", "order", "id"),
            )
        )
        .order_by("-creation_date", "-id")
    )
    paginator = Paginator(product_list, 12)
    page_number = request.GET.get("page", 1)
    store_products = paginator.get_page(page_number)
    for product in store_products:
        product.cover = next(iter(product.images.all()), None)

    context = {
        "store": store,
        "store_products": store_products,
        "is_store_member": request.user.is_authenticated
        and Membership.objects.filter(user=request.user, store=store, is_active=True).exists(),
    }

    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return render(request, "merchant_interface/_product_cards.html", context)

    return render(request, "merchant_interface/show_store.html", context)


@login_required
def create_store(request):
    create_store_form = StoreForm(prefix="store", require_name=True)
    suggest_niche_form = SuggestNicheForm(prefix="niche")

    if request.method == "POST":
        if "suggest_niche_btn" in request.POST:
            suggest_niche_form = SuggestNicheForm(request.POST, prefix="niche")
            if suggest_niche_form.is_valid():
                suggested_niche = suggest_niche_form.save(commit=False)
                suggested_niche.suggested_by = request.user
                suggested_niche.save()
                messages.success(request, "Niche suggested successfully!")
                return redirect("create_store")
            else:
                messages.error(request, "Error suggesting niche. Please try again.")

        elif "create_store_btn" in request.POST:
            create_store_form = StoreForm(
                request.POST, request.FILES, prefix="store", require_name=True
            )
            if create_store_form.is_valid():
                with transaction.atomic():
                    store = create_store_form.save()
                    Membership.objects.create(
                        user=request.user,
                        store=store,
                        role="owner",
                        join_date=timezone.now().date(),
                        wage_type="percentage",
                        wage=100,
                    )
                messages.success(request, "Store created successfully!")
                return redirect("manage_store_invitations", store_id=store.id)
            else:
                messages.error(request, "Error creating store. Please try again.")

    context = {
        "create_store_form": create_store_form,
        "suggest_niche_form": suggest_niche_form,
    }
    return render(request, "merchant_interface/create_store.html", context)


@login_required
def manage_store_invitations(request, store_id):
    store = Store.objects.filter(id=store_id).first()
    if not store:
        messages.error(request, "Store not found.")
        return redirect("create_store")

    user_membership = Membership.objects.filter(user=request.user, store=store, is_active=True).first()
    if not user_membership:
        messages.error(request, "You do not have permission to view this store.")
        return redirect("create_store")

    can_manage = user_membership.role in ("owner", "manager")

    owners = Membership.objects.filter(store=store, role="owner", is_active=True)
    managers = Membership.objects.filter(store=store, role="manager", is_active=True)
    helpers = Membership.objects.filter(store=store, role="helper", is_active=True)
    pending_invitations = MembershipInvitation.objects.filter(
        store=store, status="pending"
    )

    if request.method == "POST":
        if not can_manage:
            messages.error(
                request, "You do not have permission to manage members of this store."
            )
            return redirect("manage_store_invitations", store_id=store.id)

        invitation_form = MembershipInvitationForm(
            request.POST, inviter_membership=user_membership
        )

        if "send_invitation_btn" in request.POST:
            if invitation_form.is_valid():
                if (
                    request.user.email
                    and invitation_form.cleaned_data["invitee_email"].lower()
                    == request.user.email.lower()
                ):
                    messages.error(request, "You cannot invite yourself.")
                    return redirect("manage_store_invitations", store_id=store.id)

                if (
                    invitation_form.cleaned_data["role"] == "owner"
                    and user_membership.role != "owner"
                ):
                    messages.error(
                        request, "Only an owner can invite someone as owner."
                    )
                    return redirect("manage_store_invitations", store_id=store.id)

                invitee_user = User.objects.filter(
                    email=invitation_form.cleaned_data["invitee_email"]
                ).first()

                if (
                    invitee_user
                    and Membership.objects.filter(
                        user=invitee_user, store=store, is_active=True
                    ).exists()
                ):
                    messages.error(
                        request, "This person is already a member of this store."
                    )
                    return redirect("manage_store_invitations", store_id=store.id)

                if MembershipInvitation.objects.filter(
                    store=store,
                    invitee_email=invitation_form.cleaned_data["invitee_email"],
                    status="pending",
                ).exists():
                    messages.error(
                        request, "An invitation is already pending for this email."
                    )
                    return redirect("manage_store_invitations", store_id=store.id)

                needs_owner_approval = user_membership.role == "manager"
                invitation = invitation_form.save(commit=False)
                invitation.inviter = request.user
                invitation.store = store
                invitation.invitee = None if needs_owner_approval else invitee_user
                invitation.requires_owner_approval = needs_owner_approval
                invitation.owner_approved = not needs_owner_approval
                invitation.save()
                if needs_owner_approval:
                    _notify_store_owners(
                        store,
                        (
                            f"{request.user} proposed inviting "
                            f"{invitation.invitee_email} as a {invitation.role} "
                            f"({invitation.wage_type} {invitation.wage}) at "
                            f"{store.name}. Owner approval is required before "
                            "the invitation is sent."
                        ),
                        sender=request.user,
                    )
                    messages.success(
                        request,
                        "Invitation sent to store owners for approval.",
                    )
                else:
                    if invitee_user:
                        Notification.objects.create(
                            recipient=invitee_user,
                            sender=request.user,
                            message=(
                                f"You have been invited to join {store.name} as a {invitation.role}. "
                                f"Accept with this one-time link: {invitation.accept_path()}"
                            ),
                        )
                    _notify_store_owners(
                        store,
                        f"{request.user} invited {invitation.invitee_email} as a "
                        f"{invitation.role} ({invitation.wage_type} {invitation.wage}) "
                        f"at {store.name}.",
                        sender=request.user,
                    )
                    messages.success(request, "Invitation sent successfully!")
                return redirect("manage_store_invitations", store_id=store.id)
            else:
                messages.error(request, "Error sending invitation. Please try again.")

        elif "approve_invitation_btn" in request.POST:
            if user_membership.role != "owner":
                messages.error(request, "Only an owner can approve manager invitations.")
                return redirect("manage_store_invitations", store_id=store.id)
            invitation = MembershipInvitation.objects.filter(
                id=request.POST.get("invitation_id"),
                store=store,
                status="pending",
                requires_owner_approval=True,
                owner_approved=False,
            ).select_related("inviter").first()
            if invitation:
                invitation.owner_approved = True
                invitee_user = User.objects.filter(
                    email__iexact=invitation.invitee_email
                ).first()
                invitation.invitee = invitee_user
                invitation.save()
                if invitee_user:
                    Notification.objects.create(
                        recipient=invitee_user,
                        sender=request.user,
                        message=(
                            f"You have been invited to join {store.name} as a {invitation.role}. "
                            f"Accept with this one-time link: {invitation.accept_path()}"
                        ),
                    )
                Notification.objects.create(
                    recipient=invitation.inviter,
                    sender=request.user,
                    message=(
                        f"{request.user} approved your invitation for "
                        f"{invitation.invitee_email} at {store.name}."
                    ),
                )
                _notify_store_owners(
                    store,
                    f"{request.user} approved the invitation for "
                    f"{invitation.invitee_email} as a {invitation.role} at {store.name}.",
                    sender=request.user,
                )
                messages.success(request, "Invitation approved and sent.")
            else:
                messages.error(request, "Pending manager invitation not found.")
            return redirect("manage_store_invitations", store_id=store.id)

        elif "approve_change_request_btn" in request.POST:
            if user_membership.role != "owner":
                messages.error(request, "Only an owner can approve manager pay changes.")
                return redirect("manage_store_invitations", store_id=store.id)
            change_request = MembershipChangeRequest.objects.filter(
                id=request.POST.get("change_request_id"),
                membership__store=store,
                membership__is_active=True,
                status="pending",
                requires_owner_approval=True,
                owner_approved=False,
            ).select_related("membership", "membership__user").first()
            if change_request:
                change_request.owner_approved = True
                change_request.save()
                Notification.objects.create(
                    recipient=change_request.membership.user,
                    sender=request.user,
                    message=(
                        f"{request.user} approved the membership change "
                        f"{change_request.requested_by} proposed for you at "
                        f"{store.name}. Review and respond."
                    ),
                )
                _notify_store_owners(
                    store,
                    f"{request.user} approved the {change_request.new_role} / "
                    f"{change_request.new_wage_type} {change_request.new_wage} "
                    f"change proposed by {change_request.requested_by} for "
                    f"{change_request.membership.user} at {store.name}.",
                    sender=request.user,
                )
                messages.success(request, "Change request approved.")
            else:
                messages.error(request, "Pending manager change request not found.")
            return redirect("manage_store_invitations", store_id=store.id)

        elif "cancel_invitation_btn" in request.POST:
            invitation_id = request.POST.get("invitation_id")
            invitation = MembershipInvitation.objects.filter(
                id=invitation_id, store=store, status="pending"
            ).first()
            if invitation:
                if user_membership.role != "owner" and invitation.inviter_id != request.user.id:
                    messages.error(request, "You can only cancel your own invitations.")
                    return redirect("manage_store_invitations", store_id=store.id)
                invitation.status = "rejected"
                invitation.save()
                _notify_store_owners(
                    store,
                    f"{request.user} canceled the invitation for "
                    f"{invitation.invitee_email} at {store.name}.",
                    sender=request.user,
                )
                messages.success(request, "Invitation canceled successfully!")
            else:
                messages.error(request, "Invitation not found.")
            return redirect("manage_store_invitations", store_id=store.id)

        else:
            messages.error(request, "Invalid request.")
            return redirect("manage_store_invitations", store_id=store.id)

    else:
        invitation_form = MembershipInvitationForm(inviter_membership=user_membership)

    context = {
        "store": store,
        "user_membership": user_membership,
        "invitation_form": invitation_form,
        "owners": owners,
        "managers": managers,
        "helpers": helpers,
        "pending_invitations": pending_invitations,
        "pending_owner_invitations": (
            MembershipInvitation.objects.filter(
                store=store,
                status="pending",
                requires_owner_approval=True,
                owner_approved=False,
            ).select_related("inviter")
            if user_membership.role == "owner"
            else MembershipInvitation.objects.none()
        ),
        "pending_owner_changes": (
            MembershipChangeRequest.objects.filter(
                membership__store=store,
                membership__is_active=True,
                status="pending",
                requires_owner_approval=True,
                owner_approved=False,
            ).select_related("membership", "membership__user", "requested_by")
            if user_membership.role == "owner"
            else MembershipChangeRequest.objects.none()
        ),
        "can_manage": can_manage,
    }

    return render(request, "merchant_interface/manage_members.html", context)


@login_required
def edit_store(request, store_id):
    store = Store.objects.filter(id=store_id).first()
    if not store:
        messages.error(request, "Store not found.")
        return redirect("create_store")

    user_membership = Membership.objects.filter(user=request.user, store=store, is_active=True).first()
    if not user_membership or user_membership.role != "owner":
        messages.error(request, "You do not have permission to edit this store.")
        return redirect("create_store")

    if request.method == "POST":
        store_status_action = request.POST.get("store_status_action")
        if store_status_action == "close":
            store.enabled = False
            store.save(update_fields=["enabled"])
            messages.success(request, f"{store.name or 'Your store'} has been closed.")
            return redirect("edit_store", store_id=store.id)

        if store_status_action == "reopen":
            store.enabled = True
            store.save(update_fields=["enabled"])
            messages.success(
                request, f"{store.name or 'Your store'} has been reopened."
            )
            return redirect("edit_store", store_id=store.id)

        form = StoreForm(request.POST, request.FILES, instance=store)
        if form.is_valid():
            form.save()
            messages.success(request, "Store updated successfully!")
            return redirect("manage_store_invitations", store_id=store.id)
        else:
            messages.error(request, "Error updating store. Please try again.")
    else:
        form = StoreForm(instance=store)

    context = {"form": form, "store": store}

    return render(request, "merchant_interface/edit_store.html", context)


@login_required
def all_my_stores(request):
    memberships = Membership.objects.filter(user=request.user, is_active=True).select_related(
        "store", "store__niche"
    )
    if not memberships:
        messages.error(request, "You are not a member of any stores.")
        return redirect("create_store")

    context = {"memberships": memberships}

    return render(request, "merchant_interface/all_my_stores.html", context)


@login_required
def edit_membership(request, membership_id):
    membership = (
        Membership.objects.filter(id=membership_id)
        .select_related("user", "store")
        .first()
    )
    if not membership:
        messages.error(request, "Membership not found.")
        return redirect("all_my_stores")

    user_membership = Membership.objects.filter(
        user=request.user, store=membership.store, is_active=True
    ).first()

    if not user_membership:
        messages.error(request, "You do not have permission to edit this membership.")
        return redirect("all_my_stores")

    if membership.user_id == request.user.id:
        messages.error(request, "You cannot edit your own membership.")
        return redirect("manage_store_invitations", store_id=membership.store.id)

    if user_membership.role == "owner":
        can_edit = True
    elif user_membership.role == "manager":
        can_edit = membership.role == "helper"
    else:
        can_edit = False

    if not can_edit:
        messages.error(request, "You do not have permission to edit this membership.")
        return redirect("manage_store_invitations", store_id=membership.store.id)

    can_remove = user_membership.role == "owner"

    other_owners_wage = (
        Membership.objects.filter(store=membership.store, role="owner", is_active=True)
        .exclude(pk=membership.pk)
        .aggregate(total=Sum("wage"))["total"]
        or 0
    )
    available_for_owner = 100 - other_owners_wage

    # How much of their own share the requester actually has to give —
    # raising another owner's percentage is funded from this, not the
    # blanket 100% total.
    requester_available_wage = (
        (user_membership.wage or 0) if user_membership.role == "owner" else 0
    )

    # Every OTHER owner's share (excluding both this member and the
    # requester) is the fixed floor. Whatever's left of the 100% can be
    # freely reallocated between this member and the requester.
    fixed_owners_wage = (
        Membership.objects.filter(store=membership.store, role="owner", is_active=True)
        .exclude(pk=membership.pk)
        .exclude(pk=user_membership.pk)
        .aggregate(total=Sum("wage"))["total"]
        or 0
    )
    max_target_wage = 100 - fixed_owners_wage

    # Placeholder for member analytics, to be added later

    def _restrict_role_choices(bound_form):
        # Managers can hand out manager/helper roles only — never owner.
        if user_membership.role == "manager":
            bound_form.fields["role"].choices = [
                choice for choice in Membership.ROLE_CHOICES if choice[0] != "owner"
            ]

    if request.method == "POST":
        form = MembershipForm(
            request.POST,
            target_membership=membership,
            requester_membership=user_membership,
        )
        _restrict_role_choices(form)
        if form.is_valid():
            _create_membership_change_request(
                request, user_membership, membership, form
            )
            return redirect("manage_store_invitations", store_id=membership.store.id)
        else:
            messages.error(request, "Error submitting changes. Please try again.")
    else:
        form = MembershipForm(
            instance=membership, requester_membership=user_membership
        )
        _restrict_role_choices(form)

    context = {
        "form": form,
        "membership": membership,
        "user_membership": user_membership,
        "can_remove": can_remove,
        "other_owners_wage": other_owners_wage,
        "available_for_owner": available_for_owner,
        "requester_available_wage": requester_available_wage,
        "max_target_wage": max_target_wage,
    }

    return render(request, "merchant_interface/edit_membership.html", context)


def _reassign_owner_share(store, departing_wage, *, exclude_id=None):
    """Spread a departing owner's profit percentage over the remaining owners.

    Uses cent-level largest-remainder allocation so the shares still total
    exactly 100.00% (not 99.99% or 100.01%) after any owner leaves.
    """
    departing_cents = int(Decimal(departing_wage or 0) * 100)
    if departing_cents <= 0:
        return
    owners = list(
        Membership.objects.select_for_update()
        .filter(store=store, role="owner", is_active=True)
        .exclude(pk=exclude_id)
        .order_by("pk")
    )
    if not owners:
        return

    existing_cents = sum(int(Decimal(o.wage or 0) * 100) for o in owners)
    allocations = {}
    if existing_cents > 0:
        pieces = []
        for owner in owners:
            exact = Decimal(departing_cents * int(Decimal(owner.wage or 0) * 100)) / Decimal(
                existing_cents
            )
            whole = int(exact)
            pieces.append((exact - whole, owner, whole))
        leftover = departing_cents - sum(piece[2] for piece in pieces)
        pieces.sort(key=lambda piece: (-piece[0], piece[1].pk))
        for index in range(leftover):
            remainder, owner, whole = pieces[index]
            pieces[index] = (remainder, owner, whole + 1)
        allocations = {owner.pk: whole for _, owner, whole in pieces}
    else:
        allocations = {owners[0].pk: departing_cents}

    for owner in owners:
        owner.wage = (owner.wage or Decimal("0.00")) + (
            Decimal(allocations[owner.pk]) / 100
        )
        owner.save(update_fields=["wage"])


@login_required
def remove_membership(request, membership_id):
    membership = (
        Membership.objects.filter(id=membership_id)
        .select_related("user", "store")
        .first()
    )
    if not membership or not membership.is_active:
        messages.error(request, "Membership not found.")
        return redirect("all_my_stores")

    store = membership.store
    is_self = membership.user_id == request.user.id
    user_membership = Membership.objects.filter(
        user=request.user, store=store, is_active=True
    ).first()

    if is_self:
        can_remove = True
    else:
        can_remove = user_membership is not None and user_membership.role == "owner"

    if not can_remove:
        messages.error(request, "You do not have permission to remove this membership.")
        if is_self:
            return redirect("all_my_stores")
        return redirect("manage_store_invitations", store_id=store.id)

    is_last_owner = (
        membership.role == "owner"
        and Membership.objects.filter(store=store, role="owner", is_active=True).count() <= 1
    )
    if is_last_owner:
        messages.error(
            request,
            "This store must have at least one owner. "
            "Promote another member to owner first.",
        )
        if is_self:
            return redirect("all_my_stores")
        return redirect("manage_store_invitations", store_id=store.id)

    # Majority rule: only an owner with >50% of the store can remove another
    # owner; a 1% founder-elected co-owner can never expel the 99% majority.
    if membership.role == "owner" and not is_self:
        if not user_membership or (user_membership.wage or Decimal("0")) <= Decimal("50"):
            messages.error(
                request,
                "Only an owner holding more than 50% of this store can remove "
                "another owner. Agree on a share transfer instead.",
            )
            return redirect("manage_store_invitations", store_id=store.id)

    if request.method != "POST":
        messages.error(request, "Invalid request.")
        return redirect("all_my_stores")

    member_name = str(membership.user)
    store_name = store.name
    removed_user = membership.user
    with transaction.atomic():
        locked = Membership.objects.select_for_update().filter(pk=membership.pk).first()
        if not locked:
            messages.error(request, "Membership not found.")
            return redirect("all_my_stores")
        if locked.role == "owner":
            _reassign_owner_share(store, locked.wage, exclude_id=locked.pk)
        # Deactivate rather than delete so claims/payroll history and commission
        # records remain intact (FKs point at memberships). Access is removed
        # immediately because active checks require is_active=True.
        locked.is_active = False
        locked.end_date = timezone.now().date()
        locked.save(update_fields=["is_active", "end_date"])
        MembershipInvitation.objects.filter(
            store=store, inviter=locked.user, status="pending"
        ).update(status="rejected")
        MembershipChangeRequest.objects.filter(
            Q(membership=locked) | Q(membership__store=store, requested_by=locked.user),
            status="pending",
        ).update(status="rejected")

    if is_self:
        _notify_store_owners(
            store,
            f"{member_name} left {store_name}. Their owner share was reassigned.",
            sender=request.user,
        )
        messages.success(request, f"You have left {store_name}.")
        return redirect("all_my_stores")

    Notification.objects.create(
        recipient=removed_user,
        sender=request.user,
        message=f"You have been removed from {store_name}.",
    )
    _notify_store_owners(
        store,
        f"{request.user} removed {member_name} from {store_name}.",
        sender=request.user,
        exclude=removed_user.id,
    )
    messages.success(request, f"{member_name} has been removed from {store_name}.")
    return redirect("manage_store_invitations", store_id=store.id)


@login_required
def my_job_invitations(request):
    verified_emails = list(
        EmailAddress.objects.filter(user=request.user, verified=True).values_list(
            "email", flat=True
        )
    )
    email_query = Q()
    for email in verified_emails:
        email_query |= Q(invitee_email__iexact=email)

    base_received = MembershipInvitation.objects.filter(status="pending").exclude(
        requires_owner_approval=True, owner_approved=False
    )
    received_invitations = base_received.filter(
        Q(invitee=request.user) | (email_query if verified_emails else Q(pk__in=[])),
        expires_at__gt=timezone.now(),
    ).select_related("store", "inviter")
    sent_invitations = MembershipInvitation.objects.filter(
        inviter=request.user, status="pending"
    ).select_related("store")
    change_requests = MembershipChangeRequest.objects.filter(
        membership__user=request.user, membership__is_active=True, status="pending"
    ).exclude(requires_owner_approval=True, owner_approved=False).select_related(
        "membership__store", "requested_by"
    )

    context = {
        "received_invitations": received_invitations,
        "sent_invitations": sent_invitations,
        "change_requests": change_requests,
    }

    if request.method == "POST":
        item_type = request.POST.get("item_type")
        action = request.POST.get("action")

        if item_type == "invitation":
            invitation_id = request.POST.get("invitation_id")
            invitation = base_received.filter(
                Q(invitee=request.user) | (email_query if verified_emails else Q(pk__in=[])),
                id=invitation_id,
                expires_at__gt=timezone.now(),
            ).first()
            if not invitation:
                messages.error(request, "Invitation not found.")
                return redirect("my_job_invitations")

            if action == "accept":
                if invitation.is_expired:
                    messages.error(request, "This invitation has expired.")
                    return redirect("my_job_invitations")
                if not _invitation_email_verified(request.user, invitation.invitee_email):
                    messages.error(
                        request,
                        "Verify the invited email address before accepting this invitation.",
                    )
                    return redirect("my_job_invitations")
                if Membership.objects.filter(
                    user=request.user, store=invitation.store, is_active=True
                ).exists():
                    messages.error(request, "You are already a member of this store.")
                    return redirect("my_job_invitations")
                if not invitation.store.enabled:
                    messages.error(
                        request,
                        f"{invitation.store.name} is currently closed and "
                        "not accepting new members.",
                    )
                    return redirect("my_job_invitations")

                if invitation.role == "owner":
                    with transaction.atomic():
                        # select_for_update locks this row until commit, so a
                        # second concurrent acceptance blocks here and then
                        # re-reads the already-updated wage below, instead of
                        # both acceptances reading the same stale value.
                        inviter_membership = (
                            Membership.objects.select_for_update()
                            .filter(user=invitation.inviter, store=invitation.store, role="owner", is_active=True)
                            .first()
                        )
                        available = (
                            (inviter_membership.wage or 0) if inviter_membership else 0
                        )
                        if not inviter_membership or invitation.wage > available:
                            messages.error(
                                request,
                                f"{invitation.inviter} no longer owns enough profit "
                                "share to honor this invitation.",
                            )
                            return redirect("my_job_invitations")

                        inviter_membership.wage = available - invitation.wage
                        if inviter_membership.wage <= 0:
                            inviter_membership.wage = 0
                            inviter_membership.role = "manager"
                        inviter_membership.save()
                        Membership.objects.create(
                            user=request.user,
                            store=invitation.store,
                            role=invitation.role,
                            wage_type=invitation.wage_type,
                            wage=invitation.wage,
                            join_date=timezone.now().date(),
                        )
                else:
                    Membership.objects.create(
                        user=request.user,
                        store=invitation.store,
                        role=invitation.role,
                        wage_type=invitation.wage_type,
                        wage=invitation.wage,
                        join_date=timezone.now().date(),
                    )

                invitation.status = "accepted"
                _notify_store_owners(
                    invitation.store,
                    f"{request.user} accepted an invitation to join "
                    f"{invitation.store.name} as a {invitation.role} "
                    f"({invitation.wage_type} {invitation.wage}).",
                    sender=request.user,
                )
                Notification.objects.create(
                    recipient=invitation.inviter,
                    sender=request.user,
                    message=(
                        f"{request.user} accepted your invitation to join "
                        f"{invitation.store.name}."
                    ),
                )
                messages.success(request, "Invitation accepted successfully!")
            elif action == "decline":
                invitation.status = "rejected"
                _notify_store_owners(
                    invitation.store,
                    f"{request.user} declined an invitation to join "
                    f"{invitation.store.name} as a {invitation.role}.",
                    sender=request.user,
                )
                Notification.objects.create(
                    recipient=invitation.inviter,
                    sender=request.user,
                    message=(
                        f"{request.user} declined your invitation to join "
                        f"{invitation.store.name}."
                    ),
                )
                messages.success(request, "Invitation declined successfully!")
            else:
                messages.error(request, "Invalid action.")
                return redirect("my_job_invitations")

            invitation.save()

        elif item_type == "change_request":
            change_request_id = request.POST.get("change_request_id")
            change_request = (
                MembershipChangeRequest.objects.filter(
                    id=change_request_id,
                    membership__user=request.user,
                    membership__is_active=True,
                    status="pending",
                )
                .exclude(requires_owner_approval=True, owner_approved=False)
                .select_related("membership")
                .first()
            )
            if not change_request:
                messages.error(request, "Change request not found.")
                return redirect("my_job_invitations")

            if action == "accept":
                transferred_wage = None
                transfer_direction = None  # "to_requester" or "from_requester"
                try:
                    with transaction.atomic():
                        membership = (
                            Membership.objects.select_for_update()
                            .select_related("store")
                            .get(pk=change_request.membership_id)
                        )
                        old_role = membership.role
                        old_wage_type = membership.wage_type
                        old_wage = membership.wage

                        new_role = change_request.new_role
                        new_wage_type = change_request.new_wage_type
                        new_wage = change_request.new_wage

                        old_owner_wage = (old_wage or 0) if old_role == "owner" else 0
                        new_owner_wage = (new_wage or 0) if new_role == "owner" else 0
                        wage_delta = new_owner_wage - old_owner_wage

                        # Any change to how much profit share this member
                        # holds as an owner — promotion into ownership, a
                        # raise, a cut, or a full demotion — is funded by,
                        # or returned to, whoever proposed the change. It's
                        # never created or destroyed out of nowhere.
                        if wage_delta != 0 and (
                            old_role == "owner" or new_role == "owner"
                        ):
                            requester_membership = (
                                Membership.objects.select_for_update()
                                .filter(
                                    user=change_request.requested_by,
                                    store=membership.store,
                                    role="owner",
                                    is_active=True,
                                )
                                .exclude(pk=membership.pk)
                                .first()
                            )
                            if not requester_membership:
                                raise _ChangeAcceptanceError(
                                    f"{change_request.requested_by} is no "
                                    "longer an owner of this store, so this "
                                    "change can't be applied."
                                )

                            if wage_delta > 0:
                                # Member's share is going UP — funded from
                                # the requester's own share.
                                available = requester_membership.wage or 0
                                if wage_delta > available:
                                    raise _ChangeAcceptanceError(
                                        f"{change_request.requested_by} only "
                                        f"has {available}% left to give — "
                                        "this change can't be applied."
                                    )
                                requester_membership.wage = available - wage_delta
                                transfer_direction = "from_requester"
                            else:
                                # Member's share is going DOWN, or they're
                                # being demoted out of ownership entirely —
                                # it reverts to the requester.
                                requester_membership.wage = (
                                    requester_membership.wage or 0
                                ) + abs(wage_delta)
                                transfer_direction = "to_requester"

                            try:
                                requester_membership.save()
                            except ValidationError as exc:
                                raise _ChangeAcceptanceError(
                                    "Couldn't update "
                                    f"{change_request.requested_by}'s own "
                                    f"share: {'; '.join(exc.messages)}"
                                )
                            transferred_wage = abs(wage_delta)

                        if new_role == "owner":
                            # Force percentage regardless of what's stored,
                            # and re-check the store-wide cap in case
                            # anything shifted since this change request was
                            # originally created. Since any increase is now
                            # funded from the requester's own share, the
                            # store's total stays conserved — this is left
                            # in purely as a safety net.
                            new_wage_type = "percentage"
                            other_owned = (
                                Membership.objects.filter(
                                    store=membership.store, role="owner", is_active=True
                                )
                                .exclude(pk=membership.pk)
                                .aggregate(total=Sum("wage"))["total"]
                                or 0
                            )
                            if new_wage is None or other_owned + new_wage > 100:
                                raise _ChangeAcceptanceError(
                                    "This change would push the store's "
                                    "owners over 100% profit share and "
                                    "can't be applied."
                                )

                        membership.role = new_role
                        membership.wage_type = new_wage_type
                        membership.wage = new_wage
                        try:
                            membership.save()
                        except ValidationError as exc:
                            raise _ChangeAcceptanceError("; ".join(exc.messages))

                        role_changed = old_role != new_role
                        wage_type_changed = old_wage_type != new_wage_type
                        wage_changed = old_wage != new_wage

                        if role_changed or wage_type_changed or wage_changed:
                            role_labels = dict(Membership.ROLE_CHOICES)
                            wage_labels = dict(Membership.WAGE_CHOICES)
                            Promotion.objects.create(
                                store=membership.store,
                                date=timezone.now().date(),
                                old_position=(
                                    role_labels.get(old_role, old_role)
                                    if role_changed
                                    else None
                                ),
                                new_position=(
                                    role_labels.get(
                                        change_request.new_role,
                                        change_request.new_role,
                                    )
                                    if role_changed
                                    else None
                                ),
                                old_wage_type=(
                                    wage_labels.get(old_wage_type, old_wage_type)
                                    if wage_type_changed
                                    else None
                                ),
                                new_wage_type=(
                                    wage_labels.get(
                                        change_request.new_wage_type,
                                        change_request.new_wage_type,
                                    )
                                    if wage_type_changed
                                    else None
                                ),
                                old_wage=old_wage if wage_changed else None,
                                new_wage=(
                                    change_request.new_wage if wage_changed else None
                                ),
                                Giver=change_request.requested_by,
                                Receiver=membership.user,
                            )

                        change_request.status = "accepted"
                        change_request.save()
                except _ChangeAcceptanceError as exc:
                    messages.error(request, str(exc))
                    return redirect("my_job_invitations")

                _notify_store_owners(
                    change_request.membership.store,
                    f"{request.user} accepted the {change_request.new_role} / "
                    f"{change_request.new_wage_type} {change_request.new_wage} "
                    f"change proposed by {change_request.requested_by} at "
                    f"{change_request.membership.store.name}.",
                    sender=request.user,
                )
                if transfer_direction == "to_requester":
                    Notification.objects.create(
                        recipient=change_request.requested_by,
                        sender=request.user,
                        message=(
                            f"{request.user} accepted the change — "
                            f"{transferred_wage}% profit share has been "
                            f"transferred back to you at {membership.store.name}."
                        ),
                    )
                elif transfer_direction == "from_requester":
                    Notification.objects.create(
                        recipient=change_request.requested_by,
                        sender=request.user,
                        message=(
                            f"{request.user} accepted the change — "
                            f"{transferred_wage}% of your own profit share "
                            f"has been given to them at {membership.store.name}."
                        ),
                    )
                else:
                    Notification.objects.create(
                        recipient=change_request.requested_by,
                        sender=request.user,
                        message=(
                            f"{request.user} accepted the membership changes "
                            f"you proposed at {membership.store.name}."
                        ),
                    )
                messages.success(request, "Membership changes accepted!")
            elif action == "reject":
                change_request.status = "rejected"
                _notify_store_owners(
                    change_request.membership.store,
                    f"{request.user} rejected the membership changes proposed "
                    f"by {change_request.requested_by} at "
                    f"{change_request.membership.store.name}.",
                    sender=request.user,
                )
                Notification.objects.create(
                    recipient=change_request.requested_by,
                    sender=request.user,
                    message=(
                        f"{request.user} rejected the membership changes you "
                        f"proposed at {change_request.membership.store.name}."
                    ),
                )
                messages.success(request, "Membership changes rejected.")
            else:
                messages.error(request, "Invalid action.")
                return redirect("my_job_invitations")

            change_request.save()

        else:
            messages.error(request, "Invalid request.")

        return redirect("my_job_invitations")

    return render(request, "merchant_interface/my_job_invitations.html", context)


@login_required
def accept_invitation(request, token):
    """One-time invite link: only the verified invited address can accept."""
    invitation = MembershipInvitation.objects.select_related(
        "store", "inviter"
    ).filter(token=token, status="pending").first()
    if not invitation:
        messages.error(request, "This invitation is no longer available.")
        return redirect("my_job_invitations")
    if invitation.requires_owner_approval and not invitation.owner_approved:
        messages.error(request, "This invitation is waiting for owner approval.")
        return redirect("my_job_invitations")
    if invitation.is_expired:
        messages.error(request, "This invitation has expired.")
        return redirect("my_job_invitations")
    if not _invitation_email_verified(request.user, invitation.invitee_email):
        messages.error(
            request,
            "Verify the invited email address before accepting this invitation.",
        )
        return redirect("my_job_invitations")
    if Membership.objects.filter(user=request.user, store=invitation.store, is_active=True).exists():
        messages.error(request, "You are already a member of this store.")
        return redirect("my_job_invitations")
    if not invitation.store.enabled:
        messages.error(request, f"{invitation.store.name} is currently closed and not accepting new members.")
        return redirect("my_job_invitations")

    # Reuse the same acceptance rules by posting through the existing path.
    if invitation.role == "owner":
        with transaction.atomic():
            inviter_membership = (
                Membership.objects.select_for_update()
                .filter(user=invitation.inviter, store=invitation.store, role="owner", is_active=True)
                .first()
            )
            available = (inviter_membership.wage or 0) if inviter_membership else 0
            if not inviter_membership or invitation.wage > available:
                messages.error(request, f"{invitation.inviter} no longer owns enough profit share to honor this invitation.")
                return redirect("my_job_invitations")
            inviter_membership.wage = available - invitation.wage
            if inviter_membership.wage <= 0:
                inviter_membership.wage = 0
                inviter_membership.role = "manager"
            inviter_membership.save()
            Membership.objects.create(
                user=request.user,
                store=invitation.store,
                role=invitation.role,
                wage_type=invitation.wage_type,
                wage=invitation.wage,
                join_date=timezone.now().date(),
            )
    else:
        Membership.objects.create(
            user=request.user,
            store=invitation.store,
            role=invitation.role,
            wage_type=invitation.wage_type,
            wage=invitation.wage,
            join_date=timezone.now().date(),
        )
    invitation.status = "accepted"
    invitation.invitee = request.user
    invitation.save()
    _notify_store_owners(
        invitation.store,
        f"{request.user} accepted an invitation to join {invitation.store.name} as a {invitation.role} ({invitation.wage_type} {invitation.wage}).",
        sender=request.user,
    )
    Notification.objects.create(
        recipient=invitation.inviter,
        sender=request.user,
        message=f"{request.user} accepted your invitation to join {invitation.store.name}.",
    )
    messages.success(request, f"You joined {invitation.store.name}.")
    return redirect("my_job_invitations")


@login_required
def my_promotion_history(request):
    if request.method == "POST":
        promotion_id = request.POST.get("promotion_id")
        promotion = Promotion.objects.filter(id=promotion_id).first()
        if not promotion:
            messages.error(request, "Promotion record not found.")
        elif promotion.Receiver_id != request.user.id:
            messages.error(request, "You do not have permission to change this.")
        else:
            promotion.enabled = not promotion.enabled
            promotion.save()
            messages.success(request, "Visibility updated.")
        return redirect("my_promotion_history")

    memberships = Membership.objects.filter(user=request.user, is_active=True).select_related("store")
    promotions = Promotion.objects.filter(Receiver=request.user).select_related(
        "store", "Giver"
    )

    role_labels = dict(Membership.ROLE_CHOICES)

    earliest_role_by_store = {}
    for promo in promotions.order_by("date"):
        if promo.old_position and promo.store_id not in earliest_role_by_store:
            earliest_role_by_store[promo.store_id] = promo.old_position

    timeline_events = []

    for membership in memberships:
        if membership.join_date:
            starting_role = earliest_role_by_store.get(
                membership.store_id, role_labels.get(membership.role, membership.role)
            )
            timeline_events.append(
                {
                    "type": "joined",
                    "date": membership.join_date,
                    "store": membership.store,
                    "role": starting_role,
                }
            )

    for promo in promotions:
        timeline_events.append(
            {
                "type": "promotion",
                "date": promo.date,
                "promotion": promo,
            }
        )

    timeline_events.sort(key=lambda e: e["date"], reverse=True)

    context = {"timeline_events": timeline_events}
    return render(request, "merchant_interface/my_promotion_history.html", context)


@login_required
def view_user_promotion_history(request, user_id):
    history_user = User.objects.filter(id=user_id).first()
    if not history_user:
        messages.error(request, "User not found.")
        return redirect("create_store")

    memberships = Membership.objects.filter(user=history_user).select_related("store")
    promotions = Promotion.objects.filter(
        Receiver=history_user, enabled=True
    ).select_related("store", "Giver")

    role_labels = dict(Membership.ROLE_CHOICES)

    # For each store, find the earliest recorded "old_position" from that
    # store's promotions, so the join event can show what role they
    # actually started at rather than their current role.
    earliest_role_by_store = {}
    for promo in promotions.order_by("date"):
        if promo.old_position and promo.store_id not in earliest_role_by_store:
            earliest_role_by_store[promo.store_id] = promo.old_position

    timeline_events = []

    for membership in memberships:
        if membership.join_date:
            starting_role = earliest_role_by_store.get(
                membership.store_id, role_labels.get(membership.role, membership.role)
            )
            timeline_events.append(
                {
                    "type": "joined",
                    "date": membership.join_date,
                    "store": membership.store,
                    "role": starting_role,
                }
            )

    for promo in promotions:
        # Recruiters only ever see role changes here — wage/salary
        # details never leave the owner's own timeline view.
        if promo.old_position or promo.new_position:
            timeline_events.append(
                {
                    "type": "promotion",
                    "date": promo.date,
                    "promotion": promo,
                }
            )

    timeline_events.sort(key=lambda e: e["date"], reverse=True)

    context = {"history_user": history_user, "timeline_events": timeline_events}
    return render(request, "merchant_interface/user_promotion_history.html", context)


@login_required
def manage_store_inventory(request, store_id):
    store = Store.objects.filter(id=store_id).select_related("niche").first()
    if not store:
        messages.error(request, "Store not found.")
        return redirect("create_store")

    user_membership = Membership.objects.filter(user=request.user, store=store, is_active=True).first()
    if not user_membership:
        messages.error(request, "You do not have permission to view this store.")
        return redirect("create_store")

    product_list = (
        Product.objects.filter(store=store)
        .select_related("category")
        .prefetch_related("images")
        .order_by("name")
    )
    paginator = Paginator(product_list, 12)
    page_number = request.GET.get("page", 1)
    store_products = paginator.get_page(page_number)

    context = {
        "store": store,
        "user_membership": user_membership,
        "store_products": store_products,
    }
    return render(request, "merchant_interface/manage_store_inventory.html", context)

@login_required
def become_merchant(request):
    """Landing page for shoppers who hit a merchant-only feature. A POST
    here just flips the flag - no separate application/approval flow yet."""
    profile = getattr(request.user, "profile", None)
    if profile and profile.is_merchant:
        messages.info(request, "You're already registered as a merchant.")
        return redirect("all_my_stores")

    if request.method == "POST":
        profile, _created = Profile.objects.get_or_create(user=request.user)
        profile.is_merchant = True
        profile.save()
        messages.success(request, "You're now a merchant! Welcome aboard.")
        return redirect("all_my_stores")

    return render(request, "merchant_interface/become_merchant.html")

