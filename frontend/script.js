// Chart times in Bangladesh time (the chart library shows UTC by default)
const CHART_TZ = { timeZone: "Asia/Dhaka", hour12: false };
function chartLocalTime(t) {
    return typeof t === "number" ? new Date(t * 1000).toLocaleString("en-GB", { ...CHART_TZ, day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" }) : "";
}
function chartLocalTick(t, type) {
    if (typeof t !== "number") return null;
    const d = new Date(t * 1000);
    if (type === 0) return d.toLocaleString("en-GB", { timeZone: "Asia/Dhaka", year: "numeric" });
    if (type === 1) return d.toLocaleString("en-GB", { timeZone: "Asia/Dhaka", month: "short" });
    if (type === 2) return d.toLocaleString("en-GB", { timeZone: "Asia/Dhaka", day: "numeric" });
    return d.toLocaleString("en-GB", { ...CHART_TZ, hour: "2-digit", minute: "2-digit" });
}

const API_BASE = "";

const TABLE_NAMES = [
    "market_prices",
    "market_sources",
    "news_articles",
    "economic_events",
    "system_logs"
];

let selectedResolution = "5";
let selectedSymbol = "";

let marketChart = null;
let candleSeries = null;
let marketRefreshTimer = null;
let liveSocket = null;
let resizeObserver = null;

let currentBars = [];
let oldestBarTime = null;
let historicalLoading = false;
let hasMoreHistory = true;
let reconnectTimer = null;

let isRestoringViewport = false;
let historyRequestId = 0;
let diagnosticsTimer = null;
let lastLiveUpdateTime = 0;
let lastHistoryError = "";

const $ = (id) => document.getElementById(id);


// ==================================================
// GENERAL HELPERS
// ==================================================

function getErrorMessage(detail, fallback) {
    if (typeof detail === "string") return detail;
    if (detail && typeof detail === "object") {
        return detail.message || JSON.stringify(detail);
    }
    return fallback;
}

function updateClock() {
    if ($("clock")) {
        $("clock").textContent = new Date().toLocaleTimeString();
    }
}

function addActivity(title, description) {
    const list = $("activity-list");
    if (!list) return;

    const item = document.createElement("div");
    item.className = "activity-item";

    const dot = document.createElement("span");
    dot.className = "activity-dot";

    const content = document.createElement("div");
    const heading = document.createElement("strong");
    heading.textContent = title;

    const paragraph = document.createElement("p");
    paragraph.textContent = description;

    content.append(heading, paragraph);

    const time = document.createElement("small");
    time.textContent = new Date().toLocaleTimeString();

    item.append(dot, content, time);
    list.prepend(item);

    while (list.children.length > 8) {
        list.removeChild(list.lastChild);
    }
}

function setMarketStatus(text) {
    if ($("market-status")) $("market-status").textContent = text;
}

function setChartMessage(text) {
    if ($("chart-message")) $("chart-message").textContent = text;
}


// ==================================================
// HEALTH AND DATABASE
// ==================================================

async function checkHealth() {
    try {
        const response = await fetch(`${API_BASE}/health`, { cache: "no-store" });
        const data = await response.json();

        if (!response.ok) throw new Error("Backend health check failed");

        if ($("api-status")) $("api-status").textContent = "Online";
        if ($("database-status")) $("database-status").textContent = data.database || "Unknown";
        if ($("sidebar-status")) $("sidebar-status").textContent = "Connected";
        if ($("sidebar-status-dot")) $("sidebar-status-dot").style.background = "#35d69a";
    } catch (error) {
        if ($("api-status")) $("api-status").textContent = "Offline";
        if ($("database-status")) $("database-status").textContent = "Unknown";
        if ($("sidebar-status")) $("sidebar-status").textContent = "Disconnected";
        if ($("sidebar-status-dot")) $("sidebar-status-dot").style.background = "#ff6b75";
    }
}

async function loadDatabaseSummary() {
    try {
        const response = await fetch(`${API_BASE}/database-summary`, { cache: "no-store" });
        if (!response.ok) throw new Error("Database summary unavailable");

        const data = await response.json();
        const tableBody = $("database-table-body");
        if (!tableBody) return;

        tableBody.replaceChildren();

        let totalTables = 0;
        TABLE_NAMES.forEach((table) => {
            const row = document.createElement("tr");

            const nameCell = document.createElement("td");
            nameCell.textContent = table;

            const countCell = document.createElement("td");
            countCell.textContent = data.tables[table] ?? 0;

            const statusCell = document.createElement("td");
            statusCell.textContent = "Connected";

            row.append(nameCell, countCell, statusCell);
            tableBody.appendChild(row);
            totalTables++;
        });

        if ($("table-count")) $("table-count").textContent = totalTables;
        if ($("db-connection-label")) $("db-connection-label").textContent = "Connected";
    } catch (error) {
        if ($("db-connection-label")) $("db-connection-label").textContent = "Unavailable";
    }
}


// ==================================================
// CHART INITIALIZATION
// ==================================================

function initializeChart() {
    const container = $("market-chart");

    if (!container || !window.LightweightCharts) {
        throw new Error("Chart library could not load");
    }

    marketChart = LightweightCharts.createChart(container, {
        localization: { timeFormatter: chartLocalTime },
        width: container.clientWidth,
        height: container.clientHeight,

        layout: {
            background: { color: "#0b1422" },
            textColor: "#aab7ca"
        },

        grid: {
            vertLines: { color: "#182438" },
            horzLines: { color: "#182438" }
        },

        rightPriceScale: {
            visible: true,
            borderColor: "#26364d",
            autoScale: true,
            scaleMargins: { top: 0.10, bottom: 0.10 }
        },

        timeScale: {
            borderColor: "#26364d",
            timeVisible: true,
            tickMarkFormatter: chartLocalTick,
            secondsVisible: false,
            rightOffset: 8,
            barSpacing: 7,
            minBarSpacing: 2,
            shiftVisibleRangeOnNewBar: false
        },

        crosshair: {
            mode: LightweightCharts.CrosshairMode.Normal
        },

        handleScroll: {
            mouseWheel: true,
            pressedMouseMove: true,
            horzTouchDrag: true,
            vertTouchDrag: true
        },

        handleScale: {
            mouseWheel: true,
            pinch: true,
            axisPressedMouseMove: true
        }
    });

    candleSeries = marketChart.addCandlestickSeries({
        upColor: "#35d69a",
        downColor: "#ff6b75",
        borderUpColor: "#35d69a",
        borderDownColor: "#ff6b75",
        wickUpColor: "#35d69a",
        wickDownColor: "#ff6b75",
        priceLineVisible: true,
        lastValueVisible: true
    });

    marketChart.timeScale().subscribeVisibleLogicalRangeChange(handleVisibleRangeChange);

    if (window.ResizeObserver) {
        resizeObserver = new ResizeObserver(() => {
            if (!marketChart) return;
            marketChart.applyOptions({
                width: container.clientWidth,
                height: container.clientHeight
            });
        });
        resizeObserver.observe(container);
    }
}


// ==================================================
// LOAD SYMBOLS
// ==================================================

async function loadGoldSymbols() {
    const select = $("market-symbol");

    try {
        const response = await fetch(`${API_BASE}/api/market/symbols`, { cache: "no-store" });
        const data = await response.json();

        if (!response.ok) {
            throw new Error(getErrorMessage(data.detail, "Could not load symbols"));
        }

        const activeSymbols = (data.symbols || []).filter(
            item => item.symbol && item.state === "stable"
        );

        if (!activeSymbols.length) throw new Error("No active Gold feed was found");

        if (select) {
            select.replaceChildren();
            activeSymbols.forEach((item) => {
                const option = document.createElement("option");
                option.value = item.symbol;
                option.textContent = item.name || item.symbol;
                select.appendChild(option);
            });
        }

        selectedSymbol = select ? select.value : activeSymbols[0].symbol;
        await loadMarketHistory(true);
        await loadResearchAnalysis();
    } catch (error) {
        if (select) {
            select.replaceChildren();
            const option = document.createElement("option");
            option.textContent = "Gold feed unavailable";
            option.value = "";
            select.appendChild(option);
        }
        setMarketStatus("Feed unavailable");
        setChartMessage(error.message);
        addActivity("Market data error", error.message);
    }
}


// ==================================================
// LOAD INITIAL HISTORICAL CANDLES
// ==================================================

async function loadMarketHistory(connectStream = false) {
    if (!selectedSymbol) return;

    const requestId = ++historyRequestId;

    setMarketStatus("Loading history...");
    setChartMessage("Loading historical candles...");

    historicalLoading = false;
    hasMoreHistory = true;
    currentBars = [];
    oldestBarTime = null;

    try {
        const params = new URLSearchParams({
            symbol: selectedSymbol,
            resolution: selectedResolution,
            bars: "500"
        });

        const response = await fetch(
            `${API_BASE}/api/market/history?${params.toString()}`,
            { cache: "no-store" }
        );
        const data = await response.json();

        if (!response.ok) {
            throw new Error(getErrorMessage(data.detail, "Market history failed"));
        }

        if (requestId !== historyRequestId) return;

        if (!Array.isArray(data.bars) || data.bars.length === 0) {
            throw new Error("Pyth returned zero historical candles for this range");
        }

        if (!marketChart) initializeChart();

        currentBars = data.bars
            .filter(bar => Number.isFinite(Number(bar.time)))
            .slice()
            .sort((a, b) => a.time - b.time);

        candleSeries.setData(currentBars);
        oldestBarTime = currentBars[0].time;
        renderSmcLayers();

        // A short first page does not prove history has ended.
        // We keep trying older pages until the provider returns no older candles.
        hasMoreHistory = currentBars.length > 0;

        marketChart.timeScale().fitContent();

        const latest = currentBars[currentBars.length - 1];
        if ($("market-price")) $("market-price").textContent = Number(latest.close).toFixed(2);

        setMarketStatus("History loaded");
        setChartMessage("");

        if ($("market-updated")) {
            $("market-updated").textContent = `History: ${currentBars.length} candles`;
        }
        if ($("market-source")) {
            $("market-source").textContent = `Source: Pyth · ${data.symbol}`;
        }

        addActivity(
            "Historical chart loaded",
            `${data.count} candles returned · oldest ${new Date(oldestBarTime * 1000).toLocaleString()}`
        );

        if (connectStream) connectLiveStream();

        // If provider returned fewer bars than requested, show the exact count.
        if (data.count < 500) {
            setChartMessage(
                `Pyth returned ${data.count} candles for this request. Pan left to request older data.`
            );
        }
    } catch (error) {
        if (requestId !== historyRequestId) return;
        setMarketStatus("Data unavailable");
        setChartMessage(error.message);
        addActivity("Market chart error", error.message);
    }
}


// ==================================================
// LOAD OLDER HISTORICAL CANDLES
// ==================================================

async function loadOlderHistory() {
    if (
        historicalLoading ||
        !hasMoreHistory ||
        !oldestBarTime ||
        !selectedSymbol ||
        !candleSeries ||
        !marketChart
    ) return;

    historicalLoading = true;

    const previousRange = marketChart.timeScale().getVisibleLogicalRange();
    const oldLength = currentBars.length;
    const requestSymbol = selectedSymbol;
    const requestResolution = selectedResolution;
    const requestOldestTime = oldestBarTime;
    const requestId = historyRequestId;

    setChartMessage("Loading older candles...");

    try {
        const params = new URLSearchParams({
            symbol: requestSymbol,
            resolution: requestResolution,
            bars: "500",
            to: String(requestOldestTime - 1)
        });

        const response = await fetch(
            `${API_BASE}/api/market/history?${params.toString()}`,
            { cache: "no-store" }
        );
        const data = await response.json();

        if (!response.ok) {
            throw new Error(getErrorMessage(data.detail, "Older history request failed"));
        }

        if (
            requestId !== historyRequestId ||
            requestSymbol !== selectedSymbol ||
            requestResolution !== selectedResolution ||
            requestOldestTime !== oldestBarTime
        ) return;

        const olderBars = (data.bars || [])
            .filter(bar => Number(bar.time) < requestOldestTime)
            .sort((a, b) => a.time - b.time);

        if (!olderBars.length) {
            hasMoreHistory = false;
            setChartMessage(
                `No older candles returned by Pyth. Current oldest candle: ${new Date(oldestBarTime * 1000).toLocaleString()}`
            );
            return;
        }

        const merged = [...olderBars, ...currentBars];
        const unique = new Map();

        merged.forEach(bar => unique.set(Number(bar.time), bar));

        currentBars = Array.from(unique.values()).sort((a, b) => a.time - b.time);

        const added = currentBars.length - oldLength;
        if (added <= 0) {
            hasMoreHistory = false;
            setChartMessage("Pyth did not return any additional older candles.");
            return;
        }

        isRestoringViewport = true;
        candleSeries.setData(currentBars);
        oldestBarTime = currentBars[0].time;
        renderSmcLayers();

        if (previousRange) {
            marketChart.timeScale().setVisibleLogicalRange({
                from: previousRange.from + added,
                to: previousRange.to + added
            });
        }

        setChartMessage(
            `${added} older candles loaded · ${currentBars.length} total`
        );

        if ($("market-updated")) {
            $("market-updated").textContent = `${currentBars.length} candles loaded`;
        }

        requestAnimationFrame(() => {
            isRestoringViewport = false;
        });

        // Keep loading available; the next page will confirm the history boundary.
        hasMoreHistory = true;
    } catch (error) {
        lastHistoryError = error.message;
        setChartMessage(`Older history error: ${error.message}`);
        console.error("Older history error:", error);
    } finally {
        historicalLoading = false;
    }
}


function handleVisibleRangeChange(range) {
    if (!range || historicalLoading || !hasMoreHistory || isRestoringViewport) return;

    // Trigger pagination when the visible chart approaches its left edge.
    if (range.from < 25) {
        loadOlderHistory();
    }
}


// ==================================================
// LIVE WEBSOCKET
// ==================================================

function closeLiveStream() {
    if (reconnectTimer) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
    }

    if (liveSocket) {
        liveSocket.onclose = null;
        liveSocket.onerror = null;
        liveSocket.onmessage = null;
        liveSocket.close();
        liveSocket = null;
    }
}

function connectLiveStream() {
    if (!selectedSymbol) return;

    if (
        liveSocket &&
        (
            liveSocket.readyState === WebSocket.OPEN ||
            liveSocket.readyState === WebSocket.CONNECTING
        )
    ) return;

    closeLiveStream();

    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url =
        `${protocol}//${window.location.host}/ws/market` +
        `?symbol=${encodeURIComponent(selectedSymbol)}`;

    liveSocket = new WebSocket(url);
    setMarketStatus("Connecting live feed...");

    liveSocket.onopen = () => {
        setMarketStatus("Live socket open; waiting for Pyth stream");
        addActivity("Live stream connected", `${selectedSymbol} · Pyth WebSocket`);
    };

    liveSocket.onmessage = (event) => {
        let message;
        try {
            message = JSON.parse(event.data);
        } catch {
            return;
        }

        if (message.type === "connection") {
            if (message.status === "connected") setMarketStatus("Pyth endpoint connected");
            if (message.status === "reconnecting") setMarketStatus("Pyth reconnecting...");
            return;
        }

        if (message.type === "heartbeat") return;

        if (message.type === "error") {
            setMarketStatus("Stream error");
            setChartMessage(message.message || "Live stream error");
            return;
        }

        if (message.type === "price") updateLiveCandle(message);
    };

    liveSocket.onerror = () => setMarketStatus("Live connection issue");

    liveSocket.onclose = () => {
        setMarketStatus("Live feed disconnected");
        if (document.visibilityState !== "hidden") {
            reconnectTimer = setTimeout(connectLiveStream, 4000);
        }
    };
}


// ==================================================
// LIVE CANDLE UPDATE
// ==================================================

function updateLiveCandle(message) {
    if (!candleSeries || !currentBars.length || !marketChart) return;

    const mantissa = Number(message.price);
    const exponent = Number(message.exponent);

    if (!Number.isFinite(mantissa) || !Number.isFinite(exponent)) return;

    const price = mantissa * Math.pow(10, exponent);
    if (!Number.isFinite(price) || price <= 0) return;

    // Use stream timestamp for candle placement.
    // feedUpdateTimestamp is only a freshness field, not the candle clock.
    const timestampUs = Number(message.timestampUs);
    if (!Number.isFinite(timestampUs) || timestampUs <= 0) return;

    const timestampSeconds = Math.floor(timestampUs / 1000000);
    const secondsPerCandle = Number(selectedResolution) * 60;
    const candleTime = Math.floor(timestampSeconds / secondsPerCandle) * secondsPerCandle;

    const latest = currentBars[currentBars.length - 1];
    if (candleTime < latest.time) return;

    const visibleRange = marketChart.timeScale().getVisibleLogicalRange();
    const wasFollowingLive = !visibleRange || visibleRange.to >= currentBars.length - 2;

    let nextCandle;

    if (candleTime === latest.time) {
        nextCandle = {
            time: latest.time,
            open: latest.open,
            high: Math.max(latest.high, price),
            low: Math.min(latest.low, price),
            close: price
        };
        currentBars[currentBars.length - 1] = nextCandle;
    } else {
        nextCandle = {
            time: candleTime,
            open: latest.close,
            high: Math.max(latest.close, price),
            low: Math.min(latest.close, price),
            close: price
        };
        currentBars.push(nextCandle);

        // Move only when the user was already following the live edge.
        if (wasFollowingLive) {
            marketChart.timeScale().scrollToRealTime();
        }
    }

    candleSeries.update(nextCandle);

    lastLiveUpdateTime = Date.now();

    if ($("market-price")) $("market-price").textContent = price.toFixed(2);
    setMarketStatus("Live · Pyth");

    if ($("market-updated")) {
        $("market-updated").textContent =
            `Stream: ${new Date(timestampSeconds * 1000).toLocaleTimeString()}`;
    }
    if ($("last-updated")) {
        $("last-updated").textContent = new Date().toLocaleTimeString();
    }
}


// ==================================================
// PYTH STREAM DIAGNOSTICS PANEL
// ==================================================

function createDiagnosticsPanel() {
    if ($("pyth-diagnostics-panel")) return;

    const chart = $("market-chart");
    if (!chart || !chart.parentElement) return;

    const panel = document.createElement("section");
    panel.id = "pyth-diagnostics-panel";
    panel.innerHTML = `
        <div class="pyth-diag-header">
            <div>
                <strong>PYTH LIVE DIAGNOSTICS</strong>
                <small>WebSocket and historical data monitor</small>
            </div>
            <span id="pyth-diag-overall">Waiting...</span>
        </div>
        <div class="pyth-diag-grid">
            <div class="pyth-diag-card"><small>Connected endpoints</small><strong id="diag-active">0 / 3</strong></div>
            <div class="pyth-diag-card"><small>Messages / minute</small><strong id="diag-messages">0</strong></div>
            <div class="pyth-diag-card"><small>Price changes / minute</small><strong id="diag-changes">0</strong></div>
            <div class="pyth-diag-card"><small>Chart candles</small><strong id="diag-candles">0</strong></div>
        </div>
        <div id="pyth-diag-endpoints"></div>
        <div class="pyth-diag-history" id="pyth-diag-history"></div>
        <small class="pyth-diag-note">
            Counts are per endpoint. The same provider update may arrive through multiple redundant endpoints.
            Counters reset when the Railway process restarts.
        </small>
    `;

    const style = document.createElement("style");
    style.textContent = `
        #pyth-diagnostics-panel{margin-top:16px;padding:18px;background:#0b1422;border:1px solid #26364d;border-radius:12px;color:#dce6f5;font-family:inherit}
        .pyth-diag-header{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:16px}
        .pyth-diag-header strong{display:block;font-size:13px;letter-spacing:1px}
        .pyth-diag-header small,.pyth-diag-note{color:#8ea0b9;font-size:11px}
        #pyth-diag-overall{font-size:12px;color:#35d69a}
        .pyth-diag-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin-bottom:14px}
        .pyth-diag-card{padding:12px;background:#111e30;border:1px solid #26364d;border-radius:8px;min-width:0}
        .pyth-diag-card small{display:block;color:#8ea0b9;font-size:11px;margin-bottom:7px}
        .pyth-diag-card strong{font-size:17px;overflow-wrap:anywhere}
        .pyth-endpoint{padding:12px;margin-top:8px;border:1px solid #26364d;background:#111e30;border-radius:8px;font-size:12px}
        .pyth-endpoint-title{display:flex;justify-content:space-between;gap:10px;margin-bottom:8px}
        .pyth-endpoint-details{color:#aab7ca;line-height:1.8;overflow-wrap:anywhere}
        .pyth-diag-history{margin-top:12px;color:#aab7ca;font-size:12px;line-height:1.7}
        .pyth-diag-note{display:block;margin-top:12px;line-height:1.5}
        @media(max-width:700px){.pyth-diag-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
    `;

    document.head.appendChild(style);
    chart.parentElement.insertAdjacentElement("afterend", panel);
}

function formatDiagnosticTime(timestamp) {
    if (!timestamp) return "Never";
    return new Date(timestamp * 1000).toLocaleTimeString();
}

function renderPythDiagnostics(data) {
    const endpoints = data.endpoints || [];
    const active = endpoints.filter(item => item.status === "connected").length;
    const messages = endpoints.reduce((sum, item) => sum + (item.messages_per_minute || 0), 0);
    const changes = endpoints.reduce((sum, item) => sum + (item.price_changes_per_minute || 0), 0);

    if ($("diag-active")) $("diag-active").textContent = `${active} / ${endpoints.length}`;
    if ($("diag-messages")) $("diag-messages").textContent = messages;
    if ($("diag-changes")) $("diag-changes").textContent = changes;
    if ($("diag-candles")) $("diag-candles").textContent = currentBars.length;

    if ($("pyth-diag-overall")) {
        $("pyth-diag-overall").textContent =
            active ? `${active} endpoint(s) connected` : "No active endpoint";
    }

    const container = $("pyth-diag-endpoints");
    if (container) {
        container.replaceChildren();

        endpoints.forEach((item, index) => {
            const card = document.createElement("div");
            card.className = "pyth-endpoint";

            const title = document.createElement("div");
            title.className = "pyth-endpoint-title";

            const name = document.createElement("strong");
            name.textContent = `Endpoint ${index + 1}`;

            const status = document.createElement("span");
            status.textContent = `${item.status} · ${item.subscription_status}`;
            status.style.color =
                item.status === "connected" && item.subscription_status === "streaming"
                    ? "#35d69a" : "#ffbd69";

            title.append(name, status);

            const details = document.createElement("div");
            details.className = "pyth-endpoint-details";

            details.textContent = [
                `Messages/min: ${item.messages_per_minute ?? 0}`,
                `Price changes/min: ${item.price_changes_per_minute ?? 0}`,
                `Total messages: ${item.messages_received_total ?? 0}`,
                `Total price changes: ${item.price_changes_total ?? 0}`,
                `Last message: ${formatDiagnosticTime(item.last_message_at)}`,
                `Last price change: ${formatDiagnosticTime(item.last_price_change_at)}`,
                `Message age: ${item.message_age_seconds == null ? "Never" : `${item.message_age_seconds}s`}`,
                `Feed age estimate: ${item.feed_age_seconds_estimate == null ? "N/A" : `${item.feed_age_seconds_estimate}s`}`,
                `Last error: ${item.last_error || "None"}`
            ].join(" | ");

            card.append(title, details);
            container.appendChild(card);
        });
    }

    if ($("pyth-diag-history")) {
        $("pyth-diag-history").textContent =
            `History: ${currentBars.length} candles · oldest candle: ${
                oldestBarTime
                    ? new Date(oldestBarTime * 1000).toLocaleString()
                    : "not loaded"
            } · ${hasMoreHistory ? "older-page requests enabled" : "history boundary reached"}` +
            (lastHistoryError ? ` · last error: ${lastHistoryError}` : "");
    }
}

async function refreshPythDiagnostics() {
    try {
        const response = await fetch(
            `${API_BASE}/api/pyth/stream-diagnostics`,
            { cache: "no-store" }
        );
        if (!response.ok) throw new Error("Diagnostics endpoint unavailable");
        renderPythDiagnostics(await response.json());
    } catch (error) {
        if ($("pyth-diag-overall")) {
            $("pyth-diag-overall").textContent = "Diagnostics unavailable";
        }
    }
}

function startPythDiagnostics() {
    createDiagnosticsPanel();
    refreshPythDiagnostics();

    if (diagnosticsTimer) clearInterval(diagnosticsTimer);
    diagnosticsTimer = setInterval(refreshPythDiagnostics, 2000);
}


// ==================================================
// EDUCATIONAL MARKET RESEARCH
// ==================================================

let researchRequestId = 0;
let researchHistory = [];

function researchElement(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined && text !== null) element.textContent = String(text);
    return element;
}

