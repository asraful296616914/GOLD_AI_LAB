// Price Action Pro overlay, shared by the gold and BTC charts
function startPaOverlay(cfg) {
    let on = true, data = null, key = "", fetchedAt = 0, busy = false, lines = [], box = null, button = null;
    const clear = () => { lines.forEach((l) => { try { cfg.series().removePriceLine(l); } catch (e) {} }); lines = []; };
    function draw() {
        const series = cfg.series(), bars = cfg.bars();
        if (!series) return;
        clear();
        const marks = [];
        if (on && data && bars.length) {
            const times = new Set(bars.map((b) => b.time));
            data.signals.forEach((s) => {
                if (!times.has(s.time)) return;
                const buy = s.direction === 1;
                marks.push({ time: s.time + cfg.offset, position: buy ? "belowBar" : "aboveBar", color: buy ? "#14b8a6" : "#f43f5e",
                    shape: buy ? "arrowUp" : "arrowDown", text: buy ? "PA BUY" : "PA SELL" });
            });
            const s = data.signals[data.signals.length - 1];
            if (s && s.open) {
                [["PA Entry", s.entry, "#9ca3af"], ["PA SL", s.stop, "#ef4444"], ["PA TP1", s.tp[0], "#22c55e"],
                 ["PA TP2", s.tp[1], "#22c55e"], ["PA TP3", s.tp[2], "#22c55e"]].forEach(([title, price, color]) => {
                    lines.push(series.createPriceLine({ title, price, color, lineStyle: 2, lineWidth: 1, axisLabelVisible: true }));
                });
            }
        }
        cfg.setMarks(marks);
        const st = data && data.stats;
        box.textContent = on && st ? ` ${st.trades} trades · win ${st.win_rate ?? "-"}% · ${st.total_r}R (before costs)` : "";
    }
    async function tick() {
        const container = document.getElementById(cfg.container);
        if (!container) return;
        if (!button) {
            button = document.createElement("button");
            button.type = "button";
            button.className = cfg.buttonClass;
            button.textContent = "PA signals: ON";
            button.onclick = () => { on = !on; button.textContent = `PA signals: ${on ? "ON" : "OFF"}`; draw(); };
            box = document.createElement("small");
            container.parentElement.insertBefore(button, container);
            container.parentElement.insertBefore(box, container);
        }
        const params = cfg.params();
        if (params && !busy) {
            const next = new URLSearchParams(params).toString();
            if (next !== key || Date.now() - fetchedAt > 30000) {
                if (next !== key) data = null;
                key = next; fetchedAt = Date.now(); busy = true;
                try {
                    const res = await fetch(`/api/pa/signals?${next}`, { cache: "no-store" });
                    if (res.ok) data = await res.json();
                } catch (e) { console.warn("PA overlay unavailable:", e); }
                busy = false;
            }
        }
        draw();
    }
    setInterval(tick, 3000);
    tick();
}
