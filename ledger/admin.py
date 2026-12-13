from django.contrib import admin

from .models import (
    Account,
    AccountGroup,
    FinancialSnapshot,
    FinancialSnapshotEntry,
    FinancialSnapshotTemplate,
    InvestmentAccount,
    InvestmentBalanceAccount,
    InvestmentBalanceAdjustment,
    InvestmentPayout,
    Project,
    ProjectAccount,
    ProjectEntry,
    ProjectFunding,
    AccountOwner,
    Transaction,
    TransactionAttachment,
    Transfer,
    UserConnection,
    UserPreference,
)


@admin.register(Account)
class AccountAdmin(admin.ModelAdmin):
    list_display = ("account_code", "name", "account_type", "owner", "group", "active")
    list_filter = ("account_type", "active", "user")
    search_fields = ("account_code", "name")


@admin.register(Transaction)
class TransactionAdmin(admin.ModelAdmin):
    list_display = ("public_id", "occurred_at", "kind", "account", "amount", "fee")
    list_filter = ("kind", "label", "user")
    search_fields = ("public_id", "narration", "account__account_code")


admin.site.register(AccountOwner)
admin.site.register(AccountGroup)
admin.site.register(Transfer)
admin.site.register(UserConnection)
admin.site.register(TransactionAttachment)
admin.site.register(UserPreference)
admin.site.register(Project)
admin.site.register(ProjectAccount)
admin.site.register(ProjectEntry)
admin.site.register(ProjectFunding)
admin.site.register(FinancialSnapshot)
admin.site.register(FinancialSnapshotEntry)
admin.site.register(FinancialSnapshotTemplate)
admin.site.register(InvestmentAccount)
admin.site.register(InvestmentBalanceAccount)
admin.site.register(InvestmentBalanceAdjustment)
admin.site.register(InvestmentPayout)
