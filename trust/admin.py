from django.contrib import admin

from .models import ChannelReport, OfficialChannel

admin.site.register(OfficialChannel)


@admin.register(ChannelReport)
class ChannelReportAdmin(admin.ModelAdmin):
    list_display = ("value", "status", "phone", "created_at")
    list_filter = ("status",)
    list_editable = ("status",)
