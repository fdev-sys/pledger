from django.contrib import admin

from .models import (
    Account,
    AccountShare,
    AccountGroup,
    ChatAttachment,
    Contact,
    FinancialRequest,
    Conversation,
    Message,
    FinancialSnapshot,
    FinancialSnapshotEntry,
    FinancialSnapshotJustification,
    FinancialSnapshotTemplate,
    InvestmentAccount,
    InvestmentBalanceAccount,
    InvestmentBalanceAdjustment,
    InvestmentPayout,
    Project,
    ProjectAccount,
    ProjectEntry,
    ProjectFunding,
    ProjectTransactionAttachment,
    ProjectTransactionBreakdown,
    ProjectMembership,
    ProjectConversation,
    ProjectMessage,
    ProjectRequest,
    AccountOwner,
    Transaction,
    TransactionAttachment,
    Transfer,
    UserApiKey,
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
    search_fields = ("public_id", "narration", "details", "account__account_code")

    def has_change_permission(self, request, obj=None):
        return not (obj and obj.closing_boundary) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return not (obj and obj.closing_boundary) and super().has_delete_permission(request, obj)

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions


admin.site.register(AccountOwner)
admin.site.register(AccountGroup)
admin.site.register(Contact)
admin.site.register(AccountShare)
admin.site.register(ChatAttachment)
admin.site.register(FinancialRequest)
admin.site.register(Conversation)
admin.site.register(Message)
admin.site.register(Transfer)
admin.site.register(TransactionAttachment)
admin.site.register(UserApiKey)

@admin.register(UserPreference)
class UserPreferenceAdmin(admin.ModelAdmin):
    readonly_fields = ("year_end_month", "year_end_day", "year_end_timezone")


admin.site.register(Project)
admin.site.register(ProjectAccount)
admin.site.register(ProjectEntry)
admin.site.register(ProjectFunding)
admin.site.register(ProjectTransactionAttachment)
admin.site.register(ProjectTransactionBreakdown)
admin.site.register(ProjectMembership)
admin.site.register(ProjectConversation)
admin.site.register(ProjectMessage)
admin.site.register(ProjectRequest)
admin.site.register(FinancialSnapshot)
admin.site.register(FinancialSnapshotEntry)
admin.site.register(FinancialSnapshotJustification)
admin.site.register(FinancialSnapshotTemplate)
admin.site.register(InvestmentAccount)
admin.site.register(InvestmentBalanceAccount)
admin.site.register(InvestmentBalanceAdjustment)
admin.site.register(InvestmentPayout)
