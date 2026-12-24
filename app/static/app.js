// Ridge Finance: the whole front-end script. First-party, no libraries.
// It does three things: asks before anything that changes money is saved, updates
// part of a page without a full reload, and tidies the expense form.
(function () {
  "use strict";

  document.documentElement.classList.add("js");

  // ---------- 1. "Are you sure?" before every money entry ----------
  // A submit button (or its form) marked data-confirm="..." opens a dialog first.
  // {name} in the text is replaced by what is typed in the field of that name, so
  // the dialog shows the actual amount about to be saved.

  var MONEY_FIELDS = { amount: 1, price: 1, day_rate: 1, card_opening: 1 };
  var DATE_FIELDS = { date: 1, date_from: 1, date_to: 1, paid_on: 1, start: 1 };
  var MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

  // Digits, with commas only where they separate thousands: the same rule as the server
  // (money.py). "12,50" is not read as 1,250: where a comma is typed for the cents, the
  // alert shows the text as typed and says it is not an amount, and the server refuses it.
  var GROUPED = "(?:\\d+|\\d{1,3}(?:,\\d{3})+)";
  var MONEY_TYPED = new RegExp("^(" + GROUPED + "(\\.\\d{0,2})?|\\.\\d{1,2})$");
  var NUMBER_TYPED = new RegExp("^(" + GROUPED + "(\\.\\d*)?|\\.\\d+)$");

  function asMoney(text) {
    var cleaned = String(text || "").replace(/[$\s]/g, "");
    if (!cleaned) return "not set";
    if (!MONEY_TYPED.test(cleaned)) return '"' + text + '" (not a valid amount)';
    return "$" + Number(cleaned.replace(/,/g, "")).toLocaleString("en-CA", {
      minimumFractionDigits: 2, maximumFractionDigits: 2
    });
  }

  function asDate(value) {
    var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value || "");
    return m ? MONTHS[+m[2] - 1] + " " + +m[3] + ", " + m[1] : (value || "not set");
  }

  function fieldText(form, name) {
    var el = form.elements.namedItem(name);
    if (!el) return "";
    if (el.tagName === "SELECT") {
      if (el.closest("[hidden]")) return "not applicable"; // e.g. House, on a one-house project
      var option = el.selectedOptions[0];
      return option ? option.textContent.trim() : "";
    }
    var value = String(el.value || "").trim();
    if (MONEY_FIELDS[name]) return asMoney(value);
    if (DATE_FIELDS[name]) return asDate(value);
    return value || "none";
  }

  function fill(template, form) {
    return template.replace(/\{(\w+)\}/g, function (_, name) { return fieldText(form, name); });
  }

  var dialog = document.getElementById("confirm");
  var pending = null;

  function ask(message, label, onYes) {
    if (!dialog || typeof dialog.showModal !== "function") {
      if (window.confirm(message)) onYes();
      return;
    }
    var lines = message.split("\n");
    dialog.querySelector("[data-confirm-title]").textContent = lines[0];
    dialog.querySelector("[data-confirm-text]").textContent = lines.slice(1).join("\n");
    dialog.querySelector("[data-confirm-yes]").textContent = label || "Yes, save";
    pending = onYes;
    dialog.showModal();
    // Focus starts on Cancel, so a stray Enter or tap never confirms.
    dialog.querySelector("[data-confirm-no]").focus();
  }

  if (dialog) {
    dialog.addEventListener("click", function (event) {
      var yes = event.target.closest("[data-confirm-yes]");
      var no = event.target.closest("[data-confirm-no]") || event.target === dialog; // or the backdrop
      if (!yes && !no) return;
      var go = yes ? pending : null;
      pending = null;
      dialog.close();
      if (go) go();
    });
    dialog.addEventListener("cancel", function () { pending = null; }); // Esc
  }

  // ---------- 2. Update part of the page without reloading ----------
  // Forms marked data-swap="#id" post in the background and replace just that
  // part of the page (plus the message bar) with the server's fresh version.

  var busy = false;

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    var submitter = event.submitter || null;

    var question = (submitter && submitter.getAttribute("data-confirm")) || form.getAttribute("data-confirm");
    if (question && !form.__confirmed) {
      event.preventDefault();
      ask(fill(question, form), submitter && submitter.getAttribute("data-confirm-label"), function () {
        form.__confirmed = true;
        if (form.requestSubmit) form.requestSubmit(submitter || undefined);
        else HTMLFormElement.prototype.submit.call(form);
      });
      return;
    }
    form.__confirmed = false;

    var selector = form.getAttribute("data-swap");
    if (!selector || !window.fetch || !window.DOMParser) return;
    event.preventDefault();
    if (busy) return;
    busy = true;

    var body = new URLSearchParams(new FormData(form));
    if (submitter && submitter.name) body.set(submitter.name, submitter.value);
    var scrollers = Array.prototype.map.call(
      document.querySelectorAll(selector + " .table-wrap"),
      function (el) { return el.scrollLeft; }
    );

    // getAttribute, not form.action: these forms have buttons named "action", and a
    // control's name shadows the form property of the same name.
    fetch(form.getAttribute("action"), { method: "POST", body: body, credentials: "same-origin" })
      .then(function (response) {
        return response.text().then(function (html) {
          var fresh = new DOMParser().parseFromString(html, "text/html");
          var next = fresh.querySelector(selector);
          var current = document.querySelector(selector);
          if (!response.ok || !next || !current) {
            // Logged out, or an unexpected page: go there properly.
            window.location.href = response.url;
            return;
          }
          current.replaceWith(next);
          var flashNow = document.getElementById("flash");
          var flashNext = fresh.getElementById("flash");
          if (flashNow && flashNext) flashNow.replaceWith(flashNext);
          Array.prototype.forEach.call(
            document.querySelectorAll(selector + " .table-wrap"),
            function (el, i) { el.scrollLeft = scrollers[i] || 0; }
          );
        });
      })
      .catch(function () { HTMLFormElement.prototype.submit.call(form); })
      .then(function () { busy = false; });
  });

  // Selects marked data-autosubmit send their form as soon as a choice is made.
  document.addEventListener("change", function (event) {
    var el = event.target;
    if (el.matches && el.matches("select[data-autosubmit]") && el.value) {
      el.form.requestSubmit();
    }
    if (el.matches && el.matches("[data-project-select]")) syncHouses();
  });

  // ---------- 3. Expense form ----------
  // Offer only the chosen project's houses, and hide the field entirely unless
  // that project has several houses.
  function syncHouses() {
    var project = document.querySelector("[data-project-select]");
    var field = document.querySelector("[data-house-field]");
    if (!project || !field) return;
    var select = field.querySelector("select");
    var any = false;
    Array.prototype.forEach.call(select.querySelectorAll("optgroup"), function (group) {
      var match = group.getAttribute("data-project") === project.value;
      group.hidden = !match;
      group.disabled = !match;
      if (match) any = true;
    });
    if (select.selectedOptions[0] && select.selectedOptions[0].parentElement.disabled) {
      select.value = "";
    }
    field.hidden = !any;
    // On the client-payment form a house must be chosen whenever the project has houses.
    if (field.hasAttribute("data-required-when-shown")) select.required = any;
  }
  syncHouses();

  // Arriving at /finance#house-12 (after saving a payment for that house) opens its row.
  function openTargetHouse() {
    if (!/^#house-\d+$/.test(window.location.hash)) return;
    var details = document.querySelector(window.location.hash + " .house-details");
    if (details) details.open = true;
  }
  openTargetHouse();
  window.addEventListener("hashchange", openTargetHouse);

  document.addEventListener("click", function (event) {
    if (event.target.closest && event.target.closest("[data-print]")) window.print();
  });

  // ---------- 3b. A payment to a worker: add up the days ticked ----------
  // The owner ticks the days a payment is for. This shows how many are ticked and what
  // they come to, puts that in the alert before saving, and fills in the amount for
  // them while the amount box is still empty or still holds what was filled in here.
  // The server decides what is against which day; this only saves adding up by hand.

  function plainMoney(cents) {
    return (cents / 100).toFixed(2);
  }

  function syncPayDays(box) {
    var ticks = box.querySelectorAll('input[type="checkbox"]');
    var count = 0;
    var cents = 0;
    Array.prototype.forEach.call(ticks, function (tick) {
      if (!tick.checked) return;
      count += 1;
      cents += Number(tick.getAttribute("data-cents")) || 0;
    });
    var text = count
      ? count + " day" + (count === 1 ? "" : "s") + " ticked, " + asMoney(plainMoney(cents))
      : "No days ticked";
    var out = box.querySelector("[data-pay-days-total]");
    if (out) out.textContent = text;
    var field = box.querySelector("[data-pay-days-field]");
    if (field) field.value = count ? count + " day" + (count === 1 ? "" : "s") + ", " + asMoney(plainMoney(cents)) : "none";
    var amount = box.form && box.form.elements.namedItem("amount");
    if (amount && (amount.value === "" || amount.getAttribute("data-filled") === amount.value)) {
      amount.value = count ? plainMoney(cents) : "";
      amount.setAttribute("data-filled", amount.value);
    }
  }

  Array.prototype.forEach.call(document.querySelectorAll("[data-pay-days]"), function (box) {
    box.addEventListener("change", function () { syncPayDays(box); });
    box.addEventListener("click", function (event) {
      if (!event.target.closest("[data-pay-days-all]")) return;
      var ticks = box.querySelectorAll('input[type="checkbox"]');
      var all = Array.prototype.every.call(ticks, function (tick) { return tick.checked; });
      Array.prototype.forEach.call(ticks, function (tick) { tick.checked = !all; });
      syncPayDays(box);
    });
    // On the change page the amount is the saved one: never overwrite it on load.
    var amount = box.form && box.form.elements.namedItem("amount");
    var keep = amount ? amount.value : "";
    syncPayDays(box);
    if (amount && keep !== "") { amount.value = keep; amount.removeAttribute("data-filled"); }
  });

  // ---------- 4. Quote form: show the ticked sections and add everything up ----------
  // The server works the totals out again when the quote is saved; this is so the
  // owner sees them while typing. An invoice is written on the same form.

  var quoteForm = document.querySelector("[data-quote]");

  function toNumber(text) {
    var cleaned = String(text || "").replace(/[$\s]/g, "");
    return NUMBER_TYPED.test(cleaned) ? Number(cleaned.replace(/,/g, "")) : NaN;
  }

  function centsText(cents) {
    return "$" + (cents / 100).toLocaleString("en-CA", {
      minimumFractionDigits: 2, maximumFractionDigits: 2
    });
  }

  function recalcQuote() {
    var grand = 0;
    var summary = [];
    Array.prototype.forEach.call(quoteForm.querySelectorAll("[data-section]"), function (section) {
      var key = section.getAttribute("data-section");
      var toggle = quoteForm.querySelector('[data-section-toggle="' + key + '"]');
      var selected = !!(toggle && toggle.checked);
      section.hidden = !selected;

      var subtotal = 0;
      var amount = section.querySelector("[data-amount]");
      if (amount) {
        var figure = toNumber(amount.value);
        subtotal = isNaN(figure) ? 0 : Math.round(figure * 100);
      }
      Array.prototype.forEach.call(section.querySelectorAll("[data-line]"), function (row) {
        var qty = toNumber(row.querySelector("[data-qty]").value);
        var priceText = row.querySelector("[data-price]").value;
        var price = priceText.trim() === "" ? 0 : toNumber(priceText);
        var cell = row.querySelector("[data-line-total]");
        if (isNaN(qty) || qty <= 0 || isNaN(price)) {
          cell.textContent = "—";
          cell.classList.remove("is-red");
          return;
        }
        // Same rounding as the server: whole cents, half up.
        var total = Math.floor((Math.round(qty * 100) * Math.round(price * 100) + 50) / 100);
        cell.textContent = centsText(total);
        cell.classList.toggle("is-red", price === 0);
        subtotal += total;
      });
      var out = section.querySelector("[data-subtotal]");
      if (out) out.textContent = centsText(subtotal);
      if (selected) {
        grand += subtotal;
        summary.push([section.getAttribute("data-name"), subtotal]);
      }
    });

    var rows = quoteForm.querySelector("[data-summary-rows]");
    rows.textContent = "";
    if (!summary.length) {
      var empty = rows.insertRow();
      var only = empty.insertCell();
      only.colSpan = 2;
      only.className = "empty";
      only.textContent = "Tick a part of the job above to start.";
    }
    summary.forEach(function (entry) {
      var row = rows.insertRow();
      row.insertCell().textContent = entry[0];
      var money = row.insertCell();
      money.className = "num";
      money.textContent = centsText(entry[1]);
    });
    // HST: added only when the box is ticked, at the rate the page was given.
    var taxBox = quoteForm.querySelector("[data-add-tax]");
    var withTax = !!(taxBox && taxBox.checked);
    var rate = Number(quoteForm.getAttribute("data-tax-bp")) || 0;
    var tax = withTax ? Math.floor((grand * rate + 5000) / 10000) : 0;
    Array.prototype.forEach.call(quoteForm.querySelectorAll("[data-tax-row]"), function (row) {
      row.hidden = !withTax;
    });
    quoteForm.querySelector("[data-subtotal-all]").textContent = centsText(grand);
    quoteForm.querySelector("[data-tax-amount]").textContent = centsText(tax);
    quoteForm.querySelector("[data-total-label]").textContent =
      withTax ? "Total, HST included" : quoteForm.getAttribute("data-note");
    quoteForm.querySelector("[data-grand-total]").textContent = centsText(grand + tax);
    // What the alert says beside the total before saving. An invoice without HST simply
    // has none; a quote without it says the price excludes HST.
    quoteForm.querySelector("[data-grand-total-field]").value =
      centsText(grand + tax) +
      (withTax ? " including HST" : (quoteForm.getAttribute("data-notax") || " (HST not included)"));
  }

  function addQuoteRow(button) {
    var body = button.closest("[data-section]").querySelector("[data-rows]");
    var key = body.getAttribute("data-key");
    var index = body.querySelectorAll("[data-line]").length;
    var row = body.insertRow();
    row.setAttribute("data-line", "");
    [["desc", "Description", "Another item", null],
     ["qty", "Quantity", "", "data-qty"],
     ["price", "Unit price", "0.00", "data-price"]].forEach(function (spec) {
      var input = document.createElement("input");
      input.name = spec[0] + "_" + key + "_" + index;
      input.setAttribute("aria-label", spec[1]);
      if (spec[2]) input.placeholder = spec[2];
      if (spec[3]) {
        input.setAttribute(spec[3], "");
        input.inputMode = "decimal";
        input.autocomplete = "off";
      } else {
        input.maxLength = 400;
      }
      row.insertCell().appendChild(input);
    });
    var total = row.insertCell();
    total.className = "num";
    total.setAttribute("data-line-total", "");
    total.textContent = "—";
    row.querySelector("input").focus();
  }

  // The comments box follows the ticked categories: each one's own comments where it
  // has them, otherwise the usual comments. Joined lists are numbered again from 1 and
  // a comment they share appears once (the same rule as combine_comments on the server).
  // Once the owner types in the box, it is left alone.

  var commentsBox = quoteForm && quoteForm.querySelector("[data-comments-box]");
  var commentsFollow = false; // true while the box still holds what was filled in for the owner

  function commentsForTicked() {
    var own = [];
    Array.prototype.forEach.call(quoteForm.querySelectorAll("[data-section]"), function (section) {
      var toggle = quoteForm.querySelector('[data-section-toggle="' + section.getAttribute("data-section") + '"]');
      var text = section.getAttribute("data-comments") || "";
      if (toggle && toggle.checked && text.trim()) own.push(text);
    });
    var sources = own.length ? own : [quoteForm.getAttribute("data-usual-comments") || ""];
    var seen = {};
    var lines = [];
    var number = 0;
    sources.forEach(function (text) {
      text.split(/\r\n|\r|\n/).forEach(function (raw) {
        var line = raw.trim();
        if (!line) return;
        var numbered = /^\d{1,3}[.)]\s+/.exec(line);
        var body = numbered ? line.slice(numbered[0].length) : line;
        var key = "=" + body.replace(/\s+/g, " ").toLowerCase();
        if (key === "=" || seen[key]) return;
        seen[key] = true;
        if (numbered) {
          number += 1;
          lines.push(number + ". " + body);
        } else {
          lines.push(line);
        }
      });
    });
    return lines.join("\n");
  }

  // why: "ticked" a category was ticked or unticked, "typed" the owner typed in the
  // box, "refill" they asked for the comments to be filled in again.
  function syncComments(why) {
    if (!commentsBox) return;
    var fresh = commentsForTicked();
    if ((why === "ticked" && commentsFollow) || why === "refill") commentsBox.value = fresh;
    var same = commentsBox.value.trim() === fresh.trim();
    if (why !== "load" || same) commentsFollow = same;
    var changed = quoteForm.querySelector("[data-comments-changed]");
    if (changed) changed.hidden = same;
  }

  function refillComments() {
    if (!commentsBox.value.trim()) {
      syncComments("refill");
      return;
    }
    ask("Replace the comments on this quote?\nWhat is in the box now is replaced with the comments for what is ticked.",
        "Yes, replace them", function () { syncComments("refill"); });
  }

  if (quoteForm) {
    quoteForm.addEventListener("input", recalcQuote);
    quoteForm.addEventListener("change", recalcQuote);
    quoteForm.addEventListener("click", function (event) {
      var button = event.target.closest("[data-add-row]");
      if (button) addQuoteRow(button);
      if (event.target.closest("[data-comments-reset]")) refillComments();
    });
    recalcQuote();

    if (commentsBox) {
      // The server says whether the box still holds what the ticked categories give.
      // A browser that put back text typed before a reload does not count as that.
      commentsFollow = commentsBox.hasAttribute("data-comments-follow") &&
        commentsBox.value === commentsBox.defaultValue;
      quoteForm.querySelector("[data-comments-live]").value = "1";
      quoteForm.addEventListener("change", function (event) {
        if (event.target.matches("[data-section-toggle]")) syncComments("ticked");
      });
      commentsBox.addEventListener("input", function () { syncComments("typed"); });
      syncComments("load");
    }
  }

  // ---------- 5. Address suggestions on the quote form ----------
  // As an address is typed, the addresses and job names already in this system are
  // offered under the box. They come from this site only (/quotes/addresses): nothing
  // is sent to, or loaded from, any map or address service.
  // Arrow keys move through the list, Enter or a click takes one, Esc closes it.

  var suggestBox = document.querySelector("[data-suggest]");

  function setUpSuggestions(box) {
    var input = box.querySelector("input");
    var url = box.getAttribute("data-suggest");
    var list = document.createElement("ul");
    var items = [];
    var active = -1;
    var timer = null;
    var asked = 0; // counts lookups, so a slow answer never replaces a newer one

    list.className = "suggest-list";
    list.id = "address-suggestions";
    list.setAttribute("role", "listbox");
    list.setAttribute("aria-label", "Addresses used before");
    list.hidden = true;
    box.appendChild(list);
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-controls", list.id);
    input.setAttribute("aria-expanded", "false");

    function close() {
      list.hidden = true;
      active = -1;
      input.setAttribute("aria-expanded", "false");
      input.removeAttribute("aria-activedescendant");
    }

    function mark(index) {
      Array.prototype.forEach.call(list.children, function (row, i) {
        row.classList.toggle("is-active", i === index);
        row.setAttribute("aria-selected", i === index ? "true" : "false");
      });
      active = index;
      if (index >= 0) {
        input.setAttribute("aria-activedescendant", list.children[index].id);
        if (list.children[index].scrollIntoView) list.children[index].scrollIntoView({ block: "nearest" });
      } else {
        input.removeAttribute("aria-activedescendant");
      }
    }

    function choose(index) {
      var item = items[index];
      if (!item) return;
      var form = input.form;
      input.value = item.address;
      // The city comes with the address. The customer's name is filled in only when
      // that box is still empty, so a name already typed is never replaced.
      if (item.city && form.elements.city) form.elements.city.value = item.city;
      var customer = form.elements.customer_name;
      if (item.customer && customer && !customer.value.trim()) customer.value = item.customer;
      close();
      input.focus();
    }

    function show(found) {
      items = found;
      list.textContent = "";
      if (!found.length) {
        close();
        return;
      }
      found.forEach(function (item, i) {
        var row = document.createElement("li");
        var main = document.createElement("span");
        var sub = document.createElement("span");
        row.id = "address-suggestion-" + i;
        row.setAttribute("role", "option");
        row.setAttribute("aria-selected", "false");
        main.className = "suggest-main";
        main.textContent = item.address;
        sub.className = "suggest-sub";
        sub.textContent = [item.city, item.customer, item.note].filter(Boolean).join(" · ");
        row.appendChild(main);
        row.appendChild(sub);
        // mousedown, not click: it comes before the box loses focus, which closes the list.
        row.addEventListener("mousedown", function (event) {
          event.preventDefault();
          choose(i);
        });
        list.appendChild(row);
      });
      active = -1;
      list.hidden = false;
      input.setAttribute("aria-expanded", "true");
    }

    function lookUp() {
      var text = input.value.trim();
      var mine = ++asked;
      if (text.length < 2) {
        close();
        return;
      }
      fetch(url + "?q=" + encodeURIComponent(text), {
        credentials: "same-origin",
        headers: { Accept: "application/json" }
      })
        .then(function (response) {
          // Logged out: the answer is the login page, not a list. Offer nothing.
          var type = response.headers.get("content-type") || "";
          return response.ok && type.indexOf("application/json") === 0 ? response.json() : [];
        })
        .then(function (found) {
          if (mine === asked && document.activeElement === input) show(Array.isArray(found) ? found : []);
        })
        .catch(close);
    }

    input.addEventListener("input", function () {
      clearTimeout(timer);
      timer = setTimeout(lookUp, 150);
    });
    input.addEventListener("blur", function () {
      clearTimeout(timer);
      asked += 1; // an answer still on its way is ignored
      close();
    });
    input.addEventListener("keydown", function (event) {
      if (list.hidden) return;
      if (event.key === "ArrowDown") {
        event.preventDefault();
        mark((active + 1) % items.length);
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        mark((active - 1 + items.length) % items.length);
      } else if (event.key === "Enter" && active >= 0) {
        event.preventDefault(); // take the suggestion; do not send the form
        choose(active);
      } else if (event.key === "Escape") {
        event.preventDefault();
        close();
      }
    });
  }

  if (suggestBox && window.fetch) setUpSuggestions(suggestBox);

  // ---------- 6. What a chart mark says ----------
  // A mark with data-tip="Title|Label: value|Label: value" shows that in a small box
  // while it is pointed at or has keyboard focus. The same figures are always on the
  // page as well (at the end of the bar, or in the table under the chart), so the box
  // only saves looking across. The text goes in as text, never as markup.

  var tipBox = null;

  function showTip(mark) {
    var parts = (mark.getAttribute("data-tip") || "").split("|");
    if (!parts[0]) return;
    if (!tipBox) {
      tipBox = document.createElement("div");
      tipBox.className = "tip";
      tipBox.setAttribute("role", "tooltip");
      document.body.appendChild(tipBox);
    }
    tipBox.textContent = "";
    var title = document.createElement("span");
    title.className = "tip-title";
    title.textContent = parts[0];
    tipBox.appendChild(title);
    parts.slice(1).forEach(function (part) {
      var at = part.indexOf(": ");
      var row = document.createElement("span");
      row.className = "tip-row";
      var label = document.createElement("span");
      label.textContent = at < 0 ? part : part.slice(0, at);
      row.appendChild(label);
      if (at >= 0) {
        var value = document.createElement("b");
        value.textContent = part.slice(at + 2);
        row.appendChild(value);
      }
      tipBox.appendChild(row);
    });
    tipBox.hidden = false;
    // Above the mark where there is room, otherwise below it; never off the screen.
    var box = mark.getBoundingClientRect();
    var tip = tipBox.getBoundingClientRect();
    var left = Math.min(Math.max(8, box.left + box.width / 2 - tip.width / 2), window.innerWidth - tip.width - 8);
    var top = box.top - tip.height - 8;
    if (top < 8) top = Math.min(box.bottom + 8, window.innerHeight - tip.height - 8);
    tipBox.style.left = Math.max(8, left) + "px";
    tipBox.style.top = Math.max(8, top) + "px";
  }

  function hideTip() {
    if (tipBox) tipBox.hidden = true;
  }

  function tipMark(target) {
    return target && target.closest ? target.closest("[data-tip]") : null;
  }

  if (document.querySelector("[data-tip]")) {
    document.addEventListener("pointerover", function (event) {
      var mark = tipMark(event.target);
      if (mark) showTip(mark); else hideTip();
    });
    document.addEventListener("focusin", function (event) {
      var mark = tipMark(event.target);
      if (mark) showTip(mark); else hideTip();
    });
    document.addEventListener("focusout", hideTip);
    document.addEventListener("keydown", function (event) { if (event.key === "Escape") hideTip(); });
    window.addEventListener("scroll", hideTip, true);
  }
})();