function addResearchMetric(container, label, value, detail = "") {
    const card = researchElement("div", "research-metric");
    card.appendChild(researchElement("small", "", label));
    card.appendChild(researchElement("strong", "", value ?? "N/A"));
    if (detail) card.appendChild(researchElement("span", "", detail));
    container.appendChild(card);
}

function renderResearchHistory() {
    const container = $("research-history");
    if (!container) return;

    container.replaceChildren();
    if ($("research-history-count")) {
        $("research-history-count").textContent = researchHistory.length;
    }

    if (!researchHistory.length) {
        container.appendChild(
            researchElement("p", "research-empty", "এখনো কোনো analysis snapshot নেই।")
        );
        return;
    }

    researchHistory.forEach((item) => {
        const row = researchElement("div", "research-history-item");
        const info = researchElement("div");
        info.appendChild(researchElement("strong", "", item.symbol));
        info.appendChild(
            researchElement("span", "", `${item.available}/5 timeframe পাওয়া গেছে`)
        );
        row.appendChild(info);
        row.appendChild(
            researchElement("time", "", new Date(item.time).toLocaleTimeString())
        );
        container.appendChild(row);
    });
}

function renderResearchAnalysis(data) {
    const container = $("research-timeframes");
    if (!container) return;

    container.replaceChildren();

    (data.timeframes || []).forEach((timeframe) => {
        const card = researchElement("article", "research-timeframe-card");
        const head = researchElement("div", "research-timeframe-head");
        const heading = researchElement("div");
        heading.appendChild(researchElement("h3", "", timeframe.label));
        heading.appendChild(
            researchElement(
                "div",
                "research-snapshot-time",
                timeframe.available
                    ? `${timeframe.bar_count} historical candles`
                    : "ডেটা পাওয়া যায়নি"
            )
        );
        head.appendChild(heading);
        head.appendChild(
            researchElement(
                "span",
                "",
                timeframe.available ? "DATA READY" : "UNAVAILABLE"
            )
        );
        card.appendChild(head);

        if (!timeframe.available || !timeframe.indicators) {
            card.appendChild(
                researchElement(
                    "p",
                    "research-error",
                    timeframe.error || "এই timeframe-এর analysis তৈরি করা যায়নি।"
                )
            );
            container.appendChild(card);
            return;
        }

        const values = timeframe.indicators;
        const metrics = researchElement("div", "research-metrics-grid");

        addResearchMetric(
            metrics,
            "LATEST CLOSE",
            Number(values.close).toFixed(2),
            "সর্বশেষ সম্পন্ন/প্রাপ্ত candle-এর close"
        );
        addResearchMetric(
            metrics,
            "RSI (14)",
            values.rsi14 === null ? "N/A" : values.rsi14,
            values.rsi_label
        );
        addResearchMetric(
            metrics,
            "EMA 20",
            values.ema20 === null ? "N/A" : Number(values.ema20).toFixed(3),
            "২০-period weighted average"
        );
        addResearchMetric(
            metrics,
            "EMA 50",
            values.ema50 === null ? "N/A" : Number(values.ema50).toFixed(3),
            "৫০-period weighted average"
        );
        addResearchMetric(
            metrics,
            "MACD (12, 26, 9)",
            values.macd ? Number(values.macd.line).toFixed(5) : "N/A",
            values.macd ? values.macd.description : "পর্যাপ্ত candle নেই"
        );
        addResearchMetric(
            metrics,
            "BOLLINGER POSITION",
            values.bollinger ? values.bollinger.position : "N/A",
            values.bollinger
                ? `Upper ${values.bollinger.upper.toFixed(2)} · Middle ${values.bollinger.middle.toFixed(2)} · Lower ${values.bollinger.lower.toFixed(2)}`
                : "২০-period band"
        );
        addResearchMetric(
            metrics,
            "ATR (14)",
            values.atr14 === null ? "N/A" : Number(values.atr14).toFixed(3),
            values.volatility_description
        );
        addResearchMetric(
            metrics,
            "CANDLE BODY",
            `${values.candle_body_percent}%`,
            "সর্বশেষ candle-এর body / high-low range"
        );

        card.appendChild(metrics);

        const observations = researchElement("ul", "research-observations");
        (values.observations || []).forEach((observation) => {
            observations.appendChild(researchElement("li", "", observation));
        });
        card.appendChild(observations);
        container.appendChild(card);
    });

    const generatedAt = data.generated_at
        ? new Date(data.generated_at * 1000).toLocaleString()
        : new Date().toLocaleString();

    if ($("research-status")) {
        $("research-status").textContent =
            `${data.available_timeframes || 0}/5 timeframe · ${generatedAt}`;
    }

    researchHistory.unshift({
        symbol: data.symbol || selectedSymbol,
        available: data.available_timeframes || 0,
        time: Date.now(),
    });
    researchHistory = researchHistory.slice(0, 8);
    renderResearchHistory();
}

