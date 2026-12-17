"""HTML fragments for in-place input, with existing validation and mutation services."""
from django.http import HttpResponse, JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import render
from django.template.loader import render_to_string
from django.utils.functional import SimpleLazyObject


def in_dialog(request):
    return request.headers.get("X-Taily-Dialog") == "1"

def render_input(request, template, context, status=200):
    if in_dialog(request):
        form=context.get("form")
        if request.method=="POST" and form is not None and form.errors and status==200:
            status=422
        # This fragment has no navigation or sidebar. The view has already
        # checked the live room and membership before building the form.
        dialog_context = {
            "room": getattr(request, "care_room", None),
            "member": getattr(request, "care_member", None),
            "csrf_token": SimpleLazyObject(lambda: get_token(request)),
            **context,
            "in_dialog": True,
            "form_action": request.get_full_path(),
        }
        body = render_to_string("care/records/_input_form.html", dialog_context)
        response = HttpResponse(body, status=status)
        response["X-Taily-Fragment"]="input-form"
        response["Cache-Control"]="no-store"
        return response
    return render(request,template,context,status=status)

def saved(request, message, url, **result):
    response=JsonResponse({"ok":True,"message":message,"url":url,**result})
    response["Cache-Control"]="no-store"
    return response
