#!/usr/bin/env python3
"""NEVO news bot : publie sur Discord les récaps / agendas de marché en français.

Modes :
  recap         lun-ven matin : clôtures de la dernière séance + pourquoi ça a bougé
  agenda        lun-ven matin : les annonces importantes du jour
  weekly_review samedi        : bilan de la semaine
  week_ahead    dimanche soir : les gros rendez-vous de la semaine suivante

Les CHIFFRES (clôtures, variations) viennent des données de marché, jamais du modèle.
Le modèle ne rédige que le commentaire et l'agenda, à partir de recherches web.
"""
import argparse
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

PARIS = ZoneInfo("Europe/Paris")
MODEL = os.environ.get("NEVO_MODEL", "claude-sonnet-5-5")
MINT = 0x72EDAA

# Marchés suivis : nom affiché -> symbole Yahoo Finance
MARKETS = {
    "Nasdaq": "^IXIC",
    "S&P 500": "^GSPC",
    "Or": "GC=F",
    "Bitcoin": "BTC-USD",
}

# Prix en direct : futures (NQ, ES, GC) + Bitcoin, puis quelques indicateurs de contexte.
# Les indicateurs « extra » sont facultatifs : s'ils manquent chez Yahoo, on les saute.
LIVE_CORE = {
    "NQ (Nasdaq 100)": "NQ=F",
    "ES (S&P 500)": "ES=F",
    "GC (Or)": "GC=F",
    "Bitcoin": "BTC-USD",
}
LIVE_EXTRA = {
    "Ethereum": "ETH-USD",
    "Dollar (DXY)": "DX-Y.NYB",
    "EUR/USD": "EURUSD=X",
    "Pétrole (WTI)": "CL=F",
}
LIVE_MARKETS = {**LIVE_CORE, **LIVE_EXTRA}
LIVE_DECIMALS = {"NQ (Nasdaq 100)": 2, "ES (S&P 500)": 2, "GC (Or)": 2, "EUR/USD": 4,
                 "Dollar (DXY)": 2, "Pétrole (WTI)": 2, "Ethereum": 2}
LIVE_GROUP_END = ("GC (Or)", "Ethereum")  # ligne vide après ces lignes : futures / crypto / macro

JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
        "septembre", "octobre", "novembre", "décembre"]

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")

# Créneaux de publication (heure de Paris) : (jours de semaine 0=lundi, début, fin).
# Un post est "dû" dès le début du créneau et jusqu'à la fin, une seule fois par jour.
WINDOWS = {
    # Le cron externe (cron-job.org) publie à 8h00 / 8h30 / sam 9h00 / dim 19h00.
    # Ces créneaux ne servent que de filet de secours : ils s'ouvrent 15 min APRÈS, pour ne
    # jamais passer avant le cron externe (le post déjà publié est ensuite ignoré).
    "recap":         ({0, 1, 2, 3, 4}, (8, 15), (18, 0)),
    "agenda":        ({0, 1, 2, 3, 4}, (8, 45), (14, 0)),
    "weekly_review": ({5}, (9, 15), (23, 59)),
    "week_ahead":    ({6}, (19, 15), (23, 59)),
    "question":      ({0, 1, 2, 3, 4, 5, 6}, (12, 15), (22, 0)),  # cron externe : 12h00
    "mot":           ({0, 1, 2, 3, 4, 5, 6}, (18, 15), (23, 0)),   # cron externe : 18h00
    "fiche":         ({2}, (17, 15), (23, 0)),                     # cron externe : mercredi 17h00
}

# Webhook dédié (nom du secret) pour les posts qui ne vont pas dans #news-marchés
WEBHOOK_ENVS = {
    "question": "DISCORD_WEBHOOK_QUESTION",
    "mot": "DISCORD_WEBHOOK_MOT",
    "prix": "DISCORD_WEBHOOK_PRIX",
    "fiche": "DISCORD_WEBHOOK_FICHE",
}

AVATAR_URL = os.environ.get(
    "NEVO_AVATAR_URL",
    "https://raw.githubusercontent.com/Freezeuuur/Nevo-Discord/main/assets/nevo.png")

DISCLAIMER = "NEVO • Information uniquement, pas un conseil financier."


def fr_date(d):
    return f"{JOURS[d.weekday()]} {d.day} {MOIS[d.month - 1]}"


def fr_num(x, decimals=2):
    s = f"{x:,.{decimals}f}"
    return s.replace(",", " ").replace(".", ",")


# ---------------------------------------------------------------- planification
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def mark_posted(mode, now, question=None):
    """question = texte (question) ou terme (mot) à mémoriser pour éviter les répétitions."""
    state = load_state()
    state[mode] = now.date().isoformat()
    if question:
        key = f"{mode}_history"
        hist = state.get(key, [])
        hist.append(question)
        state[key] = hist[-QUESTION_HISTORY_MAX:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)


def due_modes(now, state):
    """Posts à publier maintenant : dans leur créneau et pas encore publiés aujourd'hui."""
    out = []
    t = (now.hour, now.minute)
    for mode, (days, start, end) in WINDOWS.items():
        if mode in WEBHOOK_ENVS and not os.environ.get(WEBHOOK_ENVS[mode]):
            continue  # pas de webhook configuré : on ne tente pas (évite des échecs en boucle)
        if now.weekday() in days and start <= t < end and state.get(mode) != now.date().isoformat():
            out.append(mode)
    return out


