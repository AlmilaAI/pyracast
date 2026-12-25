"use strict";

const consoleHeader = document.querySelector(".rail");
if (consoleHeader instanceof HTMLElement) {
  const syncHeaderHeight = () => {
    document.documentElement.style.setProperty("--console-header-height", `${consoleHeader.offsetHeight}px`);
  };
  syncHeaderHeight();
  const headerObserver = new ResizeObserver(syncHeaderHeight);
  headerObserver.observe(consoleHeader, { box: "border-box" });
}

const pageFocus = document.querySelector("[data-error-summary]") ?? document.querySelector("[data-page-focus]");
if (pageFocus instanceof HTMLElement) pageFocus.focus();

// Native validation must reveal every ancestor before focusing an invalid control.
document.addEventListener(
  "invalid",
  (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    let disclosure = target.closest("details");
    while (disclosure) {
      disclosure.open = true;
      disclosure = disclosure.parentElement?.closest("details");
    }
  },
  true,
);

// The next page may read for up to a minute.
const tellReading = (pressed) => {
  const status = pressed.querySelector("[data-reading]");
  if (status) status.textContent = status.dataset.reading;
};

// A form is sent once. The pressed button stays enabled: disabling it would drop its
// name and value (for example action=approve) from the submitted data.
document.addEventListener("submit", (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement) || event.defaultPrevented) return;
  if ("submitting" in form.dataset) {
    event.preventDefault();
    return;
  }
  form.dataset.submitting = "";
  tellReading(form);
});
document.addEventListener("click", (event) => {
  const link = event.target instanceof Element && event.target.closest("a.row-title");
  if (link && !event.ctrlKey && !event.metaKey && !event.shiftKey) tellReading(link.parentElement);
});
window.addEventListener("pageshow", () => {
  document.querySelectorAll("[data-reading]").forEach((status) => {
    status.textContent = "";
  });
  document.querySelectorAll("form[data-submitting]").forEach((form) => {
    delete form.dataset.submitting;
  });
});

// The workspace uses the same coordinate rule, pinned by the shared paste cases.
const axisDegrees = [
  ["90", String.raw`[1-8]?\d`],
  ["180", String.raw`(?:1[0-7]\d|[1-9]?\d)`],
];
const coordinateDraft = /^-?\d*(?:[.,]\d{0,6})?$/u;

function coordinatePattern([limit, belowLimit], fraction) {
  return String.raw`\s*-?(?:${limit}(?:[.,]0${fraction})?|${belowLimit}(?:[.,]\d${fraction})?)\s*`;
}

const pastedPatterns = axisDegrees.map(
  (degrees) => new RegExp(`^${coordinatePattern(degrees, "+")}$`, "u"),
);

function coordinateNumber(axis, text) {
  return pastedPatterns[axis].test(text) ? Number(text.replace(",", ".")) : Number.NaN;
}

function pairParts(input) {
  if (input.includes(";")) return input.split(";").map((part) => part.trim());
  if (/,\s/.test(input)) return input.split(/,\s+/).map((part) => part.trim());
  if (/\s/.test(input)) return input.split(/\s+/);
  const parts = input.split(",");
  const splits =
    parts.length === 2 &&
    (parts.every((part) => part.includes(".")) || parts[1].startsWith("-"));
  return splits ? parts : [input];
}

function parseCoordinatePair(text) {
  const parts = pairParts(text);
  if (parts.length !== 2) return null;
  const pair = parts.map((part, axis) => coordinateNumber(axis, part));
  return pair.some(Number.isNaN) ? null : pair;
}

function insertAtSelection(field, text) {
  return field.value.slice(0, field.selectionStart) + text + field.value.slice(field.selectionEnd);
}

function trackCoordinateDraft(field) {
  const readSelection = () => [field.selectionStart, field.selectionEnd, field.selectionDirection];
  let draft = field.value;
  let selection = readSelection();
  let composing = false;
  function rememberSelection() {
    selection = readSelection();
  }
  function acceptDraft() {
    draft = field.value;
    rememberSelection();
  }
  function finishEdit() {
    if (coordinateDraft.test(field.value)) {
      acceptDraft();
    } else {
      field.value = draft;
      field.setSelectionRange(...selection);
    }
  }
  function rememberUnchangedSelection() {
    if (!composing && field.value === draft) rememberSelection();
  }

  field.addEventListener("selectionchange", rememberUnchangedSelection);
  field.addEventListener("drop", rememberUnchangedSelection);
  field.addEventListener("beforeinput", (event) => {
    if (event.isComposing || composing) return;
    if (event.inputType !== "insertFromDrop") rememberSelection();
    if (event.inputType === "insertText" && !coordinateDraft.test(insertAtSelection(field, event.data ?? ""))) {
      event.preventDefault();
    }
  });
  field.addEventListener("input", (event) => {
    if (!composing && !event.isComposing) finishEdit();
  });
  field.addEventListener("compositionstart", () => {
    rememberSelection();
    composing = true;
  });
  field.addEventListener("compositionend", () => {
    composing = false;
    finishEdit();
  });
  return {
    get composing() { return composing; },
    replace(value) {
      if (field.value !== value) field.value = value;
      acceptDraft();
    },
  };
}