async function loadResearchAnalysis() {
    if (!selectedSymbol) return;

    const requestId = ++researchRequestId;
    const button = $("research-refresh");
    if (button) {
        button.disabled = true;
        button.textContent = "Analyzing data...";
    }
    if ($("research-status")) $("research-status").textContent = "Pyth history সংগ্রহ করা হচ্ছে...";

    try {
        const params = new URLSearchParams({ symbol: selectedSymbol });
        const response = await fetch(
            `${API_BASE}/api/market/analysis?${params.toString()}`,
            { cache: "no-store" }
        );
        const data = await response.json();

        if (!response.ok) {
            throw new Error(getErrorMessage(data.detail, "Research analysis unavailable"));
        }
        if (requestId !== researchRequestId) return;

        renderResearchAnalysis(data);
        addActivity(
            "Research snapshot updated",
            `${data.available_timeframes || 0}/5 timeframe · ${selectedSymbol}`
        );
    } catch (error) {
        if (requestId !== researchRequestId) return;
        if ($("research-status")) $("research-status").textContent = "Analysis unavailable";
        const container = $("research-timeframes");
        if (container) {
            container.replaceChildren(
                researchElement("p", "research-error", error.message)
            );
        }
    } finally {
        if (requestId === researchRequestId && button) {
            button.disabled = false;
            button.textContent = "↻ Refresh analysis";
        }
    }
}