# ---------------------------------------------------------------- données
def fetch_market_data():
    """Retourne {nom: {last_date, last, prev, d1_pct, w_pct}} (dernière séance COMPLÈTE)."""
    import yfinance as yf

    today_utc = datetime.now(timezone.utc).date()
    out = {}
    for name, sym in MARKETS.items():
        hist = None
        for attempt in range(4):  # Yahoo refuse parfois : on réessaie
            try:
                hist = yf.Ticker(sym).history(period="6mo", interval="1d", auto_adjust=False)
                if len(hist):
                    break
            except Exception as e:
                print(f"{sym} tentative {attempt + 1} : {e}", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
        if hist is None or not len(hist):
            raise RuntimeError(f"Aucune donnée Yahoo pour {name} ({sym})")
        hist = hist.dropna(subset=["Close"])
        # on retire la bougie du jour (incomplète pour BTC / or)
        hist = hist[[d.date() < today_utc for d in hist.index]]
        closes = hist["Close"]
        if len(closes) < 3:
            raise RuntimeError(f"Pas assez de données pour {name} ({sym})")
        last_date = closes.index[-1].date()
        last, prev = float(closes.iloc[-1]), float(closes.iloc[-2])
        # variation hebdo : dernier cours vs dernier cours <= (date - 7 jours)
        ref_cut = last_date - timedelta(days=7)
        ref = closes[[d.date() <= ref_cut for d in closes.index]]
        week_ref = float(ref.iloc[-1]) if len(ref) else float(closes.iloc[0])
        out[name] = {
            "last_date": last_date.isoformat(),
            "last": last,
            "prev": prev,
            "d1_pct": (last / prev - 1) * 100,
            "w_pct": (last / week_ref - 1) * 100,
            "ohlc_d": _ohlc_rows(hist.tail(8)),
            "ohlc_w": _ohlc_rows(hist.resample("W").agg(
                {"Open": "first", "High": "max", "Low": "min", "Close": "last"}).dropna().tail(8)),
        }
    return out


def _ohlc_rows(df):
    return [(float(r["Open"]), float(r["High"]), float(r["Low"]), float(r["Close"]))
            for _, r in df.iterrows()]


def fetch_live_prices():
    """Prix actuel, variation sur 1 h et sur la journée, pour chaque marché.

    - 1 h : dernier cours 5 min vs cours d'il y a 60 min (None si marché fermé / pas de donnée).
    - jour : dernier cours vs clôture précédente (pour un marché fermé : clôture de la dernière séance).
    """
    import yfinance as yf

    now_utc = datetime.now(timezone.utc)
    out = {}
    for name, sym in LIVE_MARKETS.items():
        t = yf.Ticker(sym)
        intr = daily = None
        for attempt in range(4):
            try:
                intr = t.history(period="2d", interval="5m", auto_adjust=False)["Close"].dropna()
                daily = t.history(period="7d", interval="1d", auto_adjust=False)["Close"].dropna()
                if len(intr) and len(daily) >= 2:
                    break
            except Exception as e:
                print(f"{sym} tentative {attempt + 1} : {e}", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
        if intr is None or not len(intr) or daily is None or len(daily) < 2:
            if name in LIVE_EXTRA:
                print(f"Indicateur ignoré (pas de données) : {name} ({sym})", file=sys.stderr)
                continue
            raise RuntimeError(f"Pas de données en direct pour {name} ({sym})")

        last_ts = intr.index[-1]
        price = float(intr.iloc[-1])
        closed = (now_utc - last_ts.to_pydatetime()) > timedelta(minutes=45)

        hour_pct = None
        if not closed:
            ref_ts = last_ts - timedelta(minutes=60)
            ref = intr[intr.index <= ref_ts]
            if len(ref) and (ref_ts - ref.index[-1]) < timedelta(minutes=20):
                hour_pct = (price / float(ref.iloc[-1]) - 1) * 100

        # clôture de référence pour la journée
        prev_close = None
        if sym.endswith("=F"):
            # futures : le « jour » démarre la veille au soir, on prend le règlement précédent de Yahoo
            try:
                pc = float(t.fast_info["previous_close"])
                if pc > 0:
                    prev_close = pc
            except Exception as e:
                print(f"{sym} : règlement précédent indisponible ({e}), repli sur les clôtures", file=sys.stderr)
        if prev_close is None:
            if daily.index[-1].date() == last_ts.date():
                prev_close = float(daily.iloc[-2])
            else:
                prev_close = float(daily.iloc[-1])
        out[name] = {"price": price, "hour_pct": hour_pct,
                     "day_pct": (price / prev_close - 1) * 100, "closed": closed}
    return out


def mock_live_prices():
    return {
        "NQ (Nasdaq 100)": {"price": 25140.25, "hour_pct": 0.12, "day_pct": 0.42, "closed": False},
        "ES (S&P 500)": {"price": 6812.5, "hour_pct": -0.05, "day_pct": 0.31, "closed": False},
        "GC (Or)": {"price": 4215.1, "hour_pct": 0.2, "day_pct": -0.55, "closed": False},
        "Bitcoin": {"price": 91200.0, "hour_pct": -0.2, "day_pct": -1.9, "closed": False},
        "Ethereum": {"price": 3150.4, "hour_pct": -0.3, "day_pct": -2.4, "closed": False},
        "Dollar (DXY)": {"price": 104.32, "hour_pct": 0.02, "day_pct": 0.15, "closed": False},
        "EUR/USD": {"price": 1.0612, "hour_pct": -0.01, "day_pct": -0.2, "closed": False},
        "Pétrole (WTI)": {"price": 71.85, "hour_pct": 0.4, "day_pct": 1.1, "closed": False},
    }


def live_text(data):
    lines = []
    for name, d in data.items():
        dec = LIVE_DECIMALS.get(name, 0 if d["price"] > 10000 else 2)
        day = f"{d['day_pct']:+.2f} %".replace(".", ",")
        if d["closed"]:
            lines.append(f"🔒 **{name}** : {fr_num(d['price'], dec)}\n"
                         f"　marché fermé · dernière séance **{day}**")
        else:
            dot = "🟢" if d["day_pct"] >= 0 else "🔴"
            hr = "—" if d["hour_pct"] is None else f"{d['hour_pct']:+.2f} %".replace(".", ",")
            lines.append(f"{dot} **{name}** : {fr_num(d['price'], dec)}\n"
                         f"　1 h : **{hr}** · jour : **{day}**")
        if name in LIVE_GROUP_END and len(lines) < len(data):
            lines.append("")  # ligne vide entre groupes : indices / crypto / macro
    return "\n".join(lines)


def mock_market_data():
    last_date = (datetime.now(PARIS).date() - timedelta(days=1)).isoformat()
    fake = {"Nasdaq": (23200.5, 0.42, 1.8), "S&P 500": (6812.3, 0.31, 1.1),
            "Or": (4215.0, -0.55, 2.3), "Bitcoin": (91200.0, -1.9, -4.2)}
    import chart
    out = {}
    for k, v in fake.items():
        steps = [v[0] * (1 + (i - 7) * 0.004 * (1 if v[1] >= 0 else -1) * -1) for i in range(8)]
        ohlc = chart._fake_ohlc(steps[:-1] + [v[0]])
        out[k] = {"last_date": last_date, "last": v[0], "prev": v[0] / (1 + v[1] / 100),
                  "d1_pct": v[1], "w_pct": v[2], "ohlc_d": ohlc, "ohlc_w": ohlc}
    return out


def ref_date(data):
    """Date de référence = dernière séance des indices américains."""
    return data["S&P 500"]["last_date"]


def market_table(data, weekly=False):
    key = "w_pct" if weekly else "d1_pct"
    ref = ref_date(data)
    lines = []
    for name, d in data.items():
        pct = d[key]
        dot = "🟢" if pct >= 0 else "🔴"
        dec = 0 if d["last"] > 10000 else 2
        row = f"{dot} **{name}** : {fr_num(d['last'], dec)} ({pct:+.2f} %)".replace(".", ",")
        if not weekly and d["last_date"] != ref:
            row += f" · journée du {fr_date(datetime.fromisoformat(d['last_date']))}"
        lines.append(row)
    return "\n".join(lines)


# ---------------------------------------------------------------- rédaction
SYSTEM = """Tu es la plume de NEVO, une communauté francophone de trading sur Discord.
Ton : direct, clair, énergique mais sérieux. Tutoiement collectif évité : écris à l'impersonnel ou au « on ».
Règles strictes :
- Tu écris en français.
- Tu t'appuies sur des recherches web (sources financières fiables). N'invente rien.
- Les chiffres de marché fournis dans le bloc DONNÉES sont la référence : ne les recalcule pas, ne les contredis pas.
- N'avance un autre chiffre (taux, prévision, résultat) que s'il vient d'une source trouvée. Si tu n'es pas sûr, ne le mets pas.
- Jamais de conseil d'investissement : pas de « acheter », « vendre », « bon moment pour », pas de prévision de cours.
- Pas de phrase d'introduction ni de conclusion, pas de titre : uniquement le contenu du post.
- Format Discord : puces « • », 4 à 7 puces maximum, 1 à 2 phrases chacune, **gras** pour l'essentiel. Maximum 1500 caractères.
- Les heures sont en heure de Paris."""

MODE_PROMPTS = {
    "recap": (
        "Écris la section « Pourquoi ça a bougé » : les 4 à 6 faits marquants qui expliquent les "
        "mouvements de la dernière séance (indices américains, or, Bitcoin) : statistiques, banques "
        "centrales, résultats d'entreprises, actualité géopolitique. Associe si possible chaque fait "
        "au marché concerné."
    ),
    "agenda": (
        "Écris l'agenda du jour : les annonces importantes d'aujourd'hui qui peuvent faire bouger les "
        "marchés (publications macro-économiques américaines et européennes, discours de banquiers "
        "centraux, grosses publications de résultats, événements crypto/or notables), avec l'heure de "
        "Paris quand elle est connue. Classe par heure. S'il n'y a rien de majeur, dis-le en une phrase."
    ),
    "weekly_review": (
        "Écris le bilan de la semaine : les 4 à 6 grands thèmes qui ont fait bouger les marchés "
        "(indices américains, or, Bitcoin) cette semaine, dans l'ordre d'importance."
    ),
    "week_ahead": (
        "Écris la semaine à venir : les gros rendez-vous de la semaine prochaine pouvant faire bouger "
        "les marchés (statistiques macro américaines, réunions et discours de banques centrales, "
        "résultats d'entreprises majeures, événements crypto/or). Organise par jour (lundi, mardi...) "
        "avec les heures de Paris quand elles sont connues. Signale les jours fériés de marché."
    ),
}

TITLES = {
    "recap": "📊 Récap de marché",
    "agenda": "🗓️ Agenda du jour",
    "weekly_review": "📈 Bilan de la semaine",
    "week_ahead": "🔭 La semaine à venir",
    "question": "❓ Question du jour",
    "mot": "📚 Mot du jour",
    "prix": "💹 Prix en direct",
    "fiche": "🏢 Fiche entreprise",
}

# Thème de la question selon le jour de la semaine (0 = lundi)
QUESTION_THEMES = {
    0: "trading : analyse technique, lecture de graphique, construction d'un setup",
    1: "crypto : Bitcoin, Ethereum, cycles, on-chain, risques propres aux cryptomonnaies",
    2: "analyse d'entreprise : lire un bilan, valorisation, ratios (PER, marge, dette), avantage concurrentiel",
    3: "investissement long terme : ETF, diversification, DCA, allocation d'actifs, fiscalité de base",
    4: "psychologie et gestion du risque : taille de position, stop, discipline, erreurs classiques du trader",
    5: "macro-économie et marchés : taux, inflation, banques centrales, liens entre classes d'actifs",
    6: "culture trading et débutants : vocabulaire, bonnes pratiques, pièges à éviter, mise en situation",
}
QUESTION_HISTORY_MAX = 40


def write_with_claude(mode, data, now):
    import anthropic

    client = anthropic.Anthropic()
    context = {
        "date_et_heure_paris": now.strftime("%A %d/%m/%Y %H:%M"),
        "jour": fr_date(now.date()),
        "donnees_marches": data,
    }
    user = (
        f"{MODE_PROMPTS[mode]}\n\nDONNÉES :\n{json.dumps(context, ensure_ascii=False, indent=2)}\n\n"
        "Fais tes recherches puis réponds uniquement avec le contenu final du post."
    )
    messages = [{"role": "user", "content": user}]
    tools = [{
        "type": "web_search_20250305", "name": "web_search", "max_uses": 6,
        "user_location": {"type": "approximate", "country": "FR", "timezone": "Europe/Paris"},
    }]
    def run_once():
        msgs = list(messages)
        resp = None
        for _ in range(4):  # gère pause_turn
            resp = client.messages.create(model=MODEL, max_tokens=4000, system=SYSTEM,
                                          messages=msgs, tools=tools)
            if resp.stop_reason != "pause_turn":
                break
            msgs.append({"role": "assistant", "content": resp.content})
        return resp

    def extract(resp):
        # on regroupe les blocs de texte consécutifs ; on garde le dernier groupe substantiel
        runs, cur = [], []
        for b in resp.content:
            if b.type == "text":
                cur.append(b.text)
            elif cur:
                runs.append("".join(cur).strip())
                cur = []
        if cur:
            runs.append("".join(cur).strip())
        runs = [r for r in runs if r]
        big = [r for r in runs if len(r) > 200]
        return (big or runs or [""])[-1]

    text = ""
    for attempt in range(2):
        resp = run_once()
        text = extract(resp)
        if text:
            break
        kinds = [b.type for b in resp.content]
        print(f"Réponse vide (tentative {attempt + 1}) stop_reason={resp.stop_reason} blocs={kinds}",
              file=sys.stderr)
    if not text:
        raise RuntimeError("Réponse vide du modèle")

    sources, seen = [], set()
    for b in resp.content:
        if b.type == "text":
            for c in getattr(b, "citations", None) or []:
                url = getattr(c, "url", None)
                if url and url not in seen:
                    seen.add(url)
                    sources.append(url)
    return text, sources[:4]


QUESTION_SYSTEM = """Tu animes NEVO, une communauté francophone de trading sur Discord.
Tu écris UNE question du jour pour lancer la discussion.
Règles :
- En français, une seule question (ou une question + une courte mise en situation d'une phrase), 300 caractères maximum.
- Tutoie toujours les membres (« tu », « ton », « ta »), jamais de vouvoiement ni de « vous ».
- Reste simple et courte : une seule question, pas de seconde question enchaînée.
- Ouverte : elle doit pousser les membres à argumenter et partager leur expérience, pas à répondre par oui/non.
- Accessible à un débutant tout en restant intéressante pour un confirmé.
- Aucun conseil d'investissement, aucune prévision de cours, aucune promesse de gains.
- Pas de formule d'introduction, pas de guillemets, pas d'émoji : uniquement le texte de la question."""


def write_question(now, history):
    import anthropic

    theme = QUESTION_THEMES[now.weekday()]
    recent = "\n".join(f"- {q}" for q in history[-QUESTION_HISTORY_MAX:]) or "(aucune)"
    user = (f"Thème du jour : {theme}.\n\nQuestions déjà posées récemment (n'en répète aucune, "
            f"ni l'idée, ni la formulation) :\n{recent}\n\nÉcris la question du jour.")
    resp = anthropic.Anthropic().messages.create(
        model=MODEL, max_tokens=400, system=QUESTION_SYSTEM,
        messages=[{"role": "user", "content": user}])
    text = "".join(b.text for b in resp.content if b.type == "text").strip().strip('"«» ')
    if not text:
        raise RuntimeError("Question vide")
    return text[:600]


MOT_SYSTEM = """Tu animes NEVO, une communauté francophone de trading sur Discord.
Tu écris le « Mot du jour » : un terme de vocabulaire du trading / de l'investissement expliqué simplement.
Format EXACT (Markdown Discord), rien avant, rien après :
**<Terme>** <équivalent anglais éventuel entre parenthèses>
<définition en 1 à 2 phrases, claire pour un débutant>

**Exemple :** <une phrase concrète avec des chiffres simples>

**À retenir :** <une phrase pratique, un piège à éviter ou une bonne habitude>
Règles :
- En français, tutoiement (« tu », « ton »), jamais de vouvoiement.
- 600 caractères maximum au total.
- Exact et prudent : si un terme a plusieurs sens, donne le plus courant.
- Aucun conseil d'investissement, aucune prévision de cours."""


def write_mot(now, history):
    import anthropic

    theme = QUESTION_THEMES[now.weekday()]
    recent = ", ".join(history[-QUESTION_HISTORY_MAX:]) or "(aucun)"
    user = (f"Domaine du jour : {theme}.\n\nTermes déjà expliqués (n'en répète aucun) : {recent}\n\n"
            "Choisis UN terme utile dans ce domaine et écris le Mot du jour.")
    resp = anthropic.Anthropic().messages.create(
        model=MODEL, max_tokens=500, system=MOT_SYSTEM,
        messages=[{"role": "user", "content": user}])
    text = "".join(b.text for b in resp.content if b.type == "text").strip()
    if not text:
        raise RuntimeError("Mot vide")
    return text[:1200]


def extract_term(text):
    """Premier passage en gras = le terme (pour l'historique)."""
    import re
    m = re.search(r"\*\*(.+?)\*\*", text)
    return (m.group(1).strip() if m else text.split("\n")[0][:60])


# ---------------------------------------------------------------- fiche entreprise
# Grandes valeurs connues (symbole Yahoo, nom). Le bot en choisit une par semaine sans répéter
# les 40 dernières (l'historique est gardé dans state.json).
FICHE_POOL = [
    ("AAPL", "Apple"), ("MSFT", "Microsoft"), ("NVDA", "Nvidia"), ("AMZN", "Amazon"),
    ("GOOGL", "Alphabet (Google)"), ("META", "Meta Platforms"), ("TSLA", "Tesla"),
    ("NFLX", "Netflix"), ("AMD", "AMD"), ("INTC", "Intel"), ("AVGO", "Broadcom"),
    ("ORCL", "Oracle"), ("CRM", "Salesforce"), ("ADBE", "Adobe"), ("QCOM", "Qualcomm"),
    ("TSM", "TSMC"), ("ASML", "ASML"), ("PLTR", "Palantir"), ("UBER", "Uber"),
    ("ABNB", "Airbnb"), ("PYPL", "PayPal"), ("SHOP", "Shopify"), ("COIN", "Coinbase"),
    ("JPM", "JPMorgan Chase"), ("V", "Visa"), ("MA", "Mastercard"), ("BAC", "Bank of America"),
    ("GS", "Goldman Sachs"), ("BRK-B", "Berkshire Hathaway"),
    ("KO", "Coca-Cola"), ("PEP", "PepsiCo"), ("MCD", "McDonald's"), ("NKE", "Nike"),
    ("DIS", "Disney"), ("WMT", "Walmart"), ("COST", "Costco"), ("HD", "Home Depot"),
    ("PG", "Procter & Gamble"), ("JNJ", "Johnson & Johnson"), ("PFE", "Pfizer"),
    ("LLY", "Eli Lilly"), ("UNH", "UnitedHealth"), ("XOM", "ExxonMobil"), ("CVX", "Chevron"),
    ("BA", "Boeing"), ("CAT", "Caterpillar"), ("GE", "GE Aerospace"), ("LMT", "Lockheed Martin"),
    ("MC.PA", "LVMH"), ("OR.PA", "L'Oréal"), ("RMS.PA", "Hermès"), ("AIR.PA", "Airbus"),
    ("TTE.PA", "TotalEnergies"), ("SAN.PA", "Sanofi"), ("BNP.PA", "BNP Paribas"),
    ("SU.PA", "Schneider Electric"), ("SAF.PA", "Safran"), ("DG.PA", "Vinci"), ("CS.PA", "AXA"),
]


def pick_companies(history):
    """Candidats dans un ordre aléatoire, ceux de l'historique en dernier."""
    import random
    pool = FICHE_POOL[:]
    random.shuffle(pool)
    recent = set(history[-QUESTION_HISTORY_MAX:])
    return [c for c in pool if c[0] not in recent] + [c for c in pool if c[0] in recent]


def fetch_fiche_data(symbol, name):
    """Chiffres clés d'une entreprise (Yahoo Finance). Lève une erreur si le cours manque."""
    import yfinance as yf

    t = yf.Ticker(symbol)
    info, hist = {}, None
    for attempt in range(3):
        try:
            hist = t.history(period="1y", interval="1d", auto_adjust=False)["Close"].dropna()
            info = t.info or {}
            if len(hist) > 20 and info:
                break
        except Exception as e:
            print(f"{symbol} tentative {attempt + 1} : {e}", file=sys.stderr)
        time.sleep(4 * (attempt + 1))
    if hist is None or len(hist) < 20 or not info:
        raise RuntimeError(f"Pas de données pour {symbol}")

    price = float(hist.iloc[-1])
    year_start = hist[hist.index.year == hist.index[-1].year]
    prev_year = hist[hist.index.year < hist.index[-1].year]
    ytd_ref = float(prev_year.iloc[-1]) if len(prev_year) else float(year_start.iloc[0])
    hi = float(hist.max())
    div_rate = info.get("dividendRate")
    return {
        "symbol": symbol, "name": name, "long_name": info.get("longName") or name,
        "sector": info.get("sector"), "industry": info.get("industry"),
        "currency": info.get("currency") or "USD", "price": price,
        "market_cap": info.get("marketCap"),
        "perf_1y": (price / float(hist.iloc[0]) - 1) * 100,
        "perf_ytd": (price / ytd_ref - 1) * 100,
        "from_high": (price / hi - 1) * 100,
        "pe": info.get("trailingPE"), "fwd_pe": info.get("forwardPE"),
        "ps": info.get("priceToSalesTrailing12Months"),
        "op_margin": info.get("operatingMargins"), "net_margin": info.get("profitMargins"),
        "rev_growth": info.get("revenueGrowth"),
        # Yahoo donne la dette / capitaux propres en % (150 = 1,5x)
        "debt_eq": (info["debtToEquity"] / 100) if info.get("debtToEquity") is not None else None,
        "div_yield": (div_rate / price * 100) if div_rate else None,
    }


def mock_fiche_data():
    return {"symbol": "MOCK", "name": "Entreprise Test", "long_name": "Entreprise Test SA",
            "sector": "Technologie", "industry": "Logiciels", "currency": "USD", "price": 189.5,
            "market_cap": 2.9e12, "perf_1y": 12.3, "perf_ytd": 8.1, "from_high": -5.2,
            "pe": 29.1, "fwd_pe": 26.4, "ps": 7.6, "op_margin": 0.30, "net_margin": 0.25,
            "rev_growth": 0.06, "debt_eq": 1.5, "div_yield": 0.5}


def _pct(x, signed=True):
    if x is None:
        return "n/d"
    return (f"{x:+.1f} %" if signed else f"{x:.1f} %").replace(".", ",")


def _ratio(x, suffix=""):
    return "n/d" if x is None else f"{x:.1f}{suffix}".replace(".", ",")


def _big(x, cur):
    if not x:
        return "n/d"
    for div, unit in ((1e12, "T"), (1e9, "Md"), (1e6, "M")):
        if x >= div:
            return f"{x / div:.1f} {unit} {cur}".replace(".", ",")
    return f"{x:,.0f} {cur}".replace(",", " ")


def fiche_figures(d):
    """Bloc de chiffres clés : calculé à partir des données, jamais écrit par le modèle."""
    cur = d["currency"]
    frac = lambda v: None if v is None else v * 100
    lines = [
        f"💰 **Cours** : {fr_num(d['price'])} {cur} · **Capitalisation** : {_big(d['market_cap'], cur)}",
        f"📈 **Performance** : 1 an {_pct(d['perf_1y'])} · depuis le 1er janvier {_pct(d['perf_ytd'])}"
        f" · vs plus haut sur 1 an {_pct(d['from_high'])}",
        f"🧮 **Valorisation** : PER {_ratio(d['pe'])} · PER prévisionnel {_ratio(d['fwd_pe'])}"
        f" · cours / chiffre d'affaires {_ratio(d['ps'])}",
        f"📊 **Rentabilité** : marge opérationnelle {_pct(frac(d['op_margin']), False)}"
        f" · marge nette {_pct(frac(d['net_margin']), False)}"
        f" · croissance du CA {_pct(frac(d['rev_growth']))}",
        f"🏦 **Dette / capitaux propres** : {_ratio(d['debt_eq'], 'x')}"
        f" · **Dividende** : {_pct(d['div_yield'], False) if d['div_yield'] else 'aucun'}",
    ]
    return "\n".join(lines)


FICHE_SYSTEM = """Tu animes NEVO, une communauté francophone de trading sur Discord.
Tu rédiges la partie qualitative d'une « Fiche entreprise » pour des débutants et intermédiaires.
Tu reçois les chiffres de l'entreprise (ne les recopie pas : ils sont déjà affichés au-dessus de ton texte).
Fais 2 ou 3 recherches web pour connaître l'actualité récente (derniers résultats, produits, risques).
Format EXACT (Markdown Discord), rien avant, rien après :
**🏢 Activité**
<2 phrases : ce que fait l'entreprise et comment elle gagne de l'argent>

**💪 Points forts**
• <point 1>
• <point 2>

**⚠️ Points de vigilance**
• <point 1>
• <point 2>

**👀 À suivre**
• <prochain événement ou publication connu, ou facteur à surveiller>

Règles :
- En français, tutoiement si tu t'adresses au lecteur, ton clair et pédagogique.
- 1 400 caractères maximum au total.
- N'invente aucun chiffre : cite uniquement ceux fournis ou trouvés dans tes recherches, avec leur date.
- Aucun conseil d'investissement : pas d'« acheter » / « vendre » / « sous-évalué » / « bonne affaire »,
  pas d'objectif de cours, pas de prévision de cours. Décris, ne recommande pas.
- Pas de source ni d'URL dans le texte."""


def write_fiche(d, now):
    import anthropic

    ctx = {k: v for k, v in d.items() if v is not None}
    user = (f"Date : {fr_date(now.date())}.\n\nCHIFFRES (déjà affichés) :\n"
            f"{json.dumps(ctx, ensure_ascii=False, indent=2)}\n\n"
            f"Écris la fiche qualitative de {d['long_name']} ({d['symbol']}).")
    client = anthropic.Anthropic()
    tools = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3,
              "user_location": {"type": "approximate", "country": "FR", "timezone": "Europe/Paris"}}]
    for attempt in range(2):
        msgs = [{"role": "user", "content": user}]
        resp = None
        for _ in range(4):  # gère pause_turn
            resp = client.messages.create(model=MODEL, max_tokens=3000, system=FICHE_SYSTEM,
                                          messages=msgs, tools=tools)
            if resp.stop_reason != "pause_turn":
                break
            msgs.append({"role": "assistant", "content": resp.content})
        runs, cur = [], []
        for b in resp.content:
            if b.type == "text":
                cur.append(b.text)
            elif cur:
                runs.append("".join(cur).strip())
                cur = []
        if cur:
            runs.append("".join(cur).strip())
        runs = [r for r in runs if "Activité" in r] or [r for r in runs if r]
        if runs:
            return runs[-1][:2200]
        print(f"Fiche vide (tentative {attempt + 1}) stop_reason={resp.stop_reason}", file=sys.stderr)
    raise RuntimeError("Fiche vide")


