from django.contrib import admin

from .models import AdminEmail, AdminEmailAttachment, AdminEmailRecipient


class RecipientInline(admin.TabularInline):
    model = AdminEmailRecipient
    extra = 0
    fields = ("email", "name", "status", "error", "sent_at")
    readonly_fields = fields
    can_delete = False


class AttachmentInline(admin.TabularInline):
    model = AdminEmailAttachment
    extra = 0
    fields = ("original_filename", "size_bytes")
    readonly_fields = fields
    can_delete = False


@admin.register(AdminEmail)
class AdminEmailAdmin(admin.ModelAdmin):
    list_display = ("subject", "sent_by", "created_at", "finished_at")
    search_fields = ("subject", "recipients__email")
    readonly_fields = ("sent_by", "created_at", "finished_at", "audience")
    inlines = [AttachmentInline, RecipientInline]
