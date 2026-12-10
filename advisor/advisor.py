"""
Guru OS — Σύμβουλος 2027
Τρέχει στο GitHub Actions. Μαζεύει τιμές, μετρά κινδύνους, βαθμολογεί κάθε θέση
με τους 4 φακούς (Druckenmiller, Buffett, Marks, Mauboussin), κάνει πρόβλεψη
(Monte Carlo + ειδήσεις από TinyFish + AI) και γράφει το frontend/public/data/dashboard.json.

Μόνο standard library. Κλειδιά (GitHub Secrets, όλα προαιρετικά):
  FINNHUB_API_KEY   θεμελιώδη (P/E, ROE, περιθώρια, ανάπτυξη)
  TINYFISH_API_KEY  ειδήσεις από όλο το web (TinySearch)
  GROQ_API_KEY      σύντομη αναφορά και πρόβλεψη σε φυσική γλώσσα

Χρήση:  python advisor/advisor.py            (ζωντανά δεδομένα)
        python advisor/advisor.py --offline F (δεδομένα από αρχείο, για test)
"""
import json, math, os, random, sys, time, urllib.parse, urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "advisor" / "config.json").read_text(encoding="utf-8"))
OUT_DIR = ROOT / "frontend" / "public" / "data"
FINNHUB = os.getenv("FINNHUB_API_KEY", "")
TINYFISH = os.getenv("TINYFISH_API_KEY", "")
GROQ = os.getenv("GROQ_API_KEY", "")
UA = {"User-Agent": "Mozilla/5.0 (GuruOS advisor)"}
OFFLINE = None


# ───────────────────────── δίκτυο ─────────────────────────
def get_json(url, headers=None, data=None, timeout=25, tries=2):
    h = dict(UA); h.update(headers or {})
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=h, data=data)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            if i == tries - 1:
                print(f"[net] {url[:80]} → {e}")
            time.sleep(1.5)
    return None


def history(sym):
    """1 χρόνος ημερήσιες τιμές κλεισίματος → {'dates': [...], 'close': [...]}"""
    if OFFLINE is not None:
        return OFFLINE["history"].get(sym)
    for host in ("query1", "query2"):
        d = get_json(f"https://{host}.finance.yahoo.com/v8/finance/chart/"
                     f"{urllib.parse.quote(sym)}?range=1y&interval=1d")
        try:
            res = d["chart"]["result"][0]
            ts, cl = res["timestamp"], res["indicators"]["quote"][0]["close"]
            pts = [(datetime.fromtimestamp(t, timezone.utc).date().isoformat(), c)
                   for t, c in zip(ts, cl) if c is not None]
            if len(pts) > 20:
                return {"dates": [p[0] for p in pts], "close": [p[1] for p in pts]}
        except Exception:
            continue
    return None


def fundamentals(sym):
    if OFFLINE is not None:
        return OFFLINE.get("fundamentals", {}).get(sym, {})
    snap = CFG.get("fundamentals_snapshot", {}).get(sym, {})
    if not FINNHUB or "." in sym or sym.startswith("^"):
        return dict(snap)
    d = get_json(f"https://finnhub.io/api/v1/stock/metric?symbol={sym}&metric=all&token={FINNHUB}")
    m = (d or {}).get("metric") or {}
    pick = lambda *ks: next((m[k] for k in ks if m.get(k) is not None), None)
    if not m:
        return dict(snap)
    return {
        "pe": snap.get("pe") or pick("peTTM", "peBasicExclExtraTTM", "peNormalizedAnnual"),
        "roe": pick("roeTTM", "roeRfy"),
        "margin": pick("netProfitMarginTTM", "netProfitMarginAnnual"),
        "growth": pick("revenueGrowthTTMYoy", "revenueGrowthQuarterlyYoy"),
        "debt_eq": pick("totalDebt/totalEquityQuarterly", "totalDebt/totalEquityAnnual"),
    }


def news(query, days=7, n=5):
    """TinyFish TinySearch — ειδήσεις από όλο το web."""
    if OFFLINE is not None:
        return OFFLINE.get("news", {}).get(query, [])
    if not TINYFISH:
        return []
    q = urllib.parse.urlencode({"query": query, "domain_type": "news",
                                "recency_minutes": days * 1440,
                                "purpose": "Short-term outlook for a personal stock portfolio"})
    d = get_json(f"https://api.search.tinyfish.ai/?{q}", headers={"X-API-Key": TINYFISH})
    out = []
    for r in (d or {}).get("results", [])[:n]:
        out.append({"title": r.get("title", ""), "url": r.get("url", ""),
                    "site": r.get("publisher") or r.get("site_name", ""),
                    "date": r.get("date", ""), "snippet": (r.get("snippet") or "")[:280]})
    return out