function setupResearchControls() {
    const button = $("research-refresh");
    if (button) {
        button.addEventListener("click", loadResearchAnalysis);
    }
    renderResearchHistory();
}


// ==================================================
// MARKET CONTROLS
// ==================================================

function setupMarketControls() {
    const symbolSelect = $("market-symbol");

    if (symbolSelect) {
        symbolSelect.addEventListener("change", async (event) => {
            selectedSymbol = event.target.value;
            closeLiveStream();
            await loadMarketHistory(true);
            await loadResearchAnalysis();
        });
    }

    document.querySelectorAll(".timeframe-btn").forEach((button) => {
        button.addEventListener("click", async () => {
            const nextResolution = button.dataset.resolution;
            if (!nextResolution || nextResolution === selectedResolution) return;

            document.querySelectorAll(".timeframe-btn").forEach(item => item.classList.remove("active"));
            button.classList.add("active");

            selectedResolution = nextResolution;
            await loadMarketHistory(false);
        });
    });
}


// ==================================================
// DASHBOARD REFRESH
// ==================================================

async function refreshDashboard() {
    await Promise.all([checkHealth(), loadDatabaseSummary()]);

    if ($("last-updated")) {
        $("last-updated").textContent = new Date().toLocaleTimeString();
    }
}

function startDashboardRefresh() {
    if (marketRefreshTimer) clearInterval(marketRefreshTimer);
    marketRefreshTimer = setInterval(refreshDashboard, 30000);
}


// ==================================================
// PAGE VISIBILITY
// ==================================================

document.addEventListener("visibilitychange", () => {
    if (
        document.visibilityState === "visible" &&
        (!liveSocket || liveSocket.readyState === WebSocket.CLOSED)
    ) {
        connectLiveStream();
    }
});


// ==================================================
// INITIALIZATION
// ==================================================

async function initializeDashboard() {
    updateClock();
    setInterval(updateClock, 1000);

    setupMarketControls();
    setupResearchControls();

    // Do not make the chart wait for status panels.
    checkHealth();
    loadDatabaseSummary();
    await loadGoldSymbols();

    if ($("last-updated")) {
        $("last-updated").textContent = new Date().toLocaleTimeString();
    }

    const refreshButton = $("refresh-button");
    if (refreshButton) {
        refreshButton.addEventListener("click", refreshDashboard);
    }

    startDashboardRefresh();
    startPythDiagnostics();
}

document.addEventListener("DOMContentLoaded", initializeDashboard);


// ==================================================
// GEMINI AI RESEARCH CARD (AI Research Center)
// ==================================================

const AI_BASE = (typeof API_BASE === "string") ? API_BASE : "";

function geminiEl(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined && text !== null) el.textContent = text;
    return el;
}

