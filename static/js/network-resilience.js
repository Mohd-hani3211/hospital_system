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
      if (isCircuitOpen("get") || isCircuitOpen("mutation")) {
        probeCircuitRecovery();
      }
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

  var prefetchedUrls = new Set();
  var prefetchControllers = new Map();
  var inFlightGets = new Map();
  var keyedAbortControllers = new Map();
  var circuitStates = {
    get: { state: "CLOSED", failures: 0, openedAt: 0 },
    mutation: { state: "CLOSED", failures: 0, openedAt: 0 }
  };
  var CIRCUIT_FAILURE_THRESHOLD = 3;
  var CIRCUIT_COOLDOWN_MS = 30000;
  var CIRCUIT_RECOVERY_BANNER_ID = "circuit-recovery-banner";

  function isProtectedNetworkRoute(url) {
    try {
      var parsed = new URL(url, window.location.href);
      var path = parsed.pathname;
      return (
        path === "/accounts/login/" ||
        path.startsWith("/accounts/login") ||
        path === "/accounts/logout/" ||
        path.startsWith("/accounts/logout") ||
        path === "/licensing/" ||
        path.startsWith("/licensing/")
      );
    } catch (error) {
      return false;
    }
  }

  function normalizedGetKey(url, credentials) {
    try {
      var parsed = new URL(url, window.location.href);
      parsed.hash = "";
      return "get:" + (credentials || "same-origin") + ":" + parsed.pathname + parsed.search;
    } catch (error) {
      return "get:same-origin:" + String(url);
    }
  }

  function isCircuitOpen(group) {
    var entry = circuitStates[group] || circuitStates.get;
    return entry.state === "OPEN";
  }

  function shouldExcludeCircuitStatus(status) {
    return status === 400 ||
      status === 401 ||
      status === 403 ||
      status === 404 ||
      status === 409 ||
      status === 302;
  }

  function showCircuitBanner() {
    var banner = document.getElementById(CIRCUIT_RECOVERY_BANNER_ID);
    if (!banner && document.body) {
      banner = document.createElement("div");
      banner.id = CIRCUIT_RECOVERY_BANNER_ID;
      banner.setAttribute("role", "status");
      banner.setAttribute("dir", "rtl");
      banner.setAttribute("aria-live", "polite");
      banner.innerHTML =
        '<span>انقطع الاتصال بشبكة المستشفى — تم إيقاف التحديث التلقائي مؤقتاً</span>' +
        '<button type="button" id="circuit-reprobe-button">إعادة الفحص الآن</button>';
      document.body.appendChild(banner);
      banner.querySelector("#circuit-reprobe-button").addEventListener("click", function () {
        probeCircuitRecovery();
      });
    }
    if (banner) {
      banner.classList.add("is-visible");
    }
  }

  function hideCircuitBanner() {
    var banner = document.getElementById(CIRCUIT_RECOVERY_BANNER_ID);
    if (banner) {
      banner.classList.remove("is-visible");
    }
  }

  function openCircuit(group) {
    var entry = circuitStates[group];
    if (!entry) {
      return;
    }
    entry.state = "OPEN";
    entry.failures = CIRCUIT_FAILURE_THRESHOLD;
    entry.openedAt = Date.now();
    prefetchControllers.forEach(function (controller) {
      controller.abort();
    });
    prefetchControllers.clear();
    showCircuitBanner();
    window.setTimeout(function () {
      var entry = circuitStates[group];
      if (entry && entry.state === "OPEN") {
        entry.state = "HALF_OPEN";
      }
    }, CIRCUIT_COOLDOWN_MS);
  }

  function closeCircuit(group) {
    var entry = circuitStates[group];
    if (!entry) {
      return;
    }
    entry.state = "CLOSED";
    entry.failures = 0;
    entry.openedAt = 0;
    if (circuitStates.get.state === "CLOSED" && circuitStates.mutation.state === "CLOSED") {
      hideCircuitBanner();
      showToast("تم استعادة الاتصال بالشبكة", "info", 3000);
    }
  }

  function recordCircuitFailure(group, status, isNetworkError) {
    var entry = circuitStates[group];
    if (!entry || shouldExcludeCircuitStatus(status)) {
      return;
    }
    if (!isNetworkError && !(status >= 500)) {
      return;
    }
    entry.failures += 1;
    if (entry.failures >= CIRCUIT_FAILURE_THRESHOLD) {
      openCircuit(group);
    }
  }

  function recordCircuitSuccess(group) {
    var entry = circuitStates[group];
    if (!entry) {
      return;
    }
    entry.failures = 0;
    if (entry.state === "HALF_OPEN" || entry.state === "OPEN") {
      closeCircuit(group);
    }
  }

  function getCircuitGroup(method) {
    return method === "GET" ? "get" : "mutation";
  }

  function probeCircuitRecovery() {
    ["get", "mutation"].forEach(function (group) {
      var entry = circuitStates[group];
      if (entry.state === "OPEN") {
        entry.state = "HALF_OPEN";
        entry.failures = 0;
      }
    });
    fetch("/offline/", {
      method: "GET",
      credentials: "same-origin",
      cache: "no-store",
      headers: { "Accept": "text/html" }
    }).then(function (response) {
      if (response.ok) {
        closeCircuit("get");
        closeCircuit("mutation");
      } else {
        ["get", "mutation"].forEach(function (group) {
          circuitStates[group].state = "OPEN";
          circuitStates[group].openedAt = Date.now();
        });
      }
    }).catch(function () {
      ["get", "mutation"].forEach(function (group) {
        circuitStates[group].state = "OPEN";
        circuitStates[group].openedAt = Date.now();
      });
    });
  }

  window.ServicingNetwork = Object.freeze({
    abortByKey: function (key) {
      var controller = keyedAbortControllers.get(String(key));
      if (controller) {
        controller.abort(new DOMException("Request aborted", "AbortError"));
        keyedAbortControllers.delete(String(key));
      }
    },
    debounce: function (delay, callback) {
      var timer = null;
      return function () {
        var args = arguments;
        var context = this;
        if (timer !== null) {
          window.clearTimeout(timer);
        }
        timer = window.setTimeout(function () {
          timer = null;
          callback.apply(context, args);
        }, typeof delay === "number" ? delay : 300);
      };
    },
    getCircuitState: function () {
      return {
        get: circuitStates.get.state,
        mutation: circuitStates.mutation.state
      };
    }
  });

  function isPrefetchDisabled() {
    if (navigator.onLine === false) {
      return true;
    }
    if (isCircuitOpen("get")) {
      return true;
    }
    var conn = navigator.connection || navigator.mozConnection || navigator.webkitConnection;
    return Boolean(conn && (conn.saveData === true || conn.effectiveType === "slow-2g" || conn.effectiveType === "2g"));
  }

  function shouldPrefetchLink(link) {
    if (!link || !link.href || link.hasAttribute("download")) {
      return false;
    }
    if (link.target && link.target !== "_self") {
      return false;
    }
    var url = new URL(link.href, window.location.href);
    if (url.origin !== window.location.origin) {
      return false;
    }
    var skippedPrefixes = [
      "/accounts/logout/",
      "/licensing/",
      "/admin/",
      "/system/backups/",
      "/accounts/backups/"
    ];
    if (skippedPrefixes.some(function (prefix) { return url.pathname.startsWith(prefix); })) {
      return false;
    }
    return url.protocol === "http:" || url.protocol === "https:";
  }

  function prefetchSidebarLink(link) {
    if (isPrefetchDisabled() || !shouldPrefetchLink(link)) {
      return;
    }
    var url = new URL(link.href, window.location.href);
    var key = url.pathname + url.search;
    if (prefetchedUrls.has(key) || prefetchControllers.has(key)) {
      return;
    }
    var controller = new AbortController();
    prefetchControllers.set(key, controller);
    var fetchFn = typeof window.servicingFetch === "function" ? window.servicingFetch : fetch;
    fetchFn(url.toString(), {
      method: "GET",
      credentials: "same-origin",
      headers: { "Purpose": "prefetch" },
      signal: controller.signal
    }).then(function (response) {
      if (response.ok) {
        prefetchedUrls.add(key);
      }
    }).catch(function () {
      // Prefetch failures must not affect navigation or show UI errors.
    }).finally(function () {
      prefetchControllers.delete(key);
    });
  }

  function setupSidebarPrefetch() {
    var sidebar = document.querySelector(".hospital-sidebar");
    if (!sidebar) {
      return;
    }
    ["mouseover", "focusin"].forEach(function (eventName) {
      sidebar.addEventListener(eventName, function (event) {
        var link = event.target.closest ? event.target.closest("a[href]") : null;
        if (link) {
          prefetchSidebarLink(link);
        }
      }, { passive: true });
    });
  }

  window.addEventListener("beforeunload", function () {
    prefetchControllers.forEach(function (controller) {
      controller.abort();
    });
    prefetchControllers.clear();
  });
  setupSidebarPrefetch();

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
    var group = getCircuitGroup(method);

    if (isCircuitOpen(group) && !isProtectedNetworkRoute(url)) {
      var circuitError = new Error("Circuit breaker is open");
      circuitError.name = "CircuitOpenError";
      circuitError.isCircuitOpen = true;
      return Promise.reject(circuitError);
    }

    var getKey = null;
    var abortKey = opts.abortKey ? String(opts.abortKey) : "";
    delete opts.abortKey;
    if (method === "GET") {
      getKey = normalizedGetKey(url, opts.credentials);
      if (inFlightGets.has(getKey)) {
        return inFlightGets.get(getKey);
      }
    }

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
      if (abortKey) {
        if (keyedAbortControllers.has(abortKey)) {
          keyedAbortControllers.get(abortKey).abort();
        }
        keyedAbortControllers.set(abortKey, controller);
      }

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
          if (abortKey && keyedAbortControllers.get(abortKey) === controller) {
            keyedAbortControllers.delete(abortKey);
          }
          if (response.status >= 500) {
            recordCircuitFailure(group, response.status, false);
          } else {
            recordCircuitSuccess(group);
          }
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
          if (abortKey && keyedAbortControllers.get(abortKey) === controller) {
            keyedAbortControllers.delete(abortKey);
          }
          if (callerSignal && callerSignal.aborted) {
            throw callerSignal.reason || new DOMException("Aborted", "AbortError");
          }
          if (timedOut) {
            recordCircuitFailure(group, 0, true);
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
          recordCircuitFailure(group, 0, true);
          throw error;
        }
      );
    }

    var promise = attempt(0);
    if (getKey) {
      inFlightGets.set(getKey, promise);
      promise.then(
        function () {
          if (inFlightGets.get(getKey) === promise) {
            inFlightGets.delete(getKey);
          }
        },
        function () {
          if (inFlightGets.get(getKey) === promise) {
            inFlightGets.delete(getKey);
          }
        }
      );
    }
    return promise;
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
