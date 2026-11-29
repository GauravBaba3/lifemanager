from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


def _vault_file_search_description(doc):
    return f"{doc.file_extension.upper()}, {doc.human_size}"


def _vault_folder_search_description(folder):
    return "Vault Folder"


class VaultConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.vault'
    verbose_name = _('Private Document Vault')

    def ready(self):
        try:
            from apps.common.services import search_registry
            from .models import DocumentFile, DocumentFolder

            search_registry.register(
                model_class=DocumentFile,
                search_fields=['display_name', 'original_filename', 'file_extension'],
                title_field='display_name',
                url_name='vault:file_detail',
                module_name='vault',
                badge_text='Document',
                date_field='updated_at',
                description_field=_vault_file_search_description,
            )
            search_registry.register(
                model_class=DocumentFolder,
                search_fields=['name'],
                title_field='name',
                url_name='vault:folder',
                module_name='vault',
                badge_text='Vault Folder',
                date_field='updated_at',
                description_field=_vault_folder_search_description,
            )
        except Exception:
            pass
