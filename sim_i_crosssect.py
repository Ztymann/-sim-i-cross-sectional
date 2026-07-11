#!/usr/bin/env python3
"""Sim I — Momentum cross-sectionnel marche-neutre (simulation papier, 10/07/2026).

Remplace Sim H (breakout 4h, suspendue le 10/07 a la demande de Zoumana).
Strategie validee par backtest 180j (`backtest_crosssect.py`,
`robustesse_crosssect.py`) : net +794$, edge brut +0,979%, 24/24 combos
positifs, drawdown max 151$ (le plus faible de toutes les strategies testees).

Principe : tous les 3 jours, classer les 20 actifs par rendement des 14
derniers jours ; LONG les 3 meilleurs, SHORT les 3 pires, a montants egaux.
Le pari n'est pas "le marche monte" mais "les forts restent forts
RELATIVEMENT aux faibles" — neutre aux krachs generalises (3 longs + 3
shorts s'annulent face a un mouvement d'ensemble).

Frais : 0,07% du notionnel par aller-retour, payes UNIQUEMENT sur les
positions qui changent au rebalancement (celles qu'on garde ne coutent rien).

Cron : 1x/jour apres la cloture quotidienne UTC. Ne rebalance que si 3 jours
se sont ecoules ; les autres jours, silencieux (pas de spam Telegram).
Etat dans state.json sous la cle "sim_i".
"""
import os
import json
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import requests

from state_lock import state_lock

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
BASE_DIR = Path("/root/trading-simulation")
STATE_FILE = BASE_DIR / "state.json"

# Memes 20 actifs que Sim H / Sim A'.
SYMBOLS = {
    "AAVE": "AAVEUSDT", "ADA": "ADAUSDT", "ARB": "ARBUSDT",
    "DOGE": "DOGEUSDT", "ENA": "ENAUSDT", "FET": "FETUSDT",
    "LTC": "LTCUSDT", "NEAR": "NEARUSDT", "OP": "OPUSDT",
    "RENDER": "RENDERUSDT", "SEI": "SEIUSDT", "SOL": "SOLUSDT",
    "SUI": "SUIUSDT", "TAO": "TAOUSDT", "TIA": "TIAUSDT",
    "UNI": "UNIUSDT", "WLD": "WLDUSDT", "XLM": "XLMUSDT",
    "XPL": "XPLUSDT", "ZEC": "ZECUSDT",
}

# Parametres du backtest (meilleure combinaison de la grille 24/24 positive).
LOOKBACK_J = 14        # classement par rendement des 14 derniers jours
K = 3                  # 3 longs + 3 shorts
REBAL_J = 3            # rebalancement tous les 3 jours
MAX_TRADE = 86         # mise (marge) par position, comme Sim H / Sim A'
LEVIER = 3
FRAIS_ROUND_TRIP = 2 * 0.00035  # 0,07% du notionnel (taker/taker Hyperliquid)

BANNIERE = "⚖️ <b>SIM I — Cross-sectionnel</b>"


def fetch_closes(pair, limit=LOOKBACK_J + 2):
    """Clotures quotidiennes, la derniere bougie (en cours) est EXCLUE :
    le signal se calcule sur des journees terminees, comme au backtest."""
    url = f"https://api.binance.com/api/v3/klines?symbol={pair}&interval=1d&limit={limit}"
    d = json.load(urllib.request.urlopen(url, timeout=15))
    return [float(k[4]) for k in d[:-1]]


def telegram(msg):
    try:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                      json={"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "HTML"},
                      timeout=10)
    except Exception:
        pass


def charger(state):
    return state.setdefault("sim_i", {
        "gains": 0, "pertes": 0, "pnl": 0.0,
        "positions": {},          # sym -> {"sens": 1/-1, "prix": entree du cycle}
        "dernier_rebal": None,
        "hist": [],
    })


