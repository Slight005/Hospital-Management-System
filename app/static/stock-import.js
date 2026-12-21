(() => {
  const form = document.getElementById("stock-import-form");
  const input = document.getElementById("stock-import-file");
  const dropzone = document.getElementById("stock-import-dropzone");
  const filename = document.getElementById("stock-import-filename");
  const progress = document.getElementById("stock-import-progress");

  if (!form || !input || !dropzone || !filename || !progress) return;

  const showSelection = () => {
    const file = input.files[0];
    filename.textContent = file ? file.name : "No file selected";
    input.setCustomValidity(
      file && file.size > 16 * 1024 * 1024 ? "Files must be 16 MB or smaller." : ""
    );
  };

  input.addEventListener("change", showSelection);
  for (const eventName of ["dragenter", "dragover"]) {
    dropzone.addEventListener(eventName, (event) => {
      event.preventDefault();
      dropzone.classList.add("is-dragging");
    });
  }
  for (const eventName of ["dragleave", "drop"]) {
    dropzone.addEventListener(eventName, (event) => {
      event.preventDefault();
      dropzone.classList.remove("is-dragging");
    });
  }
  dropzone.addEventListener("drop", (event) => {
    if (event.dataTransfer.files.length) {
      input.files = event.dataTransfer.files;
      showSelection();
    }
  });
  form.addEventListener("submit", (event) => {
    if (!input.files.length) {
      event.preventDefault();
      input.focus();
      return;
    }
    if (!form.reportValidity()) {
      event.preventDefault();
      return;
    }
    progress.hidden = false;
    form.querySelector("button[type=submit]").disabled = true;
  });
})();
