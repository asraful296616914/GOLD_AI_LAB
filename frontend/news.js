// News Center and Economic Events on the dashboard (data from /api/ai/context and /api/ai/calendar)
(function () {
    const IMP = { HIGH: ["উচ্চ", "#ef4444"], MEDIUM: ["মাঝারি", "#f59e0b"], LOW: ["কম", "#9ca3af"], HOLIDAY: ["ছুটি", "#60a5fa"] };
    const SENT = { BULLISH: ["ঊর্ধ্বমুখী (Bullish)", "#22c55e"], BEARISH: ["নিম্নমুখী (Bearish)", "#ef4444"], NEUTRAL: ["নিরপেক্ষ", "#9ca3af"] };
    const BIAS = { BULLISH: "ঊর্ধ্বমুখী", BEARISH: "নিম্নমুখী", NEUTRAL: "নিরপেক্ষ", RANGE: "রেঞ্জবাউন্ড" };
    const el = (tag, text, style) => { const n = document.createElement(tag); if (text != null) n.textContent = text; if (style) n.style.cssText = style; return n; };
    const bd = (t, o) => new Date(t * 1000).toLocaleString("bn-BD", { timeZone: "Asia/Dhaka", ...o });
    const when = (t) => bd(t, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hour12: false });
    const day = (t) => bd(t, { weekday: "long", day: "numeric", month: "long" });
    const badge = (text, color) => el("span", text, `background:${color}22;color:${color};border:1px solid ${color}66;border-radius:6px;padding:1px 7px;font-size:11px;margin-left:6px`);
    const muted = (text) => el("p", text, "color:var(--muted);font-size:12px;margin:6px 0");
    const getJSON = async (url) => { const r = await fetch(url, { cache: "no-store" }); if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); };

    function card(title, children) {
        const box = el("div", null, "border:1px solid var(--border);border-radius:10px;padding:12px;margin-top:10px");
        box.appendChild(el("h3", title, "font-size:14px;margin:0 0 6px"));
        children.forEach((c) => box.appendChild(c));
        return box;
    }

    function renderNews(ctx) {
        const root = document.getElementById("news-body");
        if (!root) return;
        const b = ctx.brief, out = [];
        if (!b) {
            out.push(muted("Gemini এখনো কোনো ব্রিফ তৈরি করেনি" + (ctx.brief_error ? " (" + ctx.brief_error + ")" : "") + ". AI স্ক্যান চললে কয়েক মিনিটের মধ্যে এখানে আসবে।"));
            root.replaceChildren(...out);
            return;
        }
        const head = el("div", null, "display:flex;gap:8px;align-items:center;flex-wrap:wrap");
        const s = SENT[b.sentiment] || SENT.NEUTRAL;
        head.append(el("b", "বাজারের সার্বিক অবস্থা"), badge(s[0], s[1]), muted("হালনাগাদ: " + when(b.generated_at) + (b.grounded ? " · ইন্টারনেট সার্চসহ" : b.source === "calendar" ? " · Forex Factory ক্যালেন্ডার ভিত্তিক (ইন্টারনেট সার্চ ছাড়া)" : " · ইন্টারনেট সার্চ ছাড়া")));
        out.push(head, el("p", b.summary, "margin:6px 0;line-height:1.6"));

        const now = Math.floor(Date.now() / 1000);
        const upcoming = (b.events || []).filter((e) => e.time >= now - 1800);
        const list = upcoming.length ? upcoming.map((e) => {
            const row = el("div", null, "border-top:1px solid var(--border);padding:8px 0");
            const t = el("div");
            const im = IMP[e.impact] || IMP.LOW;
            t.append(el("b", e.name), badge(im[0], im[1]), el("span", "  " + when(e.time), "color:var(--muted);font-size:12px"));
            row.append(t);
            if (e.consensus || e.previous) row.append(muted("পূর্বাভাস (consensus): " + (e.consensus || "-") + " · আগের মান: " + (e.previous || "-")));
            if (e.forecast) row.append(el("p", "সম্ভাব্য ফলাফল: " + e.forecast, "margin:4px 0;line-height:1.5"));
            return row;
        }) : [muted("পরের ৭২ ঘণ্টায় যাচাই করা কোনো বড় ইভেন্ট পাওয়া যায়নি।")];
        out.push(card("আসন্ন নিউজ ও সম্ভাব্য ফলাফল", list));

        const o = b.outlook;
        if (o && (o.text || (o.scenarios || []).length)) {
            const kids = [];
            if (o.text) kids.push(el("p", "গোল্ডের ঝোঁক: " + (BIAS[o.bias] || o.bias) + ". " + o.text, "margin:4px 0;line-height:1.5"));
            (o.scenarios || []).forEach((sc) => kids.push(el("p", "যদি " + sc.if + " → " + sc.then, "margin:4px 0;line-height:1.5")));
            out.push(card("পরের কয়েক ঘণ্টার দৃশ্যপট", kids));
        }
        const recent = b.recent_events || [];
        if (recent.length) {
            out.push(card("সদ্য প্রকাশিত", recent.map((e) => {
                const row = el("div", null, "border-top:1px solid var(--border);padding:8px 0");
                row.append(el("b", e.name), el("span", "  " + when(e.time), "color:var(--muted);font-size:12px"));
                row.append(muted("আসল: " + (e.actual || "-") + " · পূর্বাভাস: " + (e.consensus || "-")));
                if (e.reaction) row.append(el("p", e.reaction, "margin:4px 0;line-height:1.5"));
                return row;
            })));
        }
        if ((b.headlines || []).length) out.push(card("সর্বশেষ শিরোনাম", b.headlines.map((h) => el("p", "• " + h, "margin:4px 0;font-size:13px"))));
        out.push(muted("Gemini AI-এর তৈরি সম্ভাবনার বিশ্লেষণ, নিশ্চিত ভবিষ্যদ্বাণী বা বিনিয়োগ পরামর্শ নয়। শিরোনামগুলো সূত্রের ভাষায় (ইংরেজি) দেওয়া।"));
        root.replaceChildren(...out);
    }

    const filter = { impact: "MEDIUM", currency: "ALL" };
    let events = [];
    function renderEvents() {
        const body = document.getElementById("events-rows");
        if (!body) return;
        const now = Math.floor(Date.now() / 1000), start = Math.floor((now + 21600) / 86400) * 86400 - 21600;
        const ok = filter.impact === "HIGH" ? ["HIGH"] : filter.impact === "MEDIUM" ? ["HIGH", "MEDIUM"] : ["HIGH", "MEDIUM", "LOW", "HOLIDAY"];
        const rows = events.filter((e) => e.time >= start && ok.includes(e.impact) && (filter.currency === "ALL" || e.currency === filter.currency));
        const next = rows.findIndex((e) => e.time >= now);
        const trs = []; let last = "";
        rows.forEach((e, i) => {
            const d = day(e.time);
            if (d !== last) {
                last = d;
                const tr = el("tr"), td = el("td", d, "color:#f5b942;font-weight:700;background:rgba(245,185,66,.08)");
                td.colSpan = 6; tr.append(td); trs.push(tr);
            }
            const tr = el("tr", null, (e.time < now ? "opacity:.55;" : "") + (i === next ? "box-shadow:inset 3px 0 0 #f5b942;" : ""));
            const im = IMP[e.impact] || IMP.LOW;
            const imp = el("td"); imp.append(badge(im[0], im[1]));
            const title = el("td", e.title + (i === next ? "  ◀ পরবর্তী" : ""), "white-space:normal;min-width:160px");
            tr.append(el("td", bd(e.time, { hour: "2-digit", minute: "2-digit", hour12: false })), el("td", e.currency), imp, title,
                el("td", e.forecast || "-"), el("td", e.previous || "-"), el("td", e.actual || "-", "color:var(--text)"));
            trs.push(tr);
        });
        if (!trs.length) { const tr = el("tr"), td = el("td", "এই ফিল্টারে কোনো ইভেন্ট নেই", "color:var(--muted)"); td.colSpan = 7; tr.append(td); trs.push(tr); }
        body.replaceChildren(...trs);
    }

    async function loadNews() {
        try { renderNews(await getJSON("/api/ai/context")); }
        catch (e) { const r = document.getElementById("news-body"); if (r) r.replaceChildren(muted("নিউজ লোড করা যায়নি (" + e.message + ")")); }
    }
    async function loadEvents() {
        const status = document.getElementById("events-status");
        try {
            const d = await getJSON("/api/ai/calendar");
            events = d.events || [];
            const src = d.source === "forexfactory" ? "Forex Factory" : d.source === "gemini" ? "Gemini (ফলব্যাক, কম নির্ভরযোগ্য)" : "কোনো ডেটা নেই";
            if (status) status.textContent = "উৎস: " + src + (d.fetched_at ? " · হালনাগাদ: " + when(d.fetched_at) : "") + (d.error ? " · সমস্যা: " + d.error : "") + " · সময় বাংলাদেশ (UTC+6)";
            renderEvents();
        } catch (e) { if (status) status.textContent = "ক্যালেন্ডার লোড করা যায়নি (" + e.message + ")"; }
    }
    // Separate Gemini key used only for the news analysis above
    const inputStyle = "background:#0f1626;color:#e6ebf5;border:1px solid #1c2740;border-radius:8px;padding:10px;width:100%;box-sizing:border-box;margin-top:6px";
    async function post(url, body) {
        try {
            const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
            let data = {}; try { data = await r.json(); } catch (e) {}
            return { ok: r.ok, data };
        } catch (e) { return { ok: false, data: { detail: "সার্ভারের সাথে সংযোগ হয়নি" } }; }
    }
    function buildKeyBox() {
        const host = document.getElementById("news-body");
        if (!host || document.getElementById("news-key-box")) return;
        const box = el("details", null, "border:1px solid var(--border);border-radius:10px;padding:10px 12px;margin-top:12px");
        box.id = "news-key-box";
        const status = el("p", "লোড হচ্ছে...", "color:var(--muted);font-size:12px;margin:8px 0");
        const key = el("input"); key.type = "password"; key.autocomplete = "off"; key.placeholder = "নতুন Gemini API Key (AIza… বা AQ.…)"; key.style.cssText = inputStyle;
        const admin = el("input"); admin.type = "password"; admin.autocomplete = "off"; admin.placeholder = "অ্যাডমিন কী (ADMIN_KEY)"; admin.style.cssText = inputStyle;
        const msg = el("p", "", "font-size:12px;margin:8px 0;min-height:1em");
        const save = el("button", "সেভ করুন"), clear = el("button", "কী সরান", "margin-left:8px");
        save.className = clear.className = "research-refresh-btn";
        box.append(el("summary", "নিউজের জন্য আলাদা Gemini API Key", "cursor:pointer;font-weight:600"),
            muted("এই কী শুধু এই নিউজ বিশ্লেষণে ব্যবহার হবে, আর নিউজ বিশ্লেষণ অন্য কোনো কী ব্যবহার করবে না। সিগন্যাল, রিভিউ ও অন্য সব কাজ আগের কী-তেই চলবে। কী সার্ভারে সংরক্ষিত থাকে এবং এখানে আর দেখানো হয় না।"),
            status, key, admin, msg, save, clear);
        host.parentNode.insertBefore(box, host.nextSibling);
        async function refresh() {
            try {
                const d = await getJSON("/api/ai/news-key");
                status.textContent = d.configured
                    ? "আলাদা কী চালু (" + d.hint + ") · " + d.calls + " বার ব্যবহার" + (d.last_status ? " · শেষ স্ট্যাটাস " + d.last_status : "") + (d.paused_for_seconds ? " · লিমিটের কারণে " + Math.ceil(d.paused_for_seconds / 60) + " মিনিট বিরতি" : "")
                    : "আলাদা কী নেই, নিউজ বিশ্লেষণ এখন মূল কী-গুলো ব্যবহার করছে";
                admin.style.display = d.admin_missing ? "none" : "block";
                if (d.admin_missing) msg.textContent = "সেভ করতে আগে Railway Variables-এ ADMIN_KEY দিন।";
            } catch (e) { status.textContent = "স্ট্যাটাস লোড করা যায়নি"; }
        }
        async function act(url, body, done) {
            msg.style.color = "var(--muted)"; msg.textContent = "অপেক্ষা করুন...";
            const { ok, data } = await post(url, body);
            msg.style.color = ok ? "#22c55e" : "#ef4444";
            msg.textContent = ok ? done : (data.detail || "ব্যর্থ হয়েছে");
            if (ok) { key.value = ""; admin.value = ""; refresh(); loadNews(); }
        }
        save.onclick = () => act("/api/ai/news-key/save", { key: key.value.trim(), admin_key: admin.value }, "সেভ হয়েছে। পরের নিউজ বিশ্লেষণ এই কী দিয়ে হবে।");
        clear.onclick = () => act("/api/ai/news-key/clear", { admin_key: admin.value }, "আলাদা কী সরানো হয়েছে।");
        refresh(); setInterval(refresh, 60000);
    }
    // Saved history: past Gemini briefs and past calendar events with their results
    function buildArchive() {
        const host = document.getElementById("news-body");
        if (!host || document.getElementById("news-archive")) return;
        const box = el("details", null, "border:1px solid var(--border);border-radius:10px;padding:10px 12px;margin-top:12px");
        box.id = "news-archive";
        const days = el("select"); days.style.cssText = "margin:8px 8px 0 0";
        [["7", "শেষ ৭ দিন"], ["30", "শেষ ৩০ দিন"], ["90", "শেষ ৯০ দিন"]].forEach(([v, t]) => { const o = el("option", t); o.value = v; days.append(o); });
        days.value = "30";
        const hint = muted("ডেটাবেসে সংরক্ষিত পুরোনো ব্রিফ আর ইভেন্টের আসল ফলাফল।");
        const out = el("div");
        box.append(el("summary", "আগের নিউজ ও ফলাফল (সংরক্ষিত)", "cursor:pointer;font-weight:600"), hint, days, out);
        host.parentNode.appendChild(box);
        async function load() {
            out.replaceChildren(muted("লোড হচ্ছে..."));
            try {
                const d = await getJSON("/api/ai/news/archive?days=" + days.value);
                if (d.error) { out.replaceChildren(muted(d.error)); return; }
                const kids = [];
                const src = { calendar: "ক্যালেন্ডার ভিত্তিক", search: "ইন্টারনেট সার্চসহ", plain: "সার্চ ছাড়া" };
                kids.push(el("h4", "আগের ব্রিফ (" + d.briefs.length + ")", "margin:12px 0 4px"));
                if (!d.briefs.length) kids.push(muted("এই সময়ে কোনো ব্রিফ সংরক্ষিত নেই।"));
                d.briefs.forEach((b) => {
                    const item = el("details", null, "border-top:1px solid var(--border);padding:6px 0");
                    const sm = el("summary", null, "cursor:pointer");
                    const sn = SENT[b.sentiment] || SENT.NEUTRAL;
                    sm.append(el("span", when(b.generated_at)), badge(sn[0], sn[1]), el("span", " · " + (src[b.source] || ""), "color:var(--muted);font-size:12px"));
                    item.append(sm, el("p", b.summary || "", "margin:6px 0;line-height:1.5"));
                    (b.events || []).forEach((e) => item.append(el("p", "• " + e.name + " (" + when(e.time) + ")" + (e.forecast ? ": " + e.forecast : ""), "margin:3px 0;font-size:13px")));
                    if (b.outlook && b.outlook.text) item.append(el("p", "গোল্ডের ঝোঁক: " + (BIAS[b.outlook.bias] || b.outlook.bias) + ". " + b.outlook.text, "margin:6px 0;font-size:13px"));
                    kids.push(item);
                });
                kids.push(el("h4", "আগের ইভেন্ট ও আসল ফলাফল (" + d.events.length + ")", "margin:14px 0 4px"));
                const rows = d.events.filter((e) => e.impact === "HIGH" || e.impact === "MEDIUM");
                if (!rows.length) kids.push(muted("এই সময়ে কোনো ইভেন্ট সংরক্ষিত নেই। ক্যালেন্ডার আনার পর থেকে জমা হতে থাকবে।"));
                else {
                    const table = el("table"); table.className = "data-table";
                    const head = el("tr"); ["সময়", "মুদ্রা", "গুরুত্ব", "ইভেন্ট", "পূর্বাভাস", "আসল"].forEach((h) => head.append(el("th", h)));
                    const body = el("tbody");
                    rows.forEach((e) => {
                        const tr = el("tr"), im = IMP[e.impact] || IMP.LOW, imp = el("td"); imp.append(badge(im[0], im[1]));
                        tr.append(el("td", when(e.time)), el("td", e.currency), imp, el("td", e.title, "white-space:normal;min-width:140px"), el("td", e.forecast || "-"), el("td", e.actual || "-"));
                        body.append(tr);
                    });
                    const thead = el("thead"); thead.append(head); table.append(thead, body);
                    const wrap = el("div"); wrap.className = "table-wrapper"; wrap.append(table); kids.push(wrap);
                }
                out.replaceChildren(...kids);
            } catch (e) { out.replaceChildren(muted("লোড করা যায়নি (" + e.message + ")")); }
        }
        days.onchange = load;
        box.addEventListener("toggle", () => { if (box.open) load(); });
    }
    function init() {
        const imp = document.getElementById("events-imp"), cur = document.getElementById("events-cur");
        if (imp) imp.onchange = () => { filter.impact = imp.value; renderEvents(); };
        if (cur) cur.onchange = () => { filter.currency = cur.value; renderEvents(); };
        buildKeyBox(); buildArchive(); loadNews(); loadEvents();
        setInterval(loadNews, 60000); setInterval(loadEvents, 300000); setInterval(renderEvents, 60000);
    }
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init); else init();
})();
