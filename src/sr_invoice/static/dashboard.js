const uploadDialog = document.getElementById('upload-dialog');
document.getElementById('open-upload').addEventListener('click', () => uploadDialog.showModal());
uploadDialog.addEventListener('keydown', event => {
  if (event.key === 'Escape') {
    event.preventDefault();
    uploadDialog.close();
  }
});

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

// Keep the edited row at the same viewport position across edit/save/cancel reloads;
// fragment scrolling after a POST redirect is unreliable in some browsers (e.g. Safari).
const rowPositionKey = 'invoice-row-position';

function rememberRowPosition(row) {
  try {
    sessionStorage.setItem(rowPositionKey, JSON.stringify({ id: row.id, top: row.getBoundingClientRect().top }));
  } catch {}
}

document.querySelectorAll('tr[id^="invoice-"] a.button-link').forEach(link => {
  link.addEventListener('click', () => rememberRowPosition(link.closest('tr')));
});
const editForm = document.getElementById('invoice-edit-form');
if (editForm) {
  editForm.addEventListener('submit', () => rememberRowPosition(editForm.closest('tr')));
}

function restoreRowPosition() {
  let saved = null;
  try {
    saved = JSON.parse(sessionStorage.getItem(rowPositionKey));
    sessionStorage.removeItem(rowPositionKey);
  } catch {}
  const hashId = decodeURIComponent(location.hash.slice(1));
  const row = (saved?.id && document.getElementById(saved.id)) || document.getElementById(hashId);
  if (!row || !row.id.startsWith('invoice-') || row.id === 'invoice-list') return;
  if (saved?.id === row.id && Number.isFinite(saved.top)) {
    window.scrollTo(0, window.scrollY + row.getBoundingClientRect().top - saved.top);
  } else {
    row.scrollIntoView({ block: 'center' });
  }
}

if (document.readyState === 'complete') restoreRowPosition();
else window.addEventListener('load', restoreRowPosition, { once: true });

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
