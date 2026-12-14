function confirmDelete(triggerEl, customMessage) {
  var targetForm = null;
  if (triggerEl && typeof triggerEl.closest === 'function') {
    targetForm = triggerEl.closest('form');
  } else if (triggerEl && triggerEl.tagName === 'FORM') {
    targetForm = triggerEl;
  }
  if (!targetForm) {
    targetForm = document.getElementById('delete-form');
  }

  var text = customMessage || 'هل أنت متأكد من حذف هذا السجل؟ لا يمكن التراجع عن هذه العملية بعد التأكيد.';

  if (typeof Swal === 'undefined') {
    if (window.confirm(text) && targetForm) {
      targetForm.submit();
    }
    return false;
  }

  Swal.fire({
    title: 'هل أنت متأكد من الحذف؟',
    text: text,
    icon: 'warning',
    type: 'warning',
    showCancelButton: true,
    confirmButtonText: 'تأكيد الحذف',
    confirmButtonClass: 'btn btn-danger',
    cancelButtonClass: 'btn btn-secondary',
    cancelButtonText: 'إلغاء',
  }).then(function (result) {
    if ((result.isConfirmed || result.value) && targetForm) {
      targetForm.submit();
    }
  });
  return false;
}
