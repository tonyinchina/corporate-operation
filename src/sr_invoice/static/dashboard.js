const pageSize = document.querySelector('.filters select[name="page_size"]');
pageSize.addEventListener('change', () => pageSize.form.requestSubmit());