def mock_fiche_text():
    return ("**🏢 Activité**\nTexte de test généré hors ligne. [MOCK]\n\n**💪 Points forts**\n• Point fort test\n"
            "• Deuxième point test\n\n**⚠️ Points de vigilance**\n• Risque test\n\n**👀 À suivre**\n• Événement test")


def build_fiche_post(d, text):
    place = " · ".join(x for x in (d["sector"], d["industry"]) if x)
    title = f"🏢 Fiche entreprise — {d['name']} ({d['symbol']})"
    parts = [f"*{place}*" if place else "", "", fiche_figures(d), "",
             "*PER = cours ÷ bénéfice par action : il se compare à celui du secteur, pas dans l'absolu.*",
             "", text]
    return title, "\n".join(parts).strip()[:4000]


def mock_write(mode, data, now):
    return ("• **[MOCK]** Texte de test généré hors ligne pour vérifier la mise en forme.\n"
            "• Deuxième puce de test : **à 14h30**, publication fictive."), ["https://example.com/article"]


# ---------------------------------------------------------------- Discord
def build_post(mode, data, text, sources, now):
    weekly = mode in ("weekly_review",)
    parts = []
    title = TITLES[mode]
    if mode in ("recap", "weekly_review"):
        sess_dt = datetime.fromisoformat(ref_date(data))
        if mode == "recap":
            title += f" — clôtures du {fr_date(sess_dt)}"
        else:
            title += f" — semaine du {fr_date(sess_dt - timedelta(days=sess_dt.weekday()))}"
        parts.append(market_table(data, weekly=weekly))
        parts.append("")
        parts.append("**Ce qui a fait bouger les marchés**" if mode == "recap"
                     else "**Les temps forts de la semaine**")
    elif mode == "question":
        title += f" — {fr_date(now.date())}"
        parts.append(text)
        parts.append("\n💬 *Réponds ici dans le salon, argumente et partage ton expérience. "
                     "Tout le monde peut réagir aux réponses des autres.*")
        return title, "\n".join(parts)[:4000]
    elif mode == "mot":
        title += f" — {fr_date(now.date())}"
        parts.append(text)
        return title, "\n".join(parts)[:4000]
    elif mode == "agenda":
        title += f" — {fr_date(now.date())}"
    else:
        next_monday = now.date() + timedelta(days=7 - now.weekday())
        title += f" — semaine du {fr_date(next_monday)}"
    parts.append(text)
    return title, "\n".join(parts)[:4000]


