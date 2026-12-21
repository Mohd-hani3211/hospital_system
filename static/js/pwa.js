(function () {
  "use strict";

  var DISMISS_STORAGE_KEY = "hmms_pwa_install_dismissed";
  var BANNER_ID = "hmms-pwa-install-banner";
  var STYLE_ID = "hmms-pwa-install-style";
  var deferredInstallPrompt = null;

  function isStandaloneMode() {
    try {
      if (window.matchMedia && window.matchMedia("(display-mode: standalone)").matches) {
        return true;
      }
      if (window.navigator && window.navigator.standalone === true) {
        return true;
      }
      if (document.referrer && document.referrer.indexOf("android-app://") === 0) {
        return true;
      }
    } catch (e) {
      // Ignore matchMedia / navigator checks if unavailable.
    }
    return false;
  }

  function isInstallDismissed() {
    try {
      return window.localStorage.getItem(DISMISS_STORAGE_KEY) === "1";
    } catch (e) {
      return false;
    }
  }

  function markInstallDismissed() {
    try {
      window.localStorage.setItem(DISMISS_STORAGE_KEY, "1");
    } catch (e) {
      // Ignore storage failures in private or restricted browsing modes.
    }
  }

  function registerServiceWorker() {
    if (!("serviceWorker" in navigator)) {
      return;
    }
    var register = function () {
      try {
        navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(function () {
          // Registration failure should never disrupt app usage.
        });
      } catch (e) {
        // Ignore synchronous registration errors.
      }
    };

    if (document.readyState === "complete") {
      register();
    } else {
      window.addEventListener("load", register, { once: true });
    }
  }

  function clearServiceWorkerCaches() {
    if (!("serviceWorker" in navigator)) {
      return;
    }

    function clearSavedFormDrafts() {
      try {
        var keys = [];
        for (var i = 0; i < window.sessionStorage.length; i += 1) {
          var key = window.sessionStorage.key(i);
          if (key && key.indexOf("hmms:draft:") === 0) {
            keys.push(key);
          }
        }
        keys.forEach(function (key) {
          window.sessionStorage.removeItem(key);
        });
      } catch (e) {
        // SessionStorage may be unavailable in restricted browsing modes.
      }
    }
    try {
      var message = { type: "CLEAR_CACHES" };
      if (navigator.serviceWorker.controller) {
        navigator.serviceWorker.controller.postMessage(message);
        return;
      }
      if (typeof navigator.serviceWorker.getRegistration === "function") {
        navigator.serviceWorker
          .getRegistration("/")
          .then(function (registration) {
            if (registration && registration.active) {
              registration.active.postMessage(message);
            }
          })
          .catch(function () {
            // Do not block or break logout submission.
          });
      }
    } catch (e) {
      // Do not block or break logout submission.
    }
  }

  function ensureBannerStyles() {
    if (document.getElementById(STYLE_ID)) {
      return;
    }
    var style = document.createElement("style");
    style.id = STYLE_ID;
    style.textContent =
      "#" + BANNER_ID + " {" +
      "  position: fixed;" +
      "  bottom: 18px;" +
      "  right: 18px;" +
      "  z-index: 1050;" +
      "  max-width: min(360px, calc(100vw - 32px));" +
      "  background: #ffffff;" +
      "  color: #0F172A;" +
      "  border: 1px solid rgba(15, 118, 110, 0.24);" +
      "  border-right: 4px solid #0F766E;" +
      "  border-radius: 12px;" +
      "  box-shadow: 0 12px 28px rgba(15, 23, 42, 0.14);" +
      "  padding: 10px 12px;" +
      "  display: flex;" +
      "  align-items: center;" +
      "  gap: 10px;" +
      "  direction: rtl;" +
      "  font-family: inherit;" +
      "}" +
      "#" + BANNER_ID + "[hidden] { display: none !important; }" +
      "#" + BANNER_ID + " .hmms-pwa-copy {" +
      "  flex: 1 1 auto;" +
      "  min-width: 0;" +
      "  text-align: right;" +
      "}" +
      "#" + BANNER_ID + " .hmms-pwa-title {" +
      "  display: block;" +
      "  font-size: 0.9rem;" +
      "  font-weight: 700;" +
      "  color: #0F172A;" +
      "  line-height: 1.35;" +
      "}" +
      "#" + BANNER_ID + " .hmms-pwa-subtitle {" +
      "  display: block;" +
      "  font-size: 0.76rem;" +
      "  color: #475569;" +
      "  line-height: 1.4;" +
      "}" +
      "#" + BANNER_ID + " .hmms-pwa-install-btn {" +
      "  flex: 0 0 auto;" +
      "  background: #0F766E;" +
      "  color: #ffffff;" +
      "  border: 0;" +
      "  border-radius: 8px;" +
      "  padding: 7px 12px;" +
      "  font-size: 0.82rem;" +
      "  font-weight: 700;" +
      "  cursor: pointer;" +
      "  white-space: nowrap;" +
      "  transition: background-color 0.15s ease;" +
      "}" +
      "#" + BANNER_ID + " .hmms-pwa-install-btn:hover," +
      "#" + BANNER_ID + " .hmms-pwa-install-btn:focus-visible {" +
      "  background: #0D5F59;" +
      "  outline: 2px solid #0F766E;" +
      "  outline-offset: 2px;" +
      "}" +
      "#" + BANNER_ID + " .hmms-pwa-dismiss-btn {" +
      "  flex: 0 0 auto;" +
      "  background: transparent;" +
      "  color: #64748B;" +
      "  border: 0;" +
      "  border-radius: 6px;" +
      "  width: 28px;" +
      "  height: 28px;" +
      "  display: inline-flex;" +
      "  align-items: center;" +
      "  justify-content: center;" +
      "  font-size: 1.15rem;" +
      "  line-height: 1;" +
      "  cursor: pointer;" +
      "}" +
      "#" + BANNER_ID + " .hmms-pwa-dismiss-btn:hover," +
      "#" + BANNER_ID + " .hmms-pwa-dismiss-btn:focus-visible {" +
      "  background: #F1F5F9;" +
      "  color: #0F172A;" +
      "  outline: 2px solid #0F766E;" +
      "  outline-offset: 1px;" +
      "}" +
      "@media (max-width: 575.98px) {" +
      "  #" + BANNER_ID + " {" +
      "    right: 12px;" +
      "    left: 12px;" +
      "    bottom: 12px;" +
      "    max-width: none;" +
      "  }" +
      "}";
    document.head.appendChild(style);
  }

  function hideInstallBanner() {
    var existing = document.getElementById(BANNER_ID);
    if (existing) {
      existing.hidden = true;
      if (existing.parentNode) {
        existing.parentNode.removeChild(existing);
      }
    }
  }

  function showInstallBanner() {
    if (!deferredInstallPrompt || isStandaloneMode() || isInstallDismissed()) {
      return;
    }
    if (!document.body) {
      document.addEventListener("DOMContentLoaded", showInstallBanner, { once: true });
      return;
    }
    if (document.getElementById(BANNER_ID)) {
      return;
    }

    ensureBannerStyles();

    var banner = document.createElement("aside");
    banner.id = BANNER_ID;
    banner.setAttribute("dir", "rtl");
    banner.setAttribute("lang", "ar");
    banner.setAttribute("role", "region");
    banner.setAttribute("aria-label", "تثبيت التطبيق");

    var copy = document.createElement("div");
    copy.className = "hmms-pwa-copy";

    var title = document.createElement("span");
    title.className = "hmms-pwa-title";
    title.textContent = "تثبيت التطبيق";

    var subtitle = document.createElement("span");
    subtitle.className = "hmms-pwa-subtitle";
    subtitle.textContent = "وصول سريع إلى نظام الصيانة الطبية";

    copy.appendChild(title);
    copy.appendChild(subtitle);

    var installBtn = document.createElement("button");
    installBtn.type = "button";
    installBtn.className = "hmms-pwa-install-btn";
    installBtn.textContent = "تثبيت التطبيق";
    installBtn.setAttribute("aria-label", "تثبيت التطبيق على الجهاز");

    var dismissBtn = document.createElement("button");
    dismissBtn.type = "button";
    dismissBtn.className = "hmms-pwa-dismiss-btn";
    dismissBtn.textContent = "×";
    dismissBtn.setAttribute("aria-label", "إغلاق إشعار تثبيت التطبيق");
    dismissBtn.setAttribute("title", "إغلاق");

    installBtn.addEventListener("click", function () {
      var promptEvent = deferredInstallPrompt;
      if (!promptEvent) {
        hideInstallBanner();
        return;
      }
      deferredInstallPrompt = null;
      try {
        promptEvent.prompt();
        if (promptEvent.userChoice && typeof promptEvent.userChoice.then === "function") {
          promptEvent.userChoice
            .then(function (choice) {
              if (choice && choice.outcome === "dismissed") {
                markInstallDismissed();
              }
              hideInstallBanner();
            })
            .catch(function () {
              hideInstallBanner();
            });
        } else {
          hideInstallBanner();
        }
      } catch (e) {
        hideInstallBanner();
      }
    });

    dismissBtn.addEventListener("click", function () {
      markInstallDismissed();
      deferredInstallPrompt = null;
      hideInstallBanner();
    });

    banner.appendChild(copy);
    banner.appendChild(installBtn);
    banner.appendChild(dismissBtn);
    document.body.appendChild(banner);
  }

  function getSidebarInstallItem() {
    return document.getElementById("sidebar-pwa-install-item");
  }

  function hideSidebarInstallItem() {
    var item = getSidebarInstallItem();
    if (item) {
      item.hidden = true;
    }
  }

  function showSidebarInstallItem() {
    var item = getSidebarInstallItem();
    if (item && !isStandaloneMode()) {
      item.hidden = false;
    }
  }

  function isIOSDevice() {
    var ua = window.navigator.userAgent || "";
    var isIOS = /iPad|iPhone|iPod/.test(ua);
    var isIPadOS = window.navigator.platform === "MacIntel" &&
      typeof window.navigator.maxTouchPoints === "number" &&
      window.navigator.maxTouchPoints > 1;
    return isIOS || isIPadOS;
  }

  function showIOSInstallToast() {
    var toastId = "hmms-ios-install-toast";
    var existing = document.getElementById(toastId);
    if (existing) {
      existing.remove();
    }
    var toast = document.createElement("aside");
    toast.id = toastId;
    toast.setAttribute("role", "status");
    toast.setAttribute("dir", "rtl");
    toast.setAttribute("aria-live", "polite");
    toast.textContent = "لتثبيت التطبيق على iPhone: اضغط زر المشاركة ثم اختر «إضافة إلى الشاشة الرئيسية»";
    document.body.appendChild(toast);
    window.setTimeout(function () {
      if (toast.parentNode) {
        toast.parentNode.removeChild(toast);
      }
    }, 6500);
  }

  function setupSidebarInstallItem() {
    var item = getSidebarInstallItem();
    if (!item) {
      return;
    }
    if (isStandaloneMode()) {
      hideSidebarInstallItem();
      return;
    }

    if (isIOSDevice()) {
      showSidebarInstallItem();
    }

    var button = document.getElementById("sidebar-pwa-install-button");
    if (button) {
      button.addEventListener("click", function () {
        if (isStandaloneMode()) {
          hideSidebarInstallItem();
          hideInstallBanner();
          return;
        }
        if (deferredInstallPrompt) {
          deferredInstallPrompt.prompt();
          var choicePromise = deferredInstallPrompt.userChoice;
          if (choicePromise && typeof choicePromise.then === "function") {
            choicePromise
              .then(function (choice) {
                if (choice && choice.outcome === "dismissed") {
                  markInstallDismissed();
                  showSidebarInstallItem();
                }
              })
              .catch(function () {
                hideInstallBanner();
              });
          }
          deferredInstallPrompt = null;
          hideInstallBanner();
          return;
        }
        if (isIOSDevice()) {
          showIOSInstallToast();
        }
      });
    }
  }

  function setupInstallPrompt() {
    if (isStandaloneMode()) {
      return;
    }

    window.addEventListener("beforeinstallprompt", function (event) {
      event.preventDefault();
      if (isStandaloneMode()) {
        return;
      }
      deferredInstallPrompt = event;
      showSidebarInstallItem();
      if (!isInstallDismissed()) {
        showInstallBanner();
      }
    });

    window.addEventListener("appinstalled", function () {
      deferredInstallPrompt = null;
      hideSidebarInstallItem();
      hideInstallBanner();
    });
  }

  function setupLogoutCacheClear() {
    document.addEventListener("submit", function (event) {
      var form = event.target;
      if (!form || form.tagName !== "FORM") {
        return;
      }
      var actionAttr = form.getAttribute("action") || "";
      var actionProp = typeof form.action === "string" ? form.action : "";
      if (
        actionAttr.toLowerCase().indexOf("logout") !== -1 ||
        actionProp.toLowerCase().indexOf("logout") !== -1
      ) {
        clearSavedFormDrafts();
        clearServiceWorkerCaches();
      }
    });
  }

  registerServiceWorker();
  setupSidebarInstallItem();
  setupInstallPrompt();
  setupLogoutCacheClear();
})();
