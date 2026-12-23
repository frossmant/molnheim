# Modified for Molnheim.
from django.conf import settings
from django.contrib.auth.views import LogoutView
from .setup import SetupLoginView as LoginView
from django.urls import path

from . import devices, oidc, passkeys, views
from .forms import LoginForm
from .otp import SingleDeviceOTPForm

app_name = "accounts"

urlpatterns = [
    path("pair/", devices.approve, name="pair"),
    # LOGOUT_REDIRECT_URL sends a signed-out user to the sign-in page
    path("logout/", LogoutView.as_view(), name="logout"),
    path("logout/others/", views.logout_others, name="logout_others"),
    path("profile/", views.profile, name="profile"),
    path("profile/<int:user_id>/", views.account, name="account"),
    path("profile/<int:user_id>/api_token/<str:token_key>/delete/", views.api_token_delete,
         name="account_api_token_delete"),
    path("profile/<int:user_id>/ssh_key/<int:pk>/delete/", views.ssh_key_delete, name="account_ssh_key_delete"),
    path("change_password/", views.change_password, name="change_password"),
    path(
        "user_instance/create/<int:user_id>/",
        views.user_instance_create,
        name="user_instance_create",
    ),
    path(
        "user_instance/<int:pk>/update/",
        views.user_instance_update,
        name="user_instance_update",
    ),
    path(
        "user_instance/<int:pk>/delete/",
        views.user_instance_delete,
        name="user_instance_delete",
    ),
    path("ssh_key/create/", views.ssh_key_create, name="ssh_key_create"),
    path("ssh_key/<int:pk>/delete/", views.ssh_key_delete, name="ssh_key_delete"),
    path("api_token/create/", views.api_token_create, name="api_token_create"),
    path("api_token/created/", views.api_token_created, name="api_token_created"),
    path("api_token/<str:token_key>/delete/", views.api_token_delete, name="api_token_delete"),
    path("oidc/", oidc.start, name="oidc_start"),
    path("oidc/callback/", oidc.callback, name="oidc_callback"),
    path("oidc/connect/", oidc.link, name="oidc_link"),
    path("oidc/disconnect/", oidc.unlink, name="oidc_unlink"),
    path("passkeys/options/", passkeys.register_options, name="passkey_options"),
    path("passkeys/add/", passkeys.register, name="passkey_add"),
    path("passkeys/<int:pk>/delete/", passkeys.delete, name="passkey_delete"),
    path("profile/<int:user_id>/passkey/<int:pk>/delete/", passkeys.delete_of, name="account_passkey_delete"),
    path("passkeys/sign-in/options/", passkeys.sign_in_options, name="passkey_sign_in_options"),
    path("passkeys/sign-in/", passkeys.sign_in, name="passkey_sign_in"),
    path("otp_enroll/", views.otp_enroll, name="otp_enroll"),
    path("email_otp/", views.email_otp, name="email_otp"),
    path("otp_qr/", views.otp_qr, name="otp_qr"),
    path(
        "admin_email_otp/<int:user_id>/",
        views.admin_email_otp,
        name="admin_email_otp",
    ),
    path("admin_reset_otp/<int:user_id>/", views.admin_reset_otp, name="admin_reset_otp"),
    path("admin_unlock/<int:user_id>/", views.admin_unlock, name="admin_unlock"),
]

if settings.OTP_ENABLED:
    urlpatterns += [
        path(
            "login/",
            LoginView.as_view(
                template_name="accounts/otp_login.html",
                authentication_form=SingleDeviceOTPForm,
                redirect_authenticated_user=True,
            ),
            name="login",
        ),
    ]
else:
    urlpatterns += (
        path("login/", LoginView.as_view(template_name="login.html", authentication_form=LoginForm,
                                           redirect_authenticated_user=True), name="login"),
    )
