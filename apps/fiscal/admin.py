from django.contrib import admin

from .models import FiscalDocument, FiscalEvent


class FiscalEventInline(admin.TabularInline):
    model = FiscalEvent
    extra = 0
    readonly_fields = ("kind", "status", "message", "user", "created_at")
    can_delete = False


@admin.register(FiscalDocument)
class FiscalDocumentAdmin(admin.ModelAdmin):
    list_display = ("order", "number", "status", "environment", "amount", "issued_at", "created_at")
    list_filter = ("status", "environment")
    search_fields = ("order__number", "number", "access_key", "reference")
    readonly_fields = [f.name for f in FiscalDocument._meta.fields]
    inlines = [FiscalEventInline]

    def has_add_permission(self, request):
        return False
