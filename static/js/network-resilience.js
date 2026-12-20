(function () {
  "use strict";

  var BAR_ID = "global-loading-bar";
  var TOAST_ID = "network-status-toast";
  var BANNER_ID = "connection-status-banner";
  var SUBMIT_SELECTOR = 'button[type="submit"], input[type="submit"], button:not([type])';

  var NAV_SLOW_MS = 4000;
  var FORM_SLOW_MS = 6000;
  var FORM_TIMEOUT_MS = 25000;
  var ONLINE_BANNER_HIDE_MS = 3000;
  var DEFAULT_FETCH_TIMEOUT_MS = 15000;

  var navSlowTimer = null;
  var toastAutoHideTimer = null;
  var onlineBannerTimer = null;
  var activeFormTimers = [];
  var wasOffline = navigator.onLine === false;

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

  function getOrCreateToast() {
    var toast = document.getElementById(TOAST_ID);
    if (!toast && document.body) {
      toast = document.createElement("div");
      toast.id = TOAST_ID;
      toast.setAttribute("role", "status");
      toast.setAttribute("aria-live", "polite");
      toast.setAttribute("aria-atomic", "true");
      document.body.appendChild(toast);
    }
    return toast;
  }

  function showToast(message, variant, autoHideMs) {
    var toast = getOrCreateToast();
    if (!toast) {
      return;
    }
    if (toastAutoHideTimer) {
      window.clearTimeout(toastAutoHideTimer);
      toastAutoHideTimer = null;
    }
    toast.classList.remove("is-info", "is-warning", "is-error");
    toast.classList.add("is-visible", "is-" + (variant || "info"));
    toast.textContent = message;

    if (typeof autoHideMs === "number" && autoHideMs > 0) {
      toastAutoHideTimer = window.setTimeout(function () {
        hideToast();
      }, autoHideMs);
    }
  }

  function hideToast() {
    if (toastAutoHideTimer) {
      window.clearTimeout(toastAutoHideTimer);
      toastAutoHideTimer = null;
    }
    var toast = document.getElementById(TOAST_ID);
    if (toast) {
      toast.classList.remove("is-visible", "is-info", "is-warning", "is-error");
    }
  }

  function getOrCreateBanner() {
    var banner = document.getElementById(BANNER_ID);
    if (!banner && document.body) {
      banner = document.createElement("div");
      banner.id = BANNER_ID;
      banner.setAttribute("role", "status");
      banner.setAttribute("aria-live", "polite");
      banner.setAttribute("aria-atomic", "true");
      document.body.appendChild(banner);
    }
    return banner;
  }

  function showBanner(message, stateClass) {
    var banner = getOrCreateBanner();
    if (!banner) {
      return;
    }
    banner.classList.remove("is-offline", "is-online", "is-slow");
    banner.classList.add("is-visible", stateClass);
    banner.textContent = message;
  }

  function hideBanner() {
    var banner = document.getElementById(BANNER_ID);
    if (banner) {
      banner.classList.remove("is-visible", "is-offline", "is-online", "is-slow");
    }
  }

  function clearNavTimer() {
    if (navSlowTimer) {
      window.clearTimeout(navSlowTimer);
      navSlowTimer = null;
    }
  }

  function clearFormTimers() {
    activeFormTimers.forEach(function (entry) {
      if (entry.slowTimer) {
        window.clearTimeout(entry.slowTimer);
      }
      if (entry.timeoutTimer) {
        window.clearTimeout(entry.timeoutTimer);
      }
    });
    activeFormTimers = [];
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

  function unlockForm(form) {
    if (!form) {
      return;
    }
    if (window.ServicingFormLock && typeof window.ServicingFormLock.unlock === "function") {
      window.ServicingFormLock.unlock(form);
      return;
    }
    // form-loading.js is the sole owner; this fallback is intentionally inert.
  }

  function shouldHandleNavigationClick(event) {
    if (event.defaultPrevented || event.button !== 0) {
      return null;
    }
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
      return null;
    }
    var link = event.target && event.target.closest ? event.target.closest("a[href]") : null;
    if (!link) {
      return null;
    }
    if (link.hasAttribute("download")) {
      return null;
    }
    if ((link.getAttribute("target") || "").toLowerCase() === "_blank") {
      return null;
    }
    if (link.getAttribute("data-no-loading") === "true") {
      return null;
    }
    if (link.hasAttribute("data-toggle") || link.hasAttribute("data-bs-toggle")) {
      return null;
    }

    var rawHref = (link.getAttribute("href") || "").trim();
    if (!rawHref || rawHref.charAt(0) === "#") {
      return null;
    }
    var lowerHref = rawHref.toLowerCase();
    if (
      lowerHref.indexOf("javascript:") === 0 ||
      lowerHref.indexOf("mailto:") === 0 ||
      lowerHref.indexOf("tel:") === 0
    ) {
      return null;
    }

    var parsedUrl;
    try {
      parsedUrl = new URL(rawHref, window.location.href);
    } catch (e) {
      return null;
    }
    if (parsedUrl.origin !== window.location.origin) {
      return null;
    }
    if (
      parsedUrl.pathname === window.location.pathname &&
      parsedUrl.search === window.location.search &&
      parsedUrl.hash
    ) {
      return null;
    }

    return link;
  }

  function handleNavigationClick(event) {
    var link = shouldHandleNavigationClick(event);
    if (!link) {
      return;
    }

    clearNavTimer();
    showLoadingBar();
    navSlowTimer = window.setTimeout(function () {
      showToast("الشبكة بطيئة، جاري تحميل الصفحة...", "info");
    }, NAV_SLOW_MS);
  }

  function isProtectedForm(form) {
    if (!form || form.tagName !== "FORM") {
      return false;
    }
    if (form.getAttribute("data-no-loading") === "true") {
      return false;
    }
    if ((form.getAttribute("target") || "").toLowerCase() === "_blank") {
      return false;
    }
    return true;
  }

  function handleFormSubmitCapture(event) {
    var form = event.target;
    if (!isProtectedForm(form)) {
      return;
    }

    if (navigator.onLine === false) {
      event.preventDefault();
      event.stopImmediatePropagation();
      showToast(
        "لا يوجد اتصال بالشبكة حالياً — بياناتك محفوظة، أعد المحاولة عند عودة الاتصال",
        "warning",
        6000
      );
    }
  }

  function handleFormSubmitBubble(event) {
    var form = event.target;
    if (!isProtectedForm(form)) {
      return;
    }
    if (event.defaultPrevented) {
      return;
    }
    if (!form.noValidate && typeof form.checkValidity === "function" && !form.checkValidity()) {
      return;
    }

    clearFormTimers();
    var entry = { form: form, slowTimer: null, timeoutTimer: null };
    entry.slowTimer = window.setTimeout(function () {
      showToast("الاتصال بطيء، جاري إرسال الطلب... يُرجى عدم إغلاق الصفحة", "info");
    }, FORM_SLOW_MS);
    entry.timeoutTimer = window.setTimeout(function () {
      showToast("تأخر رد الخادم بشكل غير معتاد. تحقق من الاتصال أو أعد المحاولة.", "warning", 8000);
      unlockForm(form);
    }, FORM_TIMEOUT_MS);
    activeFormTimers.push(entry);
  }

  function resetAllTransientFeedback() {
    clearNavTimer();
    clearFormTimers();
    hideLoadingBar();
    hideToast();
  }

  function handleVisibilityChange() {
    if (document.hidden) {
      clearNavTimer();
      hideLoadingBar();
      hideToast();
    }
  }

  function isSlowConnection() {
    var conn = navigator.connection || navigator.mozConnection || navigator.webkitConnection;
    if (!conn) {
      return false;
    }
    return conn.saveData === true || conn.effectiveType === "slow-2g" || conn.effectiveType === "2g";
  }

  function showSlowConnectionIfNeeded() {
    if (navigator.onLine !== false && isSlowConnection()) {
      showBanner("الاتصال بالشبكة بطيء حالياً", "is-slow");
    }
  }

  function handleOffline() {
    if (onlineBannerTimer) {
      window.clearTimeout(onlineBannerTimer);
      onlineBannerTimer = null;
    }
    wasOffline = true;
    showBanner("انقطع الاتصال بشبكة المستشفى — بانتظار عودة الاتصال...", "is-offline");
  }

  function handleOnline() {
    if (onlineBannerTimer) {
      window.clearTimeout(onlineBannerTimer);
      onlineBannerTimer = null;
    }
    if (wasOffline) {
      wasOffline = false;
      showBanner("تم استعادة الاتصال بالشبكة", "is-online");
      onlineBannerTimer = window.setTimeout(function () {
        onlineBannerTimer = null;
        hideBanner();
        showSlowConnectionIfNeeded();
      }, ONLINE_BANNER_HIDE_MS);
      return;
    }
    hideBanner();
    showSlowConnectionIfNeeded();
  }

  function initConnectionState() {
    if (navigator.onLine === false) {
      handleOffline();
    } else {
      showSlowConnectionIfNeeded();
    }

    function handleOptimisticNotificationSubmit(event) {
      var form = event.target;
      if (!form || form.tagName !== "FORM") {
        return;
      }
      var row = form.getAttribute("data-optimistic-notification") === "true"
        ? form.closest("[data-notification-row]")
        : null;
      if (!row) {
        return;
      }

      event.preventDefault();
      var originalHtml = row.innerHTML;
      row.classList.add("notification-read-optimistic");
      row.style.opacity = "0.55";

      var csrfInput = form.querySelector('input[name="csrfmiddlewaretoken"]');
      var idempotencyInput = form.querySelector('input[name="_idempotency_key"]');
      var headers = {
        "Accept": "application/json",
        "X-Requested-With": "XMLHttpRequest"
      };
      if (csrfInput) {
        headers["X-CSRFToken"] = csrfInput.value;
      }
      if (idempotencyInput && idempotencyInput.value) {
        headers["X-Idempotency-Key"] = idempotencyInput.value;
      }

      var fetchFn = typeof window.servicingFetch === "function" ? window.servicingFetch : fetch;
      fetchFn(form.action, {
        method: "POST",
        credentials: "same-origin",
        headers: headers,
        body: new URLSearchParams(new FormData(form))
      }).then(function (response) {
        if (!response.ok) {
          throw new Error("Notification update failed");
        }
        if (row.querySelector(".notification")) {
          row.querySelector(".notification").remove();
        }
        row.classList.remove("notification-read-optimistic");
        row.style.opacity = "";
        try {
          var badge = document.querySelector(".hospital-navbar-actions .notification");
          if (badge) {
            var count = Math.max(0, parseInt(badge.textContent, 10) - 1);
            if (count > 0) {
              badge.textContent = String(count);
            } else {
              badge.remove();
            }
          }
        } catch (error) {}
      }).catch(function () {
        row.innerHTML = originalHtml;
        row.classList.remove("notification-read-optimistic");
        row.style.opacity = "";
        showToast("تعذر تحديث الإشعار. لم يتم تغيير الحالة.", "error", 6000);
      });
    }

    var conn = navigator.connection || navigator.mozConnection || navigator.webkitConnection;
    if (conn && typeof conn.addEventListener === "function") {
      conn.addEventListener("change", function () {
        if (navigator.onLine === false || wasOffline) {
          return;
        }
        if (isSlowConnection()) {
          showBanner("الاتصال بالشبكة بطيء حالياً", "is-slow");
        } else {
          hideBanner();
        }
      });
    }
  }

  window.servicingFetch = function servicingFetch(url, options) {
    var opts = Object.assign({}, options);
    var timeoutMs =
      typeof opts.timeoutMs === "number" && opts.timeoutMs > 0
        ? opts.timeoutMs
        : DEFAULT_FETCH_TIMEOUT_MS;
    delete opts.timeoutMs;

    var callerSignal = opts.signal || null;
    var method = String(opts.method || "GET").toUpperCase();
    var headers = opts.headers || {};
    var idempotencyKey = headers["X-Idempotency-Key"] ||
      (headers instanceof Headers ? headers.get("X-Idempotency-Key") : "");

    function isRetryAllowed() {
      return method === "GET" || (method === "POST" && Boolean(idempotencyKey));
    }

    function wait(ms) {
      return new Promise(function (resolve) {
        window.setTimeout(resolve, ms);
      });
    }

    function attempt(attemptIndex) {
      if (callerSignal && callerSignal.aborted) {
        return Promise.reject(callerSignal.reason || new DOMException("Aborted", "AbortError"));
      }

      var controller = new AbortController();
      var timedOut = false;
      var timer = null;

      function onCallerAbort() {
        controller.abort(callerSignal.reason);
      }

      if (callerSignal) {
        callerSignal.addEventListener("abort", onCallerAbort, { once: true });
      }
      timer = window.setTimeout(function () {
        timedOut = true;
        controller.abort();
      }, timeoutMs);

      var attemptOptions = Object.assign({}, opts, { signal: controller.signal });

      return fetch(url, attemptOptions).then(
        function (response) {
          window.clearTimeout(timer);
          callerSignal && callerSignal.removeEventListener("abort", onCallerAbort);
          if (
            isRetryAllowed() &&
            attemptIndex < 3 &&
            response.status !== 409 &&
            (response.status === 408 ||
              response.status === 429 ||
              response.status >= 500)
          ) {
            var delay = (1000 * Math.pow(2, attemptIndex)) + Math.floor(Math.random() * 500);
            return wait(delay).then(function () {
              if (callerSignal && callerSignal.aborted) {
                throw callerSignal.reason || new DOMException("Aborted", "AbortError");
              }
              return attempt(attemptIndex + 1);
            });
          }
          return response;
        },
        function (error) {
          window.clearTimeout(timer);
          callerSignal && callerSignal.removeEventListener("abort", onCallerAbort);
          if (callerSignal && callerSignal.aborted) {
            throw callerSignal.reason || new DOMException("Aborted", "AbortError");
          }
          if (timedOut) {
            if (isRetryAllowed() && attemptIndex < 3) {
              var timeoutRetryDelay =
                (1000 * Math.pow(2, attemptIndex)) + Math.floor(Math.random() * 500);
              return wait(timeoutRetryDelay).then(function () {
                return attempt(attemptIndex + 1);
              });
            }
            var timeoutError = new Error("Request timed out after " + timeoutMs + "ms");
            timeoutError.name = "TimeoutError";
            timeoutError.isTimeout = true;
            throw timeoutError;
          }
          if (isRetryAllowed() && attemptIndex < 3) {
            var retryDelay = (1000 * Math.pow(2, attemptIndex)) + Math.floor(Math.random() * 500);
            return wait(retryDelay).then(function () {
              if (callerSignal && callerSignal.aborted) {
                throw callerSignal.reason || new DOMException("Aborted", "AbortError");
              }
              return attempt(attemptIndex + 1);
            });
          }
          throw error;
        }
      );
    }

    return attempt(0);
  };

  document.addEventListener("click", handleNavigationClick);
  document.addEventListener("submit", handleOptimisticNotificationSubmit);
  document.addEventListener("submit", handleFormSubmitCapture, true);
  document.addEventListener("submit", handleFormSubmitBubble);
  window.addEventListener("pageshow", resetAllTransientFeedback);
  window.addEventListener("beforeunload", resetAllTransientFeedback);
  document.addEventListener("visibilitychange", handleVisibilityChange);
  window.addEventListener("online", handleOnline);
  window.addEventListener("offline", handleOffline);

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initConnectionState);
  } else {
    initConnectionState();
  }
})();
