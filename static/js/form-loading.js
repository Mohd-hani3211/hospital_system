(function () {
  "use strict";

  var BAR_ID = "global-loading-bar";
  var SUBMIT_SELECTOR = 'button[type="submit"], input[type="submit"], button:not([type])';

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
  window.addEventListener("pageshow", resetAllLoadingStates);
})();