async function loadGeminiResearch() {
    const body = document.getElementById("ai-gemini-body");
    const meta = document.getElementById("ai-gemini-meta");
    if (!body) return;

    try {
        const [statusRes, researchRes] = await Promise.all([
            fetch(`${AI_BASE}/api/ai/status`),
            fetch(`${AI_BASE}/api/ai/research/latest`),
        ]);
        if (!statusRes.ok || !researchRes.ok) throw new Error("AI API unavailable");

        const status = await statusRes.json();
        const { research } = await researchRes.json();

        if (meta) {
            meta.textContent =
                `Gemini: ${status.gemini_configured ? `on (${status.model})` : "no API key"}`
                + ` · auto: ${status.auto ? `every ${status.interval_minutes} min` : "off"}`
                + (status.market_closed ? " · market closed" : "");
        }

        body.replaceChildren();
        if (!research) {
            body.appendChild(geminiEl("p", "research-empty", "এখনো কোনো AI রিসার্চ নেই। 'Run Gemini AI' চাপুন।"));
            return;
        }

        const colors = { BUY: "#22c55e", SELL: "#ef4444", NEUTRAL: "#8a96b0" };
        const head = geminiEl("p", "", "");
        const badge = geminiEl("strong", "", research.bias || "NEUTRAL");
        badge.style.color = colors[research.bias] || colors.NEUTRAL;
        head.appendChild(badge);
        head.appendChild(document.createTextNode(
            ` · ${research.confidence ?? 0}% · ${research.model} · ${new Date(research.created_at * 1000).toLocaleString()}`
        ));
        body.appendChild(head);
        body.appendChild(geminiEl("p", "", research.summary || ""));
        if (research.risk_note) {
            body.appendChild(geminiEl("p", "research-empty", `⚠ ${research.risk_note}`));
        }
    } catch (error) {
        body.replaceChildren(geminiEl("p", "research-error", error.message));
    }
}

async function adminPost(url) {
  // asks for ADMIN_KEY once; shares the saved key with /admin
  let key = "";
  try { key = localStorage.getItem("gi-admin-key") || ""; } catch (e) {}
  if (!key) key = window.prompt("অ্যাডমিন কী (ADMIN_KEY) দিন") || "";
  const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ admin_key: key }) });
  try {
    if (r.status === 403) localStorage.removeItem("gi-admin-key");
    else if (r.ok) localStorage.setItem("gi-admin-key", key);
  } catch (e) {}
  if (r.status === 403) throw new Error("অ্যাডমিন কী ভুল");
  if (!r.ok) throw new Error("HTTP " + r.status);
  return r.json();
}

async function runGeminiResearch() {
    const button = document.getElementById("ai-gemini-run");
    const meta = document.getElementById("ai-gemini-meta");
    if (button) { button.disabled = true; button.textContent = "Running..."; }

    let message = "";
    try {
        const result = await adminPost(`${AI_BASE}/api/ai/run`);
        if (result.status === "cooldown") message = `wait ${result.wait_seconds}s`;
        else if (result.status === "busy") message = "previous run in progress";
        else if (result.status === "market_closed") message = "market closed, no new signal";
        else message = result.gemini_error ? result.gemini_error : "done";
    } catch (error) {
        message = `failed: ${error.message}`;
    }

    await loadGeminiResearch();
    if (meta && message) meta.textContent += ` · ${message}`;
    if (button) { button.disabled = false; button.textContent = "▶ Run Gemini AI"; }
}

function setupGeminiResearch() {
    const button = document.getElementById("ai-gemini-run");
    if (button) button.addEventListener("click", runGeminiResearch);
    loadGeminiResearch();
    setInterval(loadGeminiResearch, 60000);
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", setupGeminiResearch);
} else {
    setupGeminiResearch();
}


// ==================================================
// PAPER TRADES ON THE MAIN CHART
// ==================================================

let paperSeries = [];
let paperPriceLines = [];
let paperOverlayEnabled = true;

function clearPaperOverlay() {
    paperSeries.forEach((item) => {
        try { marketChart.removeSeries(item); } catch (error) { /* already removed */ }
    });
    paperPriceLines.forEach((line) => {
        try { candleSeries.removePriceLine(line); } catch (error) { /* already removed */ }
    });
    paperSeries = [];
    paperPriceLines = [];
    paperMarkers = [];
    applyChartMarkers();
}

async function refreshPaperOverlay() {
    if (!candleSeries || !marketChart) return;
    if (!paperOverlayEnabled) { clearPaperOverlay(); return; }

    try {
        const response = await fetch(`${AI_BASE}/api/ai/signals?limit=12`, { cache: "no-store" });
        if (!response.ok) return;
        const { signals } = await response.json();

        clearPaperOverlay();

        const step = Number(selectedResolution) * 60;
        const align = (time) => time - (time % step);
        const lastBar = currentBars.length ? currentBars[currentBars.length - 1].time : null;
        const markers = [];

        signals.forEach((signal) => {
            const isBuy = signal.direction === "BUY";
            const isOpen = signal.status === "OPEN";
            const startTime = align(signal.created_at);
            let endTime = isOpen ? lastBar : align(signal.closed_at || signal.created_at);
            if (endTime === null || endTime <= startTime) endTime = startTime + step;

            const levels = [
                [signal.entry, "#f5b942", "ENTRY"],
                [signal.stop_loss, "#ef4444", "SL"],
                [signal.take_profit, "#22c55e", "TP"],
            ];

            levels.forEach(([price, color, label]) => {
                const line = marketChart.addLineSeries({
                    color,
                    lineWidth: 1,
                    lineStyle: 2,
                    priceLineVisible: false,
                    lastValueVisible: false,
                    crosshairMarkerVisible: false,
                });
                line.setData([
                    { time: startTime, value: Number(price) },
                    { time: endTime, value: Number(price) },
                ]);
                paperSeries.push(line);

                if (isOpen) {
                    paperPriceLines.push(candleSeries.createPriceLine({
                        price: Number(price),
                        color,
                        lineVisible: false,
                        axisLabelVisible: true,
                        title: `${signal.strategy} ${label}`,
                    }));
                }
            });

            markers.push({
                time: startTime,
                position: isBuy ? "belowBar" : "aboveBar",
                color: isBuy ? "#22c55e" : "#ef4444",
                shape: isBuy ? "arrowUp" : "arrowDown",
                text: `${signal.direction} ${signal.strategy}`,
            });

            if (!isOpen) {
                const won = signal.status === "WIN";
                const lost = signal.status === "LOSS";
                markers.push({
                    time: endTime,
                    position: "inBar",
                    color: won ? "#22c55e" : lost ? "#ef4444" : "#8a96b0",
                    shape: "circle",
                    text: signal.status,
                });
            }
        });

        markers.sort((a, b) => a.time - b.time);
        paperMarkers = markers;
        applyChartMarkers();
    } catch (error) {
        console.warn("Paper overlay unavailable:", error);
    }
}

function setupPaperOverlay() {
    document.querySelectorAll(".timeframe-btn").forEach((button) => {
        button.addEventListener("click", () => setTimeout(refreshPaperOverlay, 2500));
    });
    setTimeout(refreshPaperOverlay, 4000);
    setInterval(refreshPaperOverlay, 20000);
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", setupPaperOverlay);
} else {
    setupPaperOverlay();
}


// ==================================================
// SMC ZONES ON THE MAIN CHART
// ==================================================

let smcSeries = [];
let smcMarkers = [];
let paperMarkers = [];
let btMarkers = [];
let paMarkers = [];
let smcOverlayEnabled = true;

function applyChartMarkers() {
    if (!candleSeries) return;
    const all = paperMarkers.concat(smcMarkers, btMarkers, paMarkers).sort((a, b) => a.time - b.time);
    try { candleSeries.setMarkers(all); } catch (error) { /* ignore marker errors */ }
}

function clearSmcOverlay() {
    smcSeries.forEach((item) => {
        try { marketChart.removeSeries(item); } catch (error) { /* already removed */ }
    });
    smcSeries = [];
    smcMarkers = [];
    applyChartMarkers();
}

async function refreshSmcOverlay() {
    if (!candleSeries || !marketChart) return;
    try {
        const response = await fetch(`${AI_BASE}/api/ai/smc/zones`, { cache: "no-store" });
        if (!response.ok) return;
        lastSmcData = await response.json();
        renderSmcLayers();
    } catch (error) {
        console.warn("SMC overlay unavailable:", error);
    }
}

function setupSmcOverlay() {
    document.querySelectorAll(".timeframe-btn").forEach((button) => {
        button.addEventListener("click", () => setTimeout(refreshSmcOverlay, 2800));
    });
    // Draw the zones as soon as the candles are on the chart.
    const waitForChart = setInterval(() => {
        if (!candleSeries || !currentBars.length) return;
        clearInterval(waitForChart);
        refreshSmcOverlay();
    }, 300);
    setInterval(refreshSmcOverlay, 60000);
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", setupSmcOverlay);
} else {
    setupSmcOverlay();
}


