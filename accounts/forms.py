from uuid import uuid4

from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.exceptions import ValidationError
from django import forms
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from PIL import Image, UnidentifiedImageError

from core.images import AVATAR_SIZE, encode_webp
from core.privacy import POLICY_VERSION

class RegisterUserForm(UserCreationForm):
    # Not checked in advance; required=True makes the server refuse a sign-up without it.
    privacy_consent = forms.BooleanField(
        required=True,
        error_messages={"required": _("To create an account, agree to the processing of your personal data")},
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["password1"].widget.render_value = True
        self.fields["password2"].widget.render_value = True

    class Meta(UserCreationForm.Meta):
        model = get_user_model()
        fields = UserCreationForm.Meta.fields + ("email",)

    def save(self, commit: bool = True):
        # The consent is saved in the same INSERT as the user.
        self.instance.privacy_accepted_at = timezone.now()
        self.instance.privacy_policy_version = POLICY_VERSION
        return super().save(commit)


class AvatarUpdateForm(forms.ModelForm):
    class Meta:
        model = get_user_model()
        fields = ("avatar_image",)
        widgets = {
            "avatar_image": forms.FileInput(
                attrs={"accept": "image/*", "class": "profile-avatar-input"}
            )
        }

    def clean_avatar_image(self):
        uploaded_file = self.cleaned_data.get("avatar_image")
        if not uploaded_file:
            return uploaded_file

        if uploaded_file.size > 12 * 1024 * 1024:
            raise ValidationError(_("The image must be smaller than 12 MB"))

        try:
            uploaded_file.seek(0)
            with Image.open(uploaded_file) as source_image:
                data = encode_webp(source_image, AVATAR_SIZE)
        except (UnidentifiedImageError, OSError, ValueError):
            raise ValidationError(_("Upload a valid image file"))

        return ContentFile(data, name=f"avatar_{uuid4().hex}.webp")

