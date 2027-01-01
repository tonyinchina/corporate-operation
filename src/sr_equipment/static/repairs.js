for (const form of document.querySelectorAll('form[data-delete-repair]')) {
  form.addEventListener('submit', event => {
    if (!window.confirm(`确定删除工单 ${form.dataset.deleteRepair} 吗？已归档的签字文件也会删除，此操作无法撤销。`)) {
      event.preventDefault();
    }
  });
  form.querySelector('button').disabled = false;
}
