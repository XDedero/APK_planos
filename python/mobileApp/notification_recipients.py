"""Account choices for notifications in the current workspace."""
from django.conf import settings
from django.contrib.auth import get_user_model

from .maintenance_alerts import account_name
from .models import CompanyAccount, CompanyAdminSetup
from .tenant_runtime import using_schema


def recipient_catalog(company, *, include_rut=False, refresh_shared=False):
    if getattr(settings, 'PLANOS_ANDROID', False):
        from android_runtime.hooks import android_recipient_catalog
        return android_recipient_catalog(include_rut=include_rut)

    def label(name, rut):
        return f'{name} · {rut}' if include_rut and rut else name

    if company:
        with using_schema(settings.PLANOS_DATABASE_SCHEMA):
            owners = list(CompanyAdminSetup.objects.filter(company_id=company.company_id).order_by('pk'))
            members = list(CompanyAccount.objects.filter(company_id=company.company_id)
                           .order_by('first_name', 'last_name', 'pk'))
        return {f'{prefix}:{account.pk}': (account, label(f'{account.first_name} {account.last_name}', account.rut))
                for prefix, accounts in (('admin', owners), ('user', members)) for account in accounts}

    if refresh_shared:
        from . import shared_accounts
        if shared_accounts.enabled():
            shared_accounts.sync_accounts()
    users = get_user_model().objects.filter(is_active=True).select_related('app_profile').order_by(
        'first_name', 'last_name', 'username')
    return {str(user.pk): (user, label(account_name(user), getattr(getattr(user, 'app_profile', None), 'rut', '')))
            for user in users}
