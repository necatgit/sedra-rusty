// SEDRA (#13): the search of the testnet block view (blocks.html). The page lists the rows of "Blocks found" without
// this script; with it, any Kaspa, Sedra or ZKas hash of the last 24 hours can be looked up in the hourly history files
// (history/<UTC hour>.json, static, written by status_page.py). A row is drawn like status_page.record_html draws it
// (without the direct parents); keep the two alike.
(function () {
  "use strict";
  var EXPLORER = "https://explorer-tn10.kaspa.org/blocks/";
  var API = "https://api-tn10.kaspa.org/blocks/";
  var form = document.getElementById("find");
  if (!form || !window.fetch) return;
  var q = document.getElementById("find-q"), hourSel = document.getElementById("find-hour");
  var out = document.getElementById("find-result");
  form.hidden = false;

  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function num(n) { return Number(n).toLocaleString("en-US"); }
  function utc(t) { return new Date(t * 1000).toISOString().slice(0, 19).replace("T", " ") + " UTC"; }
  function full(h) { return '<span class="mono hash">' + esc(h) + "</span>"; }
  function hex(s) {
    var o = "";
    for (var i = 0; i < s.length; i++) o += ("0" + s.charCodeAt(i).toString(16)).slice(-2);
    return o;
  }

  function render(r) {
    var parts = [], k = r.kas;
    if (k) {
      parts.push("<h3>Kaspa testnet-10 block</h3><p>" + full(k.hash) + '<br><a href="' + EXPLORER + esc(k.hash) +
        '" rel="noopener">explorer</a> · <a href="' + API + esc(k.hash) + '?includeTransactions=true" rel="noopener">API (JSON)</a>' +
        (k.height ? " · DAA " + num(k.height) : "") + (k.status ? " · " + esc(k.status) : "") + "</p>");
    } else if (r.p) {
      parts.push('<h3>Kaspa parent</h3><p>A Kaspa testnet-10 header whose hash starts with <span class="mono">' + esc(r.p) +
        "</span>. It met the Sedra or ZKas target but not Kaspa's, so it is not a Kaspa block and no explorer has it: " +
        "the header, its coinbase and the Merkle branch travel inside the Sedra or ZKas block, and every node of that chain checks them.</p>");
    }
    [["sdr", "Sedra testnet block", "SDM1"], ["zkas", "ZKas test block", "ZKM1"]].forEach(function (c) {
      var b = r[c[0]];
      if (!b) return;
      var line = "<h3>" + c[1] + "</h3><p>" + full(b.hash) + "<br>DAA " + num(b.daa) + " · " +
        (b.kind === "merged" ? "merged-mined" : "native") + (b.red ? " · red" : "") + (b.tag ? " · tag " + esc(b.tag) : "") + "</p>";
      if (b.c) {
        line += '<p>In the Kaspa coinbase payload (as text): <span class="mono hash commit">' + esc(b.c) + "</span><br>" +
          '<span class="muted small">the same in hex, as in the raw payload: <span class="mono hash">' + hex(b.c) + "</span></span></p>";
      } else if (b.kind === "merged") {
        line += '<p class="muted small">' + c[2] + " commitment: not known here (block older than the monitor's details).</p>";
      }
      if (b.amounts && b.amounts.length) {
        line += '<div class="small">coinbase: ' + b.amounts.map(function (a) {
          return (a[0] / 1e8).toLocaleString("en-US", { minimumFractionDigits: 8 }) + " SDR" +
            (a[1] === true ? " · ours" : a[1] === false ? " · not ours" : "");
        }).join(", ") + "</div>";
      }
      parts.push(line);
    });
    return '<section class="panel block found-hit"><h2>' + utc(r.t) + (r.p ? " · Kaspa parent " + esc(r.p) + "…" : "") +
      "</h2>" + parts.join("") + "</section>";
  }

  function match(r, h) {
    return (r.kas && r.kas.hash === h) || (r.sdr && r.sdr.hash === h) || (r.zkas && r.zkas.hash === h) ||
      (r.p && h.indexOf(r.p) === 0 && !r.kas);
  }
  function get(url) {
    return fetch(url, { cache: "no-cache" }).then(function (res) {
      if (!res.ok) throw new Error(res.status);
      return res.json();
    });
  }

  var hours = [];
  get("history/index.json").then(function (idx) {
    hours = idx.map(function (x) { return x.hour; });
    idx.forEach(function (x) {
      var o = document.createElement("option");
      o.value = x.hour;
      o.textContent = x.hour.replace("T", " ") + ":00 UTC (" + num(x.rows) + " rows)";
      hourSel.appendChild(o);
    });
  }).catch(function () {});

  form.addEventListener("submit", function (ev) {
    ev.preventDefault();
    var h = q.value.trim().toLowerCase();
    if (!/^[0-9a-f]{64}$/.test(h)) {
      out.innerHTML = '<p class="muted">A block hash is 64 hex digits.</p>';
      return;
    }
    var listed = Array.prototype.filter.call(document.querySelectorAll("section.block .hash"), function (el) {
      return el.textContent === h;
    })[0];
    if (listed) {
      out.innerHTML = '<p class="muted">Listed below.</p>';
      listed.closest("section").scrollIntoView();
      return;
    }
    var todo = hourSel.value ? [hourSel.value] : hours.slice();
    function next() {
      if (!todo.length) {
        out.innerHTML = '<p class="muted">Not found in the last 24 hours of rows with a Kaspa parent. Native blocks ' +
          "are listed only while they are in the Blocks found list.</p>";
        return;
      }
      var hour = todo.shift();
      out.innerHTML = '<p class="muted">Searching ' + esc(hour.replace("T", " ")) + ":00 UTC…</p>";
      get("history/" + hour + ".json").then(function (rows) {
        var hit = rows.filter(function (r) { return match(r, h); })[0];
        if (hit) out.innerHTML = render(hit);
        else next();
      }).catch(next);
    }
    next();
  });
})();
