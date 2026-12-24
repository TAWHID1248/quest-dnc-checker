from django.contrib import admin

from .models import VerifyJob


@admin.register(VerifyJob)
class VerifyJobAdmin(admin.ModelAdmin):
    """Read-only: changing a job by hand would leave its credit hold behind."""
    list_display = ('job_id', 'user', 'service', 'status', 'total', 'registered', 'not_registered',
                    'unverified', 'provider_cost', 'created_at')
    list_filter = ('service', 'status', 'created_at')
    search_fields = ('job_id', 'user__email', 'filename', 'provider_task_id')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
