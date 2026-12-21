(() => {
  const config = window.pharmacyScanConfig;
  const scanInput = document.getElementById("scan-barcode");
  const message = document.getElementById("scan-message");
  const ready = document.getElementById("scan-ready");
  const tbody = document.getElementById("scan-items");
  const emptyRow = document.getElementById("scan-empty");
  const saveButton = document.getElementById("save-scan");
  const saveSummary = document.getElementById("save-summary");
  const registerPanel = document.getElementById("register-panel");
  const registerForm = document.getElementById("register-form");
  const resultPanel = document.getElementById("scan-result");
  const cameraButton = document.getElementById("camera-button");
  const cameraPanel = document.getElementById("camera-panel");
  const cameraMessage = document.getElementById("camera-message");
  const items = [];
  let sessionKey = crypto.randomUUID();
  let pendingScan = null;
  let previousKeyAt = null;
  let scanIntervals = [];
  let cameraStream = null;
  let cameraTimer = null;
  let cameraDecoder = null;
  let cameraLibrary = null;
  let lookupBusy = false;

  function focusScanner() {
    window.setTimeout(() => scanInput.focus({ preventScroll: true }), 0);
  }

  function setMessage(text, kind) {
    message.textContent = text;
    message.className = `scan-message ${kind || ""}`;
    ready.classList.toggle("scan-ready-error", kind === "error");
  }

  function beep(success) {
    try {
      const context = new (window.AudioContext || window.webkitAudioContext)();
      const oscillator = context.createOscillator();
      const gain = context.createGain();
      oscillator.type = "sine";
      oscillator.frequency.value = success ? 880 : 260;
      gain.gain.value = 0.045;
      oscillator.connect(gain);
      gain.connect(context.destination);
      oscillator.start();
      oscillator.stop(context.currentTime + (success ? 0.11 : 0.22));
      oscillator.onended = () => context.close();
    } catch (error) {
      console.warn("Audio feedback is not available.", error);
    }
  }

  function fail(text) {
    setMessage(text, "error");
    beep(false);
    focusScanner();
  }

  async function post(url, data) {
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRFToken": config.csrfToken },
      body: JSON.stringify(data)
    });
    const body = await response.json();
    if (!response.ok) throw new Error(body.error || "The request could not be completed.");
    return body;
  }

  function drawItems() {
    tbody.replaceChildren();
    if (!items.length) {
      tbody.append(emptyRow);
      saveButton.disabled = true;
      return;
    }
    saveButton.disabled = false;
    items.forEach((item, index) => {
      const tr = document.createElement("tr");
      const medicine = document.createElement("td");
      medicine.textContent = [item.name, item.strength, item.form, item.unit]
        .filter(Boolean).join(" ");
      tr.append(medicine);
      tr.append(textCell(item.barcode));
      tr.append(inputCell(item, "batch_no", "text", 60, true));
      tr.append(inputCell(item, "expiry_date", "date", null, true));
      tr.append(inputCell(item, "quantity", "number", null, true, "1"));
      tr.append(inputCell(item, "buying_price", "number", null, true, "0.01"));
      tr.append(inputCell(item, "selling_price", "number", null, true, "0.01"));
      const actionCell = document.createElement("td");
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "link-btn";
      remove.textContent = "Remove";
      remove.setAttribute("aria-label", `Remove ${item.name}`);
      remove.addEventListener("click", () => {
        items.splice(index, 1);
        drawItems();
        focusScanner();
      });
      actionCell.append(remove);
      tr.append(actionCell);
      tbody.append(tr);
    });
  }

  function textCell(text) {
    const cell = document.createElement("td");
    cell.textContent = text || "";
    return cell;
  }

  function expiresWithinSixMonths(value) {
    if (!value) return false;
    const now = new Date();
    const today = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
    const monthIndex = now.getMonth() + 6;
    const targetYear = now.getFullYear() + Math.floor(monthIndex / 12);
    const targetMonth = monthIndex % 12;
    const lastDay = new Date(targetYear, targetMonth + 1, 0).getDate();
    const targetDay = Math.min(now.getDate(), lastDay);
    const threshold = `${targetYear}-${String(targetMonth + 1).padStart(2, "0")}-${String(targetDay).padStart(2, "0")}`;
    return value > today && value <= threshold;
  }

  function inputCell(item, key, type, maxLength, required, step) {
    const cell = document.createElement("td");
    const input = document.createElement("input");
    input.type = type;
    input.value = item[key] ?? "";
    input.required = required;
    input.setAttribute("aria-label", key.replaceAll("_", " "));
    if (maxLength) input.maxLength = maxLength;
    if (type === "number") {
      input.min = key === "quantity" ? "1" : "0";
      if (step) input.step = step;
    }
    input.addEventListener("input", () => { item[key] = input.value; });
    if (key === "expiry_date") {
      input.addEventListener("change", () => {
        if (expiresWithinSixMonths(input.value)) {
          setMessage("Warning: this item expires within six months.", "warning");
        }
      });
    }
    cell.append(input);
    return cell;
  }

  function appendMedicine(medicine, barcode, gs1) {
    const batch = gs1.batch_confident ? (gs1.batch || "") : "";
    const expiry = gs1.expiry || "";
    const nearExpiry = expiresWithinSixMonths(expiry);
    const sameMedicine = items.filter(item => item.medicine_id === medicine.id);
    const existing = batch
      ? sameMedicine.find(item =>
        item.batch_no.trim().toLocaleLowerCase() === batch.trim().toLocaleLowerCase())
      : (!gs1.gtin && sameMedicine.length === 1 && sameMedicine[0].batch_no.trim()
        ? sameMedicine[0] : null);
    if (existing) {
      existing.quantity = String((Number(existing.quantity) || 0) + 1);
    } else {
      items.push({
        medicine_id: medicine.id,
        name: medicine.name,
        strength: medicine.strength,
        form: medicine.form,
        unit: medicine.unit,
        barcode,
        batch_no: batch,
        expiry_date: expiry,
        quantity: "1",
        buying_price: String(medicine.buying_price ?? "0"),
        selling_price: String(medicine.selling_price ?? "0")
      });
    }
    drawItems();
    const notices = [];
    if (!gs1.batch_confident) {
      notices.push("Type the batch number because the scan did not include a safe separator.");
    } else if (!batch) {
      notices.push("Confirm the batch and expiry before saving.");
    }
    if (nearExpiry) notices.push("This item expires within six months.");
    const notice = notices.length ? ` ${notices.join(" ")}` : "";
    setMessage(`${medicine.name} added to the receiving list.${notice}`,
      notices.length ? "warning" : "success");
    ready.classList.add("scan-ready-success");
    window.setTimeout(() => ready.classList.remove("scan-ready-success"), 400);
    beep(true);
    focusScanner();
  }

  async function handleBarcode(raw) {
    const value = raw.trim();
    if (lookupBusy) {
      fail("Please wait for the previous scan to finish.");
      return;
    }
    if (value.length < 6) {
      fail("That barcode is too short. Scan a code with at least 6 characters.");
      return;
    }
    lookupBusy = true;
    scanInput.value = "";
    try {
      const result = await post(config.lookupUrl, { barcode: value });
      if (result.medicine) {
        registerPanel.hidden = true;
        appendMedicine(result.medicine, result.barcode, result.gs1);
      } else {
        pendingScan = result;
        registerForm.elements.barcode.value = result.barcode;
        registerForm.elements.barcode_display.value = result.barcode;
        registerForm.elements.name.value = "";
        registerPanel.hidden = false;
        const batchNotice = result.gs1.batch_confident && result.gs1.batch
          ? `Batch ${result.gs1.batch} and expiry ${result.gs1.expiry || "not found"} were read from GS1. `
          : "";
        fail(`Unknown barcode. Register the medicine to add it. ${batchNotice}`);
        registerForm.elements.name.focus();
      }
    } catch (error) {
      fail(error.message);
    } finally {
      lookupBusy = false;
      scanInput.value = "";
      if (registerPanel.hidden) focusScanner();
    }
  }

  scanInput.addEventListener("keydown", event => {
    if (event.key === "Enter") {
      event.preventDefault();
      event.stopPropagation();
      const value = scanInput.value.trim();
      const fast = value.length >= 6 && scanIntervals.length >= value.length - 1 &&
        scanIntervals.slice(-value.length + 1).every(interval => interval < 50);
      scanIntervals = [];
      previousKeyAt = null;
      if (!fast) {
        scanInput.value = "";
        fail("No fast barcode scan was detected. Use the scanner or tap Use camera.");
        return;
      }
      handleBarcode(value);
      return;
    }
    if (event.key.length === 1) {
      const now = performance.now();
      if (previousKeyAt !== null) scanIntervals.push(now - previousKeyAt);
      previousKeyAt = now;
      if (scanIntervals.length > 200) scanIntervals.shift();
    }
  });

  document.addEventListener("keydown", event => {
    if (event.key !== "Enter" || event.target === scanInput) return;
    if (event.target instanceof HTMLButtonElement) return;
    if (event.target.closest("#register-form")) {
      event.preventDefault();
      event.stopPropagation();
    }
  }, true);

  registerForm.addEventListener("submit", async event => {
    event.preventDefault();
    if (!pendingScan) return;
    const form = new FormData(registerForm);
    const data = Object.fromEntries(form.entries());
    data.barcode = pendingScan.barcode;
    try {
      const result = await post(config.registerUrl, data);
      const gs1 = pendingScan.gs1;
      registerPanel.hidden = true;
      appendMedicine(result.medicine, result.medicine.barcode_sku, gs1);
      pendingScan = null;
    } catch (error) {
      fail(error.message);
      registerForm.elements.name.focus();
    }
  });

  document.getElementById("cancel-register").addEventListener("click", () => {
    registerPanel.hidden = true;
    pendingScan = null;
    setMessage("Ready for the next barcode.", "success");
    focusScanner();
  });

  saveButton.addEventListener("click", async () => {
    if (!items.length) return;
    saveButton.disabled = true;
    saveButton.textContent = "Saving…";
    try {
      const result = await post(config.saveUrl, {
        session_key: sessionKey,
        items: items.map(item => ({
          medicine_id: item.medicine_id,
          barcode: item.barcode,
          batch_no: item.batch_no,
          expiry_date: item.expiry_date,
          quantity: item.quantity,
          buying_price: item.buying_price,
          selling_price: item.selling_price
        }))
      });
      resultPanel.hidden = false;
      resultPanel.replaceChildren();
      const heading = document.createElement("h2");
      heading.textContent = `Stock received: ${result.added_count} ${result.added_count === 1 ? "item" : "items"}`;
      resultPanel.append(heading);
      const list = document.createElement("ul");
      result.items.forEach(item => {
        const line = document.createElement("li");
        line.textContent = `${item.medicine}, batch ${item.batch}: ${item.quantity} units added`;
        list.append(line);
      });
      resultPanel.append(list);
      if (result.warnings && result.warnings.length) {
        const warning = document.createElement("ul");
        warning.className = "scan-warning-list";
        result.warnings.forEach(text => {
          const line = document.createElement("li");
          line.textContent = text;
          warning.append(line);
        });
        resultPanel.append(warning);
      }
      if (result.audit_warning) {
        const warning = document.createElement("p");
        warning.className = "flash warn";
        warning.textContent = result.audit_warning;
        resultPanel.append(warning);
      }
      items.splice(0, items.length);
      drawItems();
      sessionKey = crypto.randomUUID();
      saveSummary.textContent = "Saved. Scan another delivery to start a new session.";
      setMessage("Stock saved successfully.", "success");
      beep(true);
    } catch (error) {
      fail(error.message);
      saveButton.disabled = false;
    } finally {
      saveButton.textContent = "Save all";
      focusScanner();
    }
  });

  async function startCamera() {
    cameraPanel.hidden = false;
    cameraMessage.textContent = "";
    if ("BarcodeDetector" in window) {
      try {
        const supported = await BarcodeDetector.getSupportedFormats();
        const preferred = ["ean_13", "ean_8", "upc_a", "code_128", "qr_code", "data_matrix"];
        const formats = preferred.filter(format => supported.includes(format));
        if (preferred.some(format => !formats.includes(format))) {
          throw new Error("Using the bundled decoder to support all requested barcode formats.");
        }
        cameraDecoder = new BarcodeDetector({ formats });
        cameraStream = await navigator.mediaDevices.getUserMedia({
          video: { facingMode: { ideal: "environment" } }
        });
        const video = document.createElement("video");
        video.autoplay = true;
        video.playsInline = true;
        video.srcObject = cameraStream;
        document.getElementById("camera-reader").replaceChildren(video);
        await video.play();
        const scanFrame = async () => {
          if (!cameraStream) return;
          try {
            const codes = await cameraDecoder.detect(video);
            if (codes.length) {
              const value = codes[0].rawValue;
              stopCamera();
              cameraPanel.hidden = true;
              handleBarcode(value);
              return;
            }
          } catch (error) {
            cameraMessage.textContent = "Hold the barcode steady in the camera frame.";
          }
          cameraTimer = window.setTimeout(scanFrame, 250);
        };
        scanFrame();
        return;
      } catch (error) {
        stopCamera();
        cameraMessage.textContent = "Using the built-in scanner fallback.";
      }
    }
    await startFallbackCamera();
  }

  async function startFallbackCamera() {
    try {
      if (!window.Html5Qrcode) {
        const script = document.createElement("script");
        script.src = config.cameraLibraryUrl;
        document.head.append(script);
        await new Promise((resolve, reject) => {
          script.onload = resolve;
          script.onerror = () => reject(new Error("Camera decoder could not be loaded."));
        });
      }
      const formats = window.Html5QrcodeSupportedFormats;
      cameraLibrary = new window.Html5Qrcode("camera-reader", {
        formatsToSupport: [
          formats.EAN_13, formats.EAN_8, formats.UPC_A, formats.CODE_128,
          formats.QR_CODE, formats.DATA_MATRIX
        ]
      });
      await cameraLibrary.start(
        { facingMode: "environment" },
        { fps: 10, qrbox: { width: 260, height: 180 } },
        value => {
          stopCamera();
          cameraPanel.hidden = true;
          handleBarcode(value);
        },
        () => {}
      );
    } catch (error) {
      cameraMessage.textContent = `${error.message} Check camera permission and use HTTPS.`;
      fail(cameraMessage.textContent);
    }
  }

  function stopCamera() {
    if (cameraTimer) window.clearTimeout(cameraTimer);
    cameraTimer = null;
    if (cameraStream) {
      cameraStream.getTracks().forEach(track => track.stop());
      cameraStream = null;
    }
    if (cameraLibrary) {
      const scanner = cameraLibrary;
      cameraLibrary = null;
      scanner.stop().then(() => scanner.clear()).catch(error =>
        console.warn("Could not stop the camera decoder cleanly.", error)
      );
    }
  }

  cameraButton.addEventListener("click", startCamera);
  document.getElementById("close-camera").addEventListener("click", () => {
    stopCamera();
    cameraPanel.hidden = true;
    focusScanner();
  });
  window.addEventListener("pagehide", stopCamera);
  drawItems();
  focusScanner();
})();
