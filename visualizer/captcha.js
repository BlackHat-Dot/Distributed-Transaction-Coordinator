(function () {
  let pendingPromise = null;

  function waitForHCaptcha(timeoutMs = 8000) {
    return new Promise((resolve, reject) => {
      if (window.hcaptcha && typeof window.hcaptcha.render === "function") {
        resolve(window.hcaptcha);
        return;
      }
      const start = Date.now();
      const timer = setInterval(() => {
        if (window.hcaptcha && typeof window.hcaptcha.render === "function") {
          clearInterval(timer);
          resolve(window.hcaptcha);
        } else if (Date.now() - start > timeoutMs) {
          clearInterval(timer);
          reject(new Error("hCaptcha script failed to load"));
        }
      }, 100);
    });
  }

  function createModal() {
    let overlay = document.getElementById("dtc-captcha-overlay");
    if (overlay) return overlay;

    overlay = document.createElement("div");
    overlay.id = "dtc-captcha-overlay";
    overlay.style.cssText = [
      "position:fixed",
      "inset:0",
      "z-index:99999",
      "display:flex",
      "align-items:center",
      "justify-content:center",
      "background:rgba(10,12,20,0.82)",
      "backdrop-filter:blur(6px)",
      "padding:16px",
    ].join(";");

    overlay.innerHTML = `
      <div style="background:#151926;border:1px solid rgba(255,255,255,0.14);border-radius:14px;padding:24px;max-width:380px;width:100%;color:#f8fafc;box-shadow:0 24px 60px rgba(0,0,0,0.6);text-align:center;font-family:inherit;">
        <h3 style="margin:0 0 8px;font-size:18px;font-weight:700;">Human Verification Required</h3>
        <p style="margin:0 0 18px;font-size:13px;color:#94a3b8;line-height:1.45;">
          Complete the security challenge to continue for the next 30 minutes.
        </p>
        <div id="dtc-hcaptcha-box" style="display:flex;justify-content:center;min-height:78px;"></div>
        <p id="dtc-captcha-error" style="margin:12px 0 0;font-size:12px;color:#f87171;min-height:16px;"></p>
      </div>
    `;
    document.body.appendChild(overlay);
    return overlay;
  }

  window.dtcEnsureCaptchaCleared = function (sitekey, coordinatorBaseUrl) {
    if (pendingPromise && document.getElementById("dtc-captcha-overlay")) {
      return pendingPromise;
    }

    pendingPromise = new Promise((rawResolve) => {
      let settled = false;
      let domObserver = null;
      const resolve = (val) => {
        if (settled) return;
        settled = true;
        if (domObserver) {
          domObserver.disconnect();
          domObserver = null;
        }
        rawResolve(val);
      };
      (async () => {
        const overlay = createModal();
        if (typeof MutationObserver !== "undefined" && document.body) {
          domObserver = new MutationObserver(() => {
            if (!document.body.contains(overlay)) {
              pendingPromise = null;
              resolve(false);
            }
          });
          domObserver.observe(document.body, { childList: true });
        }
      const box = document.getElementById("dtc-hcaptcha-box");
      const errEl = document.getElementById("dtc-captcha-error");
      overlay.style.display = "flex";
      errEl.textContent = "";
      box.innerHTML = "";

      try {
        const hcaptcha = await waitForHCaptcha();
        const widgetId = hcaptcha.render(box, {
          sitekey: sitekey,
          theme: "dark",
          callback: async (token) => {
            errEl.textContent = "Verifying...";
            errEl.style.color = "#93c5fd";
            const sid = localStorage.getItem("dtc_anon_session_id") || "";
            const base = (coordinatorBaseUrl || "").replace(/\/+$/, "");
            try {
              const res = await fetch(`${base}/auth/captcha/verify/`, {
                method: "POST",
                headers: {
                  "Content-Type": "application/json",
                  ...(sid ? { "X-Session-ID": sid } : {}),
                },
                body: JSON.stringify({ token }),
              });
              if (res.ok) {
                overlay.style.display = "none";
                pendingPromise = null;
                resolve(true);
                return;
              }
              const errData = await res.json().catch(() => ({}));
              errEl.style.color = "#f87171";
              errEl.textContent = errData.error || "Verification failed. Please try again.";
              hcaptcha.reset(widgetId);
            } catch (err) {
              errEl.style.color = "#f87171";
              errEl.textContent = "Network error verifying challenge. Please try again.";
              hcaptcha.reset(widgetId);
            }
          },
          "error-callback": () => {
            errEl.style.color = "#f87171";
            errEl.textContent = "Challenge error. Please retry.";
          },
          "expired-callback": () => {
            errEl.style.color = "#f87171";
            errEl.textContent = "Challenge expired. Please solve again.";
          },
        });
      } catch (err) {
        overlay.style.display = "none";
        pendingPromise = null;
        resolve(false);
      }
      })();
    });

    return pendingPromise;
  };
})();
