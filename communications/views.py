"""Admin email API. Every endpoint is for superusers only."""
import json

from rest_framework import serializers, status
from rest_framework.decorators import api_view, parser_classes, permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from . import service
from .models import AdminEmail

PARSERS = [JSONParser, MultiPartParser, FormParser]


def _require_admin(user):
    if not user.is_superuser:
        raise PermissionDenied("Only an administrator can send emails from the platform.")


class ComposeSerializer(serializers.Serializer):
    subject = serializers.CharField(max_length=200)
    heading = serializers.CharField(max_length=200, required=False, allow_blank=True)
    body = serializers.CharField(max_length=20000)
    cta_label = serializers.CharField(max_length=60, required=False, allow_blank=True)
    cta_url = serializers.URLField(max_length=500, required=False, allow_blank=True)
    reply_to = serializers.EmailField(required=False, allow_blank=True)
    emails = serializers.CharField(required=False, allow_blank=True, max_length=200000)
    roles = serializers.ListField(child=serializers.CharField(), required=False)
    all_users = serializers.BooleanField(required=False, default=False)

    def validate(self, data):
        if bool(data.get("cta_label")) != bool(data.get("cta_url")):
            raise serializers.ValidationError(
                "A button needs both its text and its link (or neither).")
        if data.get("cta_url") and not data["cta_url"].lower().startswith(("http://", "https://")):
            raise serializers.ValidationError("The button link must start with http:// or https://.")
        return data


def _payload(request):
    """JSON, or multipart where `roles` arrives as a JSON string beside files."""
    data = request.data.copy() if hasattr(request.data, "copy") else dict(request.data)
    if hasattr(data, "getlist"):
        plain = {k: data.get(k) for k in data.keys() if k != "files"}
        roles = plain.get("roles")
        if isinstance(roles, str):
            try:
                plain["roles"] = json.loads(roles) if roles else []
            except ValueError:
                plain["roles"] = [r for r in roles.split(",") if r]
        data = plain
    serializer = ComposeSerializer(data=data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


def _files(request):
    return request.FILES.getlist("files") if hasattr(request, "FILES") else []


def _summary(message):
    return {
        **service.progress(message),
        "subject": message.subject,
        "sent_by": (message.sent_by.full_name or message.sent_by.email) if message.sent_by else None,
        "created_at": message.created_at,
        "finished_at": message.finished_at,
        "audience": message.audience,
        "attachments": [a.original_filename for a in message.attachments.all()],
    }


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def audience(request):
    _require_admin(request.user)
    return Response(service.audience_counts())


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@parser_classes(PARSERS)
def preview(request):
    """The branded HTML, and how many people the chosen audience reaches."""
    _require_admin(request.user)
    data = _payload(request)
    emails, invalid = service.parse_emails(data.get("emails", ""))
    people = service.resolve_recipients(emails, data.get("roles") or [],
                                        data.get("all_users"))
    sample = people[0][1] if people else (request.user.full_name or "")
    text, html = service.render(
        data["subject"], data.get("heading", ""), data["body"],
        data.get("cta_label", ""), data.get("cta_url", ""), name=sample)
    return Response({"html": html, "text": text, "recipient_count": len(people),
                     "invalid_emails": invalid})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@parser_classes(PARSERS)
def send_test(request):
    _require_admin(request.user)
    data = _payload(request)
    try:
        service.send_test(request.user, data, _files(request))
    except service.ComposeError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    except Exception as exc:
        return Response({"detail": f"The test email couldn't be sent: {exc}"},
                        status=status.HTTP_502_BAD_GATEWAY)
    return Response({"detail": f"Test sent to {request.user.email}."})


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
@parser_classes(PARSERS)
def emails(request):
    """History, or create a new email (sending then runs in batches)."""
    _require_admin(request.user)
    if request.method == "GET":
        rows = AdminEmail.objects.select_related("sent_by").prefetch_related("attachments")[:100]
        return Response({"emails": [_summary(m) for m in rows]})
    data = _payload(request)
    try:
        message = service.create(request.user, data, _files(request))
    except service.ComposeError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response(_summary(message), status=status.HTTP_201_CREATED)


def _get(pk):
    return AdminEmail.objects.select_related("sent_by").filter(pk=pk).first()


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def email_detail(request, pk):
    _require_admin(request.user)
    message = _get(pk)
    if not message:
        return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
    return Response({
        **_summary(message),
        "heading": message.heading,
        "body": message.body,
        "cta_label": message.cta_label,
        "cta_url": message.cta_url,
        "reply_to": message.reply_to,
        "recipients": list(message.recipients.values(
            "email", "name", "status", "error", "sent_at")),
    })


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def send_next(request, pk):
    """Send the next batch. The page calls this until `done`."""
    _require_admin(request.user)
    message = _get(pk)
    if not message:
        return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
    try:
        return Response(service.send_batch(message))
    except service.ComposeError as exc:
        return Response({"detail": str(exc), **service.progress(message)},
                        status=status.HTTP_502_BAD_GATEWAY)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def retry(request, pk):
    _require_admin(request.user)
    message = _get(pk)
    if not message:
        return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
    return Response(service.retry_failed(message))