GROQ_PREFER = ["openai/gpt-oss-120b", "llama-3.3-70b-versatile", "moonshotai/kimi-k2-instruct",
               "qwen/qwen3-32b", "openai/gpt-oss-20b", "llama-3.1-8b-instant"]


def groq_models():
    auth = {"Authorization": f"Bearer {GROQ}"}
    d = get_json("https://api.groq.com/openai/v1/models", headers=auth)
    have = [m["id"] for m in (d or {}).get("data", []) if m.get("active", True)]
    ordered = [m for m in GROQ_PREFER if m in have]
    ordered += [m for m in have if m not in ordered and not any(x in m for x in ("whisper", "tts", "guard", "embed"))]
    return ordered or GROQ_PREFER[:2]


def ask_ai(prompt, max_tokens=1800):
    if OFFLINE is not None:
        return OFFLINE.get("ai")
    if not GROQ:
        return None
    headers = {"Authorization": f"Bearer {GROQ}", "Content-Type": "application/json"}
    for model in groq_models()[:3]:
        for fmt in (True, False):
            body = {"model": model, "temperature": 0.2, "max_tokens": max_tokens,
                    "messages": [{"role": "user", "content": prompt}]}
            if fmt:
                body["response_format"] = {"type": "json_object"}
            d = get_json("https://api.groq.com/openai/v1/chat/completions", headers=headers,
                         data=json.dumps(body).encode(), timeout=90, tries=1)
            try:
                txt = d["choices"][0]["message"]["content"]
                a, b = txt.find("{"), txt.rfind("}")
                out = json.loads(txt[a:b + 1])
                out["model"] = model
                return out
            except Exception:
                continue
    return None


# ───────────────────────── μαθηματικά ─────────────────────────
def sma(xs, n):
    return sum(xs[-n:]) / n if len(xs) >= n else None


def returns(closes):
    return [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))]


def stdev(xs):
    if len(xs) < 2: return 0.0
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def clamp(x, a=1, b=5):
    return max(a, min(b, x))


def pct(a, b):
    return (a / b - 1) * 100 if b else 0.0


def trading_days_until(d):
    days = (date.fromisoformat(d) - date.today()).days
    return max(20, int(days * 252 / 365))


# ───────────────────────── 4 φακοί ─────────────────────────
def lens_scores(h, f, vix, is_etf):
    c = h["close"]; p = c[-1]
    ma50, ma200 = sma(c, 50), sma(c, 200)
    hi = max(c)
    # Druckenmiller: τάση και ορμή
    dr = 3 + (1 if ma50 and p > ma50 else -1) + (1 if ma200 and p > ma200 else -1)
    # Buffett: ποιότητα σε λογική τιμή
    if is_etf:
        bu = 4
    else:
        bu = 2
        roe, mg, pe, de = f.get("roe"), f.get("margin"), f.get("pe"), f.get("debt_eq")
        if roe is not None and roe > 20: bu += 1
        if mg is not None and mg > 20: bu += 1
        if pe is not None and 0 < pe < 25: bu += 1
        if pe is not None and (pe > 60 or pe < 0): bu -= 1
        if de is not None and de > 1.0: bu -= 1
        if not f: bu = 3
    # Marks: κύκλος και κίνδυνος
    ma = 3
    if vix and vix > 30: ma += 1
    if vix and vix < 14: ma -= 1
    off_high = pct(p, hi)
    if off_high > -5: ma -= 1            # κοντά στα υψηλά = ενθουσιασμός
    if off_high < -40 and bu >= 3: ma += 1  # ποιότητα σε έκπτωση
    # Mauboussin: τι έχει ήδη τιμολογηθεί (P/E προς ανάπτυξη)
    mb = 3
    pe, g = f.get("pe"), f.get("growth")
    if is_etf:
        mb = 3
    elif pe and g and pe > 0 and g > 0:
        peg = pe / g
        mb = 5 if peg < 1 else 4 if peg < 1.5 else 3 if peg < 2.5 else 2 if peg < 4 else 1
    elif pe is not None and pe < 0:
        mb = 1
    return {"druck": clamp(dr), "buffett": clamp(bu), "marks": clamp(ma), "mauboussin": clamp(mb)}


