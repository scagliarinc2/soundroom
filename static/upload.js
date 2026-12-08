(() => {
    const form = document.getElementById("sound-upload-form");
    const input = document.getElementById("sound_files");
    const list = document.getElementById("selected-file-list");
    const status = document.getElementById("upload-selection-status");
    const submit = document.getElementById("upload-submit-button");
    if (!form || !input || !list || !status || !submit) return;

    const maxFiles = Number(form.dataset.maxFiles);
    const maxBytes = Number(form.dataset.maxBytes);
    const allowedExtensions = new Set(["flac", "m4a", "mp3", "ogg", "wav"]);
    let files = [];
    const titles = new Map();

    const formatSize = (bytes) => {
        if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
        return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    };

    const defaultTitle = (filename) =>
        filename.replace(/\.[^.]+$/, "").replace(/[_-]+/g, " ").trim();

    const updateStatus = (errors) => {
        const totalBytes = files.reduce((total, file) => total + file.size, 0);
        const titleError = files.some((file) => {
            const value = titles.get(file)?.trim() ?? "";
            return value.length === 0 || value.length > 120;
        });
        const messages = errors.slice();
        if (titleError) messages.push("Enter a title between 1 and 120 characters for every file.");

        if (files.length === 0) {
            status.textContent = "No files selected.";
        } else {
            status.textContent = `${files.length} file${files.length === 1 ? "" : "s"} selected (${formatSize(totalBytes)}).${messages.length ? ` ${messages.join(" ")}` : ""}`;
        }
        status.classList.toggle("upload-selection-error", messages.length > 0);
        submit.disabled = messages.length > 0 || files.length === 0;
    };

    const updateSelection = () => {
        list.replaceChildren();
        const totalBytes = files.reduce((total, file) => total + file.size, 0);
        const errors = [];
        if (files.length > maxFiles) errors.push(`Choose no more than ${maxFiles} files.`);
        if (totalBytes > maxBytes) errors.push(`The combined size must be no more than ${formatSize(maxBytes)}.`);

        files.forEach((file, index) => {
            const extension = file.name.includes(".")
                ? file.name.split(".").pop().toLowerCase()
                : "";
            if (!allowedExtensions.has(extension)) {
                errors.push(`${file.name}: unsupported format.`);
            }

            const row = document.createElement("li");
            row.className = "upload-file-row";

            const summary = document.createElement("div");
            summary.className = "min-width-0";
            const filename = document.createElement("div");
            filename.className = "upload-file-name";
            filename.textContent = file.name;
            filename.title = file.name;
            const size = document.createElement("div");
            size.className = "upload-file-size";
            size.textContent = formatSize(file.size);
            summary.append(filename, size);

            const remove = document.createElement("button");
            remove.className = "btn btn-sm btn-outline-secondary upload-file-remove";
            remove.type = "button";
            remove.textContent = "Remove";
            remove.setAttribute("aria-label", `Remove ${file.name}`);
            if (typeof DataTransfer === "undefined") remove.hidden = true;
            remove.addEventListener("click", () => {
                if (typeof DataTransfer === "undefined") return;
                files.splice(index, 1);
                titles.delete(file);
                const transfer = new DataTransfer();
                files.forEach((selected) => transfer.items.add(selected));
                input.files = transfer.files;
                updateSelection();
            });

            const title = document.createElement("input");
            title.className = "form-control upload-file-title";
            title.type = "text";
            title.name = "file_titles";
            title.maxLength = 120;
            title.required = true;
            title.value = titles.get(file) ?? defaultTitle(file.name);
            title.setAttribute("aria-label", `Title for ${file.name}`);
            title.placeholder = "Sound title";
            titles.set(file, title.value);
            title.addEventListener("input", () => {
                titles.set(file, title.value);
                updateStatus(errors);
            });

            row.append(summary, remove, title);
            list.append(row);
        });

        updateStatus(errors);
    };

    input.addEventListener("change", () => {
        files = Array.from(input.files || []);
        files.forEach((file) => titles.set(file, defaultTitle(file.name)));
        updateSelection();
    });

    form.addEventListener("submit", () => {
        submit.disabled = true;
        submit.textContent = "Uploading...";
    });
})();
