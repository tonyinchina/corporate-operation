const pageSize = document.querySelector('.filters select[name="page_size"]');
pageSize.addEventListener('change', () => pageSize.form.requestSubmit());

const monthInput = pageSize.form.elements.namedItem('issued_month');
if (monthInput.type !== 'month') {
  const picker = document.querySelector('.month-picker');
  const summary = picker.querySelector('summary');
  const yearLabel = picker.querySelector('.month-picker-year span');
  const months = picker.querySelectorAll('button[data-month]');
  let year = Number(monthInput.value.slice(0, 4)) || new Date().getFullYear();

  function monthValue(month) {
    return month ? `${String(year).padStart(4, '0')}-${month}` : '';
  }

  function updatePicker() {
    summary.textContent = monthInput.value ? `开票月份：${monthInput.value}` : '开票月份';
    yearLabel.textContent = `${year}年`;
    months.forEach(button => {
      button.setAttribute('aria-pressed', String(monthValue(button.dataset.month) === monthInput.value));
    });
  }

  picker.querySelectorAll('button[data-year-step]').forEach(button => {
    button.addEventListener('click', () => {
      year = Math.min(9999, Math.max(1, year + Number(button.dataset.yearStep)));
      updatePicker();
    });
  });
  months.forEach(button => {
    button.addEventListener('click', () => {
      monthInput.value = monthValue(button.dataset.month);
      updatePicker();
      picker.open = false;
      summary.focus();
    });
  });
  picker.addEventListener('keydown', event => {
    if (event.key === 'Escape' && picker.open) {
      picker.open = false;
      summary.focus();
    }
  });
  monthInput.closest('label').hidden = true;
  monthInput.type = 'hidden';
  picker.hidden = false;
  updatePicker();
}

const bookingForm = document.getElementById('invoice-booking-form');
if (bookingForm) {
  const checkboxes = Array.from(bookingForm.elements).filter(input => input.name === 'invoice_uid');
  const selectPage = document.getElementById('select-page');
  const submitButtons = bookingForm.querySelectorAll('button[type="submit"]');

  function updateSelection() {
    selectPage.textContent = checkboxes.every(checkbox => checkbox.checked) ? '取消全选' : '全选';
    const hasSelection = checkboxes.some(checkbox => checkbox.checked);
    submitButtons.forEach(button => { button.disabled = !hasSelection; });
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
