from django.contrib import admin

from .models import ContactMessage


@admin.register(ContactMessage)
class ContactMessageAdmin(admin.ModelAdmin):
    list_display = ("created_at", "name", "phone", "email", "email_sent", "handled")
    list_editable = ("handled",)
    list_filter = ("handled", "email_sent", "created_at")
    search_fields = ("name", "email", "phone", "message")
    readonly_fields = ("name", "email", "phone", "message", "email_sent", "created_at")

    def has_add_permission(self, request):
        return False