document.querySelectorAll("[data-coordinate-fields]").forEach((group) => {
  const locale = document.documentElement.lang;
  const format = new Intl.NumberFormat(locale, {
    useGrouping: false,
    maximumFractionDigits: 6,
    signDisplay: "negative",
  });
  const decimal = format.formatToParts(1.1).find(({ type }) => type === "decimal").value;
  const fields = [group.querySelector('[name="latitude"]'), group.querySelector('[name="longitude"]')];
  const errors = [...group.querySelectorAll("[data-coordinate-error]")];
  const hint = group.querySelector("[data-coordinate-hint]");
  const serverErrors = fields.map((field) => field.getAttribute("aria-invalid") === "true");
  const descriptions = fields.map((field) =>
    [field.getAttribute("aria-describedby"), hint.id].filter(Boolean).join(" "),
  );
  hint.hidden = false;

  if (group.hasAttribute("data-stored-coordinates")) {
    const stored = new Intl.NumberFormat(locale, {
      useGrouping: false,
      minimumFractionDigits: 4,
      maximumFractionDigits: 6,
      signDisplay: "negative",
    });
    fields.forEach((field, axis) => {
      field.value = stored.format(coordinateNumber(axis, field.value));
    });
  }

  const drafts = fields.map(trackCoordinateDraft);
  function clearPasteError(axis, reserveSpace = false) {
    const error = errors[axis];
    if (reserveSpace && error.textContent) {
      error.setAttribute("aria-hidden", "true");
    } else {
      error.textContent = "";
      error.removeAttribute("aria-hidden");
    }
    fields[axis].setAttribute("aria-describedby", descriptions[axis]);
    if (!serverErrors[axis]) fields[axis].removeAttribute("aria-invalid");
  }
  function enterPaste(axis, value) {
    drafts[axis].replace(format.format(value));
    clearPasteError(axis);
  }

  fields.forEach((field, axis) => {
    const error = errors[axis];
    const draft = drafts[axis];
    field.pattern = coordinatePattern(axisDegrees[axis], "{1,6}");
    field.title = error.dataset.coordinateError;
    field.setAttribute("aria-describedby", descriptions[axis]);

    field.addEventListener("input", () => clearPasteError(axis));
    field.addEventListener("blur", () => {
      clearPasteError(axis, true);
      if (!draft.composing && field.validity.valid) {
        draft.replace(field.value.trim().replace(/[.,]/u, decimal));
      }
    });

    field.addEventListener("paste", (event) => {
      if (draft.composing) return;
      event.preventDefault();
      const text = event.clipboardData.getData("text/plain").trim();
      const pair = parseCoordinatePair(text);
      if (pair) {
        pair.forEach((value, index) => enterPaste(index, value));
        return;
      }

      const single = coordinateNumber(axis, text);
      if (Number.isNaN(single)) {
        error.removeAttribute("aria-hidden");
        error.textContent = field.title;
        field.setAttribute("aria-describedby", `${descriptions[axis]} ${error.id}`);
        if (!field.validity.valid) field.setAttribute("aria-invalid", "true");
        return;
      }
      enterPaste(axis, single);
    });
  });
});

// The figures belong to the choices they were read for: another choice hides them.
const comparedChoices = [...document.querySelectorAll("select[data-compared-value]")];
if (comparedChoices.length > 0) {
  const figures = document.querySelector("[data-compared-figures]");
  const syncFigures = () => {
    figures.hidden = comparedChoices.some((choice) => choice.value !== choice.dataset.comparedValue);
  };
  comparedChoices.forEach((choice) => choice.addEventListener("change", syncFigures));
  // The browser may keep the other choice when it returns to this page.
  window.addEventListener("pageshow", syncFigures);
}

// A mail preview is as tall as its mail; a closed disclosure has no height until it opens.
document.querySelectorAll("iframe.mail-view").forEach((frame) => {
  const fit = () => {
    const height = frame.contentDocument?.documentElement.scrollHeight ?? 0;
    if (height > 0) frame.style.height = `${height + 2}px`;
  };
  frame.addEventListener("load", fit);
  frame.closest("details")?.addEventListener("toggle", fit);
  fit();
});

// Keep the chosen-recipient count current and route Enter in add/search inputs to their own action.
const recipientSummary = document.querySelector("[data-recipient-summary]");
if (recipientSummary instanceof HTMLElement) {
  const form = recipientSummary.closest("form");
  const syncSummary = () => {
    const counts = { to: 0, cc: 0, bcc: 0 };
    form?.querySelectorAll(".person-row").forEach((row) => {
      const box = row.querySelector('input[type="checkbox"]');
      if (!(box instanceof HTMLInputElement) || !box.checked) return;
      const role = row.querySelector('.role-bar input[type="radio"]:checked');
      const value = role instanceof HTMLInputElement ? role.value : "to";
      if (value in counts) counts[value] += 1;
    });
    const parts = [`${recipientSummary.dataset.labelTo} ${counts.to}`];
    if (counts.cc) parts.push(`${recipientSummary.dataset.labelCc} ${counts.cc}`);
    if (counts.bcc) parts.push(`${recipientSummary.dataset.labelBcc} ${counts.bcc}`);
    recipientSummary.textContent = parts.join(" · ");
  };
  form?.addEventListener("change", syncSummary);
  window.addEventListener("pageshow", syncSummary);
}
document.addEventListener("keydown", (event) => {
  if (event.key !== "Enter") return;
  const input = event.target;
  if (!(input instanceof HTMLInputElement) || !input.dataset.enterAction) return;
  event.preventDefault();
  const sourceId = input.dataset.enterSource;
  const source = sourceId ? document.getElementById(sourceId) : input;
  if (!(source instanceof HTMLInputElement) || !source.value.trim()) return;
  const button = input.form?.querySelector(`button[name="action"][value="${input.dataset.enterAction}"]`);
  if (button instanceof HTMLButtonElement) button.click();
});