// ==================================================
// CHART LAYERS: toggle buttons + coloured zone boxes (SMC / ICT / FVG / OB / SD)
// ==================================================

const CHART_LAYER_KEY = "gold_chart_layers";
const CHART_LAYERS = [
    { key: "signals", label: "Signals", color: "#f5b942" },
    { key: "smc", label: "SMC", color: "#22c55e" },
    { key: "ict", label: "ICT", color: "#8b5cf6" },
    { key: "fvg", label: "FVG", color: "#38bdf8" },
    { key: "ob", label: "OB", color: "#ef4444" },
    { key: "sd", label: "SD", color: "#e879f9" },
];
let chartLayers = { signals: true, smc: true, ict: true, fvg: true, ob: true, sd: true };
try {
    Object.assign(chartLayers, JSON.parse(localStorage.getItem(CHART_LAYER_KEY) || "{}"));
} catch (error) { /* storage unavailable */ }

let lastSmcData = null;
let zonePrimitive = null;

const ZONE_FAMILY = { OB: "ob", BRK: "ob", FVG: "fvg", IFVG: "fvg", SD: "sd" };
const ZONE_NAME = { OB: "OB", FVG: "FVG", SD: "S/D", BRK: "Breaker", IFVG: "IFVG", OTE: "OTE" };
const ZONE_COLORS = {
    "SMC:OB": { bull: "#22c55e", bear: "#ef4444" },
    "SMC:FVG": { bull: "#38bdf8", bear: "#f97316" },
    "SMC:SD": { bull: "#a3e635", bear: "#e879f9" },
    "ICT:BRK": { bull: "#8b5cf6", bear: "#f59e0b" },
    "ICT:IFVG": { bull: "#14b8a6", bear: "#ec4899" },
    "ICT:OTE": { bull: "#facc15", bear: "#facc15" },
};

function layerOn(key) {
    return chartLayers[key] !== false;
}

function zoneVisible(zone) {
    const strategy = String(zone.strategy || "SMC").toLowerCase();
    if (!layerOn(strategy)) return false;
    const family = ZONE_FAMILY[zone.kind];
    return family ? layerOn(family) : true;
}

function zoneColor(zone) {
    const look = ZONE_COLORS[`${zone.strategy || "SMC"}:${zone.kind}`] || ZONE_COLORS["SMC:OB"];
    return zone.direction === "bull" ? look.bull : look.bear;
}

function zoneLabel(zone) {
    const arrow = zone.direction === "bull" ? "▲" : "▼";
    return `${zone.strategy || "SMC"} · ${ZONE_NAME[zone.kind] || zone.kind} ${arrow}`;
}

