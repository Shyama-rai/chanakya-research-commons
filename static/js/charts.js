/*
 * Chanakya Research Commons - tiny dependency-free chart library (SVG + HTML).
 *
 * Why not a charting package? The app must run offline on a laptop during the demo, and these few
 * chart types are all the dashboards need. Every chart has a hover tooltip and a "Show as table"
 * view, so values never depend on colour alone.
 *
 * Usage in a template:
 *   <div class="chart" data-chart="line" data-src="my-data"></div>
 *   (plus a JSON script tag with id="my-data" holding {{ data|tojson }})
 * Charts are drawn automatically when the page loads.
 */
(function () {
    "use strict";
    // Brand categorical palette, led by Midnight-Blue-derived blue and Pirate Gold. Fixed order, never cycled;
    // validated for colour-vision deficiency (adjacent pairs) with the data-viz palette checker.
    // Sequential ramp: one hue, very light blue to Midnight Blue (#14264B).
    var SERIES = ["#2B5797", "#D6A329", "#00b894", "#c4467a", "#008a17", "#6a4ce2", "#ec4647", "#38a3d6"];
    var RAMP = ["#F3F6FB", "#DCE4F2", "#B9C9E4", "#8EA7D0", "#5F80B6", "#3A5D99", "#22407A", "#14264B"];
    var NS = "http://www.w3.org/2000/svg";
    var tip;

    function el(tag, attrs, parent) {
        var n = document.createElementNS(NS, tag);
        for (var k in attrs) { n.setAttribute(k, attrs[k]); }
        if (parent) { parent.appendChild(n); }
        return n;
    }
    function fmt(v) {
        if (v === null || v === undefined) { return "–"; }
        if (typeof v !== "number") { return String(v); }
        return Math.abs(v) >= 1000 ? v.toLocaleString() : (Math.round(v * 10) / 10).toString();
    }
    function esc(s) {
        return String(s).replace(/[&<>"]/g, function (c) { return {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]; });
    }
    function tooltip() {
        if (!tip) {
            tip = document.createElement("div");
            tip.className = "chart-tip";
            tip.hidden = true;
            document.body.appendChild(tip);
        }
        return tip;
    }
    function showTip(html, evt) {
        var t = tooltip();
        t.innerHTML = html;
        t.hidden = false;
        var x = evt.pageX + 14, y = evt.pageY + 14;
        var w = t.offsetWidth;
        if (x + w > window.scrollX + document.documentElement.clientWidth - 8) { x = evt.pageX - w - 14; }
        t.style.left = x + "px";
        t.style.top = y + "px";
    }
    function hideTip() { if (tip) { tip.hidden = true; } }
    function niceMax(v) {
        if (v <= 0) { return 1; }
        var p = Math.pow(10, Math.floor(Math.log10(v))), m = v / p;
        return (m <= 1 ? 1 : m <= 2 ? 2 : m <= 5 ? 5 : 10) * p;
    }
    function tableView(container, head, rows) {
        var d = document.createElement("details");
        d.className = "chart-table";
        var s = document.createElement("summary");
        s.textContent = "Show as table";
        d.appendChild(s);
        var wrap = document.createElement("div");
        wrap.className = "table-wrap";
        var html = "<table class='data'><thead><tr>" + head.map(function (h) { return "<th>" + esc(h) + "</th>"; }).join("") +
            "</tr></thead><tbody>" + rows.map(function (r) {
                return "<tr>" + r.map(function (c) { return "<td>" + esc(fmt(c)) + "</td>"; }).join("") + "</tr>";
            }).join("") + "</tbody></table>";
        wrap.innerHTML = html;
        d.appendChild(wrap);
        container.appendChild(d);
    }
    function legend(container, series) {
        if (series.length < 2) { return; }
        var lg = document.createElement("div");
        lg.className = "chart-legend";
        series.forEach(function (s, i) {
            var item = document.createElement("span");
            item.innerHTML = "<i style='background:" + (s.color || SERIES[i % SERIES.length]) + "'></i>" + esc(s.name);
            lg.appendChild(item);
        });
        container.appendChild(lg);
    }

    /* ---------- line chart (time series) ---------- */
    function line(container, d) {
        var W = container.clientWidth || 600, H = d.height || 240;
        var m = {l: 44, r: 16, t: 12, b: 28};
        var labels = d.labels, n = labels.length;
        var series = d.series;
        var maxV = niceMax(Math.max.apply(null, [1].concat(series.map(function (s) { return Math.max.apply(null, s.values.concat([0])); }))));
        var x = function (i) { return m.l + (n <= 1 ? 0 : i * (W - m.l - m.r) / (n - 1)); };
        var y = function (v) { return H - m.b - v / maxV * (H - m.t - m.b); };
        legend(container, series);
        var svg = el("svg", {viewBox: "0 0 " + W + " " + H, width: "100%", height: H, role: "img",
            "aria-label": d.title || "line chart"}, container);
        // highlighted bands (e.g. spike alerts)
        (d.bands || []).forEach(function (b) {
            var i0 = labels.indexOf(b.from), i1 = labels.indexOf(b.to);
            if (i0 < 0 && i1 < 0) { return; }
            i0 = i0 < 0 ? 0 : i0;
            i1 = i1 < 0 ? n - 1 : i1;
            el("rect", {x: x(i0) - 2, y: m.t, width: Math.max(x(i1) - x(i0) + 4, 4), height: H - m.t - m.b,
                class: "band"}, svg);
        });
        for (var g = 0; g <= 4; g++) {
            var gv = maxV * g / 4, gy = y(gv);
            el("line", {x1: m.l, x2: W - m.r, y1: gy, y2: gy, class: "grid"}, svg);
            el("text", {x: m.l - 6, y: gy + 4, "text-anchor": "end", class: "axis"}, svg).textContent = fmt(gv);
        }
        var ticks = Math.max(2, Math.min(6, n, Math.floor((W - m.l - m.r) / 90)));
        for (var t = 0; t < ticks; t++) {
            var ti = Math.round(t * (n - 1) / Math.max(ticks - 1, 1));
            el("text", {x: x(ti), y: H - 8, "text-anchor": t === 0 ? "start" : t === ticks - 1 ? "end" : "middle",
                class: "axis"}, svg).textContent = labels[ti];
        }
        series.forEach(function (s, si) {
            var pts = s.values.map(function (v, i) { return x(i) + "," + y(v || 0); }).join(" ");
            el("polyline", {points: pts, fill: "none", stroke: s.color || SERIES[si % SERIES.length], "stroke-width": 2,
                "stroke-linejoin": "round", "stroke-linecap": "round"}, svg);
        });
        var cross = el("line", {y1: m.t, y2: H - m.b, class: "cross", visibility: "hidden"}, svg);
        var dots = series.map(function (s, si) {
            return el("circle", {r: 4, fill: s.color || SERIES[si % SERIES.length], stroke: "#fff", "stroke-width": 2,
                visibility: "hidden"}, svg);
        });
        var hit = el("rect", {x: m.l, y: m.t, width: W - m.l - m.r, height: H - m.t - m.b, fill: "transparent"}, svg);
        hit.addEventListener("mousemove", function (evt) {
            var r = svg.getBoundingClientRect(), px = (evt.clientX - r.left) * W / r.width;
            var i = Math.max(0, Math.min(n - 1, Math.round((px - m.l) / ((W - m.l - m.r) / Math.max(n - 1, 1)))));
            cross.setAttribute("x1", x(i));
            cross.setAttribute("x2", x(i));
            cross.setAttribute("visibility", "visible");
            var html = "<strong>" + esc(labels[i]) + "</strong>";
            series.forEach(function (s, si) {
                dots[si].setAttribute("cx", x(i));
                dots[si].setAttribute("cy", y(s.values[i] || 0));
                dots[si].setAttribute("visibility", "visible");
                html += "<div><i style='background:" + (s.color || SERIES[si % SERIES.length]) + "'></i>" +
                    esc(s.name) + ": <b>" + fmt(s.values[i]) + "</b></div>";
            });
            (d.bands || []).forEach(function (b) {
                if (labels[i] >= b.from && labels[i] <= b.to) { html += "<div class='tip-note'>" + esc(b.label) + "</div>"; }
            });
            showTip(html, evt);
        });
        hit.addEventListener("mouseleave", function () {
            cross.setAttribute("visibility", "hidden");
            dots.forEach(function (c) { c.setAttribute("visibility", "hidden"); });
            hideTip();
        });
        tableView(container, [d.xLabel || "Date"].concat(series.map(function (s) { return s.name; })),
            labels.map(function (l, i) { return [l].concat(series.map(function (s) { return s.values[i]; })); }));
    }

    /* ---------- ranked horizontal bars ---------- */
    function bars(container, d) {
        var items = d.items;
        var maxV = Math.max.apply(null, [1].concat(items.map(function (it) { return it.value; })));
        var list = document.createElement("div");
        list.className = "hbars";
        items.forEach(function (it) {
            var row = document.createElement(it.href ? "a" : "div");
            row.className = "hbar";
            if (it.href) { row.href = it.href; }
            row.innerHTML = "<span class='hbar-label'>" + esc(it.label) + "</span>" +
                "<span class='hbar-track'><span class='hbar-fill' style='width:" + (100 * it.value / maxV).toFixed(1) +
                "%'></span></span><span class='hbar-value'>" + esc(fmt(it.value)) + "</span>";
            row.addEventListener("mousemove", function (evt) {
                showTip("<strong>" + esc(it.label) + "</strong><div>" + esc(d.unit || "Value") + ": <b>" + fmt(it.value) +
                    "</b></div>" + (it.note ? "<div class='tip-note'>" + esc(it.note) + "</div>" : ""), evt);
            });
            row.addEventListener("mouseleave", hideTip);
            list.appendChild(row);
        });
        container.appendChild(list);
    }

    /* ---------- heatmap (HTML table, one-hue ramp) ---------- */
    function heatmap(container, d) {
        var maxV = 0;
        d.values.forEach(function (r) { r.forEach(function (v) { if (v > maxV) { maxV = v; } }); });
        var wrap = document.createElement("div");
        wrap.className = "table-wrap";
        var tbl = document.createElement("table");
        tbl.className = "heatmap";
        var head = "<thead><tr><th></th>" + d.cols.map(function (c, j) {
            return "<th><span title='" + esc(c) + "'>" + esc(d.colLabels ? d.colLabels[j] : c) + "</span></th>";
        }).join("") + "</tr></thead>";
        tbl.innerHTML = head;
        var body = document.createElement("tbody");
        d.rows.forEach(function (r, i) {
            var tr = document.createElement("tr");
            var th = document.createElement("th");
            th.innerHTML = d.rowHref ? "<a href='" + esc(d.rowHref[i]) + "'>" + esc(r) + "</a>" : esc(r);
            tr.appendChild(th);
            d.cols.forEach(function (c, j) {
                var v = d.values[i][j], td = document.createElement("td");
                var step = v <= 0 ? 0 : 1 + Math.min(RAMP.length - 2, Math.floor((v / (maxV || 1)) * (RAMP.length - 1)));
                td.style.background = RAMP[step];
                td.style.color = step >= 5 ? "#fff" : "#263248";
                td.textContent = v > 0 ? fmt(v) : "";
                if (d.cellHref && d.cellHref[i] && d.cellHref[i][j] && v > 0) {
                    td.className = "clickable";
                    td.addEventListener("click", function () { window.location = d.cellHref[i][j]; });
                }
                td.addEventListener("mousemove", function (evt) {
                    showTip("<strong>" + esc(r) + " → " + esc(c) + "</strong><div>" + esc(d.unit || "Value") + ": <b>" +
                        fmt(v) + "</b></div>" + (td.className ? "<div class='tip-note'>Click to drill down</div>" : ""), evt);
                });
                td.addEventListener("mouseleave", hideTip);
                tr.appendChild(td);
            });
            body.appendChild(tr);
        });
        tbl.appendChild(body);
        wrap.appendChild(tbl);
        container.appendChild(wrap);
        var scale = document.createElement("div");
        scale.className = "ramp-legend";
        scale.innerHTML = "<span>0</span>" + RAMP.slice(1).map(function (c) { return "<i style='background:" + c + "'></i>"; }).join("") +
            "<span>" + fmt(maxV) + " " + esc(d.unit || "") + "</span>";
        container.appendChild(scale);
    }

    /* ---------- sparkline ---------- */
    function spark(container, d) {
        var vals = Array.isArray(d) ? d : d.values, W = 120, H = 28, n = vals.length;
        var maxV = Math.max.apply(null, [1].concat(vals));
        var svg = el("svg", {viewBox: "0 0 " + W + " " + H, width: W, height: H, class: "spark", role: "img",
            "aria-label": "weekly activity: " + vals.join(", ")}, container);
        var pts = vals.map(function (v, i) { return (2 + i * (W - 4) / Math.max(n - 1, 1)) + "," + (H - 3 - v / maxV * (H - 6)); });
        el("polyline", {points: pts.join(" "), fill: "none", stroke: SERIES[0], "stroke-width": 2, "stroke-linejoin": "round"}, svg);
        var last = pts[pts.length - 1].split(",");
        el("circle", {cx: last[0], cy: last[1], r: 2.5, fill: SERIES[0]}, svg);
        svg.addEventListener("mousemove", function (evt) {
            showTip("<strong>Last " + n + " weeks</strong><div>" + vals.join(" · ") + "</div>", evt);
        });
        svg.addEventListener("mouseleave", hideTip);
    }

    /* ---------- dendrogram (hierarchical clustering) ---------- */
    function dendrogram(container, d) {
        var leaves = d.labels.length, rowH = 22, W = container.clientWidth || 600;
        var H = leaves * rowH + 30, m = {l: 8, r: 250, t: 8, b: 22};
        var maxD = Math.max.apply(null, d.dcoord.map(function (c) { return Math.max.apply(null, c); })) || 1;
        // scipy: leaf positions 5, 15, 25...; distance on the other axis. Draw leaves on the right.
        var py = function (v) { return m.t + (v - 5) / 10 * rowH + rowH / 2; };
        var px = function (dist) { return W - m.r - dist / maxD * (W - m.l - m.r); };
        var svg = el("svg", {viewBox: "0 0 " + W + " " + H, width: "100%", height: H, role: "img",
            "aria-label": "topic dendrogram"}, container);
        d.icoord.forEach(function (ic, k) {
            var dc = d.dcoord[k];
            var pts = [0, 1, 2, 3].map(function (j) { return px(dc[j]) + "," + py(ic[j]); }).join(" ");
            el("polyline", {points: pts, fill: "none", stroke: d.linkColors ? d.linkColors[k] : "#8EA7D0", "stroke-width": 1.5}, svg);
        });
        d.labels.forEach(function (lab, i) {
            var t = el("text", {x: W - m.r + 6, y: py(5 + 10 * i) + 4, class: "dlabel"}, svg);
            t.textContent = lab;
            if (d.leafColors) {
                el("circle", {cx: W - m.r + 1, cy: py(5 + 10 * i), r: 3, fill: d.leafColors[i]}, svg);
            }
        });
        el("text", {x: W - m.r, y: H - 6, "text-anchor": "end", class: "axis"}, svg).textContent = (d.axisLabel || "← more different");
        if (d.cut) {
            var cx = px(d.cut);
            el("line", {x1: cx, x2: cx, y1: m.t, y2: H - m.b, class: "cutline"}, svg);
        }
    }

    var KINDS = {line: line, bars: bars, heatmap: heatmap, spark: spark, dendrogram: dendrogram};

    function draw(node) {
        var src = document.getElementById(node.getAttribute("data-src"));
        if (!src) { return; }
        var data = JSON.parse(src.textContent);
        node.innerHTML = "";
        KINDS[node.getAttribute("data-chart")](node, data);
    }
    function drawAll() {
        document.querySelectorAll("[data-chart]").forEach(draw);
    }
    document.addEventListener("DOMContentLoaded", drawAll);
    var resizeTimer;
    window.addEventListener("resize", function () {
        clearTimeout(resizeTimer);
        resizeTimer = setTimeout(function () {
            document.querySelectorAll("[data-chart=line],[data-chart=dendrogram]").forEach(draw);
        }, 200);
    });
    window.Charts = {draw: draw, drawAll: drawAll, SERIES: SERIES};
})();
