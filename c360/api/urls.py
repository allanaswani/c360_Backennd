from django.urls import path

from . import auth_views, feedback_views, observability_views, views

app_name = 'c360'

urlpatterns = [
    path('meta/', views.MetaView.as_view(), name='meta'),
    # --- auth: JWT + login 2FA (admin-provisioned users; no self-service) ---
    # Sign-in is two-step: login/ verifies the password and emails a code; login/verify/
    # exchanges the code for tokens. (No single-step token endpoint, so 2FA can't be
    # bypassed.) token/refresh/ powers the SPA's silent refresh — a STATELESS refresh
    # (no rotation/blacklist) so it can also refresh a portfolio single-sign-on token,
    # whose user isn't in Customer 360's DB (the stock view 500s on that). See the view.
    path('auth/login/', auth_views.LoginStartView.as_view(), name='auth-login'),
    path('auth/login/verify/', auth_views.LoginVerifyView.as_view(), name='auth-login-verify'),
    path('auth/token/refresh/', auth_views.ClaimsTokenRefreshView.as_view(), name='token-refresh'),
    path('auth/password-reset/', auth_views.PasswordResetRequestView.as_view(), name='auth-password-reset'),
    path('auth/password-reset/confirm/', auth_views.PasswordResetConfirmView.as_view(), name='auth-password-reset-confirm'),
    path('auth/logout/', auth_views.LogoutAPIView.as_view(), name='auth-logout'),
    path('auth/me/', auth_views.MeView.as_view(), name='auth-me'),
    # --- admin user management (staff/superuser only) ---
    path('auth/users/', auth_views.AdminUserListCreateView.as_view(), name='admin-user-list'),
    path('auth/users/<int:pk>/', auth_views.AdminUserDetailView.as_view(), name='admin-user-detail'),
    path('auth/users/<int:pk>/set-password/', auth_views.AdminSetPasswordView.as_view(), name='admin-user-set-password'),
    path('auth/roles/', auth_views.RoleListView.as_view(), name='admin-role-list'),
    path('auth/user-meta/', auth_views.UserMetaChoicesView.as_view(), name='admin-user-meta'),
    path('customers/', views.CustomerListView.as_view(), name='customer-list'),
    path('property-clients/', views.PropertyClientListView.as_view(), name='property-client-list'),
    path('insurance-clients/', views.InsuranceClientListView.as_view(), name='insurance-client-list'),
    path('customers/<str:cust_id>/', views.CustomerDetailView.as_view(), name='customer-detail'),
    path('customers/<str:cust_id>/overview/', views.CustomerOverviewView.as_view(), name='customer-overview'),
    path('customers/<str:cust_id>/last-transaction/', views.CustomerLastTransactionView.as_view(), name='customer-last-transaction'),
    path('customers/<str:cust_id>/linked/', views.LinkedPartiesView.as_view(), name='customer-linked'),
    path('customers/<str:cust_id>/domains/hfcb/', views.HFCBDomainView.as_view(), name='hfcb-domain'),
    path('customers/<str:cust_id>/domains/<str:domain>/', views.DomainView.as_view(), name='domain'),
    path('customers/<str:cust_id>/recommendations/', views.RecommendationsView.as_view(), name='recommendations'),
    path('customers/<str:cust_id>/insights/', views.CustomerInsightsView.as_view(), name='customer-insights'),
    path('customers/<str:cust_id>/relationship/', views.CustomerRelationshipView.as_view(), name='customer-relationship'),
    path('customers/<str:cust_id>/ask/', views.CustomerAskView.as_view(), name='customer-ask'),
    path('customers/<str:cust_id>/pitch-brief/', views.CustomerPitchBriefView.as_view(), name='customer-pitch-brief'),
    path('customers/<str:cust_id>/statement/', views.CustomerStatementView.as_view(), name='customer-statement'),
    # --- recommendation outcome-logging (the feedback loop) ---
    path('recommendations/feedback/', feedback_views.FeedbackView.as_view(), name='rec-feedback'),
    path('recommendations/feedback/stats/', feedback_views.FeedbackStatsView.as_view(), name='rec-feedback-stats'),
    path('portfolio/overview/', views.PortfolioOverviewView.as_view(), name='portfolio-overview'),
    path('portfolio/worklist/', views.WorklistView.as_view(), name='worklist'),
    path('portfolio/activity-prospects/', views.ActivityProspectsView.as_view(), name='activity-prospects'),
    path('portfolio/maturities/', views.MaturitiesView.as_view(), name='maturities'),
    path('alerts/', views.AlertsView.as_view(), name='alerts'),
    path('birthdays/', views.BirthdaysView.as_view(), name='birthdays'),
    # --- an RM's own book (or whole book for management) roll-up ---
    path('book/', views.BookSummaryView.as_view(), name='book-summary'),
    # --- admin: live-warehouse data health ---
    path('admin/health/', views.DataHealthView.as_view(), name='data-health'),
    # --- observability: ops dashboard + audit trail (admin) + client telemetry beacon ---
    path('observability/overview/', observability_views.ObservabilityOverviewView.as_view(), name='obs-overview'),
    path('observability/audit/', observability_views.AuditListView.as_view(), name='obs-audit'),
    # Change audit — who altered an account, role, RM allocation or feedback label.
    path('observability/changes/', observability_views.ChangeAuditView.as_view(), name='obs-changes'),
    # One file for a whole filtered table (CSV / Excel), built server-side.
    path('observability/export/', observability_views.ReportExportView.as_view(), name='obs-export'),
    path('telemetry/collect/', observability_views.TelemetryCollectView.as_view(), name='telemetry-collect'),
]