def main():
    maintenant = datetime.now(timezone.utc)
    closes = {}
    for sym, pair in SYMBOLS.items():
        try:
            closes[sym] = fetch_closes(pair)
        except Exception as e:
            print(f"Erreur {sym}: {e}")

    with state_lock():
        state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
        sim = charger(state)

        # Rebalance uniquement tous les REBAL_J jours.
        if sim["dernier_rebal"]:
            age_j = (maintenant - datetime.fromisoformat(sim["dernier_rebal"])).total_seconds() / 86400
            if age_j < REBAL_J - 0.1:      # -0.1 : tolerance de derive du cron
                print(f"Sim I — prochain rebalancement dans {REBAL_J - age_j:.1f}j. "
                      f"P&L {sim['pnl']:+.2f}$, {len(sim['positions'])} positions")
                return

        # 1) classement par rendement des LOOKBACK_J derniers jours
        scores = {}
        for sym, c in closes.items():
            if len(c) >= LOOKBACK_J + 1 and c[-1 - LOOKBACK_J] > 0:
                scores[sym] = (c[-1] - c[-1 - LOOKBACK_J]) / c[-1 - LOOKBACK_J]
        if len(scores) < 2 * K:
            print(f"Sim I — donnees insuffisantes ({len(scores)} actifs), rebalancement saute")
            return
        classe = sorted(scores, key=scores.get, reverse=True)
        cible = {s: 1 for s in classe[:K]}
        cible.update({s: -1 for s in classe[-K:]})

        lignes = []
        frais_unite = MAX_TRADE * LEVIER * FRAIS_ROUND_TRIP

        # 2) solder le PnL du cycle ecoule pour toutes les positions tenues
        for sym, p in sim["positions"].items():
            c = closes.get(sym)
            if not c:
                continue
            pct = p["sens"] * (c[-1] - p["prix"]) / p["prix"]
            gain = round(MAX_TRADE * LEVIER * pct, 2)
            change = cible.get(sym) != p["sens"]
            pnl = round(gain - (frais_unite if change else 0.0), 2)
            sim["pnl"] = round(sim["pnl"] + pnl, 2)
            if change:                      # position fermee : compte au score
                sim["gains" if pnl > 0 else "pertes"] += 1
                sim["hist"].append({"sym": sym, "sens": p["sens"], "prix": p["prix"],
                                    "exit": c[-1], "pnl": pnl, "ferme": maintenant.isoformat()})
                lignes.append(f"{'✅' if pnl > 0 else '❌'} {sym} {'LONG' if p['sens'] > 0 else 'SHORT'} "
                              f"fermé → <b>{pnl:+.2f}$</b>")
            else:                           # gardee : PnL du cycle encaisse, nouveau point d'entree
                lignes.append(f"🔄 {sym} {'LONG' if p['sens'] > 0 else 'SHORT'} garde ({pnl:+.2f}$ ce cycle)")

        # 3) nouvelles positions. Frais : comme au backtest, 1 x frais_unite
        #    (round-trip complet) par CHANGEMENT — deja deduit dans la boucle
        #    de solde pour les actifs qu'on tenait ; reste a le deduire pour
        #    les actifs qui entrent sans avoir ete tenus du tout.
        for sym, sens in cible.items():
            if sim["positions"].get(sym, {}).get("sens") != sens:
                if sym not in sim["positions"]:
                    sim["pnl"] = round(sim["pnl"] - frais_unite, 2)
                lignes.append(f"🆕 <b>{sym} {'LONG' if sens > 0 else 'SHORT'}</b> @ {closes[sym][-1]:.4f} "
                              f"(rendement 14j {scores[sym]*100:+.1f}%)")

        sim["positions"] = {s: {"sens": v, "prix": closes[s][-1]} for s, v in cible.items()}
        sim["dernier_rebal"] = maintenant.isoformat()
        STATE_FILE.write_text(json.dumps(state, indent=2))

    entete = (f"{BANNIERE}\n📅 {maintenant.strftime('%d/%m/%Y %H:%M')} UTC — rebalancement\n"
              f"Fermes: {sim['gains']}G/{sim['pertes']}P | P&L <b>{sim['pnl']:+.2f}$</b>\n\n")
    msg = entete + "\n".join(lignes) + f"\n\nPanier : {K} LONG + {K} SHORT, prochain rebal dans {REBAL_J}j"
    print(msg)
    telegram(msg)


if __name__ == "__main__":
    main()