function hexToRgba(hex, alpha) {
    const value = hex.replace("#", "");
    const r = parseInt(value.slice(0, 2), 16);
    const g = parseInt(value.slice(2, 4), 16);
    const b = parseInt(value.slice(4, 6), 16);
    return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

class ZoneBoxesRenderer {
    constructor(source) { this._source = source; }

    draw(target) {
        const source = this._source;
        if (!source._chart || !source._series || !source._zones.length) return;
        target.useMediaCoordinateSpace((scope) => {
            const ctx = scope.context;
            const width = scope.mediaSize.width;
            const height = scope.mediaSize.height;
            const timeScale = source._chart.timeScale();
            const firstTime = currentBars.length ? currentBars[0].time : 0;

            ctx.save();
            ctx.beginPath();
            ctx.rect(0, 0, width, height);
            ctx.clip();
            ctx.font = "bold 11px sans-serif";
            ctx.textBaseline = "top";

            source._zones.forEach((zone) => {
                const y1 = source._series.priceToCoordinate(zone.top);
                const y2 = source._series.priceToCoordinate(zone.bottom);
                if (y1 === null || y2 === null) return;
                let x1 = timeScale.timeToCoordinate(zone.start);
                if (x1 === null) {
                    if (zone.start < firstTime) x1 = 0;
                    else return;
                }
                const left = Math.max(0, x1);
                const top = Math.min(y1, y2);
                const boxHeight = Math.max(2, Math.abs(y2 - y1));
                const boxWidth = width - left;
                if (boxWidth <= 0) return;

                ctx.fillStyle = hexToRgba(zone.color, 0.18);
                ctx.fillRect(left, top, boxWidth, boxHeight);
                ctx.strokeStyle = hexToRgba(zone.color, 0.85);
                ctx.lineWidth = 1;
                ctx.strokeRect(left + 0.5, top + 0.5, boxWidth - 1, boxHeight - 1);

                ctx.fillStyle = zone.color;
                const labelY = boxHeight >= 16 ? top + 3 : top - 13;
                ctx.fillText(zone.label, left + 6, labelY);
            });
            ctx.restore();
        });
    }
}

class ZoneBoxesPaneView {
    constructor(source) { this._renderer = new ZoneBoxesRenderer(source); }
    zOrder() { return "bottom"; }
    renderer() { return this._renderer; }
}

class ZoneBoxesPrimitive {
    constructor() {
        this._zones = [];
        this._chart = null;
        this._series = null;
        this._requestUpdate = null;
        this._views = [new ZoneBoxesPaneView(this)];
    }
    attached({ chart, series, requestUpdate }) {
        this._chart = chart;
        this._series = series;
        this._requestUpdate = requestUpdate;
    }
    detached() {
        this._chart = null;
        this._series = null;
        this._requestUpdate = null;
    }
    setZones(zones) {
        this._zones = zones;
        if (this._requestUpdate) this._requestUpdate();
    }
    updateAllViews() {}
    paneViews() { return this._views; }
}

function ensureZonePrimitive() {
    if (!candleSeries || typeof candleSeries.attachPrimitive !== "function") return null;
    if (!zonePrimitive || zonePrimitive._series !== candleSeries) {
        zonePrimitive = new ZoneBoxesPrimitive();
        candleSeries.attachPrimitive(zonePrimitive);
    }
    return zonePrimitive;
}

function renderSmcLayers() {
    if (!candleSeries || !marketChart) return;
    const primitive = ensureZonePrimitive();
    smcMarkers = [];
    const data = lastSmcData;
    if (!data || !currentBars.length) {
        if (primitive) primitive.setZones([]);
        applyChartMarkers();
        return;
    }

    const step = Number(selectedResolution) * 60;
    const align = (time) => time - (time % step);

    if (primitive) {
        primitive.setZones(
            (data.zones || []).filter(zoneVisible).map((zone) => ({
                ...zone,
                start: align(zone.time),
                color: zoneColor(zone),
                label: zoneLabel(zone),
            }))
        );
    }

    if (layerOn("smc")) {
        (data.events || []).forEach((event) => {
            smcMarkers.push({
                time: align(event.time),
                position: event.direction === 1 ? "belowBar" : "aboveBar",
                color: event.direction === 1 ? "#38bdf8" : "#f97316",
                shape: "square",
                text: `${event.kind} ${event.direction === 1 ? "▲" : "▼"}`,
            });
        });
        (data.sweeps || []).forEach((sweep) => {
            smcMarkers.push({
                time: align(sweep.time),
                position: sweep.direction === 1 ? "belowBar" : "aboveBar",
                color: "#facc15",
                shape: "circle",
                text: "SWEEP",
            });
        });
    }
    applyChartMarkers();
}

function styleLayerButton(button, layer) {
    const on = layerOn(layer.key);
    button.textContent = `${on ? "●" : "○"} ${layer.label}`;
    button.style.background = on ? hexToRgba(layer.color, 0.22) : "transparent";
    button.style.borderColor = on ? layer.color : "#3b4252";
    button.style.color = on ? "#ffffff" : "#8b93a7";
    button.style.opacity = on ? "1" : "0.75";
}

function setupChartLayerBar() {
    const container = document.getElementById("market-chart");
    if (!container || !container.parentElement || document.getElementById("chart-layer-bar")) return;

    paperOverlayEnabled = layerOn("signals");

    const bar = document.createElement("div");
    bar.id = "chart-layer-bar";
    bar.style.cssText = "display:flex;flex-wrap:wrap;gap:6px;margin:0 0 8px;";

    CHART_LAYERS.forEach((layer) => {
        const button = document.createElement("button");
        button.type = "button";
        button.dataset.layer = layer.key;
        button.style.cssText = "border:1px solid;border-radius:999px;padding:5px 12px;font-size:12px;font-weight:600;cursor:pointer;";
        styleLayerButton(button, layer);
        button.addEventListener("click", () => {
            chartLayers[layer.key] = !layerOn(layer.key);
            try { localStorage.setItem(CHART_LAYER_KEY, JSON.stringify(chartLayers)); } catch (error) { /* ignore */ }
            styleLayerButton(button, layer);
            if (layer.key === "signals") {
                paperOverlayEnabled = layerOn("signals");
                refreshPaperOverlay();
            } else {
                renderSmcLayers();
            }
        });
        bar.appendChild(button);
    });
    container.parentElement.insertBefore(bar, container);
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", setupChartLayerBar);
} else {
    setupChartLayerBar();
}


// ==================================================
// PAPER TRADING MONITOR (live P/L under the chart)
// ==================================================

let paperMonitorData = null;

function paperMarketPrice() {
    if (typeof currentBars === "undefined" || !currentBars.length) return null;
    const price = Number(currentBars[currentBars.length - 1].close);
    return Number.isFinite(price) ? price : null;
}

function paperMoney(value) {
    const number = Number(value) || 0;
    return `${number >= 0 ? "+" : "-"}$${Math.abs(number).toFixed(2)}`;
}

function paperColor(value) {
    return Number(value) > 0 ? "#22c55e" : Number(value) < 0 ? "#ef4444" : "#8a96b0";
}

function paperCell(text, color, bold) {
    const cell = document.createElement("td");
    cell.textContent = text;
    cell.style.cssText = "padding:7px 6px;border-bottom:1px solid rgba(138,150,176,.2);white-space:nowrap";
    if (color) cell.style.color = color;
    if (bold) cell.style.fontWeight = "700";
    return cell;
}

function paperHeaderRow(labels) {
    const row = document.createElement("tr");
    labels.forEach((label) => {
        const cell = document.createElement("th");
        cell.textContent = label;
        cell.style.cssText = "text-align:left;padding:7px 6px;color:#8a96b0;font-weight:600;white-space:nowrap";
        row.appendChild(cell);
    });
    return row;
}

function paperTile(label, value, color) {
    const tile = document.createElement("div");
    const small = document.createElement("div");
    small.textContent = label;
    small.style.cssText = "font-size:12px;color:#8a96b0";
    const big = document.createElement("div");
    big.textContent = value;
    big.style.cssText = "font-size:20px;font-weight:800";
    if (color) big.style.color = color;
    tile.appendChild(small);
    tile.appendChild(big);
    return tile;
}

function renderPaperMonitor() {
    const summary = document.getElementById("paper-monitor-summary");
    const table = document.getElementById("paper-monitor-table");
    const sub = document.getElementById("paper-monitor-sub");
    if (!summary || !table || !paperMonitorData) return;

    const data = paperMonitorData;
    const price = paperMarketPrice();
    let floating = 0;

    const openRows = data.open_trades.map((trade) => {
        const direction = trade.direction === "BUY" ? 1 : -1;
        const pnl = price === null ? null : (price - trade.entry) * direction * trade.units;
        if (pnl !== null) floating += pnl;
        return { trade, pnl };
    });

    sub.textContent = `Virtual balance $${Number(data.start_balance).toFixed(0)} · risk ${data.risk_pct}% per trade · not real money`
        + (price === null ? "" : ` · price ${price.toFixed(2)}`);

    summary.replaceChildren(
        paperTile("Floating P/L (open)", price === null ? "--" : paperMoney(floating), paperColor(floating)),
        paperTile("Realized P/L (closed)", paperMoney(data.net_pnl), paperColor(data.net_pnl)),
        paperTile("Equity", `$${(Number(data.equity) + floating).toFixed(2)}`),
        paperTile("Open / Closed", `${data.open_count} / ${data.closed_count}`),
        paperTile("Win rate", data.win_rate === null ? "-" : `${data.win_rate}%`)
    );

    table.replaceChildren();

    if (!openRows.length && !data.recent_closed.length) {
        const row = document.createElement("tr");
        const cell = paperCell("এখনো কোনো পেপার ট্রেড নেই। সিগন্যাল তৈরি হলে এখানে দেখাবে।", "#8a96b0");
        row.appendChild(cell);
        table.appendChild(row);
        return;
    }

    if (openRows.length) {
        table.appendChild(paperHeaderRow(["চলমান", "Strategy", "Entry", "SL", "TP", "Now", "P/L ($)", "R"]));
        openRows.forEach(({ trade, pnl }) => {
            const row = document.createElement("tr");
            const isBuy = trade.direction === "BUY";
            row.appendChild(paperCell(trade.direction, isBuy ? "#22c55e" : "#ef4444", true));
            row.appendChild(paperCell(trade.strategy));
            row.appendChild(paperCell(Number(trade.entry).toFixed(2)));
            row.appendChild(paperCell(Number(trade.stop_loss).toFixed(2), "#ef4444"));
            row.appendChild(paperCell(Number(trade.take_profit).toFixed(2), "#22c55e"));
            row.appendChild(paperCell(price === null ? "--" : price.toFixed(2)));
            row.appendChild(paperCell(pnl === null ? "--" : paperMoney(pnl), paperColor(pnl), true));
            row.appendChild(paperCell(pnl === null ? "--" : `${(pnl / trade.risk_amount).toFixed(2)}R`, paperColor(pnl)));
            table.appendChild(row);
        });
    }

    if (data.recent_closed.length) {
        table.appendChild(paperHeaderRow(["বন্ধ", "Strategy", "Result", "P/L ($)", "Closed", "", "", ""]));
        data.recent_closed.forEach((trade) => {
            const row = document.createElement("tr");
            row.appendChild(paperCell(trade.direction, trade.direction === "BUY" ? "#22c55e" : "#ef4444", true));
            row.appendChild(paperCell(trade.strategy));
            row.appendChild(paperCell(trade.status, paperColor(trade.pnl)));
            row.appendChild(paperCell(paperMoney(trade.pnl), paperColor(trade.pnl), true));
            row.appendChild(paperCell(new Date(trade.closed_at * 1000).toLocaleString()));
            table.appendChild(row);
        });
    }
}

async function loadPaperMonitor() {
    try {
        const response = await fetch(`${AI_BASE}/api/ai/paper`, { cache: "no-store" });
        if (!response.ok) return;
        paperMonitorData = await response.json();
        renderPaperMonitor();
    } catch (error) {
        console.warn("Paper monitor unavailable:", error);
    }
}

function setupPaperMonitor() {
    loadPaperMonitor();
    setInterval(loadPaperMonitor, 15000);
    setInterval(renderPaperMonitor, 2000);
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", setupPaperMonitor);
} else {
    setupPaperMonitor();
}


// ==================================================
// BACKTEST TRADES ON THE MAIN CHART (entry, SL, TP, exit)
// ==================================================

let btSeries = [];

function clearBtOverlay() {
    btSeries.forEach((item) => {
        try { marketChart.removeSeries(item); } catch (error) { /* already removed */ }
    });
    btSeries = [];
    btMarkers = [];
    applyChartMarkers();
}

function setBtStatus(text) {
    const el = document.getElementById("bt-chart-status");
    if (el) el.textContent = text;
}

async function drawBtTrades() {
    const select = document.getElementById("bt-chart-set");
    if (!select || !marketChart || !candleSeries) return;
    if (!select.value) { clearBtOverlay(); setBtStatus(""); return; }
    if (!currentBars.length) return;

    try {
        const response = await fetch(`${AI_BASE}/api/ai/backtest/trades?key=${encodeURIComponent(select.value)}`, { cache: "no-store" });
        if (!response.ok) return;
        const { trades } = await response.json();

        clearBtOverlay();

        const step = Number(selectedResolution) * 60;
        const align = (time) => time - (time % step);
        const firstBar = currentBars[0].time;
        const lastBar = currentBars[currentBars.length - 1].time;
        const visible = trades.filter((t) => t[1] >= firstBar && t[0] <= lastBar).slice(-30);
        const markers = [];

        visible.forEach(([opened, closed, direction, entry, stopLoss, takeProfit, outcome]) => {
            const start = align(opened);
            const end = Math.max(align(closed), start + step);
            [[entry, "#f5b942"], [stopLoss, "#ef4444"], [takeProfit, "#22c55e"]].forEach(([price, color]) => {
                const line = marketChart.addLineSeries({
                    color, lineWidth: 1, lineStyle: 2,
                    priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false,
                });
                line.setData([{ time: start, value: Number(price) }, { time: end, value: Number(price) }]);
                btSeries.push(line);
            });
            const isBuy = direction > 0;
            markers.push({
                time: start,
                position: isBuy ? "belowBar" : "aboveBar",
                color: isBuy ? "#22c55e" : "#ef4444",
                shape: isBuy ? "arrowUp" : "arrowDown",
                text: isBuy ? "BT BUY" : "BT SELL",
            });
            markers.push({
                time: end,
                position: "inBar",
                color: outcome === "W" ? "#22c55e" : outcome === "L" ? "#ef4444" : "#8a96b0",
                shape: "circle",
                text: outcome === "W" ? "TP ✓" : outcome === "L" ? "SL ✗" : "⏱",
            });
        });

        markers.sort((a, b) => a.time - b.time);
        btMarkers = markers;
        applyChartMarkers();
        setBtStatus(visible.length ? `${visible.length}টি ট্রেড দেখাচ্ছে` : "এই চার্টের সময়সীমায় কোনো ট্রেড নেই (বড় টাইমফ্রেম বেছে দেখুন)");
    } catch (error) {
        console.warn("Backtest overlay unavailable:", error);
    }
}

async function loadBtSets() {
    const select = document.getElementById("bt-chart-set");
    if (!select) return;
    try {
        const response = await fetch(`${AI_BASE}/api/ai/backtest/sets`, { cache: "no-store" });
        if (!response.ok) return;
        const { sets } = await response.json();
        const current = select.value;
        select.replaceChildren();
        const none = document.createElement("option");
        none.value = "";
        none.textContent = "ব্যাকটেস্ট ট্রেড: বন্ধ";
        select.appendChild(none);
        sets.forEach((item) => {
            const option = document.createElement("option");
            option.value = item.key;
            option.textContent = item.label;
            select.appendChild(option);
        });
        if (current && sets.some((item) => item.key === current)) select.value = current;
    } catch (error) {
        console.warn("Backtest sets unavailable:", error);
    }
}

function setupBtOverlay() {
    const container = document.getElementById("market-chart");
    if (!container || !container.parentElement || document.getElementById("bt-chart-set")) return;

    const select = document.createElement("select");
    select.id = "bt-chart-set";
    select.style.cssText = "max-width:100%;margin:0 8px 8px 0;background:#0f1626;color:#e6ebf5;border:1px solid #1c2740;border-radius:8px;padding:8px";
    select.addEventListener("change", drawBtTrades);
    const status = document.createElement("span");
    status.id = "bt-chart-status";
    status.style.cssText = "font-size:12px;color:#8a96b0";

    container.parentElement.insertBefore(select, container);
    container.parentElement.insertBefore(status, container);

    loadBtSets();
    setInterval(loadBtSets, 120000);
    setInterval(drawBtTrades, 20000);
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", setupBtOverlay);
} else {
    setupBtOverlay();
}


// ==================================================
// FULLSCREEN CHART
// ==================================================

let chartFullscreen = false;

function resizeChartToContainer() {
    const container = document.getElementById("market-chart");
    if (!container || typeof marketChart === "undefined" || !marketChart) return;
    requestAnimationFrame(() => {
        marketChart.resize(container.clientWidth, container.clientHeight);
        try { marketChart.timeScale().scrollToRealTime(); } catch (error) { /* older chart versions */ }
    });
}

function setChartFullscreen(on) {
    const container = document.getElementById("market-chart");
    if (!container || !container.parentElement) return;
    const panel = container.parentElement;
    chartFullscreen = on;
    panel.classList.toggle("chart-fs", on);
    document.body.style.overflow = on ? "hidden" : "";
    const button = document.getElementById("chart-fs-toggle");
    if (button) button.textContent = on ? "✕ ফুল স্ক্রিন বন্ধ" : "⛶ ফুল স্ক্রিন";

    if (on && panel.requestFullscreen && !document.fullscreenElement) {
        panel.requestFullscreen().catch(() => { /* the fixed layout still fills the screen */ });
    } else if (!on && document.fullscreenElement && document.exitFullscreen) {
        document.exitFullscreen().catch(() => {});
    }
    setTimeout(resizeChartToContainer, 60);
    setTimeout(resizeChartToContainer, 300);
}

function setupChartFullscreen() {
    const container = document.getElementById("market-chart");
    if (!container || !container.parentElement || document.getElementById("chart-fs-toggle")) return;

    const style = document.createElement("style");
    style.textContent = `
        .chart-fs { position: fixed !important; inset: 0; z-index: 9999; margin: 0 !important; padding: 10px !important;
            background: #080d18; overflow: auto; display: flex !important; flex-direction: column; border-radius: 0 !important; }
        .chart-fs #market-chart { flex: 1 1 auto; height: auto !important; min-height: 55vh; }
    `;
    document.head.appendChild(style);

    const button = document.createElement("button");
    button.id = "chart-fs-toggle";
    button.type = "button";
    button.className = "research-refresh-btn";
    button.style.cssText = "margin:0 8px 8px 0";
    button.textContent = "⛶ ফুল স্ক্রিন";
    button.addEventListener("click", () => setChartFullscreen(!chartFullscreen));
    container.parentElement.insertBefore(button, container.parentElement.firstChild);

    document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && chartFullscreen) setChartFullscreen(false);
    });
    document.addEventListener("fullscreenchange", () => {
        if (!document.fullscreenElement && chartFullscreen) setChartFullscreen(false);
    });
    window.addEventListener("resize", () => { if (chartFullscreen) resizeChartToContainer(); });
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", setupChartFullscreen);
} else {
    setupChartFullscreen();
}


