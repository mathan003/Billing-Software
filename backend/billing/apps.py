import os
from django.apps import AppConfig
from django.db.models.signals import post_migrate


def auto_seed_default_users(sender, **kwargs):
    """
    Automatically creates default administrator and operator accounts upon migration
    so Railway cloud deployments and fresh databases are immediately accessible.
    """
    try:
        from django.contrib.auth.models import User
        from .models import UserProfile, CompanySettings, Branch, SoftwareUpdate

        # 1. Initialize Company Settings
        CompanySettings.get_settings()

        # 2. Initialize Default Branch
        Branch.get_default_branch()

        # 3. Ensure Primary 'Mathan003' Superuser exists (Single Primary Administrator)
        mathan_user, m_created = User.objects.get_or_create(username="Mathan003")
        if m_created or not mathan_user.has_usable_password():
            mathan_user.set_password(os.getenv("MATHAN_PASSWORD", "M@th@n93612003"))
            mathan_user.is_superuser = True
            mathan_user.is_staff = True
            mathan_user.email = "mathan003m@gmail.com"
            mathan_user.save()

        prof_mathan, _ = UserProfile.objects.get_or_create(user=mathan_user)
        prof_mathan.role = "admin"
        prof_mathan.device_limit = 2
        prof_mathan.save()

        # 4. Check DeletedClient blacklist to guarantee deleted clients are NEVER recreated on restart/migration
        from .models import DeletedClient
        deleted_names = set(DeletedClient.objects.values_list("username", flat=True))

        # Only seed demo client 'operator1' if fresh system, never deleted, and no clients exist
        has_any_client = UserProfile.objects.filter(role="client", is_deleted=False).exists()
        if not has_any_client and "operator1" not in deleted_names:
            operator_user, o_created = User.objects.get_or_create(username="operator1")
            if o_created or not operator_user.has_usable_password():
                operator_user.set_password("operator123")
                operator_user.is_staff = False
                operator_user.save()

            prof_op, _ = UserProfile.objects.get_or_create(user=operator_user)
            prof_op.role = "client"
            prof_op.shop_name = "MathanHub Branch 1"
            prof_op.device_limit = 5
            prof_op.access_mode = "online_offline"
            prof_op.is_deleted = False
            prof_op.save()

        # 4b. Ensure client 'Goutham' exists (unless explicitly deleted by Admin)
        if "Goutham" not in deleted_names:
            g_user, g_created = User.objects.get_or_create(username="Goutham")
            if g_created or not g_user.has_usable_password():
                g_user.set_password("Goutham12345")
                g_user.is_staff = False
                g_user.is_active = True
                g_user.save()

            g_prof, _ = UserProfile.objects.get_or_create(user=g_user)
            if g_created or g_prof.role != "client":
                g_prof.role = "client"
            if not g_prof.shop_name:
                g_prof.shop_name = "Goutham"
            g_prof.device_limit = g_prof.device_limit or 5
            g_prof.access_mode = g_prof.access_mode or "online_offline"
            g_prof.is_deleted = False
            g_prof.save()

        # 5. Auto-publish Current Code Version to SoftwareUpdate table
        from .version import APP_VERSION, APP_TITLE, APP_RELEASE_NOTES
        SoftwareUpdate.objects.update_or_create(
            version=APP_VERSION,
            defaults={
                "title": APP_TITLE,
                "release_notes": APP_RELEASE_NOTES,
                "is_published": True,
            }
        )

    except Exception:
        pass


class BillingConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "billing"

    def ready(self):
        post_migrate.connect(auto_seed_default_users, sender=self)
