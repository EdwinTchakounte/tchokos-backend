from django.contrib import admin

from .models import Vendor


@admin.register(Vendor)
class VendorAdmin(admin.ModelAdmin):
    list_display = ("shop_name", "name", "phone", "status", "is_active")
    list_editable = ("status", "is_active")
    list_filter = ("status",)
    search_fields = ("shop_name", "name", "phone")
