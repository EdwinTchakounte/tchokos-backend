from django.contrib import admin

from .models import Arrival, ArrivalSize, Reservation


class ArrivalSizeInline(admin.TabularInline):
    model = ArrivalSize
    extra = 3


@admin.register(Arrival)
class ArrivalAdmin(admin.ModelAdmin):
    list_display = ("title", "price", "deposit", "is_active", "created_at")
    list_editable = ("is_active",)
    inlines = [ArrivalSizeInline]


@admin.register(Reservation)
class ReservationAdmin(admin.ModelAdmin):
    list_display = ("order", "size", "status", "oversold", "expires_at")
    list_filter = ("status", "oversold")
    raw_id_fields = ("order",)
