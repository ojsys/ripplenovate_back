from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from . import email_check


class EmailTestSerializer(serializers.Serializer):
    to = serializers.EmailField()
    kind = serializers.ChoiceField(choices=["basic", "invoice"], default="basic")
    project_id = serializers.IntegerField(required=False, allow_null=True)


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def email_test(request):
    """Admins only: show the mail settings in use, or send a test email."""
    if not request.user.is_superuser:
        raise PermissionDenied("Only an administrator can run the email test.")
    if request.method == "GET":
        config = email_check.config_summary()
        return Response({"config": config,
                         "warnings": email_check.warnings_for(config)})
    serializer = EmailTestSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    return Response(email_check.send_test(
        data["to"], kind=data["kind"], project_id=data.get("project_id"),
        sender=request.user))
