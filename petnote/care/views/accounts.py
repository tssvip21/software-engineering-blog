"""Personal account settings and destructive action confirmations."""

import time

from django.contrib import messages
from django.contrib.auth import logout
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import OperationalError
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from care import services
from care.models import Membership
from care.services import accounts


def recently_authenticated(request):
    verified = request.session.get("account_verified_at")
    return isinstance(verified, (int, float)) and 0 <= time.time() - verified <= 600


def account_page(request, problem="", status=200, confirmation="", restore_id=None):
    rows = list(accounts.memberships_for(request.user))
    own = [row for row in rows if row.room.owner_id == request.user.pk]
    joined = [row for row in rows if row.room.owner_id != request.user.pk and row.active]
    sign = signing.dumps([request.user.pk, accounts.impact_signature(rows)], salt="account.close")
    return render(request, "care/account/manage.html", {
        "title": "계정과 공간 관리", "owned_count": len(own), "joined_count": len(joined),
        "owned": Paginator(own, 20).get_page(request.GET.get("owned")),
        "joined": Paginator(joined, 20).get_page(request.GET.get("joined")),
        "impact": sign, "recent": recently_authenticated(request), "problem": problem,
        "confirmation": confirmation, "restore_id": restore_id, "archived_count": sum(bool(row.room.archived_at) for row in own),
    }, status=status)


@require_GET
def manage(request):
    accounts.editable_account(request.user)
    return account_page(request)


@require_POST
def close(request):
    accounts.editable_account(request.user)
    if not recently_authenticated(request):
        return account_page(request, "탈퇴하려면 다시 로그인한 뒤 10분 안에 진행해 주세요.", 403)
    confirmation = request.POST.get("confirmation", "")
    try:
        uid, signature = signing.loads(request.POST.get("impact", ""), salt="account.close", max_age=600)
        if uid != request.user.pk:
            raise signing.BadSignature()
        accounts.close_account(request.user, signature, confirmation)
    except signing.BadSignature:
        return account_page(request, "탈퇴 확인 시간이 지났어요. 아래 내용을 다시 확인해 주세요.", 409)
    except ValidationError as exc:
        return account_page(request, " ".join(exc.messages), 409 if isinstance(exc, services.Conflict) else 422, confirmation)
    except OperationalError:
        return account_page(request, "탈퇴를 완료하지 못했어요. 잠시 후 다시 시도해 주세요.", 503, confirmation)
    logout(request)
    messages.success(request, "탈퇴했어요. 이 계정으로 연결된 모든 공간에서 나왔어요.")
    return redirect("home")


@require_http_methods(["GET", "POST"])
def transfer(request, room_id, target_id):
    accounts.editable_account(request.user)
    room, actor = services.get_room(request, room_id)
    services.require_owner(actor)
    target = get_object_or_404(Membership, pk=target_id, room=room, active=True, user__isnull=False, user__is_active=True)
    if target.pk == actor.pk:
        raise PermissionDenied("다른 계정 구성원을 선택해 주세요.")
    problem, status = "", 200
    if request.method == "POST":
        try:
            accounts.transfer_owner(actor, target.pk, request.POST.get("revision"), request.POST.get("confirmation", ""))
        except ValidationError as exc:
            problem, status = " ".join(exc.messages), 409 if isinstance(exc, services.Conflict) else 422
        except OperationalError:
            problem, status = "저장하지 못했어요. 잠시 후 다시 시도해 주세요.", 503
        else:
            messages.success(request, "방장을 이전했어요. 이제 관리자로 참여해요.")
            return redirect("members", room_id=room.pk)
    return render(request, "care/account/transfer.html", {"title": "방장 이전", "target": target,
        "problem": problem, "confirmation": request.POST.get("confirmation", "")}, status=status)


@require_POST
def restore(request, room_id):
    accounts.editable_account(request.user)
    try:
        room = accounts.restore_room(request.user, room_id, request.POST.get("revision"), request.POST.get("confirmation", ""))
    except ValidationError as exc:
        return account_page(request, " ".join(exc.messages), 409 if isinstance(exc, services.Conflict) else 422,
                            request.POST.get("confirmation", ""), room_id)
    except OperationalError:
        return account_page(request, "복구하지 못했어요. 잠시 후 다시 시도해 주세요.", 503,
                            request.POST.get("confirmation", ""), room_id)
    messages.success(request, "공간을 다시 열었어요. 새 구성원에게는 새 초대 링크를 보내 주세요.")
    return redirect("today", room_id=room.pk)
