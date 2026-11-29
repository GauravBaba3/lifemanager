from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from .cloudinary_client import CloudinaryConfigError, CloudinaryOperationError, is_cloudinary_configured
from .forms import DocumentFolderForm, DocumentMoveForm, DocumentRenameForm
from .models import CloudinaryDeletionQueue, DocumentFile, DocumentFolder
from .services import VaultService
from .validators import FILE_FORMAT_SPECS, get_max_file_size_bytes


def _apply_no_store_security_headers(response, referrer_policy='no-referrer'):
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate, private'
    response['Pragma'] = 'no-cache'
    response['X-Content-Type-Options'] = 'nosniff'
    response['Referrer-Policy'] = referrer_policy
    return response


def _wants_json(request):
    accept = request.headers.get('Accept', '')
    return 'application/json' in accept or request.headers.get('X-Requested-With') == 'XMLHttpRequest'


@login_required
def vault_explorer_view(request, pk=None):
    """Main hierarchical Vault browser with search, filtering, sorting, view toggle, and pagination."""
    current_folder = None
    if pk is not None:
        current_folder = get_object_or_404(DocumentFolder, pk=pk, user=request.user, is_deleted=False)

    q = (request.GET.get('q') or '').strip()
    file_type = (request.GET.get('type') or 'all').strip().lower()
    sort_by = (request.GET.get('sort') or 'newest').strip().lower()
    fav_only = request.GET.get('favorite') == '1'
    view_mode = 'grid' if request.GET.get('view') == 'grid' else 'list'

    is_filtered = bool(q or (file_type and file_type != 'all') or fav_only)

    # Folders: inside current folder when browsing normally, or filtered across user's folders when searching
    if is_filtered and current_folder is None:
        folders_qs = DocumentFolder.objects.filter(user=request.user, is_deleted=False)
        if q:
            folders_qs = folders_qs.filter(name__icontains=q)
        else:
            folders_qs = folders_qs.none()
    else:
        folders_qs = DocumentFolder.objects.filter(
            user=request.user, parent=current_folder, is_deleted=False
        )
        if q:
            folders_qs = folders_qs.filter(name__icontains=q)

    # Files: scoped to folder or across all user files when filtering at root
    if is_filtered and current_folder is None:
        files_qs = DocumentFile.objects.filter(user=request.user, is_deleted=False).select_related('folder')
    elif current_folder is not None:
        files_qs = DocumentFile.objects.filter(
            user=request.user, folder=current_folder, is_deleted=False
        ).select_related('folder')
    else:
        files_qs = DocumentFile.objects.filter(
            user=request.user, folder__isnull=True, is_deleted=False
        )

    if q:
        files_qs = files_qs.filter(
            Q(display_name__icontains=q)
            | Q(original_filename__icontains=q)
            | Q(file_extension__icontains=q)
        )

    if fav_only:
        files_qs = files_qs.filter(is_favorite=True)

    if file_type == 'image':
        files_qs = files_qs.filter(file_extension__in=['jpg', 'jpeg', 'png', 'webp', 'gif'])
    elif file_type == 'pdf':
        files_qs = files_qs.filter(file_extension='pdf')
    elif file_type == 'document':
        files_qs = files_qs.filter(file_extension__in=['doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'txt', 'csv'])

    sort_map_files = {
        'newest': ('-created_at', 'display_name'),
        'oldest': ('created_at', 'display_name'),
        'name': ('display_name', '-created_at'),
        'size': ('-file_size_bytes', 'display_name'),
    }
    sort_map_folders = {
        'newest': ('name',),
        'oldest': ('created_at', 'name'),
        'name': ('name',),
        'size': ('name',),
    }
    folders = folders_qs.order_by(*sort_map_folders.get(sort_by, ('name',)))
    files_qs = files_qs.order_by(*sort_map_files.get(sort_by, ('-created_at', 'display_name')))

    paginator = Paginator(files_qs, 24)
    page_obj = paginator.get_page(request.GET.get('page'))

    storage_cache = VaultService.get_storage_cache(request.user)
    pending_queue_count = CloudinaryDeletionQueue.objects.filter(
        user=request.user, status__in=['PENDING', 'FAILED']
    ).count()
    breadcrumbs = current_folder.get_ancestors() if current_folder else []

    return render(request, 'modules/vault/explorer.html', {
        'current_folder': current_folder,
        'breadcrumbs': breadcrumbs,
        'folders': folders,
        'page_obj': page_obj,
        'files': page_obj.object_list,
        'storage_cache': storage_cache,
        'pending_queue_count': pending_queue_count,
        'cloudinary_configured': is_cloudinary_configured(),
        'max_file_mb': round(get_max_file_size_bytes() / (1024 * 1024), 1),
        'current_q': q,
        'current_type': file_type,
        'current_sort': sort_by,
        'fav_only': fav_only,
        'view_mode': view_mode,
        'is_filtered': is_filtered,
    })


@login_required
def folder_create_view(request):
    initial_parent_id = request.GET.get('parent') or request.POST.get('parent')
    initial_parent = None
    if initial_parent_id:
        initial_parent = DocumentFolder.objects.filter(
            pk=initial_parent_id, user=request.user, is_deleted=False
        ).first()

    if request.method == 'POST':
        form = DocumentFolderForm(request.user, request.POST)
        if form.is_valid():
            try:
                folder = VaultService.create_folder(
                    request.user,
                    name=form.cleaned_data['name'],
                    parent=form.cleaned_data.get('parent'),
                )
                messages.success(request, f"Created folder '{folder.name}'.")
                return redirect('vault:folder', pk=folder.pk)
            except ValidationError as exc:
                for msg in exc.messages:
                    form.add_error(None, msg)
    else:
        form = DocumentFolderForm(request.user, initial={'parent': initial_parent})

    return render(request, 'modules/vault/folder_form.html', {
        'form': form,
        'mode': 'create',
        'cancel_url': reverse('vault:folder', args=[initial_parent.pk]) if initial_parent else reverse('vault:explorer'),
    })


@login_required
def folder_edit_view(request, pk):
    folder = get_object_or_404(DocumentFolder, pk=pk, user=request.user, is_deleted=False)
    descendant_ids = [folder.pk] + VaultService._collect_descendant_ids(folder, include_deleted=True)

    if request.method == 'POST':
        form = DocumentFolderForm(request.user, request.POST, exclude_folder_ids=descendant_ids)
        if form.is_valid():
            try:
                new_name = form.cleaned_data['name']
                new_parent = form.cleaned_data.get('parent')
                if new_parent and new_parent.user_id != request.user.pk:
                    raise ValidationError("Invalid destination folder.")
                if new_parent != folder.parent:
                    folder = VaultService.move_folder(request.user, folder, new_parent=new_parent)
                if new_name != folder.name:
                    folder = VaultService.rename_folder(request.user, folder, new_name=new_name)
                messages.success(request, f"Updated folder '{folder.name}'.")
                return redirect('vault:folder', pk=folder.pk)
            except (ValidationError, PermissionError) as exc:
                msg_list = exc.messages if hasattr(exc, 'messages') else [str(exc)]
                for msg in msg_list:
                    form.add_error(None, msg)
    else:
        form = DocumentFolderForm(
            request.user,
            initial={'name': folder.name, 'parent': folder.parent},
            exclude_folder_ids=descendant_ids,
        )

    return render(request, 'modules/vault/folder_form.html', {
        'form': form,
        'mode': 'edit',
        'folder': folder,
        'cancel_url': reverse('vault:folder', args=[folder.pk]),
    })


@login_required
def folder_delete_view(request, pk):
    folder = get_object_or_404(DocumentFolder, pk=pk, user=request.user, is_deleted=False)
    descendant_ids = VaultService._collect_descendant_ids(folder, include_deleted=False)
    subtree_folder_ids = [folder.pk] + descendant_ids
    subfolder_count = len(descendant_ids)
    file_count = DocumentFile.objects.filter(
        user=request.user, folder_id__in=subtree_folder_ids, is_deleted=False
    ).count()

    if request.method == 'POST':
        if (subfolder_count > 0 or file_count > 0) and request.POST.get('confirm_recursive') != 'yes':
            messages.warning(request, "Please confirm moving this folder and its nested items to the Recycle Bin.")
            return redirect('vault:folder_delete', pk=folder.pk)
        parent_pk = folder.parent_id
        VaultService.soft_delete_folder(request.user, folder)
        messages.success(
            request,
            f"Moved folder '{folder.name}' ({file_count} files) to Recycle Bin. Cloud assets remain preserved until permanent purge.",
        )
        if parent_pk:
            return redirect('vault:folder', pk=parent_pk)
        return redirect('vault:explorer')

    return render(request, 'modules/vault/folder_confirm_delete.html', {
        'folder': folder,
        'subfolder_count': subfolder_count,
        'file_count': file_count,
    })


@login_required
def file_upload_view(request):
    folder_id = request.GET.get('folder') or request.POST.get('folder')
    target_folder = None
    if folder_id:
        target_folder = DocumentFolder.objects.filter(pk=folder_id, user=request.user, is_deleted=False).first()

    if request.method == 'POST':
        uploaded_files = request.FILES.getlist('files') or request.FILES.getlist('file')
        if not uploaded_files:
            err_msg = "Please select at least one file to upload."
            if _wants_json(request):
                return JsonResponse({'status': 'error', 'errors': [err_msg]}, status=400)
            messages.error(request, err_msg)
            return redirect(request.path + (f'?folder={target_folder.pk}' if target_folder else ''))

        created_docs = []
        errors = []
        for fobj in uploaded_files:
            try:
                doc = VaultService.upload_document(request.user, fobj, folder=target_folder)
                created_docs.append({
                    'id': str(doc.pk),
                    'name': doc.display_name,
                    'size': doc.human_size,
                    'detail_url': reverse('vault:file_detail', args=[doc.pk]),
                })
            except (ValidationError, CloudinaryConfigError, CloudinaryOperationError, PermissionError) as exc:
                if hasattr(exc, 'messages'):
                    errors.extend(f"{fobj.name}: {m}" for m in exc.messages)
                else:
                    errors.append(f"{fobj.name}: {exc}")

        if _wants_json(request):
            status_code = 200 if created_docs and not errors else (207 if created_docs and errors else 400)
            return JsonResponse({
                'status': 'ok' if not errors else ('partial' if created_docs else 'error'),
                'uploaded': created_docs,
                'errors': errors,
                'redirect_url': (
                    reverse('vault:folder', args=[target_folder.pk]) if target_folder else reverse('vault:explorer')
                ),
            }, status=status_code)

        if created_docs:
            messages.success(request, f"Uploaded {len(created_docs)} file(s) securely to the Document Vault.")
        for err in errors:
            messages.error(request, err)
        if errors and not created_docs:
            return redirect(request.path + (f'?folder={target_folder.pk}' if target_folder else ''))
        if target_folder:
            return redirect('vault:folder', pk=target_folder.pk)
        return redirect('vault:explorer')

    folders = DocumentFolder.objects.filter(user=request.user, is_deleted=False).order_by('full_path')
    allowed_exts = sorted(FILE_FORMAT_SPECS.keys())
    return render(request, 'modules/vault/upload_form.html', {
        'target_folder': target_folder,
        'folders': folders,
        'allowed_extensions': allowed_exts,
        'accept_attr': ','.join(f'.{ext}' for ext in allowed_exts),
        'max_file_bytes': get_max_file_size_bytes(),
        'max_file_mb': round(get_max_file_size_bytes() / (1024 * 1024), 1),
        'cloudinary_configured': is_cloudinary_configured(),
    })


@login_required
def file_detail_view(request, pk):
    doc = get_object_or_404(DocumentFile, pk=pk, user=request.user, is_deleted=False)
    breadcrumbs = doc.folder.get_ancestors() if (doc.folder and not doc.folder.is_deleted) else []
    rename_form = DocumentRenameForm(initial={'display_name': doc.display_name})
    move_form = DocumentMoveForm(request.user, initial={'folder': doc.folder})
    response = render(request, 'modules/vault/file_detail.html', {
        'doc': doc,
        'breadcrumbs': breadcrumbs,
        'rename_form': rename_form,
        'move_form': move_form,
        'cloudinary_configured': is_cloudinary_configured(),
        'preview_url': reverse('vault:file_preview', args=[doc.pk]) if doc.is_previewable else None,
        'download_url': reverse('vault:file_download', args=[doc.pk]),
    })
    return _apply_no_store_security_headers(response, referrer_policy='same-origin')


@login_required
def file_preview_view(request, pk):
    doc = get_object_or_404(DocumentFile, pk=pk, user=request.user, is_deleted=False)
    if not doc.is_previewable:
        messages.warning(request, "Inline preview is unavailable for this file format. Downloading securely instead.")
        return redirect('vault:file_download', pk=doc.pk)

    try:
        signed_url = VaultService.generate_preview_url(request.user, doc, ttl_seconds=300)
    except (CloudinaryConfigError, ValidationError) as exc:
        msg = exc.messages[0] if hasattr(exc, 'messages') else str(exc)
        messages.error(request, msg)
        return redirect('vault:file_detail', pk=doc.pk)

    return _apply_no_store_security_headers(HttpResponseRedirect(signed_url))


@login_required
def file_download_view(request, pk):
    doc = get_object_or_404(DocumentFile, pk=pk, user=request.user, is_deleted=False)
    try:
        signed_url = VaultService.generate_download_url(request.user, doc, ttl_seconds=300)
    except (CloudinaryConfigError, ValidationError) as exc:
        msg = exc.messages[0] if hasattr(exc, 'messages') else str(exc)
        messages.error(request, msg)
        return redirect('vault:file_detail', pk=doc.pk)

    return _apply_no_store_security_headers(HttpResponseRedirect(signed_url))


@login_required
@require_POST
def file_rename_view(request, pk):
    doc = get_object_or_404(DocumentFile, pk=pk, user=request.user, is_deleted=False)
    form = DocumentRenameForm(request.POST)
    if form.is_valid():
        try:
            VaultService.rename_document(request.user, doc, form.cleaned_data['display_name'])
            messages.success(request, f"Renamed file to '{doc.display_name}'.")
        except ValidationError as exc:
            for msg in exc.messages:
                messages.error(request, msg)
    else:
        messages.error(request, "Please enter a valid document name.")
    return redirect('vault:file_detail', pk=doc.pk)


@login_required
@require_POST
def file_move_view(request, pk):
    doc = get_object_or_404(DocumentFile, pk=pk, user=request.user, is_deleted=False)
    form = DocumentMoveForm(request.user, request.POST)
    if form.is_valid():
        try:
            VaultService.move_document(request.user, doc, target_folder=form.cleaned_data.get('folder'))
            dest = doc.folder.full_path if doc.folder else '/'
            messages.success(request, f"Moved '{doc.display_name}' to {dest}.")
        except (ValidationError, PermissionError) as exc:
            msg = exc.messages[0] if hasattr(exc, 'messages') else str(exc)
            messages.error(request, msg)
    else:
        messages.error(request, "Invalid destination folder selected.")
    return redirect('vault:file_detail', pk=doc.pk)


@login_required
@require_POST
def file_favorite_toggle_view(request, pk):
    doc = get_object_or_404(DocumentFile, pk=pk, user=request.user, is_deleted=False)
    doc.is_favorite = not doc.is_favorite
    doc.save(update_fields=['is_favorite', 'updated_at'])
    if _wants_json(request):
        return JsonResponse({'status': 'ok', 'is_favorite': doc.is_favorite})
    return redirect(request.POST.get('next') or reverse('vault:file_detail', args=[doc.pk]))


@login_required
@require_POST
def file_delete_view(request, pk):
    doc = get_object_or_404(DocumentFile, pk=pk, user=request.user, is_deleted=False)
    folder_pk = doc.folder_id
    title = doc.display_name
    VaultService.soft_delete_document(request.user, doc)
    messages.success(
        request,
        f"Moved '{title}' to Recycle Bin. Remote cloud asset stays intact until permanent purge.",
    )
    if folder_pk:
        return redirect('vault:folder', pk=folder_pk)
    return redirect('vault:explorer')


@login_required
def deletion_queue_view(request):
    """Operational telemetry showing the current user's pending/failed Cloudinary cleanup retries."""
    queue_items = CloudinaryDeletionQueue.objects.filter(user=request.user).order_by('-created_at')
    counts = {
        'pending': queue_items.filter(status='PENDING').count(),
        'failed': queue_items.filter(status='FAILED').count(),
        'completed': queue_items.filter(status='COMPLETED').count(),
    }
    return render(request, 'modules/vault/queue_status.html', {
        'queue_items': queue_items[:50],
        'counts': counts,
        'cloudinary_configured': is_cloudinary_configured(),
    })


@login_required
def storage_summary_api(request):
    cache = VaultService.get_storage_cache(request.user)
    return JsonResponse({
        'status': 'ok',
        'total_bytes_used': cache.total_bytes_used,
        'human_bytes_used': cache.human_bytes_used,
        'total_active_files': cache.total_active_files,
        'total_active_folders': cache.total_active_folders,
        'trashed_bytes_used': cache.trashed_bytes_used,
        'trashed_files_count': cache.trashed_files_count,
        'last_calculated_at': cache.last_calculated_at.isoformat(),
    })
