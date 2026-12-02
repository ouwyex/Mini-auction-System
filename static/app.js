/* Small progressive enhancements. Every page still works without JavaScript. */
(function () {
  "use strict";
  var T = window.I18N || {};
  function t(key, fallback, values) {
    var text = T[key] || fallback;
    Object.keys(values || {}).forEach(function (name) { text = text.split("{" + name + "}").join(values[name]); });
    return text;
  }
  // Same format as wallet.money in Python: 27 500 ₸, or 1 250.50 ₸ when there are tiyn.
  function money(value) {
    var amount = Math.round(Number(value) * 100) / 100;
    var whole = amount === Math.round(amount);
    var parts = Math.abs(amount).toFixed(whole ? 0 : 2).split(".");
    parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, "\u00a0");
    return (amount < 0 ? "-" : "") + parts.join(".") + "\u00a0₸";
  }

  /* ---------- Theme ---------- */
  var root = document.documentElement;
  document.querySelectorAll("[data-theme-toggle]").forEach(function (button) {
    button.addEventListener("click", function () {
      var next = root.dataset.theme === "dark" ? "light" : "dark";
      root.dataset.theme = next;
      try { localStorage.setItem("theme", next); } catch (e) { /* storage can be unavailable */ }
    });
  });

  /* ---------- Toasts ---------- */
  function dismiss(toast) {
    if (!toast || toast.classList.contains("is-leaving")) return;
    toast.classList.add("is-leaving");
    setTimeout(function () { toast.remove(); }, 220);
  }
  document.querySelectorAll(".toast").forEach(function (toast) {
    var close = toast.querySelector("[data-dismiss]");
    if (close) close.addEventListener("click", function () { dismiss(toast); });
    if (!toast.classList.contains("error")) setTimeout(function () { dismiss(toast); }, 5000);
  });

  /* ---------- Account and language menus: close on outside click and Escape ---------- */
  document.querySelectorAll(".account-menu, .lang-menu").forEach(function (menu) {
    document.addEventListener("click", function (event) {
      if (menu.open && !menu.contains(event.target)) menu.open = false;
    });
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && menu.open) { menu.open = false; menu.querySelector("summary").focus(); }
    });
  });

  /* ---------- Filters: always open on wide screens, a toggle on phones ---------- */
  var filters = document.querySelector("[data-filters]");
  if (filters && window.matchMedia) {
    var wide = matchMedia("(min-width: 761px)");
    var sync = function () { if (wide.matches) filters.open = true; };
    if (!wide.matches && !filters.dataset.filtered) filters.open = false;  // phones start collapsed
    if (wide.addEventListener) wide.addEventListener("change", sync);
    filters.addEventListener("toggle", function () { if (wide.matches && !filters.open) filters.open = true; });
  }

  /* ---------- Countdowns ---------- */
  function parseTime(value) {
    var time = Date.parse(value);
    return isNaN(time) ? null : time;
  }
  function formatLeft(ms) {
    var s = Math.max(0, Math.floor(ms / 1000));
    var d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60), sec = s % 60;
    if (d) return t("left_d", "{d}d {h}h left", { d: d, h: h });
    if (h) return t("left_h", "{h}h {m}m left", { h: h, m: m });
    return t("left_m", "{m}m {s}s left", { m: m, s: String(sec).padStart(2, "0") });
  }
  var countdowns = Array.prototype.slice.call(document.querySelectorAll("[data-countdown]"));
  function tick() {
    var now = Date.now();
    countdowns.forEach(function (node) {
      var end = parseTime(node.dataset.countdown);
      var text = node.querySelector("[data-countdown-text]");
      if (end === null || !text) return;
      var left = end - now;
      text.textContent = left > 0 ? formatLeft(left) : t("closing", "Closing…");
      node.classList.toggle("is-urgent", left > 0 && left < 3600 * 1000);
    });
  }
  if (countdowns.length) { tick(); setInterval(tick, 1000); }

  /* ---------- Live lot page ---------- */
  var live = document.querySelector("[data-live-url]");
  if (live && window.fetch) {
    var priceNode = live.querySelector("[data-live-price]");
    var minNode = live.querySelector("[data-live-min]");
    var countNode = live.querySelector("[data-live-count]");
    var amountInput = live.querySelector("[data-live-placeholder]");
    var timer = live.querySelector(".countdown");
    var lastCount = null;
    var poll = function () {
      if (document.hidden) return;
      fetch(live.dataset.liveUrl, { headers: { "Accept": "application/json" } })
        .then(function (response) { return response.ok ? response.json() : null; })
        .then(function (data) {
          if (!data) return;
          if (data.status !== "active") { window.location.reload(); return; }
          if (lastCount !== null && data.bid_count !== lastCount) {
            // Someone else bid: reload so the history and the form show the new state.
            window.location.reload();
            return;
          }
          lastCount = data.bid_count;
          if (priceNode) priceNode.textContent = money(data.current_price);
          if (minNode) { minNode.textContent = money(data.minimum_bid); minNode.dataset.value = data.minimum_bid.toFixed(2); }
          if (amountInput) amountInput.placeholder = data.minimum_bid.toFixed(2);
          if (timer && timer.dataset.countdown !== data.closes_at) { timer.dataset.countdown = data.closes_at; tick(); }
        })
        .catch(function () { /* offline: try again on the next tick */ });
    };
    poll();
    setInterval(poll, 5000);
  }

  /* ---------- Quick amounts ---------- */
  document.querySelectorAll("[data-quick-bids]").forEach(function (group) {
    var input = group.closest("form").querySelector("input[name='amount']");
    var step = parseFloat(group.dataset.step);
    group.querySelectorAll("[data-add]").forEach(function (chip) {
      chip.addEventListener("click", function () {
        var min = parseFloat(((document.querySelector("[data-live-min]") || {}).dataset || {}).value) || parseFloat(group.dataset.min);
        input.value = (min + step * parseInt(chip.dataset.add, 10)).toFixed(2);
        input.focus();
      });
    });
  });
  document.querySelectorAll("[data-fill-amount]").forEach(function (group) {
    var input = group.closest("form").querySelector("input[name='amount']");
    group.querySelectorAll("[data-value]").forEach(function (chip) {
      chip.addEventListener("click", function () { input.value = chip.dataset.value; input.focus(); });
    });
  });

  /* ---------- Photo previews on the lot form ---------- */
  document.querySelectorAll("[data-photo-input]").forEach(function (input) {
    var drop = input.closest("[data-photo-drop]");
    var box = drop.querySelector("[data-photo-previews]");
    var note = drop.querySelector("small");
    var original = note.textContent;
    input.addEventListener("change", function () {
      box.innerHTML = "";
      note.textContent = original;
      note.classList.remove("is-error");
      var files = Array.prototype.slice.call(input.files || []);
      var tooBig = files.filter(function (file) { return file.size > 3 * 1024 * 1024; });
      if (tooBig.length) {
        note.textContent = t("too_big", "{name} is larger than 3 MB. Choose a smaller photo.", { name: tooBig[0].name });
        note.classList.add("is-error");
        input.value = "";
        return;
      }
      if (files.length > 5) {
        note.textContent = t("too_many", "Choose up to 5 photos.");
        note.classList.add("is-error");
        input.value = "";
        return;
      }
      files.forEach(function (file) {
        if (!window.URL) return;
        var img = document.createElement("img");
        img.src = URL.createObjectURL(file);
        img.alt = "";
        box.appendChild(img);
      });
      drop.classList.toggle("has-previews", files.length > 0);
    });
  });

  /* ---------- Lot photo gallery ---------- */
  document.querySelectorAll("[data-gallery]").forEach(function (gallery) {
    var main = gallery.querySelector("[data-gallery-main]");
    var thumbs = gallery.querySelectorAll("[data-gallery-thumb]");
    thumbs.forEach(function (thumb, index) {
      thumb.addEventListener("click", function (event) {
        event.preventDefault();
        main.src = thumb.getAttribute("href");
        main.alt = t("photo_n", "Photo {i} of {n}", { i: index + 1, n: thumbs.length });
        thumbs.forEach(function (other) { other.classList.toggle("is-active", other === thumb); });
      });
    });
  });

  /* ---------- Confirm dialogs ---------- */
  var dialog = document.getElementById("confirm-dialog");
  function ask(title, text, okLabel, onConfirm) {
    if (!dialog || typeof dialog.showModal !== "function") {
      if (window.confirm(text)) onConfirm();
      return;
    }
    dialog.querySelector("[data-confirm-title]").textContent = title;
    dialog.querySelector("[data-confirm-text]").textContent = text;
    dialog.querySelector("[data-confirm-ok]").textContent = okLabel;
    dialog.returnValue = "";
    dialog.onclose = function () { if (dialog.returnValue === "ok") onConfirm(); };
    dialog.showModal();
  }
  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      if (form.dataset.confirmed) return;
      event.preventDefault();
      var submitter = event.submitter;
      ask(t("sure", "Are you sure?"), form.dataset.confirm, t("confirm", "Confirm"), function () {
        form.dataset.confirmed = "1";
        if (form.requestSubmit) form.requestSubmit(submitter || undefined); else form.submit();
      });
    });
  });
  document.querySelectorAll("form[data-confirm-bid]").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      if (form.dataset.confirmed) return;
      var amount = parseFloat(form.querySelector("input[name='amount']").value);
      if (!isFinite(amount)) return;
      event.preventDefault();
      ask(t("bid_title", "Place a bid of {amount}?", { amount: money(amount) }), t("bid_text", "The full amount is held from your wallet until someone outbids you or the auction ends."),
        t("place_bid", "Place bid"), function () { form.dataset.confirmed = "1"; form.submit(); });
    });
  });
})();