def webhook_for(mode):
    return os.environ[WEBHOOK_ENVS.get(mode, "DISCORD_WEBHOOK_URL")]


JOURS_ABR = ["LUN.", "MAR.", "MER.", "JEU.", "VEN.", "SAM.", "DIM."]


def build_chart(mode, data, now, out_path):
    """Image « poster » des 4 marchés (recap : séances du jour ; bilan : bougies hebdo). None si échec."""
    try:
        import chart
        weekly = mode == "weekly_review"
        sess = datetime.fromisoformat(ref_date(data))
        if weekly:
            monday = sess - timedelta(days=sess.weekday())
            title, label = "BILAN DE LA SEMAINE", f"SEM. {monday:%d.%m}"
        else:
            title, label = "RÉCAP DE MARCHÉ", f"{JOURS_ABR[sess.weekday()]} {sess:%d.%m}"
        cards = [{"name": name.upper(), "price": d["last"], "pct": d["w_pct" if weekly else "d1_pct"],
                  "dec": 0 if d["last"] > 10000 else 2, "ohlc": d["ohlc_w" if weekly else "ohlc_d"]}
                 for name, d in data.items()]
        return chart.make_recap_chart(
            cards, label, out_path, title=title,
            logo_path=os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "logo_sur_vert.png"))
    except Exception as e:  # le post part quand même, sans image
        print(f"Image impossible : {e}", file=sys.stderr)
        return None


