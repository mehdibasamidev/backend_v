from django.contrib import admin

from apps.chat.models import SupportSettings


@admin.register(SupportSettings)
class SupportSettingsAdmin(admin.ModelAdmin):
    fields = ("user", "legacy_user_id")
    readonly_fields = ("legacy_user_id",)
    autocomplete_fields = ("user",)

    def has_add_permission(self, request):
        return not SupportSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False
