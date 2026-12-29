const pageSize = document.querySelector('.filters select[name="page_size"]');
pageSize.addEventListener('change', () => pageSize.form.requestSubmit());

const bookingForm = document.getElementById('invoice-booking-form');
if (bookingForm) {
  const checkboxes = Array.from(bookingForm.elements).filter(input => input.name === 'invoice_uid');
  const selectPage = document.getElementById('select-page');
  const submitBooking = bookingForm.querySelector('button[type="submit"]');

  function updateSelection() {
    selectPage.textContent = checkboxes.every(checkbox => checkbox.checked) ? '取消全选' : '全选';
    submitBooking.disabled = !checkboxes.some(checkbox => checkbox.checked);
  }

  selectPage.addEventListener('click', () => {
    const checked = !checkboxes.every(checkbox => checkbox.checked);
    checkboxes.forEach(checkbox => { checkbox.checked = checked; });
    updateSelection();
  });
  checkboxes.forEach(checkbox => checkbox.addEventListener('change', updateSelection));
  window.addEventListener('pageshow', updateSelection);
  selectPage.hidden = false;
  updateSelection();
}
