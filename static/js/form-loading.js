(function () {
  "use strict";

  var BAR_ID = "global-loading-bar";
  var SUBMIT_SELECTOR = 'button[type="submit"], input[type="submit"], button:not([type])';
  var DRAFT_PREFIX = "hmms:draft:";
  var DRAFT_DEBOUNCE_MS = 300;
  var draftTimers = new WeakMap();

  function createUuid() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return window.crypto.randomUUID();
    }
    return "id-" + Date.now().toString(36) + "-" +
      Math.random().toString(36).slice(2, 14) + "-" +
      Math.random().toString(36).slice(2, 14);
  }

  function injectIdempotencyKey(form, forceNewKey) {
    if (!form || form.tagName !== "FORM") {
      return;
    }
    if ((form.getAttribute("method") || "get").toLowerCase() !== "post") {
      return;
    }
    if (form.classList.contains("login-card") || isLoginForm(form)) {
      return;
    }
    var existing = form.querySelector('input[name="_idempotency_key"]');
    if (!existing) {
      existing = document.createElement("input");
      existing.type = "hidden";
      existing.name = "_idempotency_key";
      form.appendChild(existing);
    }
    if (forceNewKey || !existing.value) {
      existing.value = createUuid();
    }
  }

  function injectAllIdempotencyKeys() {
    document.querySelectorAll('form[method="post"], form[method="POST"]').forEach(function (form) {
      injectIdempotencyKey(form, true);
    });
  }

  function unlockForm(form) {
    if (!form) {
      return;
    }
    delete form.dataset.submitting;
    form.querySelectorAll('input[data-submitter-clone="true"]').forEach(function (clone) {
      clone.remove();
    });
    form.querySelectorAll(SUBMIT_SELECTOR).forEach(function (btn) {
      if (btn.dataset.wasDisabled !== "true") {
        btn.disabled = false;
      }
      delete btn.dataset.wasDisabled;
      btn.classList.remove("is-loading");
      btn.removeAttribute("aria-busy");
      restoreElementContent(btn);
    });
    hideLoadingBar();
  }

  window.ServicingFormLock = Object.freeze({
    unlock: unlockForm
  });

  function getOrCreateLoadingBar() {
    var bar = document.getElementById(BAR_ID);
    if (!bar && document.body) {
      bar = document.createElement("div");
      bar.id = BAR_ID;
      bar.setAttribute("role", "progressbar");
      bar.setAttribute("aria-hidden", "true");
      bar.setAttribute("aria-label", "جاري تنفيذ الطلب");
      document.body.appendChild(bar);
    }
    return bar;
  }

  function showLoadingBar() {
    var bar = getOrCreateLoadingBar();
    if (bar) {
      bar.classList.add("is-active");
      bar.setAttribute("aria-hidden", "false");
    }
  }

  function hideLoadingBar() {
    var bar = document.getElementById(BAR_ID);
    if (bar) {
      bar.classList.remove("is-active");
      bar.setAttribute("aria-hidden", "true");
    }
  }

  function isLoginForm(form) {
    if (form.classList.contains("login-card")) {
      return true;
    }
    var action = form.getAttribute("action") || window.location.pathname || "";
    return /\/login\/?$/.test(action);
  }

  function getLoadingText(el, form) {
    if (el && el.dataset && el.dataset.loadingText) {
      return el.dataset.loadingText;
    }
    if (form && isLoginForm(form)) {
      return "جاري تسجيل الدخول...";
    }
    return "جاري المعالجة...";
  }

  function setElementLoadingContent(el, text) {
    if (!el) {
      return;
    }
    if (el.tagName === "INPUT") {
      if (!Object.prototype.hasOwnProperty.call(el.dataset, "originalValue")) {
        el.dataset.originalValue = el.value;
      }
      el.value = text;
      return;
    }

    if (!Object.prototype.hasOwnProperty.call(el.dataset, "originalHtml")) {
      el.dataset.originalHtml = el.innerHTML;
    }

    var spinner = document.createElement("span");
    spinner.className = "btn-loading-spinner";
    spinner.setAttribute("aria-hidden", "true");

    var label = document.createElement("span");
    label.textContent = text;

    el.textContent = "";
    el.appendChild(spinner);
    el.appendChild(label);
  }

  function restoreElementContent(el) {
    if (!el || !el.dataset) {
      return;
    }
    if (el.tagName === "INPUT") {
      if (Object.prototype.hasOwnProperty.call(el.dataset, "originalValue")) {
        el.value = el.dataset.originalValue;
        delete el.dataset.originalValue;
      }
      return;
    }
    if (Object.prototype.hasOwnProperty.call(el.dataset, "originalHtml")) {
      el.innerHTML = el.dataset.originalHtml;
      delete el.dataset.originalHtml;
    }
  }

  function getDraftScope(form) {
    if (!form || form.getAttribute("data-draft-save") !== "true") {
      return null;
    }
    if (isLoginForm(form) || form.classList.contains("login-card")) {
      return null;
    }
    var body = document.body;
    var userId = form.dataset.userId || (body ? body.dataset.userId : "");
    if (!userId || userId === "anon") {
      return null;
    }
    var formName = form.id || form.getAttribute("name") || form.getAttribute("action") || "form";
    return DRAFT_PREFIX + userId + ":" + encodeURIComponent(window.location.pathname) + ":" + encodeURIComponent(formName);
  }

  function isDraftField(field) {
    if (!field || !field.name) {
      return false;
    }
    var excludedNames = {
      "password": true,
      "csrfmiddlewaretoken": true,
      "_idempotency_key": true,
      "approval_mode": true
    };
    if (excludedNames[field.name]) {
      return false;
    }
    return (
      field.tagName === "TEXTAREA" ||
      ((field.tagName === "INPUT" || field.tagName === "SELECT") &&
        field.type !== "password" &&
        field.type !== "hidden" &&
        field.type !== "file" &&
        field.type !== "checkbox" &&
        field.type !== "radio")
    );
  }

  function collectDraft(form) {
    var payload = {};
    Array.prototype.forEach.call(form.elements, function (field) {
      if (isDraftField(field) && field.name) {
        payload[field.name] = field.value;
      }
    });
    return payload;
  }

  function saveDraft(form) {
    var scope = getDraftScope(form);
    if (!scope) {
      return;
    }
    try {
      var payload = collectDraft(form);
      if (!Object.keys(payload).length) {
        window.sessionStorage.removeItem(scope);
        return;
      }
      window.sessionStorage.setItem(scope, JSON.stringify({
        savedAt: Date.now(),
        fields: payload
      }));
    } catch (error) {
      // Restricted sessionStorage must never block form submission.
    }
  }

  function clearDraft(form) {
    var scope = getDraftScope(form);
    if (!scope) {
      return;
    }
    try {
      window.sessionStorage.removeItem(scope);
    } catch (error) {
      // Ignore restricted sessionStorage.
    }
  }

  function restoreDraft(form) {
    var scope = getDraftScope(form);
    if (!scope) {
      return;
    }
    var raw = null;
    try {
      raw = window.sessionStorage.getItem(scope);
    } catch (error) {
      return;
    }
    if (!raw) {
      return;
    }
    var saved = null;
    try {
      saved = JSON.parse(raw);
    } catch (error) {
      clearDraft(form);
      return;
    }
    if (!saved || !saved.fields) {
      clearDraft(form);
      return;
    }
    var restored = false;
    Object.keys(saved.fields).forEach(function (name) {
      Array.prototype.forEach.call(form.elements, function (field) {
        if (field.name === name && isDraftField(field) && field.value === "") {
          field.value = saved.fields[name];
          restored = true;
        }
      });
    });
    if (restored) {
      showDraftRestoreBanner(form);
    }
  }

  function showDraftRestoreBanner(form) {
    if (document.getElementById("draft-restored-banner")) {
      return;
    }
    var banner = document.createElement("div");
    banner.id = "draft-restored-banner";
    banner.className = "draft-restored-banner";
    banner.setAttribute("dir", "rtl");
    banner.setAttribute("role", "status");
    banner.innerHTML =
      '<span>تم استعادة مسودة غير محفوظة</span>' +
      '<button type="button" class="draft-clear-button">مسح المسودة</button>';
    banner.querySelector("button").addEventListener("click", function () {
      clearDraft(form);
      banner.remove();
    });
    document.body.appendChild(banner);
  }

  function handleDraftInput(event) {
    var form = event.target && event.target.closest ? event.target.closest("form") : null;
    if (!form || form.getAttribute("data-draft-save") !== "true" || !isDraftField(event.target)) {
      return;
    }
    if (draftTimers.has(form)) {
      window.clearTimeout(draftTimers.get(form));
    }
    var timer = window.setTimeout(function () {
      saveDraft(form);
      draftTimers.delete(form);
    }, DRAFT_DEBOUNCE_MS);
    draftTimers.set(form, timer);
  }

  window.ServicingDrafts = Object.freeze({
    clear: clearDraft
  });

  function resetAllLoadingStates() {
    document.querySelectorAll('form[data-submitting="true"]').forEach(function (form) {
      delete form.dataset.submitting;
      form.querySelectorAll('input[data-submitter-clone="true"]').forEach(function (clone) {
        clone.remove();
      });
      form.querySelectorAll(SUBMIT_SELECTOR).forEach(function (btn) {
        if (btn.dataset.wasDisabled !== "true") {
          btn.disabled = false;
        }
        delete btn.dataset.wasDisabled;
        btn.classList.remove("is-loading");
        btn.removeAttribute("aria-busy");
        restoreElementContent(btn);
      });
    });

    document.querySelectorAll('[data-loading-link="true"][data-submitting="true"]').forEach(function (el) {
      delete el.dataset.submitting;
      el.classList.remove("is-loading");
      el.removeAttribute("aria-busy");
      el.removeAttribute("aria-disabled");
      el.style.pointerEvents = "";
      restoreElementContent(el);
    });

    hideLoadingBar();
    injectAllIdempotencyKeys();
    document.querySelectorAll('form[data-draft-save="true"]').forEach(restoreDraft);
  }

  function handleFormSubmit(event) {
    var form = event.target;
    if (!form || form.tagName !== "FORM") {
      return;
    }

    if (form.getAttribute("data-no-loading") === "true") {
      return;
    }

    if ((form.getAttribute("target") || "").toLowerCase() === "_blank") {
      return;
    }

    if (form.dataset.submitting === "true") {
      event.preventDefault();
      event.stopImmediatePropagation();
      return;
    }

    if (event.defaultPrevented) {
      return;
    }

    if (!form.noValidate && typeof form.checkValidity === "function" && !form.checkValidity()) {
      return;
    }

    clearDraft(form);
    injectIdempotencyKey(form);

    var submitter = event.submitter || null;
    if (!submitter && document.activeElement && form.contains(document.activeElement)) {
      if (document.activeElement.matches && document.activeElement.matches(SUBMIT_SELECTOR)) {
        submitter = document.activeElement;
      }
    }

    var submitButtons = Array.prototype.slice.call(form.querySelectorAll(SUBMIT_SELECTOR));
    if (!submitter && submitButtons.length > 0) {
      submitter = submitButtons[0];
    }

    // Preserve submitter name/value BEFORE disabling buttons
    if (submitter && submitter.getAttribute("name")) {
      var clone = document.createElement("input");
      clone.type = "hidden";
      clone.name = submitter.getAttribute("name");
      clone.value = submitter.value || "";
      clone.setAttribute("data-submitter-clone", "true");
      form.appendChild(clone);
    }

    form.dataset.submitting = "true";

    submitButtons.forEach(function (btn) {
      btn.dataset.wasDisabled = btn.disabled ? "true" : "false";
      btn.disabled = true;
      btn.classList.add("is-loading");
      btn.setAttribute("aria-busy", "true");
    });

    if (submitter) {
      setElementLoadingContent(submitter, getLoadingText(submitter, form));
    }

    showLoadingBar();
  }

  function handleLoadingLinkClick(event) {
    var link = event.target.closest ? event.target.closest('[data-loading-link="true"]') : null;
    if (!link) {
      return;
    }

    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
      return;
    }

    if ((link.getAttribute("target") || "").toLowerCase() === "_blank") {
      return;
    }

    if (link.dataset.submitting === "true") {
      event.preventDefault();
      event.stopImmediatePropagation();
      return;
    }

    link.dataset.submitting = "true";
    link.classList.add("is-loading");
    link.setAttribute("aria-busy", "true");
    link.setAttribute("aria-disabled", "true");
    link.style.pointerEvents = "none";
    setElementLoadingContent(link, getLoadingText(link, null));
    showLoadingBar();
  }

  document.addEventListener("submit", handleFormSubmit);
  document.addEventListener("click", handleLoadingLinkClick);
  document.addEventListener("input", handleDraftInput);
  document.addEventListener("change", handleDraftInput);
  window.addEventListener("pageshow", resetAllLoadingStates);
  injectAllIdempotencyKeys();
  document.querySelectorAll('form[data-draft-save="true"]').forEach(restoreDraft);
})();
