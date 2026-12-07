from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

from apps.accounts.models import User


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    list_display = ("username", "email", "first_name", "last_name", "tenant", "is_staff")
    list_filter = ("tenant", "groups", "is_staff")
    fieldsets = BaseUserAdmin.fieldsets + (("Organisation", {"fields": ("tenant", "job_title")}),)
    add_fieldsets = BaseUserAdmin.add_fieldsets + (("Organisation", {"fields": ("tenant", "job_title")}),)
