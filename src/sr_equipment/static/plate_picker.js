const platePicker = document.getElementById('plate-picker');
if (platePicker) {
  const input = platePicker.querySelector('input');
  const disclosure = platePicker.querySelector('details');
  const options = Array.from(disclosure.querySelectorAll('button[data-plate]'));
  const noMatches = disclosure.querySelector('[role="status"]');
  const department = document.getElementById(platePicker.dataset.departmentTarget);
  disclosure.hidden = false;

  function filterOptions(query) {
    const term = query.trim().toUpperCase();
    options.forEach(option => {
      option.hidden = !Array.from(option.children).some(part => part.textContent.toUpperCase().includes(term));
    });
    noMatches.hidden = options.some(option => !option.hidden && option.dataset.plate);
  }

  disclosure.querySelector('summary').addEventListener('click', () => {
    if (!disclosure.open) filterOptions('');
  });
  input.addEventListener('input', () => {
    filterOptions(input.value);
    disclosure.open = true;
  });
  input.form.addEventListener('reset', () => {
    disclosure.open = false;
  });
  disclosure.addEventListener('click', event => {
    const option = event.target.closest('button[data-plate]');
    if (!option) return;
    input.value = option.dataset.plate;
    if (department) department.value = option.dataset.department;
    disclosure.open = false;
    input.focus();
  });
  platePicker.addEventListener('keydown', event => {
    if (event.key === 'Escape' && disclosure.open) {
      event.preventDefault();
      disclosure.open = false;
      input.focus();
    } else if (event.key === 'ArrowDown' && event.target === input) {
      event.preventDefault();
      if (!disclosure.open) filterOptions('');
      disclosure.open = true;
      options.find(option => !option.hidden)?.focus();
    }
  });
  platePicker.addEventListener('focusout', event => {
    if (event.relatedTarget && !platePicker.contains(event.relatedTarget)) disclosure.open = false;
  });
  document.addEventListener('click', event => {
    if (!platePicker.contains(event.target)) disclosure.open = false;
  });
}