# ───────────────────────── κύριο ─────────────────────────
def main():
    global OFFLINE
    if "--offline" in sys.argv:
        OFFLINE = json.loads(Path(sys.argv[sys.argv.index("--offline") + 1]).read_text())
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)

    mk = {k: history(s) for k, s in CFG["market"].items()}
    last = lambda k: mk[k]["close"][-1] if mk.get(k) else None
    vix, fx = last("vix"), last("fx") or CFG["ref_fx_gbpusd"]

    rows, series = [], {}
    for p in CFG["positions"]:
        h = history(p["yahoo"])
        if not h:
            v = p["value_gbp_ref"]
            rows.append({**p, "value": v, "price": None, "day_pct": 0, "since_pct": 0,
                         "stale": True, "scores": None})
            continue
        price = h["close"][-1]
        fx_ratio = (CFG["ref_fx_gbpusd"] / fx) if p["ccy"] == "USD" else 1.0
        value = p["value_gbp_ref"] * price / p["ref_price"] * fx_ratio
        day = pct(price, h["close"][-2]) if len(h["close"]) > 1 else 0
        f = fundamentals(p["yahoo"])
        rets = returns(h["close"][-252:])
        vol = stdev(rets) * math.sqrt(252)
        # εύρος 12 μηνών (λογαριθμοκανονική, χωρίς τάση) p10/p50/p90
        z = 1.2816
        rng = [round(price * math.exp(-0.5 * vol ** 2 - z * vol), 2),
               round(price * math.exp(-0.5 * vol ** 2), 2),
               round(price * math.exp(-0.5 * vol ** 2 + z * vol), 2)]
        sc = lens_scores(h, f, vix, p["plan"] == "core")
        series[p["ticker"]] = h
        rows.append({**p, "value": round(value, 2), "price": round(price, 2),
                     "day_pct": round(day, 2), "since_pct": round(pct(value, p["value_gbp_ref"]), 1),
                     "vol": round(vol * 100), "range12m": rng, "fund": f, "scores": sc,
                     "ma50": sma(h["close"], 50), "ma200": sma(h["close"], 200),
                     "spark": [round(x, 2) for x in h["close"][-60:]]})

    small = CFG["other_small_gbp"]
    total = sum(r["value"] for r in rows) + small
    base = CFG["baseline_gbp"]

    # ιστορικό αξίας και κορυφή
    hist_path = OUT_DIR / "history.json"
    hist = json.loads(hist_path.read_text()) if hist_path.exists() else []
    today = now.date().isoformat()
    hist = [x for x in hist if x["d"] != today] + [{"d": today, "v": round(total, 2)}]
    hist = hist[-800:]
    hist_path.write_text(json.dumps(hist))
    peak = max([base] + [x["v"] for x in hist])
    dd = pct(total, peak)
    vs_base = pct(total, base)
    day_total = sum(r["value"] * r["day_pct"] / (100 + r["day_pct"]) for r in rows if r.get("price"))
    goal_progress = max(0.0, min(100.0, vs_base / CFG["goal_pct"] * 100))

    # βάρη και ενέργειες
    for r in rows:
        r["weight"] = round(r["value"] / total * 100, 1)
    hard, defence, warn = dd <= CFG["max_drawdown_pct"], dd <= CFG["defence_drawdown_pct"], dd <= CFG["warn_drawdown_pct"]
    for r in rows:
        s = r["scores"]
        avg = sum(s.values()) / 4 if s else 3
        r["avg"] = round(avg, 1)
        if r["plan"] == "close":
            a, why = "ΚΛΕΙΣΕ", "Εκτός σχεδίου: τα λεφτά δουλεύουν καλύτερα στον πυρήνα."
        elif r["weight"] > CFG["max_weight_pct"]:
            a, why = "ΜΕΙΩΣΕ", f"Είναι {r['weight']:.0f}% του χαρτοφυλακίου (όριο {CFG['max_weight_pct']}%)."
        elif hard:
            a, why = "ΑΜΥΝΑ", "Όριο -20%: καμία νέα αγορά σε ρίσκο."
        elif avg >= 3.75 and not defence:
            a, why = "ΠΡΟΣΘΕΣΕ", "Οι φακοί συμφωνούν θετικά."
        elif avg >= 2.75:
            a, why = "ΚΡΑΤΑ", "Μικτή εικόνα, κανένας λόγος για κίνηση."
        else:
            a, why = "ΠΡΟΣΟΧΗ", "Οι περισσότεροι φακοί είναι αρνητικοί."
        if s and max(s.values()) - min(s.values()) >= 3:
            why += " Οι φακοί διαφωνούν έντονα."
        r["action"], r["why"] = a, why

    # διάθεση αγοράς (Marks)
    spx = mk.get("spx")
    spx_vs200 = pct(spx["close"][-1], sma(spx["close"], 200)) if spx and sma(spx["close"], 200) else 0
    if vix is None: mood = "Άγνωστο"
    elif vix >= 30: mood = "Πανικός"
    elif vix >= 20: mood = "Φόβος"
    elif vix >= 14: mood = "Ουδέτερο"
    else: mood = "Ευφορία"
    mood_pos = 0.5 if vix is None else max(0.0, min(1.0, (vix - 10) / 30))  # 0 ευφορία → 1 πανικός
    market = {"mood": mood, "mood_pos": round(mood_pos, 2), "vix": vix and round(vix, 1),
              "spx": spx and round(spx["close"][-1]), "spx_vs200": round(spx_vs200, 1),
              "gold": last("gold") and round(last("gold")), "btc": last("btc") and round(last("btc")),
              "gbpusd": round(fx, 4),
              "spx_1m": spx and round(pct(spx["close"][-1], spx["close"][-22]), 1),
              "btc_1m": mk.get("btc") and round(pct(mk["btc"]["close"][-1], mk["btc"]["close"][-31]), 1),
              "gold_1m": mk.get("gold") and round(pct(mk["gold"]["close"][-1], mk["gold"]["close"][-22]), 1)}

    # Monte Carlo: πιθανότητα x2 και πιθανότητα να αγγίξει το -20%
    sims = monte_carlo(rows, series, total, small, base, peak)
    # ίδια προσομοίωση για το χαρτοφυλάκιο-στόχο (μετά το καθάρισμα)
    if mk.get("gold"):
        series["GOLD"] = mk["gold"]
    tw = {k: v / 100 for k, v in CFG["targets_pct"].items() if k != "CASH"}
    plan_sims = monte_carlo(rows, series, total, small, base, peak, weights=tw)
    if sims and plan_sims:
        sims["plan"] = {k: plan_sims[k] for k in ("p_goal", "p_stop", "p10", "p50", "p90", "vol")}

    # κύρια κίνηση σήμερα
    closes = [r["ticker"] for r in rows if r["action"] == "ΚΛΕΙΣΕ"]
    trims = [r["ticker"] for r in rows if r["action"] == "ΜΕΙΩΣΕ"]
    if hard:
        main_action = ("🔴", "Όριο -20%: μείωσε το ρίσκο", "Κράτα μόνο τον πυρήνα (VUSA, GOOGL, χρυσός, μετρητά) μέχρι να σταθεροποιηθεί η αγορά.")
    elif defence:
        main_action = ("🟠", "Λειτουργία άμυνας", "Καμία νέα αγορά σε ρίσκο. Αν χρειαστεί, μείωσε πρώτα τις πιο αδύναμες θέσεις.")
    elif closes or trims:
        parts = []
        if closes: parts.append("κλείσε " + ", ".join(closes) + " και τις μικρές θέσεις")
        if trims: parts.append("μείωσε " + ", ".join(f"{t} στο ~{CFG['targets_pct'].get(t, 20)}%" for t in trims))
        main_action = ("🟡", "Καθάρισε το χαρτοφυλάκιο", "Σήμερα: " + "· ".join(parts) + ". Τα έσοδα σε GOOGL, VUSA, χρυσό σε 2 δόσεις.")
    elif vix and vix > 30:
        main_action = ("🟢", "Παράθυρο αγοράς", "Ο φόβος είναι υψηλός: μικρή αγορά πυρήνα (VUSA/GOOGL).")
    else:
        main_action = ("🟢", "Καμία κίνηση", "Άφησέ το να δουλέψει. Τα £%d του μήνα στο VUSA." % CFG["monthly_gbp"])
    status = "red" if hard else "amber" if (defence or warn) else "green"
    status_text = {"red": "Κίνδυνος", "amber": "Προσοχή", "green": "Όλα εντάξει"}[status]

    # ειδήσεις (TinyFish) + αναφορά (AI)
    top = sorted([r for r in rows if r["plan"] != "close"], key=lambda r: -r["value"])[:5]
    headlines = {"Αγορά": []}
    for q in CFG["news_queries"]:
        headlines["Αγορά"] += news(q, n=3)
    for r in top:
        headlines[r["ticker"]] = news(f"{r['name']} {r['ticker']} stock", n=4)
    report = build_report(rows, top, market, sims, headlines, total, vs_base, dd, main_action)

    out = {
        "updated": now.isoformat(timespec="minutes"),
        "status": status, "status_text": status_text,
        "total": round(total, 2), "day_gbp": round(day_total, 2),
        "day_pct": round(day_total / (total - day_total) * 100, 2) if total else 0,
        "baseline": base, "vs_base_pct": round(vs_base, 1), "peak": round(peak, 2),
        "drawdown_pct": round(dd, 1), "goal_pct": CFG["goal_pct"], "goal_progress": round(goal_progress, 1),
        "max_dd": CFG["max_drawdown_pct"], "goal_date": CFG["goal_date"],
        "main_action": {"icon": main_action[0], "title": main_action[1], "text": main_action[2]},
        "market": market, "sims": sims,
        "positions": [{k: r.get(k) for k in ("ticker", "name", "theme", "value", "weight", "price", "ccy",
                                               "day_pct", "since_pct", "scores", "avg", "action", "why",
                                               "range12m", "vol", "spark", "plan", "stale")} for r in rows],
        "small": {"label": CFG["other_small_label"], "value": small, "weight": round(small / total * 100, 1)},
        "report": report,
        "news": headlines,
        "history": hist[-120:],
        "sources": {"prices": "Yahoo Finance",
                    "fundamentals": "Finnhub" if FINNHUB else "Yahoo (στιγμιότυπο " + CFG.get("fundamentals_snapshot", {}).get("_date", "") + ")",
                    "news": "TinyFish" if TINYFISH else None,
                    "ai": ("Groq · " + report.get("model", "")) if report.get("by") == "ai" else None},
    }
    (OUT_DIR / "dashboard.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"OK  £{total:.2f}  vs base {vs_base:+.1f}%  dd {dd:.1f}%  {status_text}  mood {mood}")


def monte_carlo(rows, series, total, small, base, peak, n=3000, seed=7, weights=None):
    """weights: {ticker: βάρος 0-1} — αν λείπει, παίρνει τα σημερινά βάρη. Ό,τι δεν έχει σειρά τιμών μετρά ως μετρητά."""
    if weights is None:
        weights = {r["ticker"]: r["value"] / total for r in rows if r.get("price")}
    keys = [k for k in weights if k in series and weights[k] > 0]
    if not keys:
        return None
    by_date = [{d: c for d, c in zip(series[k]["dates"], series[k]["close"])} for k in keys]
    common = sorted(set.intersection(*[set(m) for m in by_date]))[-252:]
    if len(common) < 60:
        return None
    w = [weights[k] for k in keys]
    port = []
    for i in range(1, len(common)):
        port.append(sum(wi * (m[common[i]] / m[common[i - 1]] - 1) for wi, m in zip(w, by_date)))
    mu = sum(port) / len(port)
    demeaned = [x - mu for x in port]
    drift = math.log(1.08) / 252  # υπόθεση: +8% τον χρόνο, όχι η ορμή του παρελθόντος
    T = trading_days_until(CFG["goal_date"])
    rnd = random.Random(seed)
    target = base * (1 + CFG["goal_pct"] / 100)
    stop = 1 + CFG["max_drawdown_pct"] / 100
    hit_goal = hit_stop = 0
    finals = []
    for _ in range(n):
        v, pk, stopped = total, max(peak, total), False
        for _t in range(T):
            v *= 1 + rnd.choice(demeaned) + drift
            pk = max(pk, v)
            if not stopped and v <= pk * stop:
                stopped = True
        finals.append(v)
        hit_goal += v >= target
        hit_stop += stopped
    finals.sort()
    q = lambda p: round(finals[int(p * (n - 1))])
    return {"p_goal": round(hit_goal / n * 100, 1), "p_stop": round(hit_stop / n * 100, 1),
            "p10": q(0.10), "p50": q(0.50), "p90": q(0.90), "target": round(target),
            "vol": round(stdev(port) * math.sqrt(252) * 100), "days": T, "paths": n}


def build_report(rows, top, market, sims, headlines, total, vs_base, dd, main_action):
    facts = {
        "portfolio_gbp": round(total), "vs_baseline_pct": round(vs_base, 1), "drawdown_from_peak_pct": round(dd, 1),
        "limits": {"max_loss_pct": CFG["max_drawdown_pct"], "goal_pct": CFG["goal_pct"], "goal_date": CFG["goal_date"]},
        "market": market, "simulation": sims,
        "positions": [{"t": r["ticker"], "w": r["weight"], "action": r["action"], "scores": r["scores"],
                       "range12m": r.get("range12m"), "fund": r.get("fund")} for r in rows],
        "today_action": main_action[1] + ": " + main_action[2],
        "headlines": {k: [h["title"] for h in v] for k, v in headlines.items()},
    }
    prompt = (
        "Είσαι επενδυτικός σύμβουλος που σκέφτεται σαν Druckenmiller, Buffett, Howard Marks και Mauboussin. "
        "Γράφεις στα ελληνικά για έναν ιδιώτη επενδυτή στο Λονδίνο, σύντομα και καθαρά, για κινητό. "
        "Χρησιμοποίησε ΜΟΝΟ τα δεδομένα και τους τίτλους ειδήσεων παρακάτω. Μην επινοείς νούμερα ή γεγονότα. "
        "Να είσαι ειλικρινής: αν ο στόχος +100% είναι απίθανος με όριο -20%, πες το. Δεν είσαι αδειοδοτημένος σύμβουλος.\n\n"
        f"ΔΕΔΟΜΕΝΑ:\n{json.dumps(facts, ensure_ascii=False)}\n\n"
        "Επέστρεψε JSON με ακριβώς αυτά τα κλειδιά:\n"
        '{"headline": "μία πρόταση έως 12 λέξεις", '
        '"now": "τι γίνεται τώρα, 2 προτάσεις", '
        '"preparing": "τι ετοιμάζει ο σύμβουλος τις επόμενες εβδομάδες, 2 προτάσεις", '
        '"long_term": "μακροπρόθεσμη εκτίμηση 6-12 μηνών, 2 προτάσεις", '
        '"forecast": {"TICKER": {"view": "θετική|ουδέτερη|αρνητική", "why": "μία πρόταση"}} για τα '
        + ", ".join(r["ticker"] for r in top) + ', '
        '"risks": ["έως 3 σύντομοι κίνδυνοι"], '
        '"watch": ["έως 3 πράγματα να παρακολουθήσει"]}'
    )
    ai = ask_ai(prompt)
    if isinstance(ai, dict) and ai.get("now"):
        ai["by"] = "ai"
        return ai
    # εφεδρικό κείμενο χωρίς AI
    mood = market["mood"]
    s = sims or {}
    view = lambda r: "θετική" if r["avg"] >= 3.5 else "αρνητική" if r["avg"] < 2.5 else "ουδέτερη"
    return {
        "by": "rules",
        "headline": f"{mood} στην αγορά, χαρτοφυλάκιο {vs_base:+.1f}% από την αφετηρία",
        "now": f"Διάθεση αγοράς: {mood} (VIX {market['vix']}, S&P {market['spx_vs200']:+.1f}% από τον μέσο όρο 200 ημερών). Το χαρτοφυλάκιο είναι {dd:.1f}% από την κορυφή του.",
        "preparing": main_action[2],
        "long_term": (f"Με τη σημερινή σύνθεση, η προσομοίωση δίνει περίπου {s.get('p_goal', '—')}% πιθανότητα για x2 "
                      f"και {s.get('p_stop', '—')}% να αγγίξει το -20% μέχρι το τέλος του 2027.") if s else "Χρειάζονται περισσότερα δεδομένα.",
        "forecast": {r["ticker"]: {"view": view(r), "why": r["why"]} for r in top},
        "risks": ["Υψηλή συγκέντρωση σε AI μετοχές"] if sum(r["weight"] for r in rows if "AI" in r["theme"]) > 50 else [],
        "watch": [],
    }


if __name__ == "__main__":
    main()