def post_discord(webhook, title, description, image_path=None):
    embed = {"title": title, "description": description, "color": MINT,
             "footer": {"text": DISCLAIMER},
             "timestamp": datetime.now(timezone.utc).isoformat()}
    payload = {"avatar_url": AVATAR_URL, "embeds": [embed]}
    if not image_path:
        req = urllib.request.Request(
            webhook, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "nevo-news-bot/1.0"})
    else:
        embed["image"] = {"url": "attachment://recap.png"}
        boundary = "----nevo" + os.urandom(8).hex()
        with open(image_path, "rb") as f:
            img = f.read()
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"payload_json\"\r\n"
                f"Content-Type: application/json\r\n\r\n{json.dumps(payload)}\r\n"
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"files[0]\"; filename=\"recap.png\"\r\n"
                f"Content-Type: image/png\r\n\r\n").encode() + img + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            webhook, data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                     "User-Agent": "nevo-news-bot/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        r.read()


def _discord_request(url, payload, method):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method=method,
        headers={"Content-Type": "application/json", "User-Agent": "nevo-news-bot/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        body = r.read()
    return json.loads(body) if body else {}


def upsert_live_message(webhook, title, description, now):
    """Modifie le message de prix existant (id gardé dans state.json) ; le recrée s'il a été supprimé."""
    embed = {"title": title, "description": description, "color": MINT,
             "footer": {"text": f"Mis à jour à {now.strftime('%H:%M')} (Paris) • Données Yahoo Finance, "
                                "décalage possible • Pas un conseil financier"}}
    state = load_state()
    msg_id = state.get("prix_message_id")
    if msg_id:
        try:
            _discord_request(f"{webhook}/messages/{msg_id}", {"embeds": [embed]}, "PATCH")
            return msg_id
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            print("Message de prix introuvable (supprimé ?) : on le recrée.", file=sys.stderr)
    res = _discord_request(f"{webhook}?wait=true", {"avatar_url": AVATAR_URL, "embeds": [embed]}, "POST")
    new_id = res["id"]
    state["prix_message_id"] = new_id
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
    return new_id


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=list(TITLES))
    ap.add_argument("--due", action="store_true",
                    help="affiche les posts à publier maintenant (séparés par des espaces) et quitte")
    ap.add_argument("--skip-if-posted", action="store_true",
                    help="ne rien faire si ce post a déjà été publié aujourd'hui")
    ap.add_argument("--mark", action="store_true",
                    help="après publication, note dans state.json que ce post est fait aujourd'hui")
    ap.add_argument("--dry-run", action="store_true", help="affiche le post sans l'envoyer")
    ap.add_argument("--mock", action="store_true", help="données et texte factices (test hors ligne)")
    ap.add_argument("--only-paris-hour", type=int, default=None,
                    help="ne rien faire si l'heure de Paris n'est pas celle-ci (gestion heure d'été/hiver)")
    args = ap.parse_args()

    now = datetime.now(PARIS)
    if args.due:
        print(" ".join(due_modes(now, load_state())))
        return 0
    if not args.mode:
        ap.error("--mode est requis (sauf avec --due)")
    if args.skip_if_posted and args.mode != "prix" and load_state().get(args.mode) == now.date().isoformat():
        print(f"{args.mode} déjà publié aujourd'hui : rien à faire.")
        return 0
    if args.only_paris_hour is not None and now.hour != args.only_paris_hour:
        print(f"Heure de Paris = {now.hour}h, attendu {args.only_paris_hour}h : rien à faire.")
        return 0

    if args.mode == "prix":
        try:
            data = mock_live_prices() if args.mock else fetch_live_prices()
        except Exception as e:
            # on ne fait pas échouer le lancement (sinon un e-mail d'erreur chaque heure) :
            # le message reste à sa dernière valeur et son horodatage montre qu'il n'a pas bougé
            print(f"Prix indisponibles ce coup-ci : {e}", file=sys.stderr)
            return 0
        description = live_text(data)
        if args.dry_run:
            print(f"# {TITLES['prix']}\n\n{description}\n\n— Mis à jour à {now.strftime('%H:%M')} (Paris)")
            return 0
        upsert_live_message(webhook_for("prix"), TITLES["prix"], description, now)
        print("Prix mis à jour :", now.strftime("%H:%M"))
        return 0

    if args.mode == "question":
        data, sources = {}, []
        try:
            text = ("Quelle est, selon toi, l'erreur la plus coûteuse d'un trader débutant, et "
                    "comment l'éviter ? [MOCK]") if args.mock else write_question(
                        now, load_state().get("question_history", []))
        except Exception as e:
            print(f"Question impossible : {e}", file=sys.stderr)
            return 1
    elif args.mode == "fiche":
        history = load_state().get("fiche_history", [])
        if args.mock:
            d, text = mock_fiche_data(), mock_fiche_text()
        else:
            d = None
            for symbol, name in pick_companies(history)[:5]:
                try:
                    d = fetch_fiche_data(symbol, name)
                    break
                except Exception as e:
                    print(f"{symbol} ignoré : {e}", file=sys.stderr)
            if d is None:
                print("Fiche impossible : aucune donnée disponible", file=sys.stderr)
                return 1
            try:
                text = write_fiche(d, now)
            except Exception as e:
                print(f"Rédaction de la fiche impossible : {e}", file=sys.stderr)
                return 1
        title, description = build_fiche_post(d, text)
        if args.dry_run:
            print(f"# {title}\n\n{description}\n\n— {DISCLAIMER}")
            return 0
        post_discord(webhook_for("fiche"), title, description)
        print("Publié :", title)
        if args.mark:
            mark_posted("fiche", now, question=d["symbol"])
        return 0
    elif args.mode == "mot":
        data, sources = {}, []
        try:
            text = ("**Slippage** (slippage)\nÉcart entre le prix attendu et le prix réellement obtenu. [MOCK]\n\n"
                    "**Exemple :** tu veux acheter à 100, tu es exécuté à 100,20.\n\n"
                    "**À retenir :** il augmente quand le marché va vite.") if args.mock else write_mot(
                        now, load_state().get("mot_history", []))
        except Exception as e:
            print(f"Mot impossible : {e}", file=sys.stderr)
            return 1
    else:
        data = mock_market_data() if args.mock else fetch_market_data()
        try:
            text, sources = (mock_write if args.mock else write_with_claude)(args.mode, data, now)
        except Exception as e:
            print(f"Rédaction impossible : {e}", file=sys.stderr)
            if args.mode in ("recap", "weekly_review"):
                text, sources = "*(Commentaire indisponible aujourd'hui.)*", []  # on publie au moins les chiffres
            else:
                return 1

    title, description = build_post(args.mode, data, text, sources, now)
    image = None
    if args.mode in ("recap", "weekly_review"):
        image = build_chart(args.mode, data, now, os.path.join(tempfile.gettempdir(), "nevo_recap.png"))
    if args.dry_run:
        print(f"# {title}\n\n{description}\n\n— {DISCLAIMER}")
        if image:
            print(f"\n[Image générée : {image}]")
        return 0
    post_discord(webhook_for(args.mode), title, description, image)
    print("Publié :", title)
    if args.mark:
        memo = {"question": text, "mot": extract_term(text) if args.mode == "mot" else None}.get(args.mode)
        mark_posted(args.mode, now, question=memo)
    return 0


if __name__ == "__main__":
    sys.exit(main())
