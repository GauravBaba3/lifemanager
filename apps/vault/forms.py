from django import forms
from django.utils.translation import gettext_lazy as _

from .models import DocumentFolder


class DocumentFolderForm(forms.Form):
    name = forms.CharField(
        max_length=150,
        label=_("Folder Name"),
        widget=forms.TextInput(attrs={'class': 'form-input', 'placeholder': 'e.g. Tax Returns, Receipts'}),
    )
    parent = forms.ModelChoiceField(
        queryset=DocumentFolder.objects.none(),
        required=False,
        empty_label=_("/ (Vault Root)"),
        label=_("Parent Folder"),
        widget=forms.Select(attrs={'class': 'form-input'}),
    )

    def __init__(self, user, *args, exclude_folder_ids=None, **kwargs):
        super().__init__(*args, **kwargs)
        qs = DocumentFolder.objects.filter(user=user, is_deleted=False).order_by('full_path')
        if exclude_folder_ids:
            qs = qs.exclude(pk__in=exclude_folder_ids)
        self.fields['parent'].queryset = qs


class DocumentRenameForm(forms.Form):
    display_name = forms.CharField(
        max_length=255,
        label=_("Document Name"),
        widget=forms.TextInput(attrs={'class': 'form-input', 'placeholder': 'Document title'}),
    )


class DocumentMoveForm(forms.Form):
    folder = forms.ModelChoiceField(
        queryset=DocumentFolder.objects.none(),
        required=False,
        empty_label=_("/ (Vault Root)"),
        label=_("Destination Folder"),
        widget=forms.Select(attrs={'class': 'form-input'}),
    )

    def __init__(self, user, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['folder'].queryset = DocumentFolder.objects.filter(
            user=user, is_deleted=False
        ).order_by('full_path')
