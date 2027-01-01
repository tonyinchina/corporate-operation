const factoryRepair = document.getElementById('factory-repair');
const factoryDateFields = document.querySelectorAll('[data-factory-date]');

function updateFactoryDates() {
  if (!factoryRepair) return;
  const sentToFactory = factoryRepair.value === '是';
  factoryDateFields.forEach(field => {
    field.hidden = !sentToFactory;
    field.querySelector('input').disabled = !sentToFactory;
  });
}

factoryRepair?.addEventListener('change', updateFactoryDates);

document.getElementById('repair-form')?.addEventListener('reset', () => {
  document.getElementById('voucher-upload')?.reset();
  // The reset event fires before the browser restores the form values.
  setTimeout(updateFactoryDates, 0);
});
