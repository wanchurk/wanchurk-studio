from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError
from django.shortcuts import redirect, render
from django.utils.translation import gettext
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods

from .access import can_create_operator
from .forms import EMAIL_IN_USE, OperatorCreationForm
from .services import EmailInUseError, email_in_use, issue_operator


@sensitive_post_parameters("password1", "password2")
@sensitive_variables()  # Validators also receive the raw password as a local Python argument.
@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def create_operator(request):
    if not can_create_operator(request.user):
        raise PermissionDenied
    form = OperatorCreationForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            issue_operator(creator=request.user, form=form)
        except EmailInUseError:
            form.add_error("email", EMAIL_IN_USE)
        except IntegrityError:
            # A concurrent public signup/operator insert may have won after validation.
            # Rollback has already finished; do not swallow unrelated integrity failures.
            if not email_in_use(form.cleaned_data["email"]):
                raise
            form.add_error("email", EMAIL_IN_USE)
        else:
            messages.success(request, gettext("Administrator created."))
            return redirect("member_ops:administrators")
    return render(request, "platform_ops/operator_form.html", {"form": form})