// ==================================================
// CHART ZOOM CONTROLS (+ / − / reset, TradingView style)
// ==================================================

(function () {
    const ZOOM_STEP = 0.2;   // each click zooms by 20%
    const MIN_VISIBLE_BARS = 5;

    function zoomChart(direction) {
        if (typeof marketChart === "undefined" || !marketChart) return;
        try {
            const timeScale = marketChart.timeScale();
            const range = timeScale.getVisibleLogicalRange();
            if (!range) return;

            const width = range.to - range.from;
            const factor = direction > 0 ? (1 - ZOOM_STEP) : (1 / (1 - ZOOM_STEP));
            const newWidth = Math.max(MIN_VISIBLE_BARS, width * factor);
            const center = (range.from + range.to) / 2;

            timeScale.setVisibleLogicalRange({
                from: center - newWidth / 2,
                to: center + newWidth / 2
            });
        } catch (error) {
            console.warn("Chart zoom failed:", error);
        }
    }

    function resetChartZoom() {
        if (typeof marketChart === "undefined" || !marketChart) return;
        try {
            marketChart.timeScale().resetTimeScale();
        } catch (error) {
            try { marketChart.timeScale().fitContent(); } catch (e) { /* ignore */ }
        }
    }

    function setupChartZoomControls() {
        const container = document.getElementById("market-chart");
        if (!container || document.getElementById("chart-zoom-controls")) return;

        if (getComputedStyle(container).position === "static") {
            container.style.position = "relative";
        }

        const style = document.createElement("style");
        style.textContent = `
            #chart-zoom-controls {
                position: absolute; left: 50%; bottom: 36px; transform: translateX(-50%);
                z-index: 10; display: flex; gap: 6px; padding: 4px;
                background: rgba(11, 20, 34, 0.75); border: 1px solid #26364d;
                border-radius: 8px; backdrop-filter: blur(4px);
            }
            #chart-zoom-controls button {
                width: 34px; height: 30px; padding: 0; cursor: pointer;
                font-size: 18px; line-height: 1; color: #d6e0ef;
                background: #121f33; border: 1px solid #26364d; border-radius: 6px;
                touch-action: manipulation; user-select: none;
            }
            #chart-zoom-controls button:hover { background: #1b2d49; color: #fff; }
            #chart-zoom-controls button:active { background: #243a5c; }
        `;
        document.head.appendChild(style);

        const bar = document.createElement("div");
        bar.id = "chart-zoom-controls";

        const makeButton = (label, title, handler) => {
            const button = document.createElement("button");
            button.type = "button";
            button.textContent = label;
            button.title = title;
            button.setAttribute("aria-label", title);
            button.addEventListener("click", handler);
            return button;
        };

        bar.appendChild(makeButton("−", "Zoom out", () => zoomChart(-1)));
        bar.appendChild(makeButton("+", "Zoom in", () => zoomChart(1)));
        bar.appendChild(makeButton("⟲", "Reset zoom", resetChartZoom));

        container.appendChild(bar);
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", setupChartZoomControls);
    } else {
        setupChartZoomControls();
    }
})();

if (typeof startPaOverlay === "function") {
    startPaOverlay({
        container: "market-chart", buttonClass: "research-refresh-btn", offset: 0,
        series: () => candleSeries, bars: () => currentBars,
        params: () => selectedSymbol ? { market: "gold", resolution: selectedResolution === "240" ? "60" : selectedResolution, symbol: selectedSymbol } : null,
        setMarks: (marks) => { paMarkers = selectedResolution === "240" ? [] : marks; applyChartMarkers(); },
    });
}
