"""Resolve the maintenance roles in the current company's workspace."""
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q

from .accounts import is_primary_administrator
from .authorization import application_profile, can_access_plan, is_administrator


def can_report(user):
    if not user.is_authenticated or not user.is_active or is_primary_administrator(user):
        return False
    profile = application_profile(user)
    return is_administrator(user) or profile is None or profile.role == 'worker'


def eligible_users(user=None, *, sync=False):
    from .tenant_runtime import schema_override, using_schema, workspace, workspace_user

    company = workspace.get()
    if company and (user is not None or sync):
        # The administrator can assign accounts that have not opened the PWA yet.
        from django.conf import settings
        from .models import CompanyAccount, CompanyAdminSetup

        tenant = schema_override.get()
        if tenant == company.schema:
            with using_schema(settings.PLANOS_DATABASE_SCHEMA):
                accounts = [
                    *CompanyAdminSetup.objects.filter(company_id=company.company_id),
                    *CompanyAccount.objects.filter(company_id=company.company_id, role__in=('worker', 'administrator')),
                ]
            return [workspace_user(account) for account in accounts]
    return list(
        get_user_model().objects.filter(is_active=True)
        .select_related('app_profile')
        .prefetch_related('user_permissions', 'groups__permissions')
        .order_by('pk')
    )


def primary_administrator(users):
    return next((candidate for candidate in users if candidate.is_active and is_primary_administrator(candidate)), None)


def resolve_supervisors(supervisor_names, users, *, fallback_admins=()):
    by_name = {user.get_username(): user for user in users if user.is_active and is_administrator(user)}
    primary = primary_administrator(users)

    def collect(usernames):
        chosen, seen = [], set()
        for username in usernames:
            account = by_name.get(username)
            if account is not None and account.pk not in seen:
                seen.add(account.pk)
                chosen.append(account)
        return chosen

    if primary is not None:
        if supervisor_names is None:
            supervisors = [primary]
            for account in fallback_admins:
                if account is not None and account.is_active and is_administrator(account) and account.pk != primary.pk:
                    supervisors.append(account)
                    break
            return supervisors[:2]
        chosen = collect(supervisor_names)
        if any(account.pk == primary.pk for account in chosen):
            return chosen[:2]
        return [primary, *[account for account in chosen if account.pk != primary.pk][:1]]

    if supervisor_names is None:
        if fallback_admins:
            chosen, seen = [], set()
            for account in fallback_admins:
                if account is not None and account.is_active and is_administrator(account) and account.pk not in seen:
                    seen.add(account.pk)
                    chosen.append(account)
            return chosen[:2]
        admins = list(by_name.values())
        admins.sort(key=lambda user: (not is_primary_administrator(user), user.pk))
        return admins[:1]
    return collect(supervisor_names)[:2]


def roles_for_button(button, users):
    users_by_name = {user.get_username(): user for user in users if user.is_active}
    responsible_names = button.maintenance_responsibles
    if responsible_names is None:
        responsible_names = [button.button_creator]
    supervisors = resolve_supervisors(button.maintenance_supervisors, users)
    plan = button.plan
    if plan.draft_of_id:
        plan = plan.draft_of
    responsible = [users_by_name[name] for name in responsible_names if name in users_by_name
                   and can_report(users_by_name[name]) and can_access_plan(users_by_name[name], plan)]
    return responsible, supervisors


def repair_reviewers(task, *, button=None, users=None):
    if users is None:
        users = eligible_users(sync=True)
    active_by_id = {user.pk: user for user in users if user.is_active and is_administrator(user)}
    primary = primary_administrator(users)
    assigner = active_by_id.get(task.assigned_by_id)
    button_supervisors = roles_for_button(button, users)[1] if button is not None else []
    if primary is not None:
        reviewers = [primary]
        second = next((account for account in button_supervisors if account.pk != primary.pk), None)
        if second is None and assigner is not None and assigner.pk != primary.pk:
            second = assigner
        if second is not None:
            reviewers.append(second)
        return reviewers[:2]
    if button is not None and button.maintenance_supervisors is not None:
        reviewers, seen = [], set()
        for account in (*button_supervisors, assigner):
            if account is not None and account.pk not in seen:
                seen.add(account.pk)
                reviewers.append(account)
        return reviewers[:2]
    return [assigner] if assigner is not None else button_supervisors[:2]


def assignment_data(user, button=None):
    if not is_administrator(user):
        return None
    users = eligible_users(user)
    primary = primary_administrator(users)
    def option(candidate):
        return {'value': candidate.username, 'label': candidate.get_full_name() or candidate.username}

    if button:
        responsible, supervisors = roles_for_button(button, users)
    else:
        responsible = [user] if can_report(user) else []
        supervisors = [primary or next((candidate for candidate in users if is_administrator(candidate)), user)]
    return {
        'responsible_options': [option(candidate) for candidate in users if can_report(candidate)
                                and (is_administrator(candidate) or application_profile(candidate) is not None)],
        'supervisor_options': [option(candidate) for candidate in users if is_administrator(candidate)],
        'responsibles': [candidate.username for candidate in responsible],
        'supervisors': [candidate.username for candidate in supervisors],
        'primary_supervisor': primary.username if primary else '',
    }


def assignment_changes(data, user, *, creating=False):
    key = 'maintenance_assignment'
    if key not in data:
        if creating and is_primary_administrator(user):
            return {'maintenance_responsibles': []}
        return {}
    if not is_administrator(user):
        raise PermissionDenied
    assignment = data[key]
    if not isinstance(assignment, dict):
        raise ValidationError('La asignación de mantención no es válida.')
    options = assignment_data(user)
    changes = {}
    for field, choices, maximum in (
        ('responsibles', 'responsible_options', len(options['responsible_options'])),
        ('supervisors', 'supervisor_options', 2),
    ):
        names = assignment.get(field)
        allowed = {option['value'] for option in options[choices]}
        if (not isinstance(names, list) or len(names) > maximum
                or any(not isinstance(name, str) or name not in allowed for name in names)
                or len(set(names)) != len(names)):
            raise ValidationError('Elige responsables habilitados y hasta dos administradores como supervisores.')
        if field == 'supervisors':
            primary_username = options.get('primary_supervisor')
            if primary_username and primary_username not in names:
                if len(names) >= 2:
                    raise ValidationError(
                        'El administrador principal siempre supervisa; elige como máximo un administrador adicional (máximo 2 en total).'
                    )
                names = [primary_username, *names]
        changes['maintenance_' + field] = names
    return changes


def assigned_buttons(queryset, user, *, responsible=False):
    # SQLite does not implement the JSON array contains lookup. Workspaces in
    # production use PostgreSQL and can filter before loading any buttons.
    from django.db import connection

    if connection.vendor != 'postgresql':
        return queryset
    username = user.get_username()
    if responsible:
        return queryset.filter(Q(maintenance_responsibles__contains=[username]) |
                               Q(maintenance_responsibles__isnull=True, button_creator=username))
    if is_primary_administrator(user):
        return queryset
    return queryset.filter(Q(maintenance_supervisors__contains=[username]) |
                           Q(maintenance_supervisors__isnull=True))
